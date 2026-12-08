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


from __future__ import annotations

import asyncio
import datetime
import inspect
import socket
import ssl
import types
import threading
from unittest.mock import patch

import asyncpg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from codemie.clients import postgres
from codemie.clients import postgres_listener

_SECRET = "s3" + "cr3t"


class _FakeConnect:
    def __init__(self) -> None:
        self.kwargs: dict = {}

    async def __call__(self, **kwargs):
        self.kwargs = kwargs
        return object()


def _pg_url(query: str = "") -> str:
    return f"postgresql://app_user:{_SECRET}@db.example:5433/appdb{query}"


@pytest.mark.parametrize(
    ("pg_url", "iam", "ssl_expected"),
    [
        ("", "aws", "require"),
        (_pg_url("?sslmode=require"), "", "require"),
        (_pg_url(), "", None),
    ],
    ids=["iam", "url-sslmode-require", "url-plain"],
)
def test_connect_listener_arguments(pg_url, iam, ssl_expected):
    asyncio.run(_check_arguments(pg_url, iam, ssl_expected))


async def _check_arguments(pg_url, iam, ssl_expected):
    fake = _FakeConnect()
    threads: list[int] = []

    def fake_token(host=None, port=None, user=None):
        threads.append(threading.get_ident())
        return "tok-" + str(len(threads))

    with (
        patch.object(postgres_listener.config, "PG_URL", pg_url),
        patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", iam),
        patch.object(postgres_listener.config, "POSTGRES_HOST", "iam-db.example"),
        patch.object(postgres_listener.config, "POSTGRES_PORT", 5432),
        patch.object(postgres_listener.config, "POSTGRES_USER", "iam_user"),
        patch.object(postgres_listener.config, "POSTGRES_DB", "iamdb"),
        patch.object(postgres, "_get_iam_token", fake_token),
    ):
        await postgres_listener.connect_listener(connect=fake, timeout=7.5)
        kwargs = fake.kwargs

        assert "dsn" not in kwargs
        assert kwargs["timeout"] == 7.5
        assert "server_settings" not in kwargs or not ({"ssl", "sslmode"} & set(kwargs["server_settings"]))
        if ssl_expected is None:
            assert "ssl" not in kwargs
        else:
            assert kwargs["ssl"] == ssl_expected

        if iam:
            assert (kwargs["host"], kwargs["port"], kwargs["user"], kwargs["database"]) == (
                "iam-db.example",
                5432,
                "iam_user",
                "iamdb",
            )
            assert callable(kwargs["password"])
            assert await kwargs["password"]() == "tok-1"
            assert await kwargs["password"]() == "tok-2"
            assert len(threads) == 2
            assert all(t != threading.get_ident() for t in threads)
        else:
            assert (kwargs["host"], kwargs["port"], kwargs["user"], kwargs["database"]) == (
                "db.example",
                5433,
                "app_user",
                "appdb",
            )
            assert kwargs["password"] == _SECRET


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("disable", False),
        ("true", "require"),
        ("false", False),
        ("prefer", "prefer"),
        ("allow", "allow"),
        ("require", "require"),
    ],
)
def test_connect_listener_sslmode_mapping(mode, expected):
    fake = _FakeConnect()
    with (
        patch.object(postgres_listener.config, "PG_URL", _pg_url(f"?sslmode={mode}")),
        patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", ""),
    ):
        asyncio.run(postgres_listener.connect_listener(connect=fake, timeout=1.0))
    assert fake.kwargs["ssl"] == expected


def _query_url(query: str, authority: str = "app_user:" + _SECRET + "@") -> str:
    return f"postgresql://{authority}/appdb{query}"


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        (_query_url("?host=/var/run/postgresql&port=5433"), "/var/run/postgresql", 5433),
        (_query_url("?host=/first&host=/last&port=1&port=5434"), "/last", 5434),
        (
            f"postgresql://app_user:{_SECRET}@db.example:5433/appdb?host=/ignored&port=9",
            "db.example",
            5433,
        ),
    ],
    ids=["query-only", "repeated-key-uses-last", "url-parts-win"],
)
def test_connect_listener_takes_host_and_port_from_the_query_when_the_url_has_none(url, host, port):
    fake = _FakeConnect()
    token_args: list[dict] = []

    def fake_token(host=None, port=None, user=None):
        token_args.append({"host": host, "port": port, "user": user})
        return "tok"

    async def run():
        with (
            patch.object(postgres_listener.config, "PG_URL", url),
            patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", "aws"),
            patch.object(postgres, "_get_iam_token", fake_token),
        ):
            await postgres_listener.connect_listener(connect=fake, timeout=1.0)
            await fake.kwargs["password"]()

    asyncio.run(run())
    assert (fake.kwargs["host"], fake.kwargs["port"]) == (host, port)
    assert token_args == [{"host": host, "port": port, "user": "app_user"}]


