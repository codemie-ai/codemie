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
from collections.abc import Mapping
from types import MappingProxyType

from codemie_acs.repository import relation
from codemie_acs.service.registry import LISTED_TYPES, required_verb
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY


@functools.cache
def statement_texts() -> Mapping[str, str]:
    texts: dict[str, str] = {}
    for entry in sorted(SHIPPED_REGISTRY.type_rules, key=lambda item: item.type):
        texts[f"{entry.type.value}.read.verbs"] = relation.sql_text(relation.detail_verbs(entry.type))
        if entry.type not in LISTED_TYPES:
            continue
        name = f"{entry.type.value}.list"
        verb = required_verb(entry.type, name)
        texts[f"{name}.filter"] = relation.sql_text(relation.list_filter(entry.type, verb, entry.id_column))
        texts[f"{name}.named_user"] = relation.sql_text(relation.named_user_term(entry.type, entry.id_column))
        texts[f"{name}.verbs"] = relation.sql_text(relation.list_verbs(entry.type))
    return MappingProxyType(texts)


@functools.cache
def rule_revision() -> str:
    return relation.rule_revision(statement_texts())
