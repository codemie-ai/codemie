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

"""Original-upload download: who may fetch which version, and how its bytes are streamed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from sqlalchemy import select

from codemie.configs.logger import logger
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.hosted_apps_gateway.admission import ContentCapacity, ContentLimits
from codemie.rest_api.models.hosted_application import HostedApplicationStorageAttempts as Attempt
from codemie.rest_api.models.hosted_application import HostedApplicationVersions as Version

if TYPE_CHECKING:
    from codemie.rest_api.security.hosted_applications import HostedActor

# Content-Type comes only from the version's ``artifact_kind``, never from the uploaded file name.
CONTENT_TYPES = {"html": "text/html", "zip": "application/zip"}
_ORIGINAL_UNAVAILABLE = "The original is unavailable"
# Each reader holds up to one storage window (8 MiB), so the total, one user's share and the queue are bounded.
_LIMITS = ContentLimits()
_capacity = ContentCapacity(_LIMITS.download_concurrency, _LIMITS.download_per_user, _LIMITS.download_queue_seconds)


class OriginalDownload(NamedTuple):
    body: AsyncIterator[bytes]
    size: int
    kind: str
    filename: str


def stored_original(version: Version, attempt: Attempt | None) -> bool:
    """Whether ``version`` has an accepted, clear, completed upload whose stored source matches its record.

    Deliberately narrower than ``HostedApplicationCatalog._eligible_versions``: the original needs no validation
    output attempt and no policy check, only an accepted, clear, completed upload whose stored source matches the
    recorded digest and size. It is a pure predicate over loaded rows; storage availability is checked separately
    when streaming.
    """
    return (
        attempt is not None
        and version.validation_state == "accepted"
        and version.security_state == "clear"
        and version.upload_state == "completed"
        and attempt.kind == "upload"
        and attempt.state == "stored"
        and attempt.receipt_digest is not None
        and attempt.receipt_digest == version.artifact_digest
        and attempt.confirmed_bytes == version.expected_bytes
    )


def storage_holds(attempt: Attempt, storage: Any) -> bool:
    """Whether the current storage is the volume that holds ``attempt``'s objects."""
    return storage is not None and attempt.provider == storage.provider and storage.owns_namespace(attempt.namespace)


def download_eligible(version: Version, attempt: Attempt | None, storage: Any) -> bool:
    """What the download route permits: a stored original that the current storage volume holds.

    The one definition behind both ``can_download`` and ``open_original``.
    """
    return stored_original(version, attempt) and storage_holds(attempt, storage)


# Object stores fingerprint a key as (key, size, modified); the filesystem stats it as (dev, ino, size, ...).
OBJECT_FINGERPRINT_LENGTH = 3


def _stored_size(fingerprint: tuple[Any, ...]) -> int:
    """The size in a storage fingerprint: ``(key, size, modified)`` for objects, ``(dev, ino, size, ...)`` for files."""
    return fingerprint[1] if len(fingerprint) == OBJECT_FINGERPRINT_LENGTH else fingerprint[2]


async def source_attempts(tx, version_ids) -> list[tuple[Version, Attempt]]:
    """Each of ``version_ids`` with the attempt its ``source_attempt_id`` names; versions without one are absent."""
    rows = await tx.session.execute(
        select(Version, Attempt)
        .join(
            Attempt,
            (Attempt.app_id == Version.app_id)
            & (Attempt.version_id == Version.id)
            & (Attempt.id == Version.source_attempt_id),
        )
        .where(Version.id.in_(version_ids))
    )
    return list(rows.all())


def _busy() -> HostedApplicationError:
    return HostedApplicationError("DOWNLOADS_BUSY", "Too many downloads are in progress", 503)


async def _admit(slot, subject: str) -> None:
    """Take a process slot and one of ``subject``'s download slots; any refusal is a retryable ``DOWNLOADS_BUSY``."""
    if not await slot.admit():
        raise _busy()
    try:
        await slot.serve(subject)
    except HostedApplicationError as exc:
        raise _busy() from exc


