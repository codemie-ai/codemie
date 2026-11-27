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

"""Bounded ClamD INSTREAM protocol; every non-clean or unhealthy result fails closed."""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.hosted_apps_validator.logging_config import LOGGER_NAME

logger = logging.getLogger(LOGGER_NAME)

MAXIMUM_SIGNATURE_AGE_SECONDS = 48 * 3600
# Signatures older than the policy age are still accepted while upstream has published nothing newer,
# but never beyond this ceiling: a stalled or spoofed upstream record cannot keep old signatures alive forever.
MAXIMUM_FALLBACK_AGE_SECONDS = 7 * 24 * 3600


def unavailable():
    return HostedApplicationError(
        "VALIDATION_UNAVAILABLE", "The malware scanner is unavailable; validation will retry", 503
    )


def validate_clamd_configuration(path: Path):
    """Require the same immutable reviewed configuration mounted into ClamD and the validator."""
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError
        options = {}
        for line in path.read_text(encoding="ascii").splitlines():
            line = line.partition("#")[0].strip()
            if not line:
                continue
            key, value = line.split(None, 1)
            if key in options:
                raise ValueError
            options[key] = value.strip()
        from codemie.core.hosted_applications.policy import POLICY_DEFINITION

        required = POLICY_DEFINITION["scanner"]["configuration"]
        if any(options.get(key) != value for key, value in required.items()):
            raise ValueError
        if any(key in options for key in ("ExcludePath", "ExcludePUA", "IncludePUA")):
            raise ValueError
    except (OSError, ValueError) as exc:
        raise unavailable() from exc


class StaleSignatures(ValueError):
    """The signature database is older than the policy allows and upstream does not excuse it."""


def _unexcused(signature: int, age: timedelta, upstream_version: int | None) -> str | None:
    """Why upstream does not excuse signatures past the policy age, or None when it does."""
    if upstream_version is None:
        return "upstream version unknown"
    if signature < upstream_version:
        return f"upstream publishes {upstream_version}"
    if age > timedelta(seconds=MAXIMUM_FALLBACK_AGE_SECONDS):
        return f"upstream publishes nothing newer, but they exceed {MAXIMUM_FALLBACK_AGE_SECONDS}s"
    return None


def parse_scanner_version(
    value: str, *, now=None, maximum_age_seconds=MAXIMUM_SIGNATURE_AGE_SECONDS, upstream_version=None
):
    """Engine and signature provenance from a clamd ``VERSION`` answer; anything unhealthy fails closed.

    Signatures older than ``maximum_age_seconds`` pass only when ``upstream_version`` (the newest daily
    version upstream publishes) is given, the local daily version is not older than it, and the database is
    younger than ``MAXIMUM_FALLBACK_AGE_SECONDS``. The result then also names the upstream version.
    """
    now = now or datetime.now(timezone.utc)
    try:
        match = re.fullmatch(r"ClamAV (\d+[.]\d+[.]\d+(?:-[a-zA-Z\d.]+)?)/(\d{1,12})/(.{20,40})", value, flags=re.ASCII)
        if not match:
            raise ValueError("Invalid scanner version")
        version, signature, stamp = match.groups()
        if version.split(".")[:2] not in (["1", "4"], ["1", "5"]):
            raise ValueError("Unapproved scanner engine")
        # clamd formats this date in its own local time: the deployments pin TZ=UTC on the clamd container.
        updated = datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        if updated > now + timedelta(minutes=5):
            raise ValueError(f"Scanner signatures {signature} are dated in the future ({updated.isoformat()})")
        result = {"version": version, "signature_version": signature, "signature_updated_at": updated.isoformat()}
        age = now - updated
        if age <= timedelta(seconds=maximum_age_seconds):
            return result
        if reason := _unexcused(int(signature), age, upstream_version):
            raise StaleSignatures(
                f"Scanner signatures {signature} from {updated.isoformat()} are older than "
                f"{maximum_age_seconds}s; {reason}"
            )
        return result | {"upstream_signature_version": str(upstream_version)}
    except (ValueError, TypeError) as exc:
        raise unavailable() from exc


# Position of the daily signature version in the upstream TXT record.
DAILY_FIELD = 2


def parse_upstream_record(values) -> int:
    """The daily signature version from the upstream TXT record (``CLAMAV_UPSTREAM_RECORD``).

    The record reads ``engine:main:daily:timestamp:...``, for example ``1.4.7:63:28194:1795777200:1:90:49192:339``.
    """
    for value in values:
        fields = value.split(":")
        if len(fields) > DAILY_FIELD and re.fullmatch(r"\d{1,12}", fields[DAILY_FIELD], flags=re.ASCII):
            return int(fields[DAILY_FIELD])
    raise ValueError(f"Unrecognized upstream signature record: {list(values)!r:.200}")


async def resolve_txt(record: str) -> list[str]:
    import dns.asyncresolver

    answer = await dns.asyncresolver.resolve(record, "TXT", lifetime=3)
    return [b"".join(item.strings).decode("ascii", errors="replace") for item in answer]


