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

"""Everything CodeMie does with the registered Control Plane RSA public key: check its signatures, seal fields.

Sealed answer: AES-256-GCM over the JSON fields, the AES key wrapped with RSA-OAEP (SHA-256, MGF1 SHA-256, no label).
Tag `A256GCM+RSA-OAEP-256+AAD1`. AAD = UTF-8 of json.dumps({v: 1, nonce, principal, project, credential_type,
setting_id, alias}, sort_keys=True, separators=(",", ":"), ensure_ascii=False); the first four members are the
request's, setting_id and alias those of the sealed integration (alias null when it has none).
"""

import base64
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from typing import Self

from pydantic import BaseModel, Field


class InvalidApplicationKeyError(ValueError):
    """The registered key is not an RSA public key of an accepted size."""


class SealingError(Exception):
    """The fields could not be sealed."""


class SealedFields(BaseModel):
    """The JSON members of a sealed answer; every value is base64 except the algorithm tag."""

    alg: str
    wrapped_key: str
    iv: str
    ciphertext: str
    tag: str


class SealBinding(BaseModel, frozen=True):
    """What a sealed answer is bound to, so it cannot be moved into another request or another integration."""

    nonce: str
    principal: str
    project: str
    credential_type: str
    setting_id: str
    alias: str | None = None
    version: int = Field(default=1, exclude=True)

    def aad(self) -> bytes:
        document = {"v": self.version, **self.model_dump()}
        return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class ApplicationKeyCrypto:
    ALGORITHM = "A256GCM+RSA-OAEP-256+AAD1"
    MIN_KEY_BITS = 2048
    OAEP = padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    _PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.AUTO)
    _IV_BYTES = 12
    _TAG_BYTES = 16

    def __init__(self, public_key_pem: bytes) -> None:
        key = self.load_public_key(public_key_pem)
        if key.key_size < self.MIN_KEY_BITS:
            raise InvalidApplicationKeyError(f"The registered RSA key has {key.key_size} bits, below the minimum")
        self._key = key

    @classmethod
    def from_path(cls, path: Path) -> Self:
        return cls(path.read_bytes())

    @staticmethod
    def load_public_key(public_key_pem: bytes) -> rsa.RSAPublicKey:
        try:
            key = serialization.load_pem_public_key(public_key_pem)
        except (ValueError, TypeError) as exc:
            raise InvalidApplicationKeyError("The registered key is not a PEM public key") from exc
        if not isinstance(key, rsa.RSAPublicKey):
            raise InvalidApplicationKeyError("The registered key is not an RSA key")
        return key

    def verify(self, signature_b64: str, message: bytes) -> bool:
        """RSA-PSS with SHA-256 over message; False for a bad or malformed signature."""
        try:
            signature = base64.b64decode(signature_b64, validate=True)
            self._key.verify(signature, message, self._PSS, hashes.SHA256())
        except (InvalidSignature, ValueError, TypeError):
            return False
        return True

    def seal(self, plaintext: bytes, binding: SealBinding) -> SealedFields:
        try:
            aes_key, iv = AESGCM.generate_key(bit_length=256), os.urandom(self._IV_BYTES)
            sealed = AESGCM(aes_key).encrypt(iv, plaintext, binding.aad())
            wrapped = self._key.encrypt(aes_key, self.OAEP)
        except Exception as exc:
            raise SealingError(f"Sealing failed: {type(exc).__name__}") from None
        return SealedFields(
            alg=self.ALGORITHM,
            wrapped_key=self._b64(wrapped),
            iv=self._b64(iv),
            ciphertext=self._b64(sealed[: -self._TAG_BYTES]),
            tag=self._b64(sealed[-self._TAG_BYTES :]),
        )

    @staticmethod
    def _b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")
