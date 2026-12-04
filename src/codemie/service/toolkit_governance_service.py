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

"""Toolkit governance service.

Owns validation, full-replacement persistence, audit, and the one
contractual read call (`resolve_toolkit_policy`) that save/run-time
enforcement code calls. `enforce_toolkit_policy` / `enforce_toolkit_policy_for_tools`
are this module's save-time enforcement entry points, wired into every
assistant/skill/workflow save path that accepts toolkit or tool selections.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from functools import cache, partial
from typing import NamedTuple
from uuid import uuid4

from langchain_core.tools import BaseTool
from sqlmodel import Session, select

from codemie.configs.customer_config import customer_config
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.assistant import ToolKitDetails
from codemie_tools.base.models import ToolKit, ToolSet
from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicy,
    ToolkitGovernancePolicyRecord,
)
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.tools.tool_metadata_service import get_enum_value
from codemie.service.tools.tools_info_service import ToolsInfoService


def _load_record() -> ToolkitGovernancePolicyRecord | None:
    with Session(ToolkitGovernancePolicyRecord.get_engine()) as session:
        return session.exec(select(ToolkitGovernancePolicyRecord)).first()


def resolve_toolkit_policy(user: User | None = None) -> ToolkitGovernancePolicy | None:  # noqa: ARG001 - shared enforcement contract, policy is platform-wide
    """One read call for save/run-time checks: None means governance has no opinion.

    `user` is accepted per the shared enforcement contract (every call site threads its
    caller's user through) but is currently unused: the stored policy is platform-wide,
    not per-user. It is kept as a parameter so callers do not have to change again if
    policy resolution becomes user-scoped.

    Returns None when the flag is off (zero table reads) or when the flag is on but no
    row exists (caller-visible "everything available", same as off). Returns the stored
    policy verbatim otherwise. An explicit empty list is kept distinguishable from the
    no-row case (a non-None policy with approved_toolkits=[]) so GET/audit can tell an
    admin saved an empty policy, but it carries the same "everything available" meaning
    as None: an empty approved list means no restriction, not zero approved toolkits. A
    non-empty stored list is the only case that restricts — a toolkit id absent from it
    is absent from the returned approved_toolkits too, with no implicit
    "unlisted = approved" fallback.
    """
    if not customer_config.is_feature_enabled("toolkitManagement"):
        return None
    record = _load_record()
    if record is None:
        return None
    return ToolkitGovernancePolicy(approved_toolkits=record.approved_toolkits)


_OUT_OF_SCOPE_TOOLKITS = {ToolSet.PLUGIN}


def _is_out_of_scope(toolkit_name: str, external_toolkits: set[str]) -> bool:
    """True for toolkits the governance story's non-goals keep platform-wide and ungoverned.

    Provider toolkits (set by `ProviderToolkitsFactory`) and the Plugin toolkit are never
    subject to policy in either direction: an unapproved policy must not block them at
    enforcement/filter time, and `_validate` must not let an admin list them as "approved"
    either, since there is nothing in scope to approve.

    The exemption covers the toolkit's own tools only. Callers must still run the ownership
    check (`_misfiled_reason`) on an exempt entry: the runtime resolves a tool by name alone,
    so a built-in tool filed under an exempt toolkit would otherwise escape policy.

    `external_toolkits` must come from `_external_toolkit_names`, never from a request
    entry's own `is_external` field: that field is client-settable (see that function's
    docstring), so trusting it here would let a caller exempt any toolkit from policy.
    """
    return toolkit_name in _OUT_OF_SCOPE_TOOLKITS or toolkit_name in external_toolkits


def _external_toolkit_names(user: User | None) -> set[str]:
    """Server-derived set of toolkit names `ProviderToolkitsFactory` marked external.

    Never substitute a request entry's own `is_external` field for this: it is a plain
    client-settable field on `ToolKitDetails`/`ToolKit` (default False), so a caller could
    set it on an ordinary internal toolkit to skip policy entirely. This mirrors how
    `_validate` already derives "external" from the catalog rather than trusting it.
    """
    return {
        toolkit["toolkit"]
        for toolkit in ToolsInfoService.get_tools_info(user=user)
        if toolkit.get("is_external", False)
    }


def _check_entry(toolkit: str, tool: str | None, approved: dict[str, list[str] | None]) -> None:
    """Check if a toolkit (and optional tool within it) is approved by policy.

    `toolkit` is normalized with `get_enum_value` before lookup and before it is formatted
    into either message: for built-in toolkits, the catalog's `toolkit` field is typed
    `str` but pydantic's smart validation leaves a `ToolSet` member in place (it is already
    an instance of `str`), and on Python 3.12 an f-string renders that as `ToolSet.VCS`
    instead of `VCS`.

    An entry's `tools=[]` carries the identical "every tool of this toolkit is approved"
    meaning as `tools=None` (see ToolkitPolicyEntry.tools docstring) - there is no
    deny-all representation for an approved toolkit's tools field. `allowed_tools` being
    falsy (None or []) is therefore treated the same: no restriction.
    """
    toolkit = get_enum_value(toolkit)
    if toolkit not in approved:
        raise ValidationException(f"Toolkit '{toolkit}' is not approved by platform policy.")
    allowed_tools = approved[toolkit]
    if tool is not None and allowed_tools and tool not in allowed_tools:
        raise ValidationException(f"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy.")


def _check_tool_entry(toolkit: str, tool: str, approved: dict[str, list[str] | None]) -> None:
    """Like `_check_entry`, but an unapproved toolkit names `tool` too.

    Used only by the tool-name-only enforcement path (`enforce_toolkit_policy_for_tools`
    and its hedge-only fallback): those callers - a workflow's stored tool list, the tool
    invoke API - have no toolkit of their own to fall back on, unlike `enforce_toolkit_policy`
    callers, which already have the submitted toolkit in the request payload they are
    rejecting. `_check_entry`'s plain "Toolkit '...' is not approved" would leave them
    unable to tell which tool triggered the rejection, so this names it explicitly instead.
    """
    toolkit = get_enum_value(toolkit)
    if toolkit not in approved:
        raise ValidationException(f"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy.")
    _check_entry(toolkit, tool, approved)


def _build_tool_owners(user: User | None) -> dict[str, set[str]]:
    """Map each catalog tool name to the toolkits that really own it.

    Built from the same catalog `_validate` uses plus the hedge-only registry that catalog
    skips. Needed because the runtime resolves a tool's class by tool name alone
    (toolkit_provider.get_tool), ignoring the toolkit the entry is filed under: without
    this, a tool filed under an approved toolkit would run even though its real toolkit
    is not approved.
    """
    owners: dict[str, set[str]] = {}
    for toolkit in ToolsInfoService.get_tools_info(user=user):
        for tool in toolkit.get("tools") or []:
            owners.setdefault(tool["name"], set()).add(toolkit["toolkit"])
    for toolkit in ToolsInfoService.get_hedgeable_tools_info(user=user):
        for tool in toolkit.tools:
            owners.setdefault(tool.name, set()).add(toolkit.toolkit)
    return owners


def _misfiled_reason(toolkit: str, tool: str, owners: dict[str, set[str]]) -> str | None:
    """Return a rejection reason when `tool` is a known catalog tool that `toolkit` does not own.

    A tool absent from the catalog entirely (MCP, plugin, datasource-built tools) is not
    misfiled: the runtime registry lookup cannot swap it for another toolkit's class, so
    it stays checked against the toolkit it is filed under.
    """
    real_toolkits = owners.get(tool)
    if real_toolkits and toolkit not in real_toolkits:
        return f"Tool '{tool}' does not belong to toolkit '{toolkit}' and is not approved by platform policy."
    return None


def _enforce_toolkit_item(
    item: ToolKitDetails,
    approved: dict[str, list[str] | None],
    external_toolkits: set[str],
    get_owners: Callable[[], dict[str, set[str]]],
) -> None:
    """Check one toolkit entry; `get_owners` is only called once a tool needs the ownership check."""
    exempt = _is_out_of_scope(item.toolkit, external_toolkits)
    if not item.tools:
        if not exempt:
            _check_entry(item.toolkit, None, approved)
        return
    for tool in item.tools:
        if not exempt:
            _check_entry(item.toolkit, tool.name, approved)
        if reason := _misfiled_reason(item.toolkit, tool.name, get_owners()):
            raise ValidationException(reason)


def enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None:
    """Validate toolkits against the active toolkit governance policy.

    Raises ValidationException if any toolkit or tool is not approved, or if a tool is
    filed under a toolkit that does not own it. Returns immediately if no policy is
    active (flag off or no row), so zero behavior change in that case.
    """
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return
    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    external_toolkits = _external_toolkit_names(user)
    get_owners = cache(partial(_build_tool_owners, user))
    for item in toolkits:
        _enforce_toolkit_item(item, approved, external_toolkits, get_owners)


def _resolve_hedge_only_toolkit_for_tool(tool_name: str, user: User | None) -> str | None:
    """Resolve the owning toolkit for a hedge-only tool.

    ToolsService.find_toolkit_for_tool's catalog (ToolsInfoService.get_tools_info(), which
    is backed by toolkit_provider.get_available_toolkits_info()) unconditionally skips every
    toolkit with is_hedging_only=True, so a real hedge-only tool always raises plain
    ValueError there rather than resolving or raising AmbiguousToolNameError. This mirrors
    that lookup against the hedge-only-inclusive registry (get_hedgeable_tools_info) so a
    tool being hedge-only does not silently exempt it from governance.
    """
    for toolkit in ToolsInfoService.get_hedgeable_tools_info(user=user):
        if any(tool.name == tool_name for tool in toolkit.tools):
            return toolkit.toolkit
    return None


def enforce_toolkit_policy_for_tools(tool_names: list[str], user: User) -> None:
    """Validate tool names against the active toolkit governance policy.

    Resolves each tool name to its parent toolkit via ToolsService, then validates
    as enforce_toolkit_policy does. Raises ValidationException if any tool is not
    approved. When ToolsService cannot resolve a tool name (ValueError) because it
    belongs to a hedge-only toolkit that the general catalog excludes, falls back to the
    hedge-only-inclusive registry before skipping - so a tool being hedge-only does not
    exempt it from governance. A tool_name absent from both catalogs is genuinely
    unresolvable and is skipped, unchanged from before. An ambiguous tool name — one that
    matches more than one available toolkit — is rejected with ValidationException rather
    than silently resolved to whichever toolkit the underlying lookup happened to return
    last: governance must fail closed when it cannot confidently identify which toolkit
    owns the tool.
    Returns immediately if no policy is active, so zero behavior change in that case.
    """
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return
    from codemie.service.tools.tool_service import AmbiguousToolNameError, ToolsService

    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    external_toolkits = _external_toolkit_names(user)
    for tool_name in tool_names:
        try:
            toolkit_info = ToolsService.find_toolkit_for_tool(user, tool_name, strict=True)
        except AmbiguousToolNameError as exc:
            raise ValidationException(str(exc)) from exc
        except ValueError:
            hedge_toolkit = _resolve_hedge_only_toolkit_for_tool(tool_name, user)
            if hedge_toolkit is None:
                continue
            _check_tool_entry(hedge_toolkit, tool_name, approved)
            continue
        if _is_out_of_scope(toolkit_info["toolkit"], external_toolkits):
            continue
        _check_tool_entry(toolkit_info["toolkit"], tool_name, approved)


def is_tool_approved_by_policy(tool_name: str, user: User | None) -> bool:
    """Filter-shaped single-tool check for Route 4 (request hedging): never raises.

    Mirrors enforce_toolkit_policy_for_tools's authorization logic exactly (same policy
    resolution, same hedge-only fallback) but returns False for a blocked tool instead of
    raising ValidationException, so a governance rejection degrades to "no hedge tool
    available" (HedgingToolService.get_tool_definition returning None) rather than
    surfacing an exception that depends on an unrelated broad `except Exception` to be
    caught gracefully by callers.
    """
    try:
        enforce_toolkit_policy_for_tools([tool_name], user)
    except ValidationException:
        return False
    return True


class FilteredToolkits(NamedTuple):
    approved: list[ToolKit]
    blocked: list[dict]


def _blocked_entry(toolkit: str, tool: str | None, reason: str) -> dict:
    return {"toolkit": toolkit, "tool": tool, "reason": reason}


def _filter_toolkit_tools(
    item: ToolKit, allowed_tools: list[str] | None, owners: dict[str, set[str]]
) -> tuple[list, list[dict]]:
    """Split `item.tools` into (kept, blocked) against misfiling and the toolkit's allowed-tools list."""
    keep_tools = []
    blocked: list[dict] = []
    for tool in item.tools:
        reason = _misfiled_reason(item.toolkit, tool.name, owners)
        if reason is None and allowed_tools and tool.name not in allowed_tools:
            reason = f"Tool '{tool.name}' in toolkit '{item.toolkit}' is not approved by platform policy."
        if reason is None:
            keep_tools.append(tool)
        else:
            blocked.append(_blocked_entry(item.toolkit, tool.name, reason))
    return keep_tools, blocked


