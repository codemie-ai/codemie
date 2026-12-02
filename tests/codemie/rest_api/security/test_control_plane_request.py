# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

import base64
import hashlib
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from codemie.configs import config
from codemie.service.internal_requests import base as control_plane_request
from codemie.service.internal_requests.base import (
    InternalRouteNotAvailableError,
    NonceStore,
    SignatureRejectedError,
    ControlPlaneRequestVerifier,
)

PATH = "/v1/internal/integrations/resolve"
BODY = b'{"project":"demo"}'


def _public_pem(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _headers(key, *, principal="u1", nonce=None, timestamp=None, app="control-plane", body=BODY) -> dict[str, str]:
    nonce, timestamp = nonce or str(uuid.uuid4()), timestamp or str(int(time.time()))
    text = "\n".join([nonce, timestamp, principal, "POST", PATH, hashlib.sha256(body).hexdigest()]).encode()
    pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
    return {
        "X-CP-App": app,
        "X-CP-Nonce": nonce,
        "X-CP-Timestamp": timestamp,
        "X-CP-Principal": principal,
        "X-CP-Signature": base64.b64encode(key.sign(text, pss, hashes.SHA256())).decode(),
    }


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def key_path(tmp_path, key, monkeypatch) -> Path:
    path = tmp_path / "control-plane.pub.pem"
    path.write_bytes(_public_pem(key))
    monkeypatch.setattr(config, "CONTROL_PLANE_PUBLIC_KEY_PATH", path)
    return path


@pytest.fixture
def verifier() -> ControlPlaneRequestVerifier:
    return ControlPlaneRequestVerifier()


def _verify(verifier, key_path, headers, body=BODY):
    return verifier.verify(key_path, headers, "POST", PATH, body)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestNonceStore:
    def test_a_nonce_is_refused_the_second_time(self):
        store = NonceStore(ttl=60, max_size=10)

        assert store.remember("a") and not store.remember("a") and store.remember("b")

    def test_a_nonce_is_forgotten_after_its_ttl_and_not_before(self):
        clock = _Clock()
        store = NonceStore(ttl=60, max_size=10, clock=clock)
        store.remember("a")

        clock.now += 59
        assert not store.remember("a")
        clock.now += 2
        assert store.remember("a")

    def test_only_expired_nonces_are_forgotten(self):
        clock = _Clock()
        store = NonceStore(ttl=60, max_size=10, clock=clock)
        store.remember("old")
        clock.now += 40
        store.remember("young")
        clock.now += 30

        assert store.remember("old") and not store.remember("young")

    def test_a_full_store_refuses_new_nonces_until_some_expire(self):
        clock = _Clock()
        store = NonceStore(ttl=60, max_size=2, clock=clock)
        store.remember("a")
        store.remember("b")

        assert not store.remember("c")
        clock.now += 61
        assert store.remember("c")

    def test_a_full_store_of_live_nonces_stays_fast(self):
        store = NonceStore(ttl=3600, max_size=60_000)
        for i in range(50_000):
            store.remember(f"n-{i}")

        started = time.perf_counter()
        for i in range(5_000):
            store.remember(f"later-{i}")

        assert time.perf_counter() - started < 1.0


class TestKeyPath:
    def test_resolves_the_configured_pem(self, verifier, key_path):
        assert verifier.key_path({"X-CP-App": "control-plane"}) == key_path

    @pytest.mark.parametrize("headers", [{}, {"X-CP-App": "somebody-else"}, {"X-CP-App": ""}])
    def test_other_or_missing_app_names_are_not_available(self, verifier, key_path, headers):
        with pytest.raises(InternalRouteNotAvailableError):
            verifier.key_path(headers)

    def test_missing_configuration_disables_the_endpoint(self, verifier, monkeypatch):
        monkeypatch.setattr(config, "CONTROL_PLANE_PUBLIC_KEY_PATH", None)
        with pytest.raises(InternalRouteNotAvailableError):
            verifier.key_path({"X-CP-App": "control-plane"})


class TestVerify:
    def test_a_valid_request_gives_application_principal_and_nonce(self, verifier, key_path, key):
        headers = _headers(key, nonce="n-1", principal="u7")

        verified = _verify(verifier, key_path, headers)

        assert (verified.application_name, verified.principal_id, verified.nonce) == ("control-plane", "u7", "n-1")

    @pytest.mark.parametrize("header", ["X-CP-Nonce", "X-CP-Timestamp", "X-CP-Principal", "X-CP-Signature"])
    def test_a_missing_header_is_rejected(self, verifier, key_path, key, header):
        headers = _headers(key)
        del headers[header]

        with pytest.raises(SignatureRejectedError) as caught:
            _verify(verifier, key_path, headers)

        assert caught.value.cause == "missing_header" and caught.value.code == 401 and caught.value.details is None

    @pytest.mark.parametrize("offset", [-31, 31])
    def test_a_timestamp_outside_the_window_is_rejected(self, verifier, key_path, key, offset):
        with pytest.raises(SignatureRejectedError) as caught:
            _verify(verifier, key_path, _headers(key, timestamp=str(int(time.time()) + offset)))

        assert caught.value.cause == "stale_timestamp"

    def test_a_timestamp_that_is_not_a_number_is_rejected(self, verifier, key_path, key):
        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, _headers(key, timestamp="yesterday"))

    @pytest.mark.parametrize("offset", [-30, 30])
    def test_the_window_includes_its_boundaries(self, verifier, key_path, key, offset):
        with patch.object(control_plane_request.time, "time", return_value=1000):
            _verify(verifier, key_path, _headers(key, timestamp=str(1000 + offset)))

    @pytest.mark.parametrize("field", ["X-CP-Principal", "X-CP-Nonce"])
    def test_a_changed_signed_header_is_rejected(self, verifier, key_path, key, field):
        headers = _headers(key) | {field: "changed"}

        with pytest.raises(SignatureRejectedError) as caught:
            _verify(verifier, key_path, headers)

        assert caught.value.cause == "bad_signature"

    def test_a_changed_body_method_or_path_is_rejected(self, verifier, key_path, key):
        headers = _headers(key)

        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, headers, body=b"{}")
        with pytest.raises(SignatureRejectedError):
            verifier.verify(key_path, headers, "PUT", PATH, BODY)
        with pytest.raises(SignatureRejectedError):
            verifier.verify(key_path, headers, "POST", "/other", BODY)

    def test_a_signature_that_is_not_base64_is_rejected(self, verifier, key_path, key):
        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, _headers(key) | {"X-CP-Signature": "%%%"})

    def test_a_replayed_request_is_rejected_and_a_forged_one_burns_no_nonce(self, verifier, key_path, key):
        headers = _headers(key)
        forged = headers | {"X-CP-Signature": _headers(rsa.generate_private_key(65537, 2048))["X-CP-Signature"]}

        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, forged)
        _verify(verifier, key_path, headers)
        with pytest.raises(SignatureRejectedError) as caught:
            _verify(verifier, key_path, headers)

        assert caught.value.cause == "replayed_nonce"

    def test_a_full_nonce_store_refuses_a_valid_request(self, key_path, key, monkeypatch):
        monkeypatch.setattr(ControlPlaneRequestVerifier, "MAX_NONCES", 1)
        verifier = ControlPlaneRequestVerifier()
        _verify(verifier, key_path, _headers(key))

        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, _headers(key))

    def test_the_warning_never_carries_header_values(self, verifier, key_path, key):
        headers = _headers(key, principal="principal-xyz", nonce="nonce-xyz") | {"X-CP-Signature": "sig-xyz"}
        with patch.object(control_plane_request.logger, "warning") as warning:
            with pytest.raises(SignatureRejectedError):
                _verify(verifier, key_path, headers)

        line = warning.call_args.args[0]
        assert "bad_signature" in line and not any(v in line for v in ("principal-xyz", "nonce-xyz", "sig-xyz"))


