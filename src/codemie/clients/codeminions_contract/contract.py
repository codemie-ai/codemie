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

"""Contract loader: reads contract/index.json and validates messages against the schemas of one version.

`load(version)` returns that version's `Contract`; `host()` returns the host block of the index. The kinds a version
accepts are the `$defs` names of its E2 messages schema (message kinds) and its E3 events schema (event kinds).
Schemas are JSON Schema 2020-12 and `$ref` each other (and `common.schema.json`) by file name.
"""

from __future__ import annotations

import json
from functools import cache, cached_property
from pathlib import Path

from typing import TYPE_CHECKING

# jsonschema and referencing are imported on first use, not here: a caller that reads only the index does not pay
# for the schema validator.
if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from referencing import Registry

ROOT = Path(__file__).resolve().parent
COMMON = "common.schema.json"
E2_MESSAGES = "e2-messages.schema.json"
E2_FAILURES = "e2-failures.schema.json"
E3_EVENTS = "e3-events.schema.json"
E4_SETTINGS = "e4-settings.schema.json"

# An E3 $defs entry annotated "x-writer": "gateway" is a kind only the backend writes; the session host never emits
# it (it is refused with event.rejected).
WRITER = "x-writer"
ORIGINS = ("host", "gateway")

# check_envelope's body names: each names the schema (or sub-schema) of one E2 request or answer body.
# Failure bodies are named by their code and live in e2-failures.schema.json#/$defs/<code>.
E2_BODIES = {
    "hello": "e2-hello.schema.json#/$defs/request",
    "hello_answer": "e2-hello.schema.json#/$defs/answer",
    "message": E2_MESSAGES,
    "events_query": "e2-events-query.schema.json",
    "events_answer": "e2-events.schema.json",
    "ack": "e2-ack.schema.json",
    "health": "e2-health.schema.json",
    "message_answer": "e2-messages-answer.schema.json",
}
# Schema files every version must list: the loader dispatches on them.
REQUIRED_FILES = {"e2": (E2_MESSAGES, E2_FAILURES), "e3": (E3_EVENTS,)}


def __getattr__(name: str):
    """`contract.ValidationError` stays re-exported (validate_settings raises it), imported on first access."""
    if name == "ValidationError":
        from jsonschema import ValidationError

        return ValidationError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ContractError(ValueError):
    """The contract is unusable: unknown version, missing index or schema file, or an index without a key it needs."""


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ContractError(f"contract file unreadable: {path}: {e}") from e


@cache
def _index() -> dict:
    """Read once per process: the version a host speaks is baked into the running process, so a host restored
    from a snapshot answers with the version it ran at snapshot time even if the files under it changed."""
    return _read(ROOT / "index.json")


def host() -> dict:
    """The host block of the index: the running host's ACP version and host-wide limits and facts."""
    block = _index().get("host")
    if not isinstance(block, dict):
        raise ContractError("contract index has no host block")
    return block


def tool_call_header() -> dict:
    """The header a git or curl request from an agent Bash call carries: name, value (the ACP toolCallId), the token
    pattern and length bound. Optional and untrusted: it labels a request, it never authorizes one."""
    header = host().get("a_int_headers", {}).get("tool_call")
    if not isinstance(header, dict) or not isinstance(header.get("name"), str):
        raise ContractError("contract index host block has no a_int_headers.tool_call header")
    return header


def turn_input_kinds() -> tuple[str, ...]:
    """The E2 kinds that are turn inputs: each gets one agent.turn_end naming it by input_message_id."""
    kinds = host().get("turn_input_kinds")
    if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) for k in kinds):
        raise ContractError("index.json host.turn_input_kinds must be a non-empty list of strings")
    return tuple(kinds)


def current() -> int:
    """The version this build speaks: the index's `current`."""
    value = _index().get("current")
    if not isinstance(value, int) or isinstance(value, bool):
        raise ContractError("contract index has no current version")
    return value


def window() -> list[int]:
    """The versions the host accepts: `current` and `current - 1`, those of them the index lists, sorted."""
    cur = current()
    listed = {int(v) for v in _index().get("versions", {})}
    return sorted(v for v in (cur - 1, cur) if v in listed)


