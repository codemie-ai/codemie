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

from __future__ import annotations

import copy
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.assistant import MCPServerDetails

_LEGACY_MASK_LENGTH = 10
_CREDENTIAL_SECTIONS = ("settings", "mcp_connect_auth_token")
_CREDENTIAL_KEY = re.compile(
    r"(?:secret|password|passwd|pwd|passphrase|token|api_?key|private_?key|access_?key|authorization)$"
)
_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_DESTINATION_FIELDS = frozenset(
    {"name", "description", "enabled", "tools", "tools_tokens_size_limit", "allow_user_context"}
)
_CONFIG_NON_DESTINATION_FIELDS = _NON_DESTINATION_FIELDS | {
    "headers",
    "env",
    "auth_token",
    "auth_config",
    "single_usage",
    "type",
}


@dataclass(frozen=True)
class SecretSlot:
    path: tuple[str | int, ...]
    get: Callable[[], Any]
    set: Callable[[Any], None]


def is_masked(value: Any) -> bool:
    from codemie.core.constants import SENSITIVE_VALUE_MASK

    return isinstance(value, str) and value in (SENSITIVE_VALUE_MASK, "*" * _LEGACY_MASK_LENGTH)


def _has_value(value: Any) -> bool:
    return value is not None and value != ""


def _slot(container: dict | list, key: str | int, path: tuple[str | int, ...]) -> SecretSlot:
    def _set(value: Any) -> None:
        container[key] = value

    return SecretSlot(path=path, get=lambda: container[key], set=_set)


def _value_slots(mapping: Any, path: tuple[str | int, ...]) -> Iterator[SecretSlot]:
    if not isinstance(mapping, dict):
        return
    for key, value in mapping.items():
        if _has_value(value):
            yield _slot(mapping, key, (*path, key))


def _is_credential_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    return bool(_CREDENTIAL_KEY.search(_CAMEL_CASE_BOUNDARY.sub("_", key).lower().replace("-", "_")))


def _is_credential_entry(key: Any, value: Any) -> bool:
    return _is_credential_key(key) and isinstance(value, str) and bool(value)


def _credential_key_slots(node: Any, path: tuple[str | int, ...]) -> Iterator[SecretSlot]:
    if isinstance(node, dict):
        for key, value in node.items():
            if _is_credential_entry(key, value):
                yield _slot(node, key, (*path, key))
            else:
                yield from _credential_key_slots(value, (*path, key))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _credential_key_slots(item, (*path, index))


def _credential_value_slots(section: Any, section_name: str) -> Iterator[SecretSlot]:
    if not isinstance(section, dict):
        return
    entries = section.get("credential_values")
    if not isinstance(entries, list):
        return
    for index, entry in enumerate(entries):
        if isinstance(entry, dict) and _has_value(entry.get("value")):
            yield _slot(entry, "value", (section_name, "credential_values", index, "value"))


def iter_secret_slots(server: dict) -> Iterator[SecretSlot]:
    config = server.get("config")
    if isinstance(config, dict):
        yield from _value_slots(config.get("headers"), ("config", "headers"))
        yield from _value_slots(config.get("env"), ("config", "env"))
        if _has_value(config.get("auth_token")):
            yield _slot(config, "auth_token", ("config", "auth_token"))
        yield from _credential_key_slots(config.get("auth_config"), ("config", "auth_config"))
    for section_name in _CREDENTIAL_SECTIONS:
        yield from _credential_value_slots(server.get(section_name), section_name)


def mask_mcp_server_payloads(servers: list[dict] | None) -> list[dict] | None:
    from codemie.core.constants import SENSITIVE_VALUE_MASK

    if not servers:
        return servers

    masked_servers = copy.deepcopy(servers)
    for server in masked_servers:
        for slot in iter_secret_slots(server):
            slot.set(SENSITIVE_VALUE_MASK)
    return masked_servers


_STDIO_URL_PLACEHOLDER = "https://placeholder.invalid"


