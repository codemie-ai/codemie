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


"""Channel tokens: one fresh secret per binding, kept sealed in ``token_enc`` and opened through the KMS service.

``open_token`` keeps plaintexts in a small in-memory cache keyed by ciphertext, so the owner pod asks the KMS once per
token. Nothing here logs a token or a ciphertext.
"""

from __future__ import annotations

import secrets
import threading

from codemie.configs import logger
from codemie.service.encryption.encryption_factory import EncryptionFactory, EncryptionType

_CACHE_LIMIT = 1024
_WEAK_TYPES = (EncryptionType.PLAIN_TEXT, EncryptionType.BASE64_ENCRYPTION)

_lock = threading.Lock()
_cache: dict[str, str] = {}
_weak_warned = False


def new_token() -> str:
    """A fresh URL-safe channel token (256 bits)."""
    return secrets.token_urlsafe(32)


def seal(token: str) -> str:
    """The token encrypted by the current encryption service, for ``token_enc``."""
    return EncryptionFactory.get_current_encryption_service().encrypt(token)


def open_token(token_enc: str) -> str:
    """The plaintext of a sealed token; decrypted once per ciphertext, then served from the cache."""
    with _lock:
        cached = _cache.get(token_enc)
    if cached is not None:
        return cached
    token = EncryptionFactory.get_current_encryption_service().decrypt(token_enc)
    with _lock:
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[token_enc] = token
    return token


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def warn_if_weak() -> None:
    """Log once when channel tokens are stored with no real encryption (``plain`` or ``base64``)."""
    global _weak_warned  # noqa: PLW0603
    with _lock:
        if _weak_warned:
            return
        weak = EncryptionFactory.get_current_encryption_service_type() in _WEAK_TYPES
        _weak_warned = weak
    if weak:
        logger.warning("CodeMinions channel tokens are stored without encryption; set a KMS ENCRYPTION_TYPE")


def _reset_weak_warning() -> None:
    global _weak_warned  # noqa: PLW0603
    with _lock:
        _weak_warned = False