def _filter_single_toolkit(
    item: ToolKit,
    approved_map: dict[str, list[str] | None],
    owners: dict[str, set[str]] | None,
    external_toolkits: set[str],
    user: User,
) -> tuple[ToolKit | None, list[dict], dict[str, set[str]] | None]:
    """Decide what to keep for one toolkit item; lazily builds/returns `owners` on first need."""
    exempt = _is_out_of_scope(item.toolkit, external_toolkits)
    if not exempt and item.toolkit not in approved_map:
        reason = f"Toolkit '{item.toolkit}' is not approved by platform policy."
        return None, [_blocked_entry(item.toolkit, None, reason)], owners
    if not item.tools:
        return item, [], owners
    if owners is None:
        owners = _build_tool_owners(user)
    keep_tools, blocked = _filter_toolkit_tools(item, None if exempt else approved_map[item.toolkit], owners)
    if len(keep_tools) == len(item.tools):
        return item, blocked, owners
    if keep_tools:
        return item.model_copy(update={"tools": keep_tools}), blocked, owners
    return None, blocked, owners


def filter_toolkits_by_policy(toolkits: Sequence[ToolKit], user: User) -> FilteredToolkits:
    """Drop unapproved toolkits/tools; keep the rest. Never raises.

    Typed against the base `ToolKit`/`Tool` (codemie_tools.base.models) rather than the
    stricter `ToolKitDetails`/`ToolDetails` subclasses: this function only ever reads
    `.toolkit`, `.tools`, each tool's `.name`, and calls `.model_copy`, all of which the
    base classes already provide. `ToolKitDetails` call sites (toolkit_service.py) and
    base-`ToolKit` call sites (assistant.py's /assistants/tools and /assistants/hedgeable_tools
    discovery endpoints) both satisfy this contract; `Sequence` (covariant) rather than
    `list` (invariant) lets a `list[ToolKitDetails]` argument type-check against it too.

    Per-item decisions are delegated to `_filter_single_toolkit`, which also threads the
    lazily-built tool-owners map through so it is computed at most once across all items.
    """
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return FilteredToolkits(approved=list(toolkits), blocked=[])
    approved_map = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    external_toolkits = _external_toolkit_names(user)
    owners: dict[str, set[str]] | None = None
    kept: list[ToolKit] = []
    blocked: list[dict] = []
    for item in toolkits:
        result, item_blocked, owners = _filter_single_toolkit(item, approved_map, owners, external_toolkits, user)
        if result is not None:
            kept.append(result)
        blocked.extend(item_blocked)
    return FilteredToolkits(approved=kept, blocked=blocked)