def _rebuild_server(server: MCPServerDetails, masked_payload: dict) -> MCPServerDetails:
    from codemie.rest_api.models.assistant import MCPServerDetails

    config_payload = masked_payload.get("config")
    unchecked = {**masked_payload, "command": None}
    if isinstance(config_payload, dict):
        stdio = bool(str(config_payload.get("command") or "").strip()) and not config_payload.get("url")
        unchecked["config"] = {
            **config_payload,
            "command": None,
            "url": _STDIO_URL_PLACEHOLDER if stdio else config_payload.get("url"),
        }

    rebuilt = MCPServerDetails.model_validate(unchecked)
    config = rebuilt.config
    if config is not None and server.config is not None:
        config = config.model_copy(update={"command": server.config.command, "url": server.config.url})
    return rebuilt.model_copy(update={"command": server.command, "config": config})


def mask_mcp_servers(servers: list[MCPServerDetails] | None) -> list[MCPServerDetails] | None:
    if not servers:
        return servers

    payloads = [server.model_dump() for server in servers]
    masked_payloads = mask_mcp_server_payloads(payloads)
    return [_rebuild_server(server, payload) for server, payload in zip(servers, masked_payloads, strict=True)]


def _payload(server: Any) -> dict:
    if isinstance(server, dict):
        return copy.deepcopy(server)
    return server.model_dump()


def _section_id(section: Any) -> Any:
    if isinstance(section, dict) and section.get("id"):
        return section["id"]
    return None


def _checked_slots(payload: dict) -> list[SecretSlot]:
    referenced = {name for name in _CREDENTIAL_SECTIONS if _section_id(payload.get(name)) is not None}
    return [slot for slot in iter_secret_slots(payload) if slot.path[0] not in referenced and is_masked(slot.get())]


def _field_name(payload: dict, path: tuple[str | int, ...]) -> str:
    if path[0] == "config":
        return ".".join(str(part) for part in path[1:])
    section, _, index, _ = path
    key = payload[section]["credential_values"][index].get("key")
    return f"{section}.credential_values.{key}"


def _without_credentials(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _without_credentials(value) for key, value in node.items() if not _is_credential_entry(key, value)}
    if isinstance(node, list):
        return [_without_credentials(item) for item in node]
    return node


def _env_values_equal(sent: Any, stored: Any) -> bool:
    return sent == stored


def _env_changed(request: dict, stored: dict) -> bool:
    sent = (request.get("config") or {}).get("env") or {}
    kept = (stored.get("config") or {}).get("env") or {}
    if set(sent) != set(kept):
        return True
    return any(not is_masked(value) and not _env_values_equal(value, kept[key]) for key, value in sent.items())


def _destination(server: dict) -> dict:
    view = {
        key: value
        for key, value in server.items()
        if key not in _NON_DESTINATION_FIELDS and key not in _CREDENTIAL_SECTIONS and key != "config"
    }
    for section in _CREDENTIAL_SECTIONS:
        view[section] = _section_id(server.get(section))
    config = server.get("config")
    if isinstance(config, dict):
        view["config"] = {key: value for key, value in config.items() if key not in _CONFIG_NON_DESTINATION_FIELDS}
        view["config.auth_config"] = _without_credentials(config.get("auth_config"))
    else:
        view["config"] = config
    return view


def _destination_changed(request: dict, stored: dict) -> bool:
    return _destination(request) != _destination(stored) or _env_changed(request, stored)


def _stored_value(request: dict, stored: dict, path: tuple[str | int, ...]) -> Any:
    if path[0] != "config":
        section, _, index, _ = path
        key = request[section]["credential_values"][index].get("key")
        entries = (stored.get(section) or {}).get("credential_values") or []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("key") == key:
                return entry.get("value")
        return None
    node: Any = stored
    for part in path:
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            return None
    return node


def _usable(value: Any) -> bool:
    return _has_value(value) and not is_masked(value)


def _restore_credential_sections(payload: dict, stored: dict) -> bool:
    restored = False
    for section in _CREDENTIAL_SECTIONS:
        request_id = _section_id(payload.get(section))
        if request_id is not None and request_id == _section_id(stored.get(section)):
            payload[section] = copy.deepcopy(stored[section])
            restored = True
    return restored


