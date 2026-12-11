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


"""The protocol handler interface of the gateway core, its input, a defaults base and the registry type.

A handler classifies one request of its path class (read, write or push), gives the write's approval binding and
builds the approval card's display-only preview. The core selects the handler by the matched rule path's class and
never names a protocol itself.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol

from codemie.core.text_redaction import redact_text, redact_url
from codemie.core.tool_confirmation_policy import SAFE_HTTP_METHODS
from codemie.service.integration_gateway.approvals import BodyBinding, PartialBodyBinding
from codemie.service.integration_gateway.candidates import PublicHost
from codemie.service.integration_gateway.patterns import match

if TYPE_CHECKING:
    from codemie.service.integration_gateway.approvals import Binding, ProbeType
    from codemie.service.integration_gateway.catalogue import Override
    from codemie.service.integration_gateway.types import Deny, E5Request
    from codemie.service.integration_gateway.validate import SelectedRequest

Classification = Literal["read", "write", "push"]

# Reads in every handler, compared exactly as sent in upper case (a lower-case `get` is not a read: fail closed).
READ_METHODS = SAFE_HTTP_METHODS
PREVIEW_BODY_BYTES = 8 * 1024


def raw_final_escaped(raw_path: str) -> bool:
    """Whether the raw final path segment held a percent-escape (normalization may have decoded it)."""
    return "%" in raw_path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class RawFacts:
    """What the normalized remainder no longer shows: an escape in the raw final segment, and a body not fully read."""

    raw_had_escape: bool = False
    body_complete: bool = True


@dataclass(frozen=True)
class ProtocolRequest:
    """What a handler reads of one request.

    `of` builds it for a selected request. `unselected` builds it for a deny before selection, from the request and
    its located url only: no remainder, no integration and no overrides. `integration` is the selected setting id, or
    the host key of a public host. `operation` is the integration Api's classification after the gateway's hardening
    (`classified`), None for a public host or an unselected request.
    """

    method: str
    remainder: str
    normalized_url: str = ""
    integration: str = ""
    overrides: tuple[Override, ...] = ()
    raw: RawFacts = RawFacts()
    content_type: str | None = None
    body_prefix: bytes = b""
    operation: Classification | None = None

    @classmethod
    def of(cls, request: E5Request, selected: SelectedRequest, overrides: tuple[Override, ...]) -> ProtocolRequest:
        owner = selected.integration
        return cls(
            method=request.method,
            remainder=selected.rest,
            normalized_url=selected.normalized_url,
            integration=owner.name if isinstance(owner, PublicHost) else owner.setting_id,
            overrides=overrides,
            raw=RawFacts(raw_had_escape=raw_final_escaped(request.raw_path), body_complete=request.body_complete),
            content_type=request.content_type,
            body_prefix=request.body_prefix,
            operation=selected.operation,
        )

    @classmethod
    def unselected(cls, request: E5Request, url: str) -> ProtocolRequest:
        return cls(
            method=request.method,
            remainder="",
            normalized_url=url,
            raw=RawFacts(raw_had_escape=raw_final_escaped(request.raw_path), body_complete=request.body_complete),
            content_type=request.content_type,
            body_prefix=request.body_prefix,
        )


class ProtocolHandler(Protocol):
    """One protocol's rules for the requests of its path class.

    Three rules hold for every handler. GET, HEAD and OPTIONS are reads. A lazy binding (a callable) is allowed only
    when everything it binds is in `body_prefix`, so it is complete. `audit_query_values` never names a caller
    credential.
    """

    audit_query_values: frozenset[str]  # query names whose values an allowed audit URL keeps
    text_deny_path: re.Pattern[str] | None  # raw paths whose deny body is one text line

    def classify(self, request: ProtocolRequest) -> Classification: ...

    def is_safe(self, request: ProtocolRequest) -> bool: ...

    def binding(
        self, request: ProtocolRequest, classification: Classification
    ) -> Binding | Callable[[], Binding | Deny | ProbeType]: ...

    def preview(self, request: ProtocolRequest, classification: Classification | None) -> dict[str, Any]: ...


class HandlerDefaults:
    """Base giving a handler's declared attributes their defaults."""

    audit_query_values: ClassVar[frozenset[str]] = frozenset()
    text_deny_path: ClassVar[re.Pattern[str] | None] = None

    def is_safe(self, request: ProtocolRequest) -> bool:
        """A request is safe exactly when the handler classifies it as a read."""
        return self.classify(request) == "read"  # type: ignore[attr-defined]  # supplied by the concrete handler