def blocked_context_tool_entry(toolkit: str, tool: str, user: User | None) -> dict | None:
    """Return a blocked entry when policy rejects a context-generated tool, else None. Never raises.

    Context tools (knowledge-base search, fallback code search/tree) are built from the
    assistant's datasources rather than from its selected toolkits, so `filter_toolkits_by_policy`
    never sees them. Callers pass the canonical toolkit/tool identity the catalog lists them under.
    """
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return None
    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    try:
        _check_tool_entry(toolkit, tool, approved)
    except ValidationException as exc:
        return _blocked_entry(get_enum_value(toolkit), tool, str(exc))
    return None


def filter_built_tools_by_policy(toolkit: str, tools: Sequence[BaseTool], user: User | None) -> tuple[list, list[dict]]:
    """Split factory-built `tools` into (kept, blocked) by exact tool name against the policy.

    The selection-time filter only sees names the assistant stored, while the toolkit factory
    builds every tool and `ToolkitService.filter_tools` also admits any tool whose name merely
    starts with a selected name plus `_` (`google_places` admits `google_places_find_near`).
    That suffix match is not authorization, so each surviving tool is checked again here.
    Never raises. Internal (`_`-prefixed) tools and out-of-scope toolkits are left alone.
    """
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return list(tools), []
    toolkit = get_enum_value(toolkit)
    if _is_out_of_scope(toolkit, _external_toolkit_names(user)):
        return list(tools), []
    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    kept: list = []
    blocked: list[dict] = []
    for tool in tools:
        if tool.name.startswith("_"):
            kept.append(tool)
            continue
        try:
            _check_tool_entry(toolkit, tool.name, approved)
        except ValidationException as exc:
            blocked.append(_blocked_entry(toolkit, tool.name, str(exc)))
        else:
            kept.append(tool)
    return kept, blocked