def _restore_masked_slots(payload: dict, stored: dict | None) -> tuple[bool, list[str]]:
    masked_slots = _checked_slots(payload)
    if not masked_slots:
        return False, []

    destination_kept = stored is not None and not _destination_changed(payload, stored)
    restored = False
    unresolved: list[str] = []
    for slot in masked_slots:
        value = _stored_value(payload, stored, slot.path) if destination_kept else None
        if _usable(value):
            slot.set(value)
            restored = True
        else:
            unresolved.append(_field_name(payload, slot.path))
    return restored, unresolved


def _restore_server(server: MCPServerDetails, stored: dict | None) -> tuple[MCPServerDetails | None, list[str]]:
    payload = server.model_dump()
    modified = stored is not None and _restore_credential_sections(payload, stored)

    slots_restored, unresolved = _restore_masked_slots(payload, stored)
    if unresolved:
        return None, unresolved
    if not (modified or slots_restored):
        return server.model_copy(deep=True), []
    return _rebuild_server(server, payload), []


def masked_secrets_error(offenders: list[tuple[str, str]]) -> ExtendedHTTPException:
    from codemie.core.exceptions import ExtendedHTTPException

    grouped: dict[str, list[str]] = {}
    for name, field in offenders:
        grouped.setdefault(name, []).append(field)
    listing = "; ".join(f"{name}: {', '.join(fields)}" for name, fields in grouped.items())
    return ExtendedHTTPException(
        code=400,
        message=f"MCP server secrets are masked and cannot be used. Enter these values again. {listing}",
        details="A masked value is only kept when the server's destination (URL, command, arguments, "
        "integration, auth configuration, clear-text environment values) is unchanged and a stored value exists.",
        help="Enter the real value for each listed field, or restore the server's destination to its stored value.",
    )


def find_masked_fields(servers: list[Any] | None) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for server in servers or []:
        payload = _payload(server)
        name = payload.get("name")
        found.extend((name, _field_name(payload, slot.path)) for slot in _checked_slots(payload))
    return found


def _masked_view(server: dict) -> dict:
    return mask_mcp_server_payloads([server])[0]


def _secrets_differ(request: dict, candidates: list[dict]) -> bool:
    slots = _checked_slots(request)
    values = [[_stored_value(request, candidate, slot.path) for slot in slots] for candidate in candidates]
    return any(value != values[0] for value in values[1:])


def _pick_counterpart(request: dict, candidates: list[dict], used: set[int], fewer_than_stored: bool) -> dict | None:
    remaining = [index for index in range(len(candidates)) if index not in used]
    if not remaining:
        return None

    view = _masked_view(request)
    same_view = [index for index in remaining if _masked_view(candidates[index]) == view]
    same_destination = [index for index in remaining if not _destination_changed(request, candidates[index])]
    tier = same_view or same_destination or remaining
    if not _checked_slots(request):
        return candidates[tier[0]]
    if fewer_than_stored and _secrets_differ(request, [candidates[index] for index in tier]):
        return None

    used.add(tier[0])
    return candidates[tier[0]]


def restore_masked_secrets(
    request_servers: list[MCPServerDetails] | None,
    stored_servers: list[MCPServerDetails] | None,
) -> list[MCPServerDetails]:
    if not request_servers:
        return []

    stored_by_name: dict[str, list[dict]] = defaultdict(list)
    for stored in stored_servers or []:
        payload = _payload(stored)
        stored_by_name[payload.get("name")].append(payload)

    payloads = [server.model_dump() for server in request_servers]
    masked_per_name = Counter(payload.get("name") for payload in payloads if _checked_slots(payload))
    used: dict[str, set[int]] = defaultdict(set)
    restored: list[MCPServerDetails] = []
    offenders: list[tuple[str, str]] = []
    for server, payload in zip(request_servers, payloads, strict=True):
        candidates = stored_by_name.get(server.name, [])
        fewer_than_stored = masked_per_name[server.name] < len(candidates)
        counterpart = _pick_counterpart(payload, candidates, used[server.name], fewer_than_stored)
        result, unresolved = _restore_server(server, counterpart)
        offenders.extend((server.name, field) for field in unresolved)
        if result is not None:
            restored.append(result)

    if offenders:
        raise masked_secrets_error(offenders)
    return restored
