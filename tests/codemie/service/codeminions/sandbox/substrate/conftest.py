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

"""Shared fakes for the Substrate adapter tests: a throwaway PKI and an in-process mTLS Control server.

Fixtures:
- ``substrate_pki``: mints a CA, a server cert and client certs; writes CA PEM and the client bundle into tmp_path.
- ``substrate_fake``: a started ``FakeControlServer`` that requires and verifies client certs.
- ``substrate_settings``: ``SubstrateSettings`` pointing at the fake with the pki files.
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import ipaddress
import os
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Callable

import grpc
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2, ateapi_pb2_grpc
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateSettings

TEST_SERVER_NAME = "substrate.test"
# grpc rounds the grpc-timeout header up and the server rebuilds the deadline on its own clock: the time a handler sees
# left may exceed the deadline the client sent by a little
DEADLINE_SLACK_S = 1.0
CONTROL_METHODS = tuple(m.name for m in ateapi_pb2.DESCRIPTOR.services_by_name["Control"].methods)


def cert_fingerprint(cert_pem: bytes) -> str:
    """SHA-256 fingerprint of a PEM certificate; compare these in tests, never the PEM itself."""
    cert = x509.load_pem_x509_certificate(cert_pem)
    return cert.fingerprint(hashes.SHA256()).hex()


def bump_mtime(path) -> None:
    """Move a file's mtime forward by one second so a stat-based change check never misses a rewrite."""
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def write_file(path, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
    bump_mtime(path)


@dataclass(frozen=True)
class Identity:
    cert_pem: bytes
    key_pem: bytes  # PKCS8

    @property
    def fingerprint(self) -> str:
        return cert_fingerprint(self.cert_pem)

    @property
    def bundle(self) -> bytes:
        """Client credential bundle: cert chain followed by the PKCS8 private key."""
        return self.cert_pem + self.key_pem


class TestPki:
    """A throwaway CA that issues server and client certs."""

    __test__ = False

    def __init__(self, directory, *, server_dns_only: bool = False):
        """``server_dns_only`` issues a server cert whose only SAN is ``TEST_SERVER_NAME`` (no localhost, no IP)."""
        self._directory = directory
        self._server_dns_only = server_dns_only
        self._ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "codemie-test-ca")])
        now = datetime.datetime.now(datetime.timezone.utc)
        self._ca_name = name
        self.ca_pem = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self._ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self._ca_key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
        )
        self.server = self._issue("substrate-server", server=True)
        self.client = self.new_client("codemie-client")
        self.ca_path = str(directory / "ca.pem")
        self.bundle_path = str(directory / "bundle.pem")
        write_file(self.ca_path, self.ca_pem)
        self.write_bundle(self.client)

    def new_client(self, common_name: str = "codemie-client-2") -> Identity:
        return self._issue(common_name, server=False)

    def write_bundle(self, identity: Identity) -> None:
        write_file(self.bundle_path, identity.bundle)

    def write_raw_bundle(self, data: bytes) -> None:
        write_file(self.bundle_path, data)

    def _issue(self, common_name: str, server: bool) -> Identity:
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(self._ca_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        )
        if server:
            names: list[x509.GeneralName] = [x509.DNSName(TEST_SERVER_NAME)]
            if not self._server_dns_only:
                names += [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        cert_pem = builder.sign(self._ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        return Identity(cert_pem=cert_pem, key_pem=key_pem)


@dataclass(frozen=True)
class FakeStatus:
    """Scripted RPC failure: the fake aborts the call with this code and details."""

    code: grpc.StatusCode
    details: str = ""


@dataclass(frozen=True)
class RecordedCall:
    method: str
    request: Any
    client_cert_pem: bytes | None

    @property
    def client_fingerprint(self) -> str | None:
        return cert_fingerprint(self.client_cert_pem) if self.client_cert_pem else None


class FakeControlServer:
    """In-process ``grpc.aio`` Control server over mTLS.

    Script a method with ``respond(method, *outcomes)`` (queued, one per call) or ``set_default(method, outcome)``
    (used when the queue is empty). An outcome is a response message, a ``FakeStatus``, an exception instance
    (raised as INTERNAL by grpc) or a callable ``(request, context)`` returning one of those, sync or async.
    Methods with no script answer UNIMPLEMENTED. ``calls`` records every call with the presented client cert.
    """

    def __init__(self, pki: TestPki):
        self._pki = pki
        self._server: grpc.aio.Server | None = None
        self.port: int = 0
        self.calls: list[RecordedCall] = []
        self._queues: dict[str, deque] = defaultdict(deque)
        self._defaults: dict[str, Any] = {}
        self._required_fingerprint: str | None = None

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def respond(self, method: str, *outcomes: Any) -> None:
        self._check_method(method)
        self._queues[method].extend(outcomes)

    def set_default(self, method: str, outcome: Any) -> None:
        self._check_method(method)
        self._defaults[method] = outcome

    def require_client_cert(self, cert_pem: bytes | None) -> None:
        """Accept only this client cert (others get UNAUTHENTICATED); None accepts any cert the CA signed."""
        self._required_fingerprint = cert_fingerprint(cert_pem) if cert_pem else None

    def calls_to(self, method: str) -> list[RecordedCall]:
        return [call for call in self.calls if call.method == method]

    async def start(self) -> None:
        server = grpc.aio.server()
        ateapi_pb2_grpc.add_ControlServicer_to_server(self._servicer(), server)
        credentials = grpc.ssl_server_credentials(
            [(self._pki.server.key_pem, self._pki.server.cert_pem)],
            root_certificates=self._pki.ca_pem,
            require_client_auth=True,
        )
        bound = server.add_secure_port(f"127.0.0.1:{self.port}", credentials)
        if not bound:
            raise RuntimeError("fake Control server could not bind its port")
        self.port = bound
        await server.start()
        self._server = server

    async def stop(self, grace: float | None = None) -> None:
        if self._server is not None:
            await self._server.stop(grace)
            self._server = None

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    def _check_method(self, method: str) -> None:
        if method not in CONTROL_METHODS:
            raise ValueError(f"unknown Control method {method}")

    def _servicer(self) -> ateapi_pb2_grpc.ControlServicer:
        servicer = ateapi_pb2_grpc.ControlServicer()
        for method in CONTROL_METHODS:
            setattr(servicer, method, self._handler(method))
        return servicer

    def _handler(self, method: str) -> Callable:
        async def handle(request, context):
            presented = context.auth_context().get("x509_pem_cert") or [None]
            cert_pem = presented[0]
            self.calls.append(RecordedCall(method=method, request=request, client_cert_pem=cert_pem))
            if self._required_fingerprint and (
                cert_pem is None or cert_fingerprint(cert_pem) != self._required_fingerprint
            ):
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "client certificate not accepted")
            outcome = self._next_outcome(method)
            if outcome is None:
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, f"{method} is not scripted")
            if callable(outcome) and not isinstance(outcome, type):
                outcome = outcome(request, context)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            if isinstance(outcome, FakeStatus):
                await context.abort(outcome.code, outcome.details)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return handle

    def _next_outcome(self, method: str) -> Any:
        queue = self._queues[method]
        if queue:
            return queue.popleft()
        return self._defaults.get(method)


@pytest.fixture
def substrate_pki(tmp_path) -> TestPki:
    return TestPki(tmp_path)


@pytest_asyncio.fixture
async def substrate_fake(substrate_pki):
    fake = FakeControlServer(substrate_pki)
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest.fixture
def substrate_settings(substrate_fake, substrate_pki) -> SubstrateSettings:
    return SubstrateSettings(
        endpoint=substrate_fake.address,
        atespace="cm-test",
        template="cm-template",
        ca_path=substrate_pki.ca_path,
        bundle_path=substrate_pki.bundle_path,
        tls_server_name=TEST_SERVER_NAME,
        version="v1.0.0",
        read_deadline_s=5.0,
        mutation_deadline_s=30.0,
        probe_deadline_s=3.0,
        reprobe_interval_s=30.0,
        router_base_url="",
    )


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)
