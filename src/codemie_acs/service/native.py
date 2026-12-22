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

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, override

from sqlalchemy import Select, Text, bindparam, true

from codemie.clients.postgres import get_session
from codemie_acs.repository.list_timeout import statement_timeout_hook
from codemie_acs.repository.relation import (
    OBJECT_PARAM,
    PROJECT_NAME_PARAM,
    RECORD_ID_PARAM,
    TIME_PARAM,
    effective_permissions,
    scoped_permissions,
    subject_binds,
)
from codemie_acs.service import statements
from codemie_acs.service.context import AcsContext
from codemie_acs.service.decision import (
    AcsVerbs,
    Governed,
    HeldPermissions,
    ListAccess,
    ListText,
    ObjectVerdict,
    OwnedTarget,
    OwnedVerdict,
    PageRow,
    Target,
    abilities_of,
)
from codemie_acs.service.errors import NoCheckError
from codemie_acs.service.facade import AcsFacade
from codemie_acs.service.parameters import merge_parameters
from codemie_acs.service.registry import ADMIN_LIST_TYPES, registration_for, shipped_cache
from codemie_acs.service.registry.entries import OwnedClassEntry
from codemie_acs.vocabulary import ObjectType, Verb


NO_MARKETPLACE_LIMIT_TEXT = "(true)"


def _held(row: PageRow) -> frozenset[Verb]:
    return frozenset(Verb[name] for name in row.verbs or ())


class VerbColumnReader:
    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]:
        return [abilities_of(_held(row)) for row in rows]

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]:
        return [
            AcsVerbs(verbs=_held(row), operations=dict(row.operations or {}), fields=dict(row.fields or {}))
            for row in rows
        ]


@shipped_cache
def _detail_statement(model: Governed, id_column: str, target_type: ObjectType, operation: str) -> Select:
    object_id = bindparam(OBJECT_PARAM, type_=Text)
    decision = statements.object_statement(target_type, operation)
    return model.lookup_select(object_id, id_column=id_column).add_columns(decision.verbs, decision.allowed)


def _binds(context: AcsContext) -> dict[str, str]:
    return subject_binds(context.effective_subject.id, context.effective_subject.type)


def _list_params(context: AcsContext, operation: str) -> Mapping[str, Any]:
    sets = [
        _binds(context),
        {TIME_PARAM: datetime.now(UTC)},
    ]
    if operation in ADMIN_LIST_TYPES:
        sets.append({PROJECT_NAME_PARAM: None})
    return merge_parameters(*sets)


class NativeImplementation(AcsFacade):
    @override
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict:
        lookup = _detail_statement(model, target.id_column, target.type, operation)
        binds = {
            **_binds(context),
            OBJECT_PARAM: target.id,
            TIME_PARAM: datetime.now(UTC),
        }
        with get_session() as session:
            row = session.execute(lookup, binds).first()
            if row is None:
                return ObjectVerdict(object=None, found=False, verbs=frozenset())
            verbs = frozenset(Verb[name] for name in row[-2] or ())
            if not row[-1]:
                return ObjectVerdict(object=None, found=True, verbs=verbs)
            return ObjectVerdict(object=model.lookup_row(row[:-2]), found=True, verbs=verbs, allowed=True)

    @override
    def check_context(self, context: AcsContext, operation: str, project_name: str | None) -> bool:
        binds = {
            **_binds(context),
            PROJECT_NAME_PARAM: project_name,
            TIME_PARAM: datetime.now(UTC),
        }
        with get_session() as session:
            return bool(session.execute(statements.context_statement(operation), binds).scalar_one())

    @override
    def held_permissions(self, context: AcsContext, project_name: str | None) -> HeldPermissions:
        subject = _binds(context)
        now = datetime.now(UTC)
        with get_session() as session:
            permissions = session.execute(
                effective_permissions(), {**subject, PROJECT_NAME_PARAM: project_name, TIME_PARAM: now}
            ).scalars()
            held = frozenset(permissions)
            scoped: dict[str, set[str]] = {}
            for code, name in session.execute(scoped_permissions(), {**subject, TIME_PARAM: now}):
                scoped.setdefault(code, set()).add(name)
        return HeldPermissions(permissions=held, scoped={code: frozenset(names) for code, names in scoped.items()})

    @override
    def check_owned(
        self, context: AcsContext, operation: str, target: OwnedTarget, owned: OwnedClassEntry
    ) -> OwnedVerdict:
        binds = {
            **_binds(context),
            RECORD_ID_PARAM: target.id,
            TIME_PARAM: datetime.now(UTC),
        }
        with get_session() as session:
            row = session.execute(statements.own_statement(owned, operation), binds).one()
        return OwnedVerdict(found=row.found, has_path=row.has_path, allowed=row.allowed)

    @override
    def list_access(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListAccess:
        params = _list_params(context, operation)
        if isinstance(target, OwnedClassEntry):
            id_column = model.__table__.c[target.id_column.name]
            filter_ = statements.own_list_statement(target, operation, id_column)
            return ListAccess.filter_only(filter_, params, statement_timeout_hook)
        if operation in ADMIN_LIST_TYPES:
            return ListAccess.filter_only(statements.admin_list_statement(operation), params, statement_timeout_hook)
        registration = registration_for(model)
        if registration is None:
            raise NoCheckError(f"no registration for {model.__name__}")
        id_column = model.__table__.c[registration.id_column.name]
        pieces = statements.list_statement(target, operation, id_column)
        return ListAccess(
            arms=pieces.arms,
            path_term=pieces.named_user,
            marketplace_limit=true(),
            verbs=pieces.verbs,
            operations=statements.row_operations(target, id_column),
            fields=statements.row_fields(target, id_column),
            params=params,
            page_reader=VerbColumnReader(),
            hook=statement_timeout_hook,
        )

    @override
    def list_text(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListText:
        reader = None
        if isinstance(target, OwnedClassEntry):
            raw = statements.raw_owned_list(target, operation)
        elif operation in ADMIN_LIST_TYPES:
            raw = statements.raw_admin_list(operation)
        else:
            registration = registration_for(model)
            if registration is None:
                raise NoCheckError(f"no registration for {model.__name__}")
            raw = statements.raw_type_list(target, operation, registration.table, registration.id_column.name)
            reader = VerbColumnReader()
        return ListText(
            filter=raw.filter,
            path_term=raw.path_term,
            marketplace_limit=NO_MARKETPLACE_LIMIT_TEXT,
            columns=raw.columns,
            params=_list_params(context, operation),
            page_reader=reader,
            hook=statement_timeout_hook,
        )
