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

"""Credential files for the CodeMinions mTLS clients, shared by the sandbox channel and the router transport.

The CA file is PEM. The client bundle is one PEM file holding the client cert chain followed by a PKCS8 private
key. ``CredentialWatcher`` decides whether the files changed since the material last accepted; a caller keeps its
working client when reading or parsing fails, and retries on the next call.
"""

from __future__ import annotations

import hashlib
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import serialization

_PEM_BLOCK = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----.+?-----END \1-----\s*", re.DOTALL)


class BadCredentials(Exception):
    """A credential file could not be used; carries the setting name only."""

    def __init__(self, setting: str):
        super().__init__(setting)
        self.setting = setting


@dataclass(frozen=True)
class Material:
    ca: bytes
    chain: bytes
    key: bytes
    digest: str
    stat: tuple


def stat_file(path: str, setting: str) -> tuple[int, int]:
    if not path:
        # ``Path("")`` is the working directory; an unset path is unusable, as ``os.stat("")`` reported.
        raise BadCredentials(setting)
    try:
        st = Path(path).stat()
    except OSError as exc:
        raise BadCredentials(setting) from exc
    return st.st_mtime_ns, st.st_size


def read_file(path: str, setting: str) -> bytes:
    try:
        with Path(path).open("rb") as handle:
            return handle.read()
    except OSError as exc:
        raise BadCredentials(setting) from exc


def parse_ca(data: bytes, setting: str) -> bytes:
    try:
        x509.load_pem_x509_certificates(data)
    except ValueError as exc:
        raise BadCredentials(setting) from exc
    return data


def ca_context(ca: bytes, setting: str) -> ssl.SSLContext:
    """A verifying context trusting only `ca` (replaces the default roots); never weakened.

    Only the CERTIFICATE blocks are passed on, so comment lines between them (non-ASCII in many system
    bundles) are ignored; a file without one is refused.
    """
    blocks = [m.group(0) for m in _PEM_BLOCK.finditer(ca) if m.group(1) == b"CERTIFICATE"]
    if not blocks:
        raise BadCredentials(setting)
    try:
        ctx = ssl.create_default_context(cadata=b"".join(blocks).decode("ascii"))
    except (ssl.SSLError, ValueError):  # UnicodeDecodeError is a ValueError
        raise BadCredentials(setting) from None
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def parse_bundle(data: bytes, setting: str) -> tuple[bytes, bytes]:
    certs, keys = [], []
    for block in _PEM_BLOCK.finditer(data):
        label = block.group(1)
        if label == b"CERTIFICATE":
            certs.append(block.group(0).strip() + b"\n")
        elif label.endswith(b"PRIVATE KEY"):
            keys.append(block.group(0).strip() + b"\n")
    if not certs or len(keys) != 1:
        raise BadCredentials(setting)
    chain, key = b"".join(certs), keys[0]
    try:
        leaf = x509.load_pem_x509_certificates(chain)[0]
        private_key = serialization.load_pem_private_key(key, password=None)
    except (ValueError, TypeError) as exc:
        raise BadCredentials(setting) from exc
    # A key that does not belong to the leaf cert fails every handshake; keep the working client instead.
    if public_der(private_key.public_key()) != public_der(leaf.public_key()):
        raise BadCredentials(setting)
    return chain, key


def public_der(public_key: Any) -> bytes:
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


class CredentialWatcher:
    """Tracks the accepted stat and digest of a CA file and a client bundle."""

    def __init__(self, ca_path: str, bundle_path: str, ca_setting: str, bundle_setting: str):
        self._ca_path = ca_path
        self._bundle_path = bundle_path
        self._ca_setting = ca_setting
        self._bundle_setting = bundle_setting
        self._accepted_stat: tuple | None = None
        self._accepted_digest: str | None = None
        self._refused_stat: tuple | None = None

    @property
    def accepted_digest(self) -> str | None:
        return self._accepted_digest

    def accept(self, material: Material) -> None:
        self._accepted_stat, self._accepted_digest = material.stat, material.digest
        self._refused_stat = None

    def refuse(self, material: Material) -> None:
        """Parsed material the caller could not use: not offered again while the files keep this stat."""
        self._refused_stat = material.stat

    def reset(self) -> None:
        self._accepted_stat = self._accepted_digest = self._refused_stat = None

    def changed(self, has_client: bool) -> Material | None:
        """Return new material when the files changed, None when the current client still matches.

        ``has_client`` says a client built from the accepted material exists; without one the files are always
        read and parsed. The stat is accepted only with parsed material, so a bad file is re-read next call.
        """
        stat = (stat_file(self._ca_path, self._ca_setting), stat_file(self._bundle_path, self._bundle_setting))
        if has_client and stat in (self._accepted_stat, self._refused_stat):
            return None
        ca = read_file(self._ca_path, self._ca_setting)
        bundle = read_file(self._bundle_path, self._bundle_setting)
        digest = hashlib.sha256(hashlib.sha256(ca).digest() + hashlib.sha256(bundle).digest()).hexdigest()
        if has_client and digest == self._accepted_digest:
            self._accepted_stat = stat
            return None
        chain, key = parse_bundle(bundle, self._bundle_setting)
        return Material(ca=parse_ca(ca, self._ca_setting), chain=chain, key=key, digest=digest, stat=stat)
