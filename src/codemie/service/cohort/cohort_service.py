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

"""Cohort listing: predefined cohorts derived live from enrichment merged with stored custom cohorts."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from codemie.clients.postgres import get_async_session
from codemie.configs import config, logger
from codemie.core.exceptions import ModelNotSelectableError, NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.repository.user_enrichment_repository import COHORT_ATTRIBUTES, user_enrichment_repository
from codemie.rest_api.models.cohort import (
    KIND_CUSTOM,
    KIND_PREDEFINED,
    Cohort,
    CohortMember,
    CohortModelAssignment,
    CohortStatus,
)
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.repository.user_enrichment_repository import _contains
from codemie.service.cohort.cohort_key import decode_predefined_id, predefined_id, resolve
from codemie.service.cohort.cohort_membership import (
    INTERRUPTED_REASON,
    UserCohortItem,
    effective_status,
    user_cohorts,
)
from codemie.service.catalog_helpers import catalog_entry as _catalog_entry
from codemie.service.llm_service.llm_service import llm_service

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMRouter

MIXED = "Mixed"
COHORT_NOT_FOUND = "Cohort not found"
NAME_TAKEN = "A cohort with this name already exists"


@dataclass
class CohortListItem:
    id: str
    name: str
    type: str  # "custom" or "predefined"
    attributes: dict[str, str | None]  # attribute -> common value, MIXED, or None when nobody has a value
    member_count: int
    models: list[str] | None
    status: str | None = None  # custom only (effective status)
    failure_reason: str | None = None
    mixed_values: dict[str, list[str]] = field(default_factory=dict)  # MIXED attribute -> its distinct values
    default_model: str | None = None


@dataclass
class OrphanedAssignment:
    id: str
    attribute: str
    value: str
    models: list[str]
    default_model: str | None = None


@dataclass
class CohortListResult:
    items: list[CohortListItem]
    total: int
    orphaned: list[OrphanedAssignment] = field(default_factory=list)


def _common(distinct_count: int, non_null: int, total: int, minimum: str | None) -> str | None:
    if distinct_count == 0:
        return None
    if distinct_count == 1 and non_null == total:
        return minimum
    return MIXED


def _others(attribute: str) -> list[str]:
    return [a for a in COHORT_ATTRIBUTES if a != attribute]


def _stats_columns(others: list[str]) -> list:
    columns = []
    for other in others:
        col = getattr(UserEnrichment, other)
        columns += [func.count(distinct(col)), func.count(col), func.min(col)]
    return columns


def _read_attributes(others: list[str], stats: tuple, total: int) -> dict[str, str | None]:
    return {other: _common(stats[3 * i], stats[3 * i + 1], total, stats[3 * i + 2]) for i, other in enumerate(others)}


async def _predefined_groups(session: AsyncSession) -> dict[tuple[str, str], tuple[int, dict[str, str | None]]]:
    """One GROUP BY per attribute: (attribute, value) -> (member count, common-or-Mixed other attributes)."""
    groups: dict[tuple[str, str], tuple[int, dict[str, str | None]]] = {}
    for attribute in COHORT_ATTRIBUTES:
        column = getattr(UserEnrichment, attribute)
        others = _others(attribute)
        query = (
            select(column, func.count(), *_stats_columns(others))
            .where(column.is_not(None), func.trim(column) != "")
            .group_by(column)
        )
        for value, total, *stats in (await session.execute(query)).all():
            attributes = _read_attributes(others, tuple(stats), total)
            attributes[attribute] = value
            groups[(attribute, value)] = (total, attributes)
    return groups


async def _custom_attributes(session: AsyncSession, cohort_id: str | None = None) -> dict[str, dict[str, str | None]]:
    """One GROUP BY over members joined to enrichment: cohort id -> attribute -> common-or-Mixed value.

    cohort_id limits it to that one cohort."""
    query = (
        select(CohortMember.cohort_id, func.count(), *_stats_columns(list(COHORT_ATTRIBUTES)))
        .select_from(CohortMember)
        .outerjoin(UserEnrichment, func.lower(UserEnrichment.email) == CohortMember.email)
        .group_by(CohortMember.cohort_id)
    )
    if cohort_id is not None:
        query = query.where(CohortMember.cohort_id == cohort_id)
    result = {}
    for member_cohort_id, total, *stats in (await session.execute(query)).all():
        result[member_cohort_id] = _read_attributes(list(COHORT_ATTRIBUTES), tuple(stats), total)
    return result


def _matches(item: CohortListItem, filters: dict[str, list[str]]) -> bool:
    """OR within an attribute's values, AND across attributes, on the cohort's common value."""

    def _hit(attribute: str, values: list[str]) -> bool:
        value = item.attributes.get(attribute)
        return value is not None and value != MIXED and value in values

    return all(_hit(attribute, values) for attribute, values in filters.items() if values)


def _present(column):
    return (column.is_not(None), func.trim(column) != "")


def _mixed_attributes(item: CohortListItem) -> list[str]:
    return [a for a, v in item.attributes.items() if v == MIXED]


async def _custom_mixed_values(
    session: AsyncSession, items: list[CohortListItem], found: dict[str, dict[str, set[str]]]
) -> None:
    """One query per attribute: the distinct member values of the custom items that read MIXED."""
    custom_ids = [i.id for i in items if i.type == KIND_CUSTOM and _mixed_attributes(i)]
    for attribute in COHORT_ATTRIBUTES if custom_ids else ():
        column = getattr(UserEnrichment, attribute)
        query = (
            select(CohortMember.cohort_id, column)
            .distinct()
            .join(UserEnrichment, func.lower(UserEnrichment.email) == CohortMember.email)
            .where(CohortMember.cohort_id.in_(custom_ids), *_present(column))
        )
        for cohort_id, value in (await session.execute(query)).all():
            found.setdefault(cohort_id, {}).setdefault(attribute, set()).add(value)


async def _predefined_mixed_values(
    session: AsyncSession, items: list[CohortListItem], found: dict[str, dict[str, set[str]]]
) -> None:
    """One query per (grouping, other) attribute pair for the predefined items that read MIXED."""
    ids_by_grouping: dict[str, dict[str, str]] = {}  # grouping attribute -> value -> item id
    for item in items:
        if item.type == KIND_PREDEFINED and _mixed_attributes(item):
            grouping, value = decode_predefined_id(item.id)
            ids_by_grouping.setdefault(grouping, {})[value] = item.id
    for grouping, ids in ids_by_grouping.items():
        group_column = getattr(UserEnrichment, grouping)
        for attribute in _others(grouping):
            column = getattr(UserEnrichment, attribute)
            query = select(group_column, column).distinct().where(group_column.in_(list(ids)), *_present(column))
            for key, value in (await session.execute(query)).all():
                found.setdefault(ids[key], {}).setdefault(attribute, set()).add(value)


async def _fill_mixed_values(session: AsyncSession, items: list[CohortListItem]) -> None:
    """Sets mixed_values on each item: for every attribute that reads MIXED, the members' distinct values, sorted.

    One query per attribute for the custom items and one per (grouping, other) attribute pair for the predefined."""
    found: dict[str, dict[str, set[str]]] = {}
    await _custom_mixed_values(session, items, found)
    await _predefined_mixed_values(session, items, found)
    for item in items:
        values = found.get(item.id, {})
        item.mixed_values = {a: sorted(values.get(a, ()), key=str.casefold) for a in _mixed_attributes(item)}


def _assigned(assignment: CohortModelAssignment | None) -> dict[str, Any]:
    """An assignment's models and default as CohortListItem fields; both None without an assignment."""
    if assignment is None:
        return {"models": None, "default_model": None}
    return {"models": assignment.models, "default_model": assignment.default_model}


