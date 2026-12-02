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
import json
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from codemie.service.internal_requests import encryption as application_key_crypto
from codemie.service.internal_requests.encryption import (
    ApplicationKeyCrypto,
    InvalidApplicationKeyError,
    SealBinding,
    SealedFields,
    SealingError,
)

BINDING = SealBinding(nonce="n-1", principal="u1", project="demo", credential_type="Git", setting_id="id-1", alias="gl")
LONG_VALUE = "x" * 600


def _public_pem(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _sign(key, message: bytes, salt_length: int = 32) -> str:
    pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=salt_length)
    return base64.b64encode(key.sign(message, pss, hashes.SHA256())).decode()


def open_sealed(sealed: SealedFields, private_key, aad: bytes) -> dict:
    """What the application does with an answer; the test side of the wire contract."""
    aes_key = private_key.decrypt(base64.b64decode(sealed.wrapped_key), ApplicationKeyCrypto.OAEP)
    box = base64.b64decode(sealed.ciphertext) + base64.b64decode(sealed.tag)
    return json.loads(AESGCM(aes_key).decrypt(base64.b64decode(sealed.iv), box, aad))


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_signature_of_the_registered_key_verifies(key):
    assert ApplicationKeyCrypto(_public_pem(key)).verify(_sign(key, b"message"), b"message")


def test_signature_with_another_salt_length_verifies(key):
    assert ApplicationKeyCrypto(_public_pem(key)).verify(_sign(key, b"message", salt_length=10), b"message")


def test_signature_of_another_key_or_message_does_not_verify(key, other_key):
    crypto = ApplicationKeyCrypto(_public_pem(key))

    assert not crypto.verify(_sign(other_key, b"message"), b"message")
    assert not crypto.verify(_sign(key, b"message"), b"another message")


@pytest.mark.parametrize("signature", ["not base64 !!", "", "AAAA", "éé"])
def test_malformed_signature_does_not_verify(key, signature):
    assert not ApplicationKeyCrypto(_public_pem(key)).verify(signature, b"message")


def test_non_rsa_key_is_rejected():
    pem = _public_pem(ec.generate_private_key(ec.SECP256R1()))

    with pytest.raises(InvalidApplicationKeyError, match="not an RSA key"):
        ApplicationKeyCrypto(pem)


def test_key_below_2048_bits_is_rejected():
    pem = _public_pem(rsa.generate_private_key(public_exponent=65537, key_size=1024))

    with pytest.raises(InvalidApplicationKeyError, match="1024 bits"):
        ApplicationKeyCrypto(pem)


@pytest.mark.parametrize("pem", [b"", b"not a key", b"-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----"])
def test_unreadable_key_is_rejected(pem):
    with pytest.raises(InvalidApplicationKeyError):
        ApplicationKeyCrypto(pem)


def test_sealed_fields_open_with_the_private_key_and_the_binding(key):
    sealed = ApplicationKeyCrypto(_public_pem(key)).seal(json.dumps({"token": LONG_VALUE}).encode(), BINDING)

    assert sealed.alg == "A256GCM+RSA-OAEP-256+AAD1"
    assert open_sealed(sealed, key, BINDING.aad()) == {"token": LONG_VALUE}
    assert LONG_VALUE not in sealed.model_dump_json()


def test_sealed_fields_do_not_open_with_another_private_key(key, other_key):
    sealed = ApplicationKeyCrypto(_public_pem(key)).seal(b"{}", BINDING)

    with pytest.raises(ValueError):
        open_sealed(sealed, other_key, BINDING.aad())


@pytest.mark.parametrize(
    "change",
    [
        {"nonce": "n-2"},
        {"principal": "u2"},
        {"project": "other"},
        {"credential_type": "Jira"},
        {"setting_id": "id-2"},
        {"alias": "other"},
        {"alias": None},
    ],
)
def test_sealed_fields_do_not_open_for_another_binding(key, change):
    sealed = ApplicationKeyCrypto(_public_pem(key)).seal(b"{}", BINDING)

    with pytest.raises(InvalidTag):
        open_sealed(sealed, key, BINDING.model_copy(update=change).aad())


def test_two_seals_of_the_same_fields_differ(key):
    crypto = ApplicationKeyCrypto(_public_pem(key))

    first, second = crypto.seal(b"{}", BINDING), crypto.seal(b"{}", BINDING)

    assert first.iv != second.iv and first.wrapped_key != second.wrapped_key


def test_associated_data_is_canonical_json_with_the_documented_members():
    binding = SealBinding(nonce="n", principal="p", project="pr", credential_type="Git", setting_id="s", alias=None)

    assert binding.aad() == (
        b'{"alias":null,"credential_type":"Git","nonce":"n","principal":"p","project":"pr","setting_id":"s","v":1}'
    )


def test_associated_data_keeps_non_ascii_as_utf8():
    binding = BINDING.model_copy(update={"alias": "ü"})

    assert "ü".encode() in binding.aad()


def test_a_failure_while_sealing_names_no_plaintext_and_no_cause(key):
    crypto = ApplicationKeyCrypto(_public_pem(key))
    with patch.object(application_key_crypto.AESGCM, "encrypt", side_effect=ValueError("secret-plaintext")):
        with pytest.raises(SealingError) as caught:
            crypto.seal(b"secret-plaintext", BINDING)

    assert "secret-plaintext" not in str(caught.value) and caught.value.__cause__ is None
