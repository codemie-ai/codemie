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

from collections.abc import Mapping
from types import MappingProxyType

from sqlalchemy import select

from codemie_acs.repository import relation
from codemie_acs.service import statements
from codemie_acs.service.registry import ADMIN_LIST_TYPES, list_operation, shipped_cache, shipped_registry


class RepeatedStatementKeyError(ValueError):
    pass


class _StatementTexts(dict[str, str]):
    def __setitem__(self, key: str, text: str) -> None:
        if key in self:
            raise RepeatedStatementKeyError(f"statement key {key} is written twice")
        super().__setitem__(key, text)


@shipped_cache
def statement_texts() -> Mapping[str, str]:
    registry = shipped_registry()
    texts = _StatementTexts()
    for entry in sorted(registry.type_rules, key=lambda item: item.type):
        facts = statements.type_facts(entry.type)
        texts[f"{entry.type.value}.read.verbs"] = relation.sql_text(relation.object_verbs(facts))
        name = list_operation(entry.type)
        pieces = statements.list_statement(entry.type, name, entry.id_column)
        if pieces.direct is not None:
            texts[f"{name}.direct_arm"] = relation.arm_text(pieces.direct, entry.id_column)
        texts[f"{name}.path_arm"] = relation.arm_text(pieces.path, entry.id_column)
        texts[f"{name}.named_user"] = relation.sql_text(pieces.named_user)
        texts[f"{name}.verbs"] = relation.sql_text(pieces.verbs)
        texts[f"{entry.type.value}.row.operations"] = relation.sql_text(
            statements.row_operations(entry.type, entry.id_column)
        )
        texts[f"{entry.type.value}.row.fields"] = relation.sql_text(statements.row_fields(entry.type, entry.id_column))
        raw = statements.raw_type_list(entry.type, name, entry.table, entry.id_column.name)
        texts[f"{name}.raw.filter"] = raw.filter
        texts[f"{name}.raw.named_user"] = raw.path_term
        for column, expression in raw.columns.items():
            texts[f"{name}.raw.{column}"] = expression
    for key in sorted(registry.object_operation_verbs, key=lambda item: (item.type, item.name)):
        decision = statements.object_statement(key.type, key.name)
        texts[f"{key.type.value}.{key.name}"] = relation.sql_text(select(decision.verbs, decision.allowed))
    for name in registry.context_operations:
        texts[f"context.{name}"] = relation.sql_text(statements.context_statement(name))
    for owned in sorted(registry.owned_classes, key=lambda item: item.table.name):
        for name in sorted(owned.operations):
            texts[f"own.{owned.table.name}.{name}"] = relation.sql_text(statements.own_statement(owned, name))
            page_id = owned.table.alias(relation.PAGE_ALIAS).c[owned.id_column.name]
            texts[f"own-list.{owned.table.name}.{name}"] = relation.arm_text(
                statements.own_list_statement(owned, name, page_id), page_id
            )
            texts[f"own-list.{owned.table.name}.{name}.raw"] = statements.raw_owned_list(owned, name).filter
    for operation in sorted(ADMIN_LIST_TYPES):
        texts[f"context.{operation}.raw"] = statements.raw_admin_list(operation).filter
    texts["permission.provenance"] = relation.sql_text(relation.permission_provenance())
    texts["permission.effective"] = relation.sql_text(relation.effective_permissions())
    texts["permission.scoped"] = relation.sql_text(relation.scoped_permissions())
    return MappingProxyType(texts)


@shipped_cache
def rule_revision() -> str:
    return relation.rule_revision(statement_texts())