class DownloadServiceMixin:
    async def _live_downloadable(self, tx, apps) -> set[UUID]:
        """Ids of ``apps`` whose live version has a stored original that ``open_original`` would serve."""
        live = {app.active_version_id: app.id for app in apps if app.active_version_id is not None}
        if not live:
            return set()
        return {
            live[version.id]
            for version, attempt in await source_attempts(tx, list(live))
            if download_eligible(version, attempt, self.storage)
        }

    async def _downloadable_app(self, tx, app_id: UUID, user, version_id: UUID | None):
        """The app a manager opens, else (live original only) the app the person was allowed to download.

        The manager path comes first and is unchanged. A named-version request is never widened to a grantee, and
        any refusal other than a 404 from ``managed_app`` is raised as it is.
        """
        try:
            return await tx.managed_app(app_id, user)
        except HostedApplicationError as exc:
            if exc.status != HTTPStatus.NOT_FOUND or version_id is not None:
                raise
        return await tx.download_granted_app(app_id, user)

    async def open_original(self, identity: HostedActor, app_id: UUID, version_id: UUID | None) -> OriginalDownload:
        """The stored original of a named or live version, refused before any byte is sent.

        The caller is a manager by then, so a refusal names its reason (``NO_LIVE_VERSION``,
        ``VERSION_NOT_DOWNLOADABLE``). The first storage window is read before the response starts, so an early
        storage failure is still a JSON 503.
        """
        await self.directory.require(identity)
        async with self.repository.transaction(*identity) as tx:
            app = await self._downloadable_app(tx, app_id, identity.user, version_id)
            target = version_id if version_id is not None else app.active_version_id
            if target is None:
                raise HostedApplicationError("NO_LIVE_VERSION", "The application has no live version", 404)
            version = await self._owned_version(tx, app, target)
            loaded = await source_attempts(tx, [version.id])
            source = loaded[0][1] if loaded else None
            if not stored_original(version, source):
                raise HostedApplicationError(
                    "VERSION_NOT_DOWNLOADABLE", "This version has no downloadable original", 404
                )
            if not download_eligible(version, source, self.storage):
                raise HostedApplicationError(
                    "STORAGE_UNAVAILABLE",
                    "This version belongs to another private storage volume",
                    503,
                    retry_after=None,
                )
            key, size = source.prefix + "/original", version.expected_bytes
            kind, filename = version.artifact_kind, version.original_filename
        # The transaction is released: a download can outlast any lock or connection.
        slot = _capacity.slot()
        try:
            await _admit(slot, identity.principal_id)
            await self._check_stored(key, size)
            stream = _SlotStream(self._stream(key, size), slot, _LIMITS.download_seconds)
            await stream.prime()
        except BaseException:
            slot.release()
            raise
        return OriginalDownload(stream, size, kind, filename)

    async def _check_stored(self, key: str, size: int) -> None:
        try:
            stored = _stored_size(await self.storage.fingerprint(key))
        except FileNotFoundError as exc:
            raise HostedApplicationError(
                "ORIGINAL_MISSING", "The original is missing from storage", 503, retry_after=None
            ) from exc
        except OSError as exc:
            raise HostedApplicationError("CONTENT_UNAVAILABLE", _ORIGINAL_UNAVAILABLE, 503) from exc
        if stored != size:
            raise HostedApplicationError("CONTENT_UNAVAILABLE", _ORIGINAL_UNAVAILABLE, 503, retry_after=None)

    async def _stream(self, key: str, size: int) -> AsyncIterator[bytes]:
        try:
            async for part in self.storage.read_range(key, 0, size - 1):
                yield part
        except Exception:
            logger.error("Original download failed mid-stream", exc_info=True)
            raise


class _SlotStream:
    """A body that holds its download slot and gives it back exactly once.

    The slot is released when the body ends, fails, passes its deadline, is closed, or is dropped without being read.
    ``prime`` reads the first chunk up front, so a failure there is still a clean error response.
    """

    def __init__(self, body: AsyncIterator[bytes], slot, seconds: float):
        self._body = body
        self._slot = slot
        self._deadline = asyncio.get_running_loop().time() + seconds
        self._pending: list[bytes] = []

    async def prime(self) -> None:
        try:
            self._pending.append(await self._next())
        except StopAsyncIteration:
            return
        except Exception as exc:
            raise HostedApplicationError("CONTENT_UNAVAILABLE", _ORIGINAL_UNAVAILABLE, 503) from exc

    async def _next(self) -> bytes:
        try:
            async with asyncio.timeout_at(self._deadline):
                return await self._body.__anext__()
        except BaseException as exc:
            self._slot.release()
            if isinstance(exc, TimeoutError):
                logger.warning("Original download passed its deadline and was stopped")
            raise

    def __aiter__(self) -> _SlotStream:
        return self

    async def __anext__(self) -> bytes:
        return self._pending.pop(0) if self._pending else await self._next()

    async def aclose(self) -> None:
        try:
            await self._body.aclose()
        finally:
            self._slot.release()

    def __del__(self) -> None:
        self._slot.release()