def _predefined_items(groups: dict, assignments: dict) -> list[CohortListItem]:
    return [
        CohortListItem(
            predefined_id(attribute, value),
            value,
            KIND_PREDEFINED,
            attributes,
            count,
            **_assigned(assignments.get((KIND_PREDEFINED, attribute, value))),
        )
        for (attribute, value), (count, attributes) in groups.items()
    ]


async def _custom_items(session: AsyncSession, assignments: dict) -> list[CohortListItem]:
    """Custom cohorts as list items; a Creating cohort past the timeout is expired and listed as Failed."""
    timeout_minutes = config.COHORT_CREATION_TIMEOUT_MINUTES
    member_attributes = await _custom_attributes(session)
    items: list[CohortListItem] = []
    timed_out: list[tuple[str, str]] = []
    for cohort in await cohort_repository.list(session):
        status, reason = effective_status(cohort, timeout_minutes=timeout_minutes)
        if status != cohort.status:
            timed_out.append((cohort.id, reason or INTERRUPTED_REASON))
        attributes = member_attributes.get(cohort.id) or dict.fromkeys(COHORT_ATTRIBUTES)
        items.append(
            CohortListItem(
                cohort.id,
                cohort.name,
                KIND_CUSTOM,
                attributes,
                cohort.member_count,
                status=status,
                failure_reason=reason,
                **_assigned(assignments.get((KIND_CUSTOM, cohort.id, None))),
            )
        )
    for timed_out_id, timed_out_reason in timed_out:
        await expire_cohort(session, timed_out_id, timed_out_reason)
    return items


