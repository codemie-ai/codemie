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

"""Send a workspace snapshot into hosted applications through the catalog's own create, upload and complete steps.

The send key is the caller's ``Idempotency-Key``; each hosted step gets a key derived from it. The version steps
also carry the bytes' SHA-256 and the try number, so a retry of the same bytes replays and receives the recorded
results, while a retry after the workspace changed starts a new version instead of colliding with the old one. Every
version a send begins is tagged with a reference derived from the send key; a retry finds the versions of earlier
attempts through it and cancels the unfinished ones whose bytes are no longer the ones being sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from codemie.configs import logger
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application_requests import AppCreate, UploadComplete, VersionCreate
from codemie.rest_api.security.hosted_applications import HostedActor
from codemie.service.workspace_send.snapshot import WorkspaceSnapshot

CHUNK_BYTES = 1024 * 1024
_APP_ETAG = re.compile(r'^"app:([^:]+):(\d+)"$')
# Tries of one send on the same bytes: each interrupted or cancelled version moves on to the next.
MAX_ATTEMPTS = 5
# Version states that mean an attempt got its bytes in: later states belong to validation, not to the send.
_SENT_STATES = frozenset({"queued", "validating", "awaiting_configuration", "accepted"})
# A replayed begin was keyed to the app etag of its day; each earlier try and each edit since moved it on.
MAX_ETAG_LOOKBACK = MAX_ATTEMPTS + 3
# Hosted refusals that mean another request is writing this send's upload, so this one must not clean it up.
_FOREIGN_WRITER_CODES = frozenset({"UPLOAD_IN_PROGRESS", "UPLOAD_IMMUTABLE", "UPLOAD_GENERATION_CONFLICT"})


@dataclass(frozen=True)
class NewApp:
    request: AppCreate


@dataclass(frozen=True)
class ExistingApp:
    app_id: UUID


@dataclass(frozen=True)
class SendResult:
    app_id: str
    name: str
    version_id: str
    validation_state: str
    # True when an earlier attempt of this send already finished with other bytes, so these bytes were not sent.
    content_changed: bool = False


def step_key(send_key: str, step: str) -> str:
    """The hosted idempotency key of one step of a send; stable for a given send key."""
    return "ws:" + hashlib.sha256(f"{send_key}:{step}".encode()).hexdigest()[:48]


def send_ref(send_key: str) -> str:
    """The tag hosted keeps on every version a send began, so a retry finds them without the key itself."""
    return hashlib.sha256(f"send-ref:{send_key}".encode()).hexdigest()[:32]


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), CHUNK_BYTES):
        yield data[start : start + CHUNK_BYTES]


def _earlier_etags(etag: str | None) -> list[str | None]:
    """The app etag, then the ones before it: a replayed begin was keyed to the etag the app had back then."""
    candidates: list[str | None] = [etag]
    match = _APP_ETAG.match(etag or "")
    if match:
        app_id, revision = match.group(1), int(match.group(2))
        candidates += [
            f'"app:{app_id}:{revision - back}"' for back in range(1, MAX_ETAG_LOOKBACK + 1) if revision - back >= 1
        ]
    return candidates


def _version_request(snapshot: WorkspaceSnapshot) -> VersionCreate:
    """The begin request, built before anything is created so a name hosted refuses cannot leave an app behind."""
    try:
        return VersionCreate(
            filename=snapshot.filename,
            artifact_kind=snapshot.artifact_kind,
            byte_size=len(snapshot.data),
            sha256=snapshot.sha256,
        )
    except ValidationError as exc:
        raise HostedApplicationError(
            "WORKSPACE_SEND_INVALID", f"The name '{snapshot.filename}' cannot be used for an application file", 422
        ) from exc


def _revision(app: dict) -> int | None:
    match = _APP_ETAG.match(app.get("etag") or "")
    return int(match.group(2)) if match else None


# Cleanup runs as its own task so a second cancellation of the request cannot interrupt it; held until done.
_CLEANUPS: set[asyncio.Future] = set()


def _cleanup_done(task: asyncio.Future) -> None:
    _CLEANUPS.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so an unobserved failure is not reported as a lost task exception


class _Send:
    def __init__(self, catalog: Any, identity: HostedActor, snapshot: WorkspaceSnapshot, send_key: str) -> None:
        self.catalog = catalog
        self.identity = identity
        self.snapshot = snapshot
        self.send_key = send_key
        self.created_app: str | None = None
        # An app an earlier attempt of this send created: never deleted here, but named when the send fails.
        self.replayed_app: str | None = None
        self.version_id: str | None = None
        self.defer_cleanup = False
        self.ref = send_ref(send_key)
        self.version_request = _version_request(snapshot)

    def key(self, step: str) -> str:
        return step_key(self.send_key, step)

    async def create(self, target: NewApp) -> dict:
        app = await self.catalog.create_app(self.identity, target.request, self.key("app"))
        # A replayed create returns the app of an earlier send of this key, which this send must never delete.
        # Only an app still at its first revision was created just now.
        try:
            current = await self.catalog.get_app(self.identity, app["id"])
        except Exception as exc:  # noqa: BLE001 - the caller must learn which app exists
            raise HostedApplicationError(
                "SEND_CLEANUP_FAILED",
                f"The send failed after the application {app['id']} was created; open or delete it manually",
                500,
            ) from exc
        if _revision(current) == 1:
            self.created_app = app["id"]
        else:
            self.replayed_app = app["id"]
        return app

    async def begin(self, app: dict, step: str) -> dict:
        request = self.version_request
        last: HostedApplicationError | None = None
        for etag in _earlier_etags(app.get("etag")):
            try:
                return await self.catalog.begin_version(
                    self.identity, app["id"], request, etag, self.key(step), send_ref=self.ref
                )
            except HostedApplicationError as exc:
                if exc.code != "IDEMPOTENCY_CONFLICT":
                    raise
                last = exc
        if last is None:
            raise HostedApplicationError("IDEMPOTENCY_CONFLICT", "The send could not be matched to an earlier one", 409)
        raise last

    async def run(self, target: NewApp | ExistingApp) -> SendResult:
        if isinstance(target, NewApp):
            app = await self.create(target)
        else:
            app = await self.catalog.get_app(self.identity, target.app_id)
        try:
            finished = await self._earlier_finished_attempt(app)
            if finished is not None:
                return finished
            await self._cancel_versions_of_other_bytes(app["id"])
            return await self._send_attempts(app)
        except BaseException as original:
            if self.defer_cleanup:
                raise  # another request of this send owns the version (and the new app); leave both alone
            cleanup = asyncio.ensure_future(self._clean_up(app["id"], self.version_id))
            _CLEANUPS.add(cleanup)
            cleanup.add_done_callback(_cleanup_done)
            try:
                await asyncio.shield(cleanup)
            except HostedApplicationError:
                if not isinstance(original, asyncio.CancelledError):
                    raise  # names the app that could not be removed
                logger.warning("Workspace send was canceled and its cleanup failed")
            named = self._error_naming_the_replayed_app(original)
            if named is None:
                raise
            raise named from original

    async def _send_attempts(self, app: dict) -> SendResult:
        """Begin the version for these bytes and send it, moving on to the next try after an interrupted one."""
        for attempt in range(MAX_ATTEMPTS):
            latest = await self.catalog.get_app(self.identity, app["id"])
            started = await self.begin(latest, f"begin:{self.snapshot.sha256}:{attempt}")
            self.version_id = started["version_id"]
            current = await self.catalog.get_version(self.identity, app["id"], self.version_id)
            state = current["validation_state"]
            if state not in ("uploading", "canceled"):
                return SendResult(app["id"], app["name"], self.version_id, state)
            if state == "uploading" and current["upload"]["state"] in ("created", "stored"):
                return await self._upload_and_complete(app, self.version_id, started, current)
            # This try was interrupted or cleaned up: drop it and go on with the next one.
            if state == "uploading":
                await self._cancel(app["id"], self.version_id, current["etag"])
            self.version_id = None
        raise HostedApplicationError(
            "SEND_RECOVERY_EXHAUSTED", "This send was interrupted too many times; start it again", 409
        )

    def _error_naming_the_replayed_app(self, original: BaseException) -> HostedApplicationError | None:
        """The error with the app an earlier attempt created named in it, or None when nothing needs adding."""
        if (
            self.created_app is not None
            or self.replayed_app is None
            or not isinstance(original, HostedApplicationError)
        ):
            return None
        return HostedApplicationError(
            original.code,
            f"{original.message} The application {self.replayed_app} that an earlier attempt of this send created "
            "is still in your catalog.",
            original.status,
            retry_after=original.retry_after,
        )

    async def _earlier_finished_attempt(self, app: dict) -> SendResult | None:
        """The result of an attempt of this send that already got its bytes in, whatever bytes it carried.

        A retry of a send that succeeded returns that one version; it never adds another. When the workspace has
        changed since, the result says so, because the new bytes were not sent.
        """
        for earlier in await self.catalog.send_versions(self.identity, app["id"], self.ref):
            version = await self.catalog.get_version(self.identity, app["id"], earlier["version_id"])
            if version["validation_state"] in _SENT_STATES:
                changed = earlier["sha256"] != self.snapshot.sha256
                return SendResult(app["id"], app["name"], earlier["version_id"], version["validation_state"], changed)
        return None

    async def _cancel_versions_of_other_bytes(self, app_id: str) -> None:
        """Cancel the unfinished versions an earlier attempt of this send began with other bytes than these."""
        for earlier in await self.catalog.send_versions(self.identity, app_id, self.ref):
            if earlier["sha256"] == self.snapshot.sha256:
                continue
            try:
                version = await self.catalog.get_version(self.identity, app_id, earlier["version_id"])
                if version["validation_state"] == "uploading":
                    await self._cancel(app_id, earlier["version_id"], version["etag"])
            except HostedApplicationError as exc:
                logger.warning(f"Workspace send could not cancel an earlier version: {exc.code}")

    async def _upload_and_complete(self, app: dict, version_id: str, started: dict, current: dict) -> SendResult:
        upload = current["upload"]
        if upload["state"] == "stored":
            receipt = {"version_etag": current["etag"], "sha256": upload["sha256"]}
        else:
            receipt = await self._transfer(app, version_id, started)
            if isinstance(receipt, SendResult):
                return receipt
        done = await self.catalog.complete_version(
            self.identity,
            app["id"],
            version_id,
            UploadComplete(
                generation=started["generation"], upload_id=UUID(started["upload_id"]), sha256=receipt["sha256"]
            ),
            receipt["version_etag"],
            self.key(f"complete:{version_id}"),
        )
        return SendResult(app["id"], app["name"], version_id, done["state"])

    async def _transfer(self, app: dict, version_id: str, started: dict) -> dict | SendResult:
        """Stream the bytes; when another request of this send wins the upload, return its result or report progress."""
        try:
            return await self.catalog.transfer(
                self.identity,
                app["id"],
                version_id,
                started["generation"],
                started["upload_etag"],
                _chunks(self.snapshot.data),
            )
        except HostedApplicationError as exc:
            if exc.code not in _FOREIGN_WRITER_CODES:
                raise
            latest = await self.catalog.get_version(self.identity, app["id"], version_id)
            if latest["validation_state"] == "canceled":
                raise
            self.defer_cleanup = True
            if latest["validation_state"] != "uploading":
                return SendResult(app["id"], app["name"], version_id, latest["validation_state"])
            raise HostedApplicationError(
                "SEND_IN_PROGRESS", "This send is still being uploaded; retry later", 409
            ) from exc

    async def _cancel(self, app_id: str, version_id: str, etag: str) -> None:
        await self.catalog.version_action(
            self.identity, app_id, version_id, "cancel", etag, self.key(f"cancel:{version_id}")
        )

    async def _clean_up(self, app_id: str, version_id: str | None) -> None:
        """Cancel the unfinished version; delete the app this send created, or name it when that fails."""
        if version_id is not None:
            try:
                version = await self.catalog.get_version(self.identity, app_id, version_id)
                if version["validation_state"] == "uploading":
                    await self._cancel(app_id, version_id, version["etag"])
            except Exception as exc:  # noqa: BLE001 - cleanup must reach the app deletion below
                logger.warning(f"Workspace send could not cancel its version: {type(exc).__name__}")
        if self.created_app is None:
            return
        try:
            current = await self.catalog.get_app(self.identity, app_id)
            await self.catalog.delete(self.identity, app_id, current.get("etag"), self.key("delete"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Workspace send could not delete its new application: {type(exc).__name__}")
            raise HostedApplicationError(
                "SEND_CLEANUP_FAILED",
                f"The send failed and the new application {app_id} could not be removed; delete it manually",
                500,
            ) from exc


async def send_snapshot(
    catalog: Any,
    identity: HostedActor,
    snapshot: WorkspaceSnapshot,
    target: NewApp | ExistingApp,
    send_key: str,
) -> SendResult:
    """Create the app (or open the existing one), store the snapshot as a new version and queue its validation."""
    return await _Send(catalog, identity, snapshot, send_key).run(target)