class TestKeyFile:
    def test_an_unreadable_key_rejects_without_logging_its_path(self, verifier, key, tmp_path):
        path = tmp_path / "missing.pem"
        with patch.object(control_plane_request.logger, "warning") as warning:
            with pytest.raises(SignatureRejectedError) as caught:
                _verify(verifier, path, _headers(key))

        assert caught.value.cause == "key_unusable"
        assert str(tmp_path) not in str(warning.call_args)

    @pytest.mark.parametrize(
        "private",
        [rsa.generate_private_key(65537, 1024), ec.generate_private_key(ec.SECP256R1())],
        ids=["short-rsa", "ec"],
    )
    def test_a_short_or_non_rsa_key_never_verifies(self, verifier, key_path, key, private):
        key_path.write_bytes(_public_pem(private))

        with pytest.raises(SignatureRejectedError) as caught:
            _verify(verifier, key_path, _headers(key))

        assert caught.value.cause == "key_unusable"

    def test_a_replaced_key_file_is_used_at_once(self, verifier, key_path, key):
        _verify(verifier, key_path, _headers(key))
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        replacement = key_path.with_suffix(".new")
        replacement.write_bytes(_public_pem(new_key))
        replacement.replace(key_path)

        _verify(verifier, key_path, _headers(new_key))
        with pytest.raises(SignatureRejectedError):
            _verify(verifier, key_path, _headers(key))