async def list_cohorts(  # noqa: PLR0913  # keyword-only query options of one listing call
    session: AsyncSession,
    *,
    types: list[str] | None = None,
    filters: dict[str, list[str]] | None = None,
    q: str | None = None,
    page: int = 0,
    per_page: int = 25,
) -> CohortListResult:
    """Merged predefined and custom cohorts, sorted by (name, id), zero-based paged.

    types: subset of "custom"/"predefined" (None or empty means both). filters: attribute -> values, matched
    against each cohort's common value ("Mixed" never matches). q: case-insensitive part of the name.
    Raises ValueError for an unknown attribute.
    Orphaned predefined assignments (no live value) are returned in 'orphaned', ignoring paging and filters.
    """
    filters = {a: v for a, v in (filters or {}).items() if v}
    unknown = set(filters) - set(COHORT_ATTRIBUTES)
    if unknown:
        raise ValueError(f"Unsupported cohort attribute: {min(unknown)}")
    wanted = set(types or (KIND_CUSTOM, KIND_PREDEFINED))

    assignments = {(a.kind, a.key_a, a.key_b): a for a in await cohort_repository.list_assignments(session)}
    groups = await _predefined_groups(session)

    items: list[CohortListItem] = []
    if KIND_PREDEFINED in wanted:
        items.extend(_predefined_items(groups, assignments))
    if KIND_CUSTOM in wanted:
        items.extend(await _custom_items(session, assignments))

    needle = (q or "").strip().casefold()
    items = [i for i in items if _matches(i, filters) and needle in i.name.casefold()]
    items.sort(key=lambda i: (i.name.casefold(), i.id))
    start = page * per_page
    page_items = items[start : start + per_page]
    await _fill_mixed_values(session, page_items)
    orphaned = sorted(
        (
            OrphanedAssignment(predefined_id(a, v), a, v, row.models, row.default_model)
            for (kind, a, v), row in assignments.items()
            if kind == KIND_PREDEFINED and (a, v) not in groups and v and v.strip() and a in COHORT_ATTRIBUTES
        ),
        key=lambda o: (o.value.casefold(), o.id),
    )
    return CohortListResult(page_items, len(items), orphaned)


# --- creation ---------------------------------------------------------------

MEMBER_BATCH_SIZE = 1000
_LOOKUP_CHUNK = 500
MAX_NAME_LENGTH = 200


class CohortValidationError(ValueError):
    """The creation request is not acceptable (maps to 400)."""


class DuplicateCohortNameError(CohortValidationError):
    """The name is taken by a custom cohort or equals a current predefined value (maps to 409)."""


@dataclass
class CohortSelection:
    """The selection rule: users matching the filters, minus the exceptions, plus the chosen ids."""

    filters: dict[str, list[str]]
    exceptions: list[str]
    chosen_ids: list[str]


@dataclass
class CohortStatusResult:
    id: str
    name: str
    status: str
    failure_reason: str | None
    member_count: int


def _normalise(emails: list[str] | None) -> set[str]:
    return {e.strip().lower() for e in (emails or []) if e and e.strip()}


async def _resolve_emails(session: AsyncSession, selection: CohortSelection) -> list[str]:
    """(users matching the filters - exceptions) + chosen ids, normalised, deduplicated and sorted."""
    filters = {a: v for a, v in (selection.filters or {}).items() if v}
    matched: set[str] = set()
    if filters:
        matched = _normalise(await user_enrichment_repository.emails_by_filters(session, filters))
    return sorted((matched - _normalise(selection.exceptions)) | _normalise(selection.chosen_ids))