class Contract:
    def __init__(self, version: int, entry: dict):
        self.version = version
        self._entry = entry
        self.dir = ROOT / "schemas" / f"v{version}"

    @property
    def limits(self) -> dict:
        return self._entry["limits"]

    @property
    def files(self) -> list[str]:
        """Every schema file of this version, `common` first."""
        names = [COMMON]
        for edge in ("e2", "e3", "e4"):
            names.extend(self._entry.get(edge, []))
        return names

    @cached_property
    def schemas(self) -> dict[str, dict]:
        return {name: _read(self.dir / name) for name in self.files}

    @cached_property
    def registry(self) -> Registry:
        from referencing import Registry, Resource
        from referencing.jsonschema import DRAFT202012

        resources = [
            (name, Resource.from_contents(s, default_specification=DRAFT202012)) for name, s in self.schemas.items()
        ]
        return Registry().with_resources(resources)

    def kinds(self, schema_file: str) -> list[str]:
        if schema_file not in self.schemas:
            raise ContractError(f"no schema {schema_file!r} in contract version {self.version}")
        return sorted(self.schemas[schema_file].get("$defs", {}))

    @property
    def gateway_kinds(self) -> list[str]:
        """E3 kinds whose $defs entry is annotated "x-writer": "gateway": only the backend writes them."""
        defs = self.schemas[E3_EVENTS].get("$defs", {})
        return sorted(k for k, d in defs.items() if isinstance(d, dict) and d.get(WRITER) == "gateway")

    @property
    def message_kinds(self) -> list[str]:
        return self.kinds(E2_MESSAGES)

    @property
    def event_kinds(self) -> list[str]:
        return self.kinds(E3_EVENTS)

    @property
    def accepts(self) -> list[str]:
        return sorted(set(self.message_kinds) | set(self.event_kinds))

    def validator(self, ref: str) -> Draft202012Validator:
        """Validator for a schema file, or for a sub-schema: "common.schema.json#/$defs/url"."""
        name = ref.partition("#")[0]
        if name not in self.schemas:
            raise ContractError(f"no schema {name!r} in contract version {self.version}")
        schema = self.schemas[name] if "#" not in ref else {"$ref": ref}
        from jsonschema import Draft202012Validator

        return Draft202012Validator(schema, registry=self.registry)

    def validate_settings(self, settings: dict) -> None:
        """Validate an E4 settings object; raises jsonschema.ValidationError (the first violation) if it is invalid."""
        self.validator(E4_SETTINGS).validate(settings)

    def check_envelope(self, body_name: str, body: dict) -> None:
        """Validate an E2 body against its envelope schema; raises jsonschema.ValidationError if it is invalid.

        body_name is a key of E2_BODIES or a failure code of e2-failures; anything else is a ContractError. The
        envelope does not look into a message payload: that is check_payload, after the 202.
        """
        if body_name in E2_BODIES:
            ref = E2_BODIES[body_name]
        elif body_name in self.kinds(E2_FAILURES):
            ref = f"{E2_FAILURES}#/$defs/{body_name}"
        else:
            raise ContractError(f"no E2 body {body_name!r} in contract version {self.version}")
        self.validator(ref).validate(body)

    def check_payload(self, kind: str, payload: object) -> None:
        """Validate a message payload against e2-messages $defs/<kind>; an unknown kind passes (reader tolerance)."""
        self._check_kind(E2_MESSAGES, kind, payload)

    def check_event_payload(self, kind: str, payload: object) -> None:
        """Validate an event payload against e3-events $defs/<kind>; an unknown kind passes (reader tolerance)."""
        self._check_kind(E3_EVENTS, kind, payload)

    def validate_event(self, event: dict, origin: str, session: str | None = None) -> None:
        """Validate an E3 event: the envelope, then who wrote it, then its payload by kind.

        origin is "host" for an event read from the session host, or "gateway" for one the backend wrote. With "host",
        session is the channel's session id and is required; the event is refused when its session differs, its source
        is not "agent", or its kind is a gateway kind. A refusal raises jsonschema.ValidationError; a missing session
        for "host" or an unknown origin is a ContractError (the caller's mistake, not the event's).
        """
        if origin not in ORIGINS:
            raise ContractError(f"unknown event origin {origin!r}: expected one of {ORIGINS}")
        if origin == "host" and session is None:
            raise ContractError("origin='host' needs the channel's session id")
        self.validator(E3_EVENTS).validate(event)
        if origin == "host":
            from jsonschema import ValidationError

            if event["session"] != session:
                raise ValidationError(f"event session {event['session']!r} is not the channel's session {session!r}")
            if event["source"] != "agent":
                raise ValidationError(f"source {event['source']!r} is written by the backend, not the host")
            if event["kind"] in self.gateway_kinds:
                raise ValidationError(f"kind {event['kind']!r} is a gateway kind, written by the backend")
        self.check_event_payload(event["kind"], event["payload"])

    def _check_kind(self, schema_file: str, kind: str, payload: object) -> None:
        if kind in self.kinds(schema_file):
            self.validator(f"{schema_file}#/$defs/{kind}").validate(payload)

    def clamp_query(self, query: dict) -> dict:
        """A copy of an events query with wait and max clamped to this version's limits; absent keys stay absent."""
        clamped = dict(query)
        for key, limit in (("wait", "wait_max_s"), ("max", "max_events")):
            if key in clamped:
                clamped[key] = min(clamped[key], self.limits[limit])
        return clamped


def load(version: int) -> Contract:
    """The contract of one version listed in the index; ValueError (ContractError) for any other."""
    versions = _index().get("versions")
    if not isinstance(versions, dict):
        raise ContractError("contract index has no versions")
    entry = versions.get(str(version))
    if entry is None:
        raise ContractError(f"contract version {version} is not served")
    if not isinstance(entry, dict) or not isinstance(entry.get("limits"), dict):
        raise ContractError(f"contract version {version} has no limits")
    for edge, names in REQUIRED_FILES.items():
        for name in names:
            if name not in (entry.get(edge) or []):
                raise ContractError(f"contract version {version} does not list {name} under {edge}")
    return Contract(version, entry)


def clamp_query(query: dict, version: int) -> dict:
    """Clamp an events query (wait, max) to versions.<version>.limits; values above the limits are not refused."""
    return load(version).clamp_query(query)


def validate_event(event: dict, origin: str, session: str | None = None, version: int = 1) -> None:
    """Validate an E3 event against contract version `version`; see Contract.validate_event."""
    load(version).validate_event(event, origin, session)
