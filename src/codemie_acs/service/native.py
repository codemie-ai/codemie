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
from typing import override

from sqlalchemy import Select, Text, bindparam

from codemie.clients.postgres import get_session
from codemie_acs.repository.relation import (
    OBJECT_PARAM,
    SUBJECT_PARAM,
    detail_verbs,
    list_filter,
    list_verbs,
    named_user_term,
)
from codemie_acs.service.context import AcsContext
from codemie_acs.service.decision import PAGE_ALIAS, ROW_ATTRIBUTE, Governed, ListAccess, ObjectVerdict, Target
from codemie_acs.service.facade import AcsFacade
from codemie_acs.service.registry import operation_allowed, required_verb
from codemie_acs.vocabulary import ObjectType, Verb


@functools.cache
def _detail_statement(model: Governed, id_column: str, target_type: ObjectType) -> Select:
    object_id = bindparam(OBJECT_PARAM, type_=Text)
    return model.lookup_select(object_id, id_column=id_column).add_columns(detail_verbs(target_type))


class NativeImplementation(AcsFacade):
    @override
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict:
        lookup = _detail_statement(model, target.id_column, target.type)
        binds = {SUBJECT_PARAM: context.effective_subject.id, OBJECT_PARAM: target.id}
        with get_session() as session:
            row = session.execute(lookup, binds).first()
            if row is None:
                return ObjectVerdict(object=None, found=False, verbs=frozenset())
            verbs = frozenset(Verb[name] for name in row[-1] or ())
            if not operation_allowed(target.type, operation, verbs):
                return ObjectVerdict(object=None, found=True, verbs=verbs)
            return ObjectVerdict(object=model.lookup_row(row[:-1]), found=True, verbs=verbs, allowed=True)

    @override
    def list_access(self, context: AcsContext, target_type: ObjectType, operation: str, model: Governed) -> ListAccess:
        id_column = model.__table__.c.id
        return ListAccess(
            filter=list_filter(target_type, required_verb(target_type, operation), id_column),
            path_term=named_user_term(target_type, id_column),
            verbs=list_verbs(target_type),
            params={SUBJECT_PARAM: context.effective_subject.id},
            page_alias=PAGE_ALIAS,
            row_attribute=ROW_ATTRIBUTE,
            external_user_limit=False,
        )