async def _predefined_name_taken(session: AsyncSession, name: str) -> bool:
    for attribute in COHORT_ATTRIBUTES:
        column = getattr(UserEnrichment, attribute)
        query = select(column).where(func.lower(func.trim(column)) == name.strip().lower()).limit(1)
        if (await session.execute(query)).first() is not None:
            return True
    return False


async def _validate_name(session: AsyncSession, name: str, *, own_id: str | None = None) -> str:
    """The trimmed name when it is free; own_id is the cohort being renamed, whose name does not count as taken."""
    name = (name or "").strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise CohortValidationError(f"Name must be 1-{MAX_NAME_LENGTH} characters")
    others = [c for c in await cohort_repository.list(session) if c.id != own_id]
    if any(c.name.lower() == name.lower() for c in others) or (await _predefined_name_taken(session, name)):
        raise DuplicateCohortNameError(NAME_TAKEN)
    return name


async def _unknown_emails(session: AsyncSession, emails: list[str]) -> list[str]:
    """Emails (already normalised) of no platform user, in input order."""
    known: set[str] = set()
    for i in range(0, len(emails), _LOOKUP_CHUNK):
        known |= await user_enrichment_repository.existing_emails(session, emails[i : i + _LOOKUP_CHUNK])
    return [e for e in emails if e not in known]


async def _checked_emails(
    session: AsyncSession, selection: CohortSelection, limit: int, *, exceptions_must_exist: bool
) -> list[str]:
    """The selection's emails, after checking its size and that the named users exist. Raises CohortValidationError."""
    chosen = sorted(_normalise(selection.chosen_ids))
    excluded = sorted(_normalise(selection.exceptions))
    filter_values = sum(len(v) for v in (selection.filters or {}).values())
    if len(chosen) + len(excluded) + filter_values > limit:
        raise CohortValidationError(f"The selection rule has too many entries; the maximum is {limit}")
    named = [("users", chosen)]
    if exceptions_must_exist:
        named.append(("exception users", excluded))
    for label, ids in named:
        unknown = await _unknown_emails(session, ids)
        if unknown:
            raise CohortValidationError(f"Unknown {label}: {', '.join(unknown[:5])}")
    try:
        return await _resolve_emails(session, selection)
    except ValueError as e:
        raise CohortValidationError(str(e)) from e


def _check_member_count(count: int, limit: int) -> None:
    if not count:
        raise CohortValidationError("The selection resolves to no users")
    if count > limit:
        raise CohortValidationError(f"The selection has {count} users; the maximum is {limit}")


async def expire_cohort(session: AsyncSession, cohort_id: str, reason: str) -> bool:
    """Persist a Creating -> Failed transition, deleting members only when this call made the transition.

    Marking first (conditional on Creating) means a cohort that just became Ready is never emptied.
    """
    if await cohort_repository.mark_failed(session, cohort_id, reason):
        await cohort_repository.delete_members(session, cohort_id)
        return True
    return False


class _CreationAbort(Exception):
    """Creation stops with a user-facing reason (stored as the failure reason)."""


async def create_cohort(
    session: AsyncSession,
    name: str,
    selection: CohortSelection,
    *,
    max_selection: int | None = None,
) -> Cohort:
    """Validate the request, count the selection and store the cohort as Creating (no members yet).

    Raises CohortValidationError (DuplicateCohortNameError for a taken name).
    """
    limit = max_selection or config.COHORT_MAX_SELECTION
    name = await _validate_name(session, name)
    emails = await _checked_emails(session, selection, limit, exceptions_must_exist=True)
    _check_member_count(len(emails), limit)
    try:
        return await cohort_repository.create(session, name)
    except IntegrityError as e:
        raise DuplicateCohortNameError(NAME_TAKEN) from e


