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

import functools
from typing import NamedTuple

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    ScalarSelect,
    Select,
    and_,
    cast,
    false,
    func,
    not_,
    select,
    union_all,
)

from codemie_acs.models import acs_object
from codemie_acs.repository.relation.held import (
    held_any_rows,
    held_rows_of_list_operation,
    materialized,
    operation_verb,
)
from codemie_acs.repository.relation.literals import (
    OBJECT_IDS_ALIAS,
    OperationRef,
    PAGE_ROW_ID,
    PAGE_ROW_ID_TEXT,
    TypeFacts,
    VERBS_LABEL,
    is_text,
)
from codemie_acs.repository.relation.paths import (
    IdsWithAVerb,
    access_to,
    any_at_platform,
    any_projects,
    grant_path,
    ids_any_in_projects,
    live_objects,
    sharing_paths,
)
from codemie_acs.vocabulary import PrincipalKind

LIST_HELD_CTE = "acs_held"
LIST_VERBS_HELD_CTE = "acs_held_verbs"
LIST_OPERATION_HELD_CTE = "acs_held_list_operation"
LIST_OPERATION_NOT_DENIED_LABEL = "acs_list_operation_not_denied"
PLATFORM_ANY_LABEL = "acs_platform_any"


class ListPieces(NamedTuple):
    direct: ColumnElement[bool] | None
    path: ColumnElement[bool]
    named_user: ColumnElement[bool]
    verbs: ScalarSelect

    @property
    def arms(self) -> tuple[ColumnElement[bool], ...]:
        return (self.path,) if self.direct is None else (self.direct, self.path)


@functools.cache
def list_verbs(facts: TypeFacts, row_id: ColumnElement[str] = PAGE_ROW_ID) -> ScalarSelect:
    held = materialized(held_any_rows(facts.type), LIST_VERBS_HELD_CTE)
    access = access_to(facts, held, row_id)
    verbs = select(access.c.verbs.label(VERBS_LABEL))
    if facts.has_project:
        verbs = verbs.add_cte(held, nest_here=True)
    return verbs.scalar_subquery()


def _platform_any_gate(facts: TypeFacts, verb: ColumnElement) -> ScalarSelect:
    held = materialized(held_any_rows(facts.type), LIST_HELD_CTE)
    holds = any_at_platform(facts, verb, held).label(PLATFORM_ANY_LABEL)
    return select(holds).add_cte(held, nest_here=True).scalar_subquery()


def _list_operation_not_denied(operation: OperationRef) -> ScalarSelect:
    held = materialized(held_rows_of_list_operation(operation), LIST_OPERATION_HELD_CTE)
    no_deny = func.coalesce(func.bool_or(held.c.denied), false()).is_(false())
    not_denied = select(no_deny.label(LIST_OPERATION_NOT_DENIED_LABEL)).select_from(held)
    return not_denied.add_cte(held, nest_here=True).scalar_subquery()


def _in_object_ids(id_column: ColumnElement, object_ids: Select | CompoundSelect) -> ColumnElement[bool]:
    if is_text(id_column):
        return id_column.in_(object_ids)
    ids = object_ids.subquery(OBJECT_IDS_ALIAS)
    return id_column.in_(select(cast(ids.c.object_id, id_column.type)).select_from(ids))


@functools.cache
def list_pieces(facts: TypeFacts, operation: OperationRef, id_column: ColumnElement[str]) -> ListPieces:
    verb = operation_verb(operation)
    operation_held = materialized(held_rows_of_list_operation(operation), LIST_OPERATION_HELD_CTE)
    not_denied = _list_operation_not_denied(operation)
    row_verbs = list_verbs(facts) if is_text(id_column) else list_verbs(facts, PAGE_ROW_ID_TEXT)
    form = IdsWithAVerb(verb, operation_held)
    named_user = grant_path(facts, PrincipalKind.USER, form).add_cte(operation_held, nest_here=True)
    named_user = _in_object_ids(id_column, named_user)
    if not facts.has_project:
        shared = union_all(*sharing_paths(facts, form)).add_cte(operation_held, nest_here=True)
        return ListPieces(None, and_(not_denied, _in_object_ids(id_column, shared)), named_user, row_verbs)
    held = materialized(held_any_rows(facts.type), LIST_HELD_CTE)
    paths = sharing_paths(facts, form, projects_shown_whole=any_projects(facts, verb, held))
    visible = union_all(*paths, ids_any_in_projects(facts, verb, held))
    visible = _in_object_ids(id_column, visible.add_cte(held, operation_held, nest_here=True))
    gate = _platform_any_gate(facts, verb)
    direct = and_(gate, not_denied, _in_object_ids(id_column, live_objects(facts.type, acs_object.alias("o"))))
    return ListPieces(direct, and_(not_(gate), not_denied, visible), named_user, row_verbs)
