# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A throwaway router PKI and a loopback TLS server that records the raw bytes it receives.

Fixtures:
- ``router_pki``: a CA, router certs for ``router.test`` and ``wrong.test``, and a client bundle in tmp_path.
- ``router_server``: a factory that starts a ``FakeRouter`` on 127.0.0.1 with an ephemeral port.
- ``router_settings``: ``RouterSettings`` pointing at the pki files with server name ``router.test``.
- ``codemie_logs``: everything the codemie logger, httpx and httpcore emit during the test, as one string.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import ssl
from dataclasses import dataclass

import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from codemie.configs.logger import logger as codemie_logger
from codemie.service.codeminions.sandbox.substrate.transport import RouterSettings

ROUTER_NAME = "router.test"
WRONG_NAME = "wrong.test"


def bump_mtime(path) -> None:
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def write_file(path, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
    bump_mtime(path)


def fingerprint(cert: bytes) -> str:
    """SHA-256 of a DER or PEM certificate; compare these, never the certificate itself."""
    loaded = x509.load_pem_x509_certificate(cert) if cert.startswith(b"-----") else x509.load_der_x509_certificate(cert)
    return loaded.fingerprint(hashes.SHA256()).hex()


@dataclass(frozen=True)
class Identity:
    cert_pem: bytes
    key_pem: bytes

    @property
    def bundle(self) -> bytes:
        return self.cert_pem + self.key_pem


class RouterPki:
    """A CA issuing router and client certificates; the CA and client bundle live in ``directory``."""

    def __init__(self, directory, common_name: str = "router-test-ca"):
        self.directory = directory
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        self.ca_pem = (
            x509.CertificateBuilder()
            .subject_name(self._name)
            .issuer_name(self._name)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self._key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
        )
        self.router = self.issue(ROUTER_NAME, dns=ROUTER_NAME)
        self.wrong = self.issue(WRONG_NAME, dns=WRONG_NAME)
        self.client = self.issue("codemie-client")
        self.ca_path = str(directory / "router-ca.pem")
        self.bundle_path = str(directory / "router-bundle.pem")
        write_file(self.ca_path, self.ca_pem)
        self.write_bundle(self.client)

    def write_bundle(self, identity: Identity) -> None:
        write_file(self.bundle_path, identity.bundle)

    def issue(self, common_name: str, dns: str | None = None) -> Identity:
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(self._name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        )
        if dns:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(dns)]), critical=False)
        cert_pem = builder.sign(self._key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        return Identity(cert_pem=cert_pem, key_pem=key_pem)


class FakeRouter:
    """Loopback HTTP/1.1 server, TLS unless ``identity`` is None; records raw request bytes and client certs.

    ``mode`` is ``ok`` (answer 200 ``ok`` and keep the connection), ``reset`` (abort after reading the head) or
    ``refuse`` (run the TLS handshake by hand, send the alert refusing the client cert, then close gracefully the way a
    real router does; asyncio's own TLS server aborts instead, and the RST can drop the alert before the client reads
    it).
    """

    def __init__(self, directory, identity: Identity | None, client_ca_pem: bytes | None, mode: str):
        self._directory = directory
        self._identity = identity
        self._client_ca_pem = client_ca_pem
        self.mode = mode
        self.received = bytearray()
        self.client_fingerprints: list[str] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    @property
    def base_url(self) -> str:
        scheme = "https" if self._identity else "http"
        return f"{scheme}://127.0.0.1:{self.port}"

    async def start(self) -> None:
        if self.mode == "refuse":
            self._server = await asyncio.start_server(self._refuse, "127.0.0.1", 0)
        else:
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._ssl_context())
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._writers):
                writer.transport.abort()
            await self._server.wait_closed()

    def _ssl_context(self) -> ssl.SSLContext | None:
        if self._identity is None:
            return None
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        chain, key = self._directory / f"server-{id(self)}.pem", self._directory / f"server-{id(self)}.key"
        chain.write_bytes(self._identity.cert_pem)
        key.write_bytes(self._identity.key_pem)
        ctx.load_cert_chain(str(chain), str(key))
        if self._client_ca_pem:
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(cadata=self._client_ca_pem.decode())
        return ctx

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        ssl_object = writer.get_extra_info("ssl_object")
        peer = ssl_object.getpeercert(binary_form=True) if ssl_object else None
        if peer:
            self.client_fingerprints.append(fingerprint(peer))
        try:
            while await self._serve_one(reader, writer):
                pass
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _refuse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = self._ssl_context().wrap_bio(incoming, outgoing, server_side=True)
        try:
            await self._handshake(tls, incoming, outgoing, reader, writer)
        except ssl.SSLError:
            writer.write(outgoing.read())  # the alert
            writer.write_eof()
            # Read the client's (never decrypted) bytes until it closes, so closing sends no RST.
            with contextlib.suppress(asyncio.TimeoutError, ConnectionError):
                while await asyncio.wait_for(reader.read(65536), timeout=5):
                    pass
        finally:
            self._writers.discard(writer)
            writer.close()

    @staticmethod
    async def _handshake(
        tls: ssl.SSLObject,
        incoming: ssl.MemoryBIO,
        outgoing: ssl.MemoryBIO,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        while True:
            try:
                tls.do_handshake()
                return
            except ssl.SSLWantReadError:
                writer.write(outgoing.read())
                await writer.drain()
                data = await reader.read(65536)
                if not data:
                    return
                incoming.write(data)

    async def _serve_one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        head = await reader.readuntil(b"\r\n\r\n")
        self.received += head
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        if length:
            self.received += await reader.readexactly(length)
        if self.mode == "reset":
            writer.transport.abort()
            return False
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        return True


@pytest.fixture
def router_pki(tmp_path) -> RouterPki:
    return RouterPki(tmp_path)


@pytest_asyncio.fixture
async def router_server(tmp_path, router_pki):
    started: list[FakeRouter] = []

    async def start(identity="router", client_ca_pem: bytes | None = None, mode: str = "ok") -> FakeRouter:
        chosen = getattr(router_pki, identity) if isinstance(identity, str) else identity
        server = FakeRouter(tmp_path, chosen, client_ca_pem, mode)
        await server.start()
        started.append(server)
        return server

    yield start
    for server in started:
        await server.stop()


@pytest.fixture
def router_settings(router_pki) -> RouterSettings:
    return RouterSettings(
        ca_path=router_pki.ca_path,
        bundle_path=router_pki.bundle_path,
        tls_server_name=ROUTER_NAME,
        wait_margin_s=0.05,
        request_timeout_s=5.0,
        pool_size=10,
        pool_timeout_s=1.0,
        wait_max_s=0,
    )


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.exc_info:
            text += "\n" + logging.Formatter().formatException(record.exc_info)
        self.lines.append(text)


@pytest.fixture
def codemie_logs():
    """Collects what codemie, httpx and httpcore log; ``str(fixture.text())`` is all of it."""
    handler = _Collect()
    loggers = [codemie_logger, logging.getLogger("httpx"), logging.getLogger("httpcore")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.setLevel(logging.DEBUG)
    handler.text = lambda: "\n".join(handler.lines)
    yield handler
    for lg, level in zip(loggers, levels):
        lg.removeHandler(handler)
        lg.setLevel(level)