async def populate_cohort(
    session: AsyncSession,
    cohort_id: str,
    selection: CohortSelection,
    *,
    batch_size: int = MEMBER_BATCH_SIZE,
) -> None:
    """Write the members in batches then mark Ready; on any error delete partial members and mark Failed.

    mark_ready/mark_failed are conditional on Creating, so a cohort deleted meanwhile stays deleted.
    """
    try:
        emails = await _resolve_emails(session, selection)
        if len(emails) > config.COHORT_MAX_SELECTION:
            raise _CreationAbort(f"Selection grew past the maximum of {config.COHORT_MAX_SELECTION} users")
        timeout = config.COHORT_CREATION_TIMEOUT_MINUTES
        for i in range(0, len(emails), batch_size):
            row = (
                await session.execute(select(Cohort.status, Cohort.created_at).where(Cohort.id == cohort_id))
            ).first()
            if row is None or row.status != CohortStatus.CREATING.value:
                return  # deleted or already failed: whoever changed it owns the cleanup
            snapshot = Cohort(status=row.status, created_at=row.created_at)  # transient, not tracked by the session
            if effective_status(snapshot, timeout_minutes=timeout)[0] != row.status:
                await expire_cohort(session, cohort_id, INTERRUPTED_REASON)
                return
            await cohort_repository.add_members_batch(session, cohort_id, emails[i : i + batch_size])
        if not await cohort_repository.mark_ready(session, cohort_id, len(emails)):
            # Failed or deleted while we were writing: leave no members behind.
            await cohort_repository.delete_members(session, cohort_id)
    except Exception as e:  # noqa: BLE001  # any failure must leave the cohort Failed, never half-built
        logger.error(f"Cohort {cohort_id} creation failed: {e}", exc_info=True)
        reason = str(e) if isinstance(e, _CreationAbort) else f"Creation failed ({type(e).__name__})"
        try:
            await session.rollback()
            await cohort_repository.delete_members(session, cohort_id)
            await cohort_repository.mark_failed(session, cohort_id, reason[:500])
        except Exception as cleanup_error:  # noqa: BLE001
            logger.error(f"Cohort {cohort_id} cleanup failed: {cleanup_error}", exc_info=True)


async def run_creation(cohort_id: str, selection: CohortSelection) -> None:
    """Background entry point: opens its own session, so the request session is not shared."""
    async with get_async_session() as session:
        await populate_cohort(session, cohort_id, selection)


async def get_cohort_status(
    session: AsyncSession, cohort_id: str, timeout_minutes: int | None = None
) -> CohortStatusResult:
    """Polling read of a custom cohort. A Creating cohort past the timeout reads Failed (interrupted) and
    its partial members are deleted. Raises NotFoundException."""
    cohort = await cohort_repository.get(session, cohort_id)
    if cohort is None:
        raise NotFoundException(COHORT_NOT_FOUND)
    timeout = timeout_minutes or config.COHORT_CREATION_TIMEOUT_MINUTES
    status, reason = effective_status(cohort, timeout_minutes=timeout)
    if status != cohort.status:
        await expire_cohort(session, cohort_id, reason or INTERRUPTED_REASON)
        await session.refresh(cohort)
        status, reason = effective_status(cohort, timeout_minutes=timeout)
    return CohortStatusResult(cohort.id, cohort.name, status, reason, cohort.member_count)


async def get_cohort(session: AsyncSession, cohort_id: str) -> CohortListItem:
    """One custom or predefined cohort in its list shape, for the details page. A Creating custom cohort past
    the timeout reads Failed, as in get_cohort_status. Raises NotFoundException for an unknown or malformed id."""
    resolved = await resolve(session, cohort_id)
    assigned = _assigned(await cohort_repository.get_assignment(session, resolved.kind, resolved.key_a, resolved.key_b))
    if resolved.kind == KIND_PREDEFINED:
        attribute, value = resolved.key_a, resolved.key_b
        others = _others(attribute)
        query = select(func.count(), *_stats_columns(others)).where(getattr(UserEnrichment, attribute) == value)
        total, *stats = (await session.execute(query)).one()
        attributes = _read_attributes(others, tuple(stats), total)
        attributes[attribute] = value
        item = CohortListItem(cohort_id, value, KIND_PREDEFINED, attributes, total, **assigned)
        await _fill_mixed_values(session, [item])
        return item

    result = await get_cohort_status(session, resolved.key_a)
    attributes = (await _custom_attributes(session, resolved.key_a)).get(resolved.key_a) or dict.fromkeys(
        COHORT_ATTRIBUTES
    )
    item = CohortListItem(
        result.id,
        result.name,
        KIND_CUSTOM,
        attributes,
        result.member_count,
        status=result.status,
        failure_reason=result.failure_reason,
        **assigned,
    )
    await _fill_mixed_values(session, [item])
    return item