def _validate(policy: ToolkitGovernancePolicy, actor: User) -> None:
    """Validate every entry against the same toolkit catalog the UI/assistant tool picker uses.

    ToolsInfoService.get_tools_info() is the single source of truth for "toolkits a user can
    actually select" — it merges autodiscovered DiscoverableToolkit subclasses with the
    hardcoded standard toolkits (Git, FileSystem, Research, ...), platform/KB/provider/plugin
    toolkits. The raw codemie_tools.base.toolkit_provider.get_available_toolkits() registry
    covers only the autodiscovered subset and would reject real built-in toolkits like Git.

    Raises before any persistence happens, so an invalid write never partially applies.
    """
    toolkit_counts = Counter(entry.toolkit for entry in policy.approved_toolkits)
    duplicates = {name for name, count in toolkit_counts.items() if count > 1}
    if duplicates:
        raise ExtendedHTTPException(
            code=400,
            message="Duplicate toolkit entry",
            details=f"Toolkit(s) listed more than once in approved_toolkits: {sorted(duplicates)}",
        )

    catalog = ToolsInfoService.get_tools_info(user=actor)
    external_toolkits = {toolkit["toolkit"] for toolkit in catalog if toolkit.get("is_external", False)}
    known: dict[str, set[str]] = {
        toolkit["toolkit"]: {tool["name"] for tool in toolkit["tools"]}
        for toolkit in catalog
        if not _is_out_of_scope(toolkit["toolkit"], external_toolkits)
    }
    for entry in policy.approved_toolkits:
        if entry.toolkit not in known:
            raise ExtendedHTTPException(
                code=400,
                message="Unknown toolkit",
                details=f"'{entry.toolkit}' is not a known built-in toolkit",
            )
        if entry.tools:
            unknown_tools = set(entry.tools) - known[entry.toolkit]
            if unknown_tools:
                raise ExtendedHTTPException(
                    code=400,
                    message="Unknown tool for toolkit",
                    details=f"{entry.toolkit}: unknown tools {sorted(unknown_tools)}",
                )


