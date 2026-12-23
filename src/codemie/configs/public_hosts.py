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

"""Public host groups of the customer config (`public_host_groups`): named sets of hosts a CodeMinion may read.

An admin defines them; a CodeMinion picks group ids per phase (`CodeMinionConfig.public_hosts`). The gateway resolves
the ids to hosts on every request, so an edit here applies to running sessions. `id` is stable and referenced by
settings, `label` is display only, and one host may be in two groups (the union is served).

Each host is a lower-case RFC 1123 name with an optional `:port`, no scheme, path, userinfo or IP literal.

Revocation bound: the groups are re-read from the customer config file without a restart (`PublicHostGroupsReader`).
A process looks at the file at most once per `REFRESH_SECONDS` (30 s) and re-reads it only when it changed, so a group
removed from the file is closed, in every process that reads it, within 30 seconds of the change reaching the pod's
disk. An edit that does not parse keeps the last good groups and is logged.

A value an admin saves in the customer config form (`features:codeminions`) replaces the file's groups
as a whole. It lives in the override snapshot, which a process reloads at most every `CUSTOMER_CONFIG_CACHE_TTL_SECONDS`
(60 s) after a load that takes a moment, and only while that refresh succeeds; the 30 s bound above is the file's alone.
An empty or unparsable value falls back to the file.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from codemie.configs import component_resolution
from codemie.configs.component_settings import override_setting
from codemie.configs.logger import logger

# A group id: lower-case, starts with a letter or digit, at most 64 characters.
GROUP_ID_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# RFC 1123: a host name is at most 253 characters.
_MAX_HOST_LENGTH = 253
_MAX_PORT = 65535
# Names that only resolve inside a network: refused as a public host (a syntactic rule, no DNS lookup).
_INTERNAL_HOST_SUFFIXES = (".local", ".internal", ".cluster.local")
_INTERNAL_HOST_NAME = "localhost"


def check_host(value: str) -> str:
    """`value` when it is `host[:port]` with a lower-case RFC 1123 host name (not all digits) and a port 1-65535;
    else ValueError naming what is wrong (the value is admin config, never a secret)."""
    host, sep, port = value.partition(":")
    if sep and (not port.isdigit() or not 0 < int(port) <= _MAX_PORT or port.startswith("0")):
        raise ValueError(f"public host {value!r} has a bad port")
    labels = host.split(".")
    if (
        not host
        or len(host) > _MAX_HOST_LENGTH
        or not all(_LABEL.match(label) for label in labels)
        or labels[-1].isdigit()  # an IPv4 literal or a numeric top-level label
    ):
        raise ValueError(f"public host {value!r} must be a lower-case host name with an optional :port")
    if host == _INTERNAL_HOST_NAME or host.endswith(_INTERNAL_HOST_SUFFIXES):
        raise ValueError(f"public host {value!r} is an internal name (localhost, .local, .internal, .cluster.local)")
    return value


CODEMINIONS_COMPONENT_ID = "features:codeminions"  # the component of FEATURE in service/codeminions/feature.py
PUBLIC_HOST_GROUPS_COMPONENT_ID = CODEMINIONS_COMPONENT_ID
PUBLIC_HOST_GROUPS_FIELD = "groups"
_TEXT_PARTS = 3


class PublicHostGroup(BaseModel):
    """One named group of public hosts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=GROUP_ID_PATTERN)
    label: str = Field(min_length=1, max_length=200)
    hosts: tuple[str, ...] = Field(min_length=1, max_length=100)

    @field_validator("hosts")
    @classmethod
    def _check_hosts(cls, hosts: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(check_host(host) for host in hosts)


def parse_public_host_groups(data: object) -> list[PublicHostGroup]:
    """The groups of the `public_host_groups` YAML entry (absent or null: none); ValueError on a bad entry or two
    groups with one id."""
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError("'public_host_groups' must be a list")
    groups = [PublicHostGroup.model_validate(entry) for entry in data]
    check_unique_ids(groups)
    return groups


def check_unique_ids(groups: Iterable[PublicHostGroup]) -> None:
    seen: set[str] = set()
    for group in groups:
        if group.id in seen:
            raise ValueError(f"public host group id {group.id!r} is defined twice")
        seen.add(group.id)


def _group_of_line(line: str) -> PublicHostGroup:
    """One `id | label | host1, host2` line as a group; ValueError when it is not one."""
    parts = [part.strip() for part in line.split("|")]
    if len(parts) != _TEXT_PARTS:
        raise ValueError("expected 'id | label | host1, host2'")
    group_id, label, hosts = parts
    return PublicHostGroup.model_validate(
        {"id": group_id, "label": label, "hosts": [host.strip() for host in hosts.split(",")]}
    )


def parse_public_host_groups_text(text: str) -> list[PublicHostGroup]:
    """The groups of the admin setting's text, one `id | label | host1, host2` per line (blank lines ignored; no
    groups when nothing is left). ValueError names the line of a bad one; a duplicate id has no single line."""
    groups: list[PublicHostGroup] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            groups.append(_group_of_line(line))
        except ValueError as e:
            raise ValueError(f"line {number}: {e}") from e
    try:
        check_unique_ids(groups)
    except ValueError as e:
        raise ValueError("a duplicate id: " + str(e)) from e
    return groups


def _override_raw(snapshot: Mapping[str, Mapping[str, object]]) -> str | None:
    """The admin's text from the snapshot, or None when nothing (or only blank space) is set."""
    value = override_setting(snapshot, PUBLIC_HOST_GROUPS_COMPONENT_ID, PUBLIC_HOST_GROUPS_FIELD)
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def override_groups(snapshot: Mapping[str, Mapping[str, object]]) -> list[PublicHostGroup] | None:
    """The groups an admin set in the customer config form, or None (nothing set, blank or unparsable: use the file)."""
    raw = _override_raw(snapshot)
    if raw is None:
        return None
    try:
        return parse_public_host_groups_text(raw) or None
    except ValueError:
        return None


# How often a process looks at the customer config file for a changed group list: the revocation bound.
REFRESH_SECONDS = 30.0
_MAX_LOGGED_ERROR = 300
_Signature = tuple[int, int, int]


def _signature(path: Path) -> _Signature:
    """What tells a changed file apart: modification time, size and inode (a ConfigMap swaps the file it points to)."""
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def _groups_in(text: str) -> list[PublicHostGroup]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("Invalid YAML structure: root must be a dictionary")
    return parse_public_host_groups(data.get("public_host_groups"))


class PublicHostGroupsReader:
    """The `public_host_groups` of a customer config file, kept fresh without a restart.

    `current()` answers from memory; at most once per `refresh_seconds` it stats the file (one system call) and reads
    and parses it only when its modification time, size or inode changed, so the request path never waits on more
    than a stat and, after an edit, one read of a small file. A file that cannot be read or parsed keeps the last good
    groups (logged once per change). Safe from the event loop and from threads: a refresh another thread is running is
    not waited for, the caller gets the groups held until then.
    """

    def __init__(
        self,
        path: Path,
        initial: Iterable[PublicHostGroup],
        *,
        refresh_seconds: float = REFRESH_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = path
        self._groups: tuple[PublicHostGroup, ...] = tuple(initial)
        self._refresh_seconds = refresh_seconds
        self._clock = clock
        self._checked_at = clock()
        self._lock = threading.Lock()
        # (raw text, its groups or None when it does not parse): one immutable value, so a reader never sees a half
        # update. A failure is memoised too, so a bad value is parsed and logged once, not on every call.
        self._override_memo: tuple[str, tuple[PublicHostGroup, ...] | None] | None = None
        try:
            self._seen: _Signature | None = _signature(path)
        except OSError:
            self._seen = None

    def current(self) -> list[PublicHostGroup]:
        override = self._override()
        if override is not None:
            return list(override)
        return self._file_groups()

    def _override(self) -> tuple[PublicHostGroup, ...] | None:
        """The groups of the admin setting in the published snapshot, parsed once per distinct text."""
        raw = _override_raw(component_resolution.current_snapshot())
        if raw is None:
            return None
        memo = self._override_memo
        if memo is None or memo[0] != raw:
            memo = (raw, self._parse_override(raw))
            self._override_memo = memo
        return memo[1]

    @staticmethod
    def _parse_override(raw: str) -> tuple[PublicHostGroup, ...] | None:
        try:
            return tuple(parse_public_host_groups_text(raw)) or None
        except ValueError as e:  # admin text, no secret
            logger.warning(
                "public host groups: customer config setting not applied, using the file error=%s: %s",
                type(e).__name__,
                str(e)[:_MAX_LOGGED_ERROR],
            )
            return None

    def _file_groups(self) -> list[PublicHostGroup]:
        if self._clock() - self._checked_at >= self._refresh_seconds and self._lock.acquire(blocking=False):
            try:
                self._refresh()
            finally:
                self._lock.release()
        return list(self._groups)

    def _refresh(self) -> None:
        self._checked_at = self._clock()
        try:
            seen = _signature(self._path)
        except OSError as e:
            if self._seen is not None:
                logger.warning(
                    "public host groups: customer config not readable, keeping the last good groups error=%s",
                    type(e).__name__,
                )
            self._seen = None
            return
        if seen == self._seen:
            return
        self._seen = seen  # a broken edit is logged once, not on every check
        try:
            groups = _groups_in(self._path.read_text())
        except (OSError, yaml.YAMLError) as e:
            logger.warning(
                "public host groups: customer config edit not applied, keeping the last good groups error=%s",
                type(e).__name__,
            )
            return
        except ValueError as e:  # our own messages and the group model's (a ValidationError): admin config, no secret
            logger.warning(
                "public host groups: customer config edit not applied, keeping the last good groups error=%s: %s",
                type(e).__name__,
                str(e)[:_MAX_LOGGED_ERROR],
            )
            return
        if groups != list(self._groups):
            logger.info("public host groups reloaded ids=%s", ",".join(g.id for g in groups))
        self._groups = tuple(groups)