# --- editing ----------------------------------------------------------------


async def _locked_ready_cohort(session: AsyncSession, cohort_id: str) -> Cohort:
    cohort = await cohort_repository.lock(session, cohort_id)
    if cohort is None:
        raise NotFoundException(COHORT_NOT_FOUND)
    status, _ = effective_status(cohort, timeout_minutes=config.COHORT_CREATION_TIMEOUT_MINUTES)
    if status != CohortStatus.READY.value:
        raise CohortValidationError(f"Cohort is {status}; only a Ready cohort can be edited")
    return cohort


async def _apply_edit(
    session: AsyncSession, cohort_id: str, selection: CohortSelection, name: str | None
) -> CohortStatusResult:
    cohort = await _locked_ready_cohort(session, cohort_id)
    new_name = cohort.name
    if name is not None and name.strip() != cohort.name:
        new_name = await _validate_name(session, name, own_id=cohort_id)

    limit = config.COHORT_MAX_SELECTION
    selected = await _checked_emails(session, selection, limit, exceptions_must_exist=False)
    current = await cohort_repository.member_emails(session, cohort_id)
    members = (current - _normalise(selection.exceptions)) | set(selected)
    # A cohort already over a lowered limit may keep its size or shrink.
    _check_member_count(len(members), limit if len(members) > len(current) else len(current))
    await cohort_repository.save_edit(
        session,
        cohort_id,
        name=new_name,
        added=members - current,
        removed=current - members,
        member_count=len(members),
    )
    return CohortStatusResult(cohort_id, new_name, CohortStatus.READY.value, None, len(members))


async def edit_cohort(
    session: AsyncSession, cohort_id: str, selection: CohortSelection, *, name: str | None = None
) -> CohortStatusResult:
    """Apply a selection on top of a Ready custom cohort's members and rename it when name is given.

    Members become ((current + users matching the filters) - exceptions) + chosen ids. Everything is saved in one
    transaction and the cohort stays Ready, so its limit never lapses. Edits of one cohort run one after another.
    Raises NotFoundException or CohortValidationError (DuplicateCohortNameError for a taken name).
    """
    resolved = await resolve(session, cohort_id)
    if resolved.kind != KIND_CUSTOM:
        raise CohortValidationError("Predefined cohorts cannot be edited")
    try:
        return await _apply_edit(session, resolved.key_a, selection, name)
    except IntegrityError as e:
        await session.rollback()
        raise DuplicateCohortNameError(NAME_TAKEN) from e
    except Exception:
        await session.rollback()
        raise


# --- members ----------------------------------------------------------------


@dataclass
class CohortMemberItem:
    email: str
    first_name: str | None = None
    last_name: str | None = None
    country: str | None = None
    job_title: str | None = None
    primary_skill: str | None = None
    job_title_group: str | None = None


@dataclass
class CohortMembersResult:
    items: list[CohortMemberItem]
    total: int


def _search_condition(text: str | None, email_column):
    if not text:
        return []
    return [
        or_(
            _contains(email_column, text),
            _contains(UserEnrichment.user_id, text),
            _contains(UserEnrichment.first_name, text),
            _contains(UserEnrichment.last_name, text),
        )
    ]