class ProtocolRegistry:
    """Read-only map of path class -> handler."""

    def __init__(self, handlers: Mapping[str, ProtocolHandler]) -> None:
        self._handlers: Mapping[str, ProtocolHandler] = MappingProxyType(dict(handlers))

    @property
    def handlers(self) -> Mapping[str, ProtocolHandler]:
        """A read-only view."""
        return self._handlers

    def handler_for(self, path_class: str | None) -> ProtocolHandler | None:
        """The handler of `path_class`; None when there is none."""
        return self._handlers.get(path_class) if path_class else None


def request_preview(
    handler: ProtocolHandler, request: ProtocolRequest, classification: Classification | None
) -> dict[str, Any]:
    """The approval card's display-only request, as the handler builds it."""
    return handler.preview(request, classification)


def override_read(request: ProtocolRequest) -> bool:
    """A read override of the integration type's rule matches both the method and the path, on a complete body.

    An override read whose body was not fully inspected is not a read: a body the core did not see never passes on
    its own.
    """
    return request.raw.body_complete and any(
        o.classification == "read" and o.method == request.method and match(o.path_pattern, request.remainder)
        for o in request.overrides
    )


def classified(request: ProtocolRequest) -> Classification | None:
    """The Api's classification of an integration request, a write a read override of the type rule turns into a
    read (`override_read`); None when the request carries none (a public host), so the handler decides itself."""
    operation = request.operation
    if operation == "write" and override_read(request):
        return "read"
    return operation


def write_binding(request: ProtocolRequest, classification: str) -> BodyBinding | PartialBodyBinding:
    """`BodyBinding` only for a complete body; a partial body is never hashed. Carries the request's classification."""
    if not request.raw.body_complete:
        return PartialBodyBinding(request.integration, request.method, request.normalized_url, classification)
    return BodyBinding(
        request.integration,
        request.method,
        request.normalized_url,
        hashlib.sha256(request.body_prefix).hexdigest(),
        classification,
    )


def _decode_preview(body: bytes) -> str | None:
    """Strict UTF-8 decode of the whole body; any invalid or incomplete sequence gives None.

    NUL becomes U+FFFD, since PostgreSQL JSONB rejects it.
    """
    try:
        text = body.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None
    return text.replace("\x00", "\ufffd")


PreviewBody = Literal["text", "binary", "size"]


def generic_preview(request: ProtocolRequest, *, body: PreviewBody = "text") -> dict[str, Any]:
    """The protocol-neutral card `request`; display only, never binds anything.

    Keys: method, url, headers?, body?, body_bytes?, body_binary?, body_truncated?. The url is the `redact_url` form
    (userinfo stripped, query values masked); the binding scope keeps its own form. The content type is always shown.
    A partial body is only flagged `body_truncated` (and `body_binary` for `"binary"`): its size is unknown. A
    complete non-empty body gives `body_bytes`. `"binary"` adds `body_binary` and `"size"` stops at the size. `"text"`
    decodes the whole body strictly (invalid UTF-8 is `body_binary`), runs `redact_text` on it and only then cuts it
    to `PREVIEW_BODY_BYTES` on a character boundary, so a token across the cap is masked whole.
    """
    preview: dict[str, Any] = {"method": request.method, "url": redact_url(request.normalized_url)}
    if request.content_type:
        preview["headers"] = {"content-type": request.content_type}
    if not request.raw.body_complete:
        preview["body_truncated"] = True
        if body == "binary":
            preview["body_binary"] = True
        return preview
    if not request.body_prefix:
        return preview
    preview["body_bytes"] = len(request.body_prefix)
    if body == "binary":
        preview["body_binary"] = True
    if body != "text":
        return preview
    text = _decode_preview(request.body_prefix)
    if text is None:
        preview["body_binary"] = True
        return preview
    encoded = redact_text(text).encode()
    preview["body"] = encoded[:PREVIEW_BODY_BYTES].decode("utf-8", "ignore")
    if len(encoded) > PREVIEW_BODY_BYTES:
        preview["body_truncated"] = True
    return preview