def _persist(policy: ToolkitGovernancePolicy, actor: User) -> None:
    """Full-replacement write of the single policy row.

    Takes a row lock (SELECT ... FOR UPDATE) when a row already exists, so two concurrent
    writes serialize instead of racing; a unique partial index on the table (see the
    add_toolkit_governance_policy_singleton_unique_index migration) backs the no-row case,
    where two concurrent inserts would otherwise both succeed and create duplicate rows.
    """
    with Session(ToolkitGovernancePolicyRecord.get_engine()) as session:
        statement = select(ToolkitGovernancePolicyRecord).with_for_update()
        record = session.exec(statement).first()
        if record is None:
            record = ToolkitGovernancePolicyRecord(id=str(uuid4()), approved_toolkits=[], updated_by=actor.id)
        record.approved_toolkits = policy.approved_toolkits
        record.updated_by = actor.id
        session.add(record)
        session.commit()


def _audit(policy: ToolkitGovernancePolicy, actor: User) -> None:
    """Record the write in the activity log. An audit failure must not fail the write."""
    event = ActivityEventCreate(
        domain=ActivityDomain.TOOLKIT_GOVERNANCE,
        event_type="policy_updated",
        entity_type=ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY,
        entity_id="toolkit_governance_policy",
        entity_label="Toolkit governance policy",
        actor_id=actor.id,
        attributes={"approved_toolkits": [entry.model_dump() for entry in policy.approved_toolkits]},
        project_name=None,
        actor_email=actor.email,
        actor_display_name=actor.name or None,
    )
    try:
        with Session(ToolkitGovernancePolicyRecord.get_engine()) as session:
            activity_event_repository.insert(event, session)
            session.commit()
    except Exception as error:  # noqa: BLE001 - audit is best-effort, must never fail the write
        logger.error(f"Failed to record toolkit governance audit event: {error}")


def save_policy(policy: ToolkitGovernancePolicy, actor: User) -> ToolkitGovernancePolicy:
    """Validate, full-replace the single stored row, and audit.

    An unknown toolkit or unknown tool (within its own toolkit's list) rejects the whole
    write with 400 and leaves the stored policy unchanged: validation runs entirely before
    any persistence.
    """
    _validate(policy, actor)
    _persist(policy, actor)
    _audit(policy, actor)
    return policy


def get_policy() -> ToolkitGovernancePolicy:
    """Return the stored policy verbatim, regardless of the feature flag.

    Distinct from resolve_toolkit_policy(), which is flag-gated and feeds enforcement;
    this is the GET endpoint's read of what is actually stored.
    """
    record = _load_record()
    if record is None:
        return ToolkitGovernancePolicy(approved_toolkits=[])
    return ToolkitGovernancePolicy(approved_toolkits=record.approved_toolkits)