async def list_members(
    session: AsyncSession,
    cohort_id: str,
    *,
    text: str | None = None,
    page: int = 0,
    per_page: int = 25,
) -> CohortMembersResult:
    """Members of a custom or predefined cohort, searchable (email/user_id/name) and zero-based paged, by email.

    Predefined: live from enrichment. Custom: the stored snapshot joined to enrichment (a member without an
    enrichment row is still listed, with empty attributes). A cohort that is not Ready has no members.
    Raises NotFoundException for an unknown id.
    """
    resolved = await resolve(session, cohort_id)
    if resolved.kind == KIND_PREDEFINED:
        column = getattr(UserEnrichment, resolved.key_a)
        source = select(UserEnrichment).where(column == resolved.key_b, *_search_condition(text, UserEnrichment.email))
        total = (await session.execute(select(func.count()).select_from(source.subquery()))).scalar_one()
        rows = (
            (await session.execute(source.order_by(UserEnrichment.email).offset(page * per_page).limit(per_page)))
            .scalars()
            .all()
        )
        return CohortMembersResult([CohortMemberItem(**_member_values(r.email, r)) for r in rows], total)

    status, _ = effective_status(resolved.cohort, timeout_minutes=config.COHORT_CREATION_TIMEOUT_MINUTES)
    if status != CohortStatus.READY.value:
        return CohortMembersResult([], 0)
    joined = (
        select(CohortMember.email, UserEnrichment)
        .select_from(CohortMember)
        .outerjoin(UserEnrichment, func.lower(UserEnrichment.email) == CohortMember.email)
        .where(CohortMember.cohort_id == resolved.key_a, *_search_condition(text, CohortMember.email))
    )
    total = (await session.execute(select(func.count()).select_from(joined.subquery()))).scalar_one()
    page_rows = (
        await session.execute(joined.order_by(CohortMember.email).offset(page * per_page).limit(per_page))
    ).all()
    return CohortMembersResult([CohortMemberItem(**_member_values(email, row)) for email, row in page_rows], total)


def _member_values(email: str, row: UserEnrichment | None) -> dict:
    values = {"email": email}
    if row is not None:
        values.update({a: getattr(row, a) for a in ("first_name", "last_name", *COHORT_ATTRIBUTES)})
    return values


# --- allowed models and user lookup -----------------------------------------


@dataclass
class SavedModels:
    models: list[str]
    default_model: str


def _switchyard_router(name: str) -> LLMRouter | None:
    return next((r for r in llm_service.get_llm_routers() if r.enabled and r.base_name == name), None)


def _stored_name(name: str) -> str | None:
    """The name a cohort stores: a model's deployment name, a router's own name; None for an unknown name."""
    entry = _catalog_entry(name)
    if entry is not None:
        return entry.base_name if entry.is_declared_litellm_router() else entry.deployment_name
    return name if _switchyard_router(name) is not None else None


def _stored_names(models: list[str], saved: Collection[str]) -> list[str]:
    """Stored names for the requested names, de-duplicated in order. Raises CohortValidationError.

    A name in `saved`, the cohort's current list, that has left the catalog is dropped, not rejected.
    """
    if not models:
        raise CohortValidationError("At least one model is required; use DELETE to clear the list")
    stored = {m: _stored_name(m) for m in models}
    unknown = [m for m, name in stored.items() if name is None and m not in saved]
    if unknown:
        raise CohortValidationError(f"Unknown models: {', '.join(unknown)}")
    names = list(dict.fromkeys(name for name in stored.values() if name is not None))
    if not names:
        raise CohortValidationError("None of these models is available any more; select an available model")
    return names


def _web_chat_problem(name: str, saved_default: str | None) -> str | None:
    """Why web chat cannot start on this stored name, by the project default's rules; None when it can.

    An unchanged deprecated default stays.
    """
    from codemie.service.project.project_service import ProjectService

    if name in ProjectService._get_cli_only_model_ids():
        return "is CLI only; choose a model available in web chat"
    try:
        llm_service.assert_model_selectable(name, allow_deprecated=name == saved_default)
    except ModelNotSelectableError as exc:
        return f"cannot be used ({exc.reason}); choose an available model"
    return None


def _default_model(default_model: str | None, names: list[str], saved_default: str | None) -> str:
    """The stored name of the cohort default, checked against the saved list. Raises CohortValidationError."""
    if not default_model:
        raise CohortValidationError("A default model is required; choose one of the selected models")
    stored = _stored_name(default_model)
    if stored is None:
        if default_model == saved_default:
            raise CohortValidationError(
                f"The saved default model '{default_model}' is no longer available; choose a new default model"
            )
        raise CohortValidationError(f"Unknown default model: {default_model}")
    if stored not in names:
        raise CohortValidationError("The default model must be one of the selected models")
    problem = _web_chat_problem(stored, saved_default)
    if problem:
        raise CohortValidationError(f"The default model '{default_model}' {problem}")
    return stored