class UpstreamSignatures:
    """The newest daily signature version upstream publishes, looked up in DNS and cached."""

    def __init__(self, record: str, *, ttl=900.0, failure_ttl=60.0, resolve=resolve_txt):
        self.record, self.ttl, self.failure_ttl, self.resolve = record, ttl, failure_ttl, resolve
        self._cached: tuple[float, int | str] | None = None
        # Concurrent callers of an expired cache wait for one lookup instead of each resolving the record.
        self._lock = asyncio.Lock()

    def _expired(self) -> bool:
        return self._cached is None or time.monotonic() >= self._cached[0]

    async def daily_version(self) -> int:
        """The upstream daily version; a failed lookup raises ``ValueError`` and is not retried for a minute."""
        if self._expired():
            async with self._lock:
                if self._expired():
                    await self._refresh()
        value = self._cached[1]
        if isinstance(value, str):
            raise ValueError(value)
        return value

    async def _refresh(self) -> None:
        try:
            version = parse_upstream_record(await self.resolve(self.record))
            self._cached = (time.monotonic() + self.ttl, version)
            logger.info("Upstream ClamAV daily signature version from %s: %d", self.record, version)
        except Exception as exc:  # noqa: BLE001 - any resolver failure only blocks the stale fallback
            failure = f"Upstream signature lookup of {self.record} failed: {type(exc).__name__}: {exc}"
            self._cached = (time.monotonic() + self.failure_ttl, failure)
            logger.warning(failure)


def scan_verdict(value: bytes) -> None:
    """Accept only a clean stream. Signature names never leave the validator, only a fixed code.

    A ``Heuristics.Limits.Exceeded`` result means the engine stopped at a size, file, depth or time limit:
    the upload could not be scanned completely, which is a rejection but not a malware finding.
    """
    if value == b"stream: OK":
        return
    if value.startswith(b"stream: ") and value.endswith(b" FOUND"):
        if value.removeprefix(b"stream: ").startswith(b"Heuristics.Limits.Exceeded"):
            raise HostedApplicationError(
                "SCAN_LIMIT_EXCEEDED", "The malware scanner could not scan the whole upload within its limits"
            )
        raise HostedApplicationError("MALWARE_DETECTED", "Malware was detected; upload a clean artifact")
    raise ValueError("Non-clean scanner result")


def failure_reason(exc: BaseException) -> str:
    cause = exc.__cause__ or exc
    return f"{type(cause).__name__}: {cause}" if str(cause) else type(cause).__name__


class ClamAvScanner:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        maximum_age_seconds=MAXIMUM_SIGNATURE_AGE_SECONDS,
        configuration=None,
        upstream=None,
    ):
        self.configuration = configuration
        self.host, self.port, self.maximum_age_seconds = host, port, maximum_age_seconds
        self.upstream = upstream
        # The last health state logged: health runs every few seconds, so only a change is written.
        self._reported = None

    async def _command(self, command):
        writer = None
        try:
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection(self.host, self.port, limit=4096)
                writer.write(command)
                await writer.drain()
                value = await reader.readuntil(b"\x00")
                if len(value) > 4096:
                    raise ValueError("Scanner response limit")
                return value[:-1].decode("ascii", errors="strict")
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise unavailable() from exc
        finally:
            if writer:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

    def _report(self, level, state, message, *args):
        if state != self._reported:
            self._reported = state
            logger.log(level, message, *args)

    async def _provenance(self, value):
        try:
            return parse_scanner_version(value, maximum_age_seconds=self.maximum_age_seconds)
        except HostedApplicationError as exc:
            if self.upstream is None or not isinstance(exc.__cause__, StaleSignatures):
                raise
            stale = exc
        try:
            upstream = await self.upstream.daily_version()
        except ValueError as lookup:
            raise unavailable() from StaleSignatures(f"{stale.__cause__}; {lookup}")
        return parse_scanner_version(value, maximum_age_seconds=self.maximum_age_seconds, upstream_version=upstream)

    async def health(self):
        try:
            if self.configuration is not None:
                validate_clamd_configuration(self.configuration)
            answer = await self._command(b"zPING\x00")
            if answer != "PONG":
                raise unavailable() from ValueError(f"clamd answered PING with {answer!r:.100}")
            provenance = await self._provenance(await self._command(b"zVERSION\x00"))
        except HostedApplicationError as exc:
            reason = failure_reason(exc)
            self._report(logging.ERROR, ("unhealthy", reason), "ClamAV scanner is unhealthy: %s", reason)
            raise
        if "upstream_signature_version" in provenance:
            self._report(
                logging.WARNING,
                ("upstream", provenance["signature_version"], provenance["upstream_signature_version"]),
                "ClamAV signatures %s from %s are older than %ss, accepted: upstream publishes daily version %s",
                provenance["signature_version"],
                provenance["signature_updated_at"],
                self.maximum_age_seconds,
                provenance["upstream_signature_version"],
            )
        else:
            self._report(
                logging.INFO,
                ("healthy", provenance["version"], provenance["signature_version"]),
                "ClamAV scanner is healthy: engine %s, signatures %s from %s",
                provenance["version"],
                provenance["signature_version"],
                provenance["signature_updated_at"],
            )
        return provenance

    async def scan(self, path: Path):
        from codemie.core.hosted_applications.policy import POLICY_DEFINITION

        # Do not cut off a healthy engine before its reviewed scan-time limit.
        # The whole validation job has its own bounded timeout and capacity slot.
        timeout = int(POLICY_DEFINITION["scanner"]["configuration"]["MaxScanTime"]) / 1000 + 10
        writer = None
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port, limit=4096)
                writer.write(b"zINSTREAM\x00")
                with path.open("rb") as file:
                    while chunk := await asyncio.to_thread(file.read, 1024 * 1024):
                        writer.write(struct.pack(">I", len(chunk)))
                        writer.write(chunk)
                        await writer.drain()
                writer.write(struct.pack(">I", 0))
                await writer.drain()
                scan_verdict((await reader.readuntil(b"\x00"))[:-1])
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise unavailable() from exc
        finally:
            if writer:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
