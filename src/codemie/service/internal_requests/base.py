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

"""Verify requests to the internal Control Plane integration route."""

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from enum import StrEnum

from fastapi import Request, status
from pydantic import BaseModel, ConfigDict

from codemie.configs import config, logger
from codemie.core.exceptions import NOT_FOUND_MESSAGE, ExtendedHTTPException
from codemie.service.internal_requests.encryption import ApplicationKeyCrypto


class InternalRouteNotAvailableError(ExtendedHTTPException):
    """The internal integration route is unavailable to the caller."""

    def __init__(self) -> None:
        super().__init__(code=status.HTTP_404_NOT_FOUND, message=NOT_FOUND_MESSAGE)


class SignatureRejectedError(ExtendedHTTPException):
    """The request failed a signature check. The cause is for server logs."""

    def __init__(self, cause: str) -> None:
        super().__init__(code=status.HTTP_401_UNAUTHORIZED, message="Authentication failed")
        self.cause = cause


class RequestTooLargeError(ExtendedHTTPException):
    def __init__(self) -> None:
        super().__init__(code=status.HTTP_413_CONTENT_TOO_LARGE, message="Request body too large")


class VerifiedControlPlaneRequest(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    application_name: str
    principal_id: str
    nonce: str
    crypto: ApplicationKeyCrypto


class SignedRequestParts(BaseModel):
    """What the Control Plane signs: its headers' nonce, timestamp and principal, and the method and body.

    Not the path: behind an ingress or a root path the one the Control Plane calls differs from the one served here."""

    model_config = ConfigDict(frozen=True)

    nonce: str
    timestamp: str
    principal: str
    method: str
    body: bytes

    def canonical(self) -> bytes:
        body_hash = hashlib.sha256(self.body).hexdigest()
        return "\n".join([self.nonce, self.timestamp, self.principal, self.method.upper(), body_hash]).encode("utf-8")


class NonceStore:
    """Nonces seen within the TTL, oldest first. In this process only; a full store refuses new nonces."""

    def __init__(self, ttl: float, max_size: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._max_size = max_size
        self._clock = clock
        self._expiry: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def remember(self, key: str) -> bool:
        """True when the nonce is new (and is now remembered); False when seen within the TTL or the store is full."""
        now = self._clock()
        with self._lock:
            while self._expiry:
                oldest_key, expires_at = next(iter(self._expiry.items()))
                if expires_at > now:
                    break
                del self._expiry[oldest_key]
            if key in self._expiry or len(self._expiry) >= self._max_size:
                return False
            self._expiry[key] = now + self._ttl
            return True


class InternalRequestOrigins(StrEnum):
    CONTROL_PLANE = "control-plane"


class ControlPlaneRequestVerifier:
    WINDOW_SECONDS = 30
    MAX_NONCES = 100_000

    def __init__(self) -> None:
        self._nonces = NonceStore(2 * self.WINDOW_SECONDS, self.MAX_NONCES)
        self._key: tuple[Path, int, ApplicationKeyCrypto] | None = None

    def _crypto(self, key_path: Path) -> ApplicationKeyCrypto:
        """The registered key, parsed once and again only when its file changes, so a request reads no file."""
        changed_at = key_path.stat().st_mtime_ns
        if self._key is None or self._key[:2] != (key_path, changed_at):
            self._key = (key_path, changed_at, ApplicationKeyCrypto.from_path(key_path))
        return self._key[2]

    @classmethod
    def key_path(
        cls, headers: Mapping[str, str], origin: InternalRequestOrigins = InternalRequestOrigins.CONTROL_PLANE
    ) -> Path:
        path = config.CONTROL_PLANE_PUBLIC_KEY_PATH
        if path is None or headers.get("X-CP-App") != origin:
            raise InternalRouteNotAvailableError
        return path

    def verify(
        self, key_path: Path, headers: Mapping[str, str], method: str, body: bytes
    ) -> VerifiedControlPlaneRequest:
        nonce = headers.get("X-CP-Nonce")
        timestamp = headers.get("X-CP-Timestamp")
        principal = headers.get("X-CP-Principal")
        signature = headers.get("X-CP-Signature")
        if not (nonce and timestamp and principal and signature):
            raise self._rejected("missing_header")
        if not self._is_fresh(timestamp):
            raise self._rejected("stale_timestamp")
        try:
            crypto = self._crypto(key_path)
        except (OSError, ValueError):
            raise self._rejected("key_unusable") from None
        signed = SignedRequestParts(nonce=nonce, timestamp=timestamp, principal=principal, method=method, body=body)
        if not crypto.verify(signature, signed.canonical()):
            raise self._rejected("bad_signature")
        if not self._nonces.remember(nonce):
            raise self._rejected("replayed_nonce")
        return VerifiedControlPlaneRequest(
            application_name=InternalRequestOrigins.CONTROL_PLANE, principal_id=principal, nonce=nonce, crypto=crypto
        )

    @classmethod
    def _is_fresh(cls, timestamp: str) -> bool:
        try:
            return abs(time.time() - int(timestamp)) <= cls.WINDOW_SECONDS
        except ValueError:
            return False

    @staticmethod
    def _rejected(cause: str) -> SignatureRejectedError:
        logger.warning(f"Control Plane signature rejected cause={cause}")
        return SignatureRejectedError(cause)


class InternalRequestServiceBase:
    MAX_BODY_BYTES = 64 * 1024

    def __init__(self, origin: InternalRequestOrigins) -> None:
        self.origin = origin

    @classmethod
    async def _read_body(cls, request: Request) -> bytes:
        limit = cls.MAX_BODY_BYTES
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                raise RequestTooLargeError from None
            if length < 0 or length > limit:
                raise RequestTooLargeError
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise RequestTooLargeError
            chunks.append(chunk)
        return b"".join(chunks)
