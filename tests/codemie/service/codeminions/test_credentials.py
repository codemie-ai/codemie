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

import datetime
import os
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from codemie.service.codeminions.credentials import BadCredentials, CredentialWatcher, ca_context

CA_SETTING = "CODEMINIONS_ROUTER_CA_PATH"
BUNDLE_SETTING = "CODEMINIONS_ROUTER_BUNDLE_PATH"


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _cert_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _watcher(tmp_path, key, bundle_key) -> CredentialWatcher:
    ca, bundle = tmp_path / "ca.pem", tmp_path / "bundle.pem"
    ca.write_bytes(_cert_pem(_key()))
    bundle.write_bytes(_cert_pem(key) + _key_pem(bundle_key))
    return CredentialWatcher(str(ca), str(bundle), CA_SETTING, BUNDLE_SETTING)


def test_bad_bundle_names_the_given_setting(tmp_path):
    watcher = _watcher(tmp_path, _key(), _key())  # key does not match the leaf certificate

    with pytest.raises(BadCredentials) as caught:
        watcher.changed(has_client=False)

    assert caught.value.setting == BUNDLE_SETTING


def test_unchanged_stat_or_digest_returns_none(tmp_path):
    key = _key()
    watcher = _watcher(tmp_path, key, key)
    material = watcher.changed(has_client=False)
    assert material is not None
    watcher.accept(material)
    assert watcher.accepted_digest == material.digest

    assert watcher.changed(has_client=True) is None

    # Same bytes, new mtime: the digest matches, the stat is recorded, nothing to rebuild.
    bundle = tmp_path / "bundle.pem"
    bundle.write_bytes(bundle.read_bytes())
    stat = bundle.stat()
    os.utime(bundle, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert watcher.changed(has_client=True) is None
    assert watcher.changed(has_client=True) is None


def test_reset_forgets_the_accepted_material(tmp_path):
    key = _key()
    watcher = _watcher(tmp_path, key, key)
    watcher.accept(watcher.changed(has_client=False))
    watcher.reset()

    assert watcher.accepted_digest is None
    assert watcher.changed(has_client=True) is not None


def test_ca_context_verifies_with_tls12_minimum():
    ctx = ca_context(_cert_pem(_key()), "S")

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize("data", [b"not a pem", "\u00e9".encode()], ids=["non-pem", "non-ascii"])
def test_ca_context_bad_material_names_the_setting(data):
    with pytest.raises(BadCredentials) as caught:
        ca_context(data, "S")

    assert caught.value.setting == "S"


def test_ca_context_ignores_non_ascii_comments_between_blocks():
    bundle = "# Issuer: CN=Autorité Racine — ünïcode comment\n".encode() + _cert_pem(_key())

    ctx = ca_context(bundle, "S")

    assert ctx.cert_store_stats()["x509"] == 1