async def set_models(
    session: AsyncSession, cohort_id: str, models: list[str], default_model: str | None = None
) -> SavedModels:
    """Save the cohort's allowed model list and its default model and return them as stored: a model under its
    catalog deployment name, a router under its own name.

    The default must be one of the saved models and usable in web chat, as a project default. Only a Ready
    custom cohort or a predefined cohort with live members can be saved.
    Raises CohortValidationError (empty, unknown model, unusable default, not Ready) or NotFoundException.
    Nothing is enforced here.
    """
    resolved = await resolve(session, cohort_id)
    if resolved.kind == KIND_CUSTOM:
        status, _ = effective_status(resolved.cohort, timeout_minutes=config.COHORT_CREATION_TIMEOUT_MINUTES)
        if status != CohortStatus.READY.value:
            raise CohortValidationError(f"Cohort is {status}; models can only be set on a Ready cohort")
    else:
        live = await session.execute(
            select(func.count())
            .select_from(UserEnrichment)
            .where(getattr(UserEnrichment, resolved.key_a) == resolved.key_b)
        )
        if not live.scalar_one():
            raise NotFoundException(COHORT_NOT_FOUND)
    current = await cohort_repository.get_assignment(session, resolved.kind, resolved.key_a, resolved.key_b)
    names = _stored_names(models, current.models if current else ())
    default = _default_model(default_model, names, current.default_model if current else None)
    await cohort_repository.upsert_assignment(session, resolved.kind, resolved.key_a, resolved.key_b, names, default)
    if resolved.kind == KIND_CUSTOM and await cohort_repository.get(session, resolved.key_a) is None:
        # Deleted between the lookup and the write: do not leave an assignment for a missing cohort.
        await cohort_repository.delete_assignment(session, resolved.kind, resolved.key_a, resolved.key_b)
        raise NotFoundException(COHORT_NOT_FOUND)
    return SavedModels(names, default)


async def clear_models(session: AsyncSession, cohort_id: str) -> None:
    """Remove the cohort's model assignment (idempotent). Orphaned predefined assignments can be cleared too."""
    resolved = await resolve(session, cohort_id)
    await cohort_repository.delete_assignment(session, resolved.kind, resolved.key_a, resolved.key_b)


async def delete_cohort(session: AsyncSession, cohort_id: str) -> None:
    """Delete a custom cohort (any status) with its members and model assignment in one transaction.

    A creation task still running finds the cohort gone: its writes fail or match nothing, so the cohort
    is not resurrected. Raises NotFoundException for an unknown id, CohortValidationError for a predefined
    cohort (it is derived from enrichment, nothing to delete; use the models route for its assignment).
    """
    resolved = await resolve(session, cohort_id)
    if resolved.kind != KIND_CUSTOM:
        raise CohortValidationError("Predefined cohorts cannot be deleted")
    try:
        # The lock an edit takes first: without it the two could wait for each other.
        await cohort_repository.lock(session, resolved.key_a)
        await session.execute(delete(CohortMember).where(CohortMember.cohort_id == resolved.key_a))
        await session.execute(
            delete(CohortModelAssignment).where(
                CohortModelAssignment.kind == KIND_CUSTOM,
                CohortModelAssignment.key_a == resolved.key_a,
                CohortModelAssignment.key_b.is_(None),
            )
        )
        await session.execute(delete(Cohort).where(Cohort.id == resolved.key_a))
        await session.commit()
    except Exception:
        await session.rollback()
        raise


async def cohorts_for_user(
    session: AsyncSession, email: str, timeout_minutes: int | None = None
) -> list[UserCohortItem]:
    """Every cohort containing the email with its model list and default: Ready custom ones through members,
    predefined ones through the user's live enrichment values. Sorted by (name, id)."""
    email = email.strip().lower()
    timeout = timeout_minutes or config.COHORT_CREATION_TIMEOUT_MINUTES
    rows = await cohort_repository.list_assignments(session)
    assignments = {(a.kind, a.key_a, a.key_b): a.models for a in rows}
    defaults = {(a.kind, a.key_a, a.key_b): a.default_model for a in rows}
    cohorts = (
        (
            await session.execute(
                select(Cohort)
                .join(CohortMember, CohortMember.cohort_id == Cohort.id)
                .where(CohortMember.email == email)
            )
        )
        .scalars()
        .all()
    )
    row = (
        (await session.execute(select(UserEnrichment).where(func.lower(UserEnrichment.email) == email)))
        .scalars()
        .first()
    )
    return user_cohorts(cohorts, row, assignments, timeout, defaults=defaults)
