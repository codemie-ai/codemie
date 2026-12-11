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


"""The git smart-HTTP protocol handler: pack reads, pushes bound to their exact ref set, the rest as HTTP writes.

A method in `READ_METHODS` is a read. Otherwise the shared smart-HTTP rule (`classify.git_verdict`) decides: a POST
whose raw final segment has no percent-escape and whose final segment is exactly `git-upload-pack` is a read, and
exactly `git-receive-pack` a push. Anything else is a write unless an override read on a complete body marks it read.
git-upload-pack stays a read with a partial body: its pkt-line body is never parsed as parameters upstream, and refusing
it would break clone and fetch of large repositories.

Push binding: the pkt-line command list of a `git-receive-pack` body prefix -> `{ref: new sha}`, read lazily, since
everything it binds is in the prefix. Pure (no I/O). A push whose command list cannot be read in full from the prefix
is never approved.
Signed pushes (`git push --signed`) are not supported: their commands sit inside a `push-cert` block, which is read as
a malformed command list, so they are unbindable (`write_denied`, spec E5) and are never approved. Push unsigned.
Push options (`git push -o ...`, AR-2) are refused the same way: they follow the command list's flush, outside the
binding, and can ask the forge for more than the card shows (open a merge request, set CI variables), so a first
command announcing the `push-options` capability is unbindable. A delete (new sha all zeros) is bound as a delete.
"""

from __future__ import annotations

import re
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from codemie.service.integration_gateway.approvals import (
    PROBE,
    BodyBinding,
    GitPushBinding,
    PartialBodyBinding,
    ProbeType,
)
from codemie.service.integration_gateway.classify import git_verdict
from codemie.service.integration_gateway.protocol import (
    READ_METHODS,
    Classification,
    HandlerDefaults,
    ProtocolRequest,
    classified,
    generic_preview,
    override_read,
    write_binding,
)
from codemie.service.integration_gateway.types import Deny, DenyReason

MAX_PUSH_REFS = 80
_RECEIVE_PACK = "/git-receive-pack"
_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_HEX4 = re.compile(rb"[0-9a-fA-F]{4}")
_PKT_HEADER_LEN = 4  # a pkt-line starts with its length as 4 hex digits, header included
_COMMAND_PARTS = 3  # "<old sha> <new sha> <ref>"
_FIRST_PRINTABLE = 0x20
_DEL = 0x7F
_GIT_FORBIDDEN = frozenset("~^:?*[\\ ")
# Bidi controls and zero-width characters: invisible, so they would let a ref name look like another one.
_INVISIBLE = frozenset(
    ["\u061c", "\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\ufeff"]
    + [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
)
_ZERO_SHA = re.compile(r"0{40}|0{64}")
_PUSH_OPTIONS = b"push-options"
_UNBINDABLE = Deny(DenyReason.WRITE_DENIED, "the push cannot be bound to an approval")

_GIT_ENDPOINT = re.compile(r"/(?:info/refs|git-upload-pack|git-receive-pack)/?\Z")


class GitSmartHttpHandler(HandlerDefaults):
    """Git smart HTTP: the `service` query value is kept in an allowed audit URL; endpoint denies are one text line."""

    audit_query_values = frozenset({"service"})
    text_deny_path = _GIT_ENDPOINT

    def classify(self, request: ProtocolRequest) -> Classification:
        operation = classified(request)
        if operation is not None:
            return operation
        if request.method in READ_METHODS:
            # A partial body on these is refused earlier, in validate().
            return "read"
        verdict = git_verdict(request.method, request.remainder, request.raw.raw_had_escape)
        if verdict is not None:
            return verdict
        return "read" if override_read(request) else "write"

    def binding(
        self, request: ProtocolRequest, classification: Classification
    ) -> BodyBinding | PartialBodyBinding | partial[GitPushBinding | Deny | ProbeType]:
        if classification == "push":
            return partial(self.bind_push, request)
        return write_binding(request, classification)

    def bind_push(self, request: ProtocolRequest) -> GitPushBinding | Deny | ProbeType:
        """Bind a push to its exact `{ref: new sha}` set; `PROBE` for a body of exactly a flush (nothing is written)."""
        body_prefix = request.body_prefix
        if request.raw.body_complete and body_prefix == b"0000":
            return PROBE
        refs = _read_commands(body_prefix)
        if refs is None:
            return _UNBINDABLE
        repo = urlsplit(request.normalized_url).path.removesuffix(_RECEIVE_PACK).lstrip("/")
        updates = {ref: new for ref, new in refs.items() if not _ZERO_SHA.fullmatch(new)}
        deletes = tuple(ref for ref in refs if ref not in updates)
        return GitPushBinding(request.integration, repo, updates, deletes)

    def preview(self, request: ProtocolRequest, classification: Classification | None) -> dict[str, Any]:
        return generic_preview(request, body="binary" if classification == "push" else "text")


GIT_SMART_HTTP = GitSmartHttpHandler()


_SKIP = object()  # `_parse_packet` result: skip this packet (never `None`, which means unbindable)


def _read_commands(data: bytes) -> dict[str, str] | None:
    refs: dict[str, str] = {}
    pos = 0
    first = True
    while True:
        header = data[pos : pos + _PKT_HEADER_LEN]
        if len(header) < _PKT_HEADER_LEN or not _HEX4.fullmatch(header):
            return None
        length = int(header, 16)
        if length == 0:  # flush: the command list ended inside the prefix
            return refs or None
        if length < _PKT_HEADER_LEN or pos + length > len(data):
            return None
        payload = data[pos + _PKT_HEADER_LEN : pos + length]
        pos += length
        parsed = _parse_packet(payload, first, refs)
        if parsed is _SKIP:
            continue
        first = False
        if parsed is None:
            return None
        ref, new = parsed
        refs[ref] = new


def _parse_packet(payload: bytes, first: bool, refs: dict[str, str]) -> tuple[str, str] | None | object:
    """One command packet: `_SKIP` for a leading shallow line, `None` for an unbindable shape, else `(ref, new sha)`."""
    if first and payload.startswith(b"shallow "):
        return _SKIP
    if first and _PUSH_OPTIONS in payload.partition(b"\0")[2].split():
        return None  # options follow the command list and are not bound
    if payload.startswith(b"shallow "):  # only leading shallow lines are part of the protocol
        return None
    parsed = _parse_command(payload)
    if parsed is None or parsed[0] in refs or len(refs) >= MAX_PUSH_REFS:
        return None
    return parsed


def _parse_command(payload: bytes) -> tuple[str, str] | None:
    line = payload.split(b"\0", 1)[0].removesuffix(b"\n")
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts = text.split(" ", 2)
    if len(parts) != _COMMAND_PARTS:
        return None
    old, new, ref = parts
    if not _SHA.fullmatch(old) or not _SHA.fullmatch(new) or not _valid_ref(ref):
        return None
    return ref, new.lower()


def _valid_ref(ref: str) -> bool:
    if not ref or ref.endswith(("/", ".lock", ".")) or ".." in ref or "@{" in ref or "//" in ref or ref.startswith("/"):
        return False
    if any(c in _GIT_FORBIDDEN or c in _INVISIBLE or ord(c) < _FIRST_PRINTABLE or ord(c) == _DEL for c in ref):
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))