@pytest.fixture
def root_cert(tmp_path):
    """A generated self-signed CA file: the root a ``sslrootcert`` query key points at."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "listener test ca")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "root.crt"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


@pytest.fixture
def client_cert(tmp_path):
    """A generated client certificate and its signing-key file: what ``sslcert`` and ``sslkey`` point at."""
    secret_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "listener test client")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(secret_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(secret_key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "leaf.crt", tmp_path / "leaf_id"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        secret_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return cert_path, key_path


def _connect_kwargs(query: str) -> dict:
    fake = _FakeConnect()
    with (
        patch.object(postgres_listener.config, "PG_URL", _pg_url(query)),
        patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", ""),
    ):
        asyncio.run(postgres_listener.connect_listener(connect=fake, timeout=1.0))
    return fake.kwargs


@pytest.mark.parametrize(("mode", "check_hostname"), [("verify-full", True), ("verify-ca", False)])
def test_verify_modes_give_a_verifying_context(mode, check_hostname):
    context = _connect_kwargs(f"?sslmode={mode}")["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is check_hostname


def test_verify_full_loads_the_root_certificate_of_the_query(root_cert):
    context = _connect_kwargs(f"?sslmode=verify-full&sslrootcert={root_cert}")["ssl"]
    assert [c["subject"][0][0][1] for c in context.get_ca_certs()] == ["listener test ca"]  # only the given root


def test_a_missing_root_certificate_file_fails_the_connect(tmp_path):
    with pytest.raises(FileNotFoundError):
        _connect_kwargs(f"?sslmode=verify-ca&sslrootcert={tmp_path / 'absent.crt'}")


@pytest.fixture
def chain_calls(monkeypatch):
    """Record the ``load_cert_chain`` calls of every context, loading nothing."""
    calls: list[tuple] = []

    def record(self, certfile, keyfile=None, password=None):
        calls.append((certfile, keyfile, password))

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", record)
    return calls


@pytest.mark.parametrize("mode", ["verify-full", "verify-ca", "require", "prefer", "allow"])
def test_sslcert_gives_a_context_that_loaded_the_chain(mode, client_cert, chain_calls):
    cert, key_file = client_cert
    context = _connect_kwargs(f"?sslmode={mode}&sslcert={cert}&sslkey={key_file}&sslpassword=pw")["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert chain_calls == [(str(cert), str(key_file), "pw")]
    assert context.verify_mode == (ssl.CERT_REQUIRED if mode.startswith("verify") else ssl.CERT_NONE)
    assert context.check_hostname is (mode == "verify-full")


def test_the_last_repeated_sslcert_value_wins(client_cert, chain_calls):
    cert, key_file = client_cert
    _connect_kwargs(f"?sslmode=require&sslcert=/first&sslcert={cert}&sslkey={key_file}")
    assert chain_calls == [(str(cert), str(key_file), None)]


def test_a_real_chain_loads_into_the_context(client_cert):
    cert, key_file = client_cert
    context = _connect_kwargs(f"?sslmode=require&sslcert={cert}&sslkey={key_file}")["ssl"]
    assert isinstance(context, ssl.SSLContext)


@pytest.mark.parametrize("mode", ["require", "prefer", "allow"])
def test_without_sslcert_the_mode_strings_stay(mode, chain_calls):
    assert _connect_kwargs(f"?sslmode={mode}&sslkey=/k")["ssl"] == mode
    assert chain_calls == []


def test_an_unknown_sslmode_with_sslcert_is_passed_through_not_unverified(chain_calls):
    assert _connect_kwargs("?sslmode=verify_full&sslcert=/c")["ssl"] == "verify_full"
    assert chain_calls == []


@pytest.mark.parametrize(("query", "expected"), [("?sslcert=/c", None), ("?sslmode=disable&sslcert=/c", False)])
def test_sslcert_without_a_tls_mode_changes_nothing(query, expected, chain_calls):
    assert _connect_kwargs(query).get("ssl") is expected
    assert chain_calls == []


@pytest.mark.parametrize("mode", ["verify-full", "require"])
def test_a_bad_client_certificate_path_names_only_the_option(mode, tmp_path):
    path = tmp_path / "absent-client"
    with pytest.raises(ValueError) as caught:
        _connect_kwargs(f"?sslmode={mode}&sslcert={path}&sslkey={path}&sslpassword=hunter2")
    text = str(caught.value)
    assert "sslcert" in text
    assert str(path) not in text and "hunter2" not in text
    assert caught.value.__cause__ is None


def test_connect_listener_arguments_fit_the_asyncpg_signature():
    """The always-run guard for the default connect path: the kwargs must bind to ``asyncpg.connect``."""
    fake = _FakeConnect()
    with (
        patch.object(postgres_listener.config, "PG_URL", _pg_url("?sslmode=require")),
        patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", ""),
    ):
        asyncio.run(postgres_listener.connect_listener(connect=fake, timeout=1.0))
    inspect.signature(asyncpg.connect).bind(**fake.kwargs)


class _FakeSocket:
    def __init__(self) -> None:
        self.opts: list[tuple[int, int, int]] = []

    def setsockopt(self, level: int, name: int, value: int) -> None:
        self.opts.append((level, name, value))


class _FakeTransport:
    def __init__(self, sock) -> None:
        self._sock = sock

    def get_extra_info(self, name: str):
        return self._sock if name == "socket" else None


class _FakeConn:
    def __init__(self, sock) -> None:
        self._transport = _FakeTransport(sock)


def test_set_socket_keepalives_sets_every_option_from_the_tuple():
    sock = _FakeSocket()
    ka = postgres_listener.Keepalive(idle_s=11, interval_s=6, count=4, user_timeout_ms=26000)

    postgres_listener.set_socket_keepalives(_FakeConn(sock), ka)

    got = {(level, name): value for level, name, value in sock.opts}
    assert got[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)] == 1
    idle_name = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE")
    assert got[(socket.IPPROTO_TCP, idle_name)] == 11
    assert got[(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)] == 6
    assert got[(socket.IPPROTO_TCP, socket.TCP_KEEPCNT)] == 4
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert got[(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)] == 26000


def test_set_socket_keepalives_defaults_to_the_shared_tuple():
    sock = _FakeSocket()
    postgres_listener.set_socket_keepalives(_FakeConn(sock))
    idle_name = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE")
    assert (socket.IPPROTO_TCP, idle_name, postgres_listener.KEEPALIVE.idle_s) in sock.opts


def test_set_socket_keepalives_warns_on_a_missing_socket():
    with patch.object(postgres_listener.logger, "warning") as warning:
        postgres_listener.set_socket_keepalives(_FakeConn(None))
    warning.assert_called_once()


def test_set_socket_keepalives_warns_on_a_missing_constant():
    sock = _FakeSocket()
    real = socket
    fake_mod = types.SimpleNamespace(
        **{k: getattr(real, k) for k in ("SOL_SOCKET", "SO_KEEPALIVE", "IPPROTO_TCP", "TCP_KEEPINTVL", "TCP_KEEPCNT")}
    )
    with (
        patch.object(postgres_listener, "socket", fake_mod),
        patch.object(postgres_listener.logger, "warning") as warning,
    ):
        postgres_listener.set_socket_keepalives(_FakeConn(sock))
    assert warning.call_count >= 1
    assert (real.SOL_SOCKET, real.SO_KEEPALIVE, 1) in sock.opts


def test_set_socket_keepalives_warns_when_setsockopt_fails():
    class _Bad(_FakeSocket):
        def setsockopt(self, level, name, value):
            raise OSError("nope")

    with patch.object(postgres_listener.logger, "warning") as warning:
        postgres_listener.set_socket_keepalives(_FakeConn(_Bad()))
    assert warning.called
