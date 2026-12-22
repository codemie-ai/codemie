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

from unittest.mock import patch

import pytest
from sqlalchemy.dialects import postgresql

from codemie.configs import config
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant import list_access as host_list_access
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import ListAccess, PageRow
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.parameters import DuplicateParameterError, merge_parameters
from codemie_acs.vocabulary import ObjectType, Verb

READER = User(id="reader", username="reader", name="Reader")
EXTERNAL = User(
    id="external", username="external", name="External", project_names=["beta"], user_type=config.EXTERNAL_USER_TYPE
)


def _sql(element) -> str:
    return str(element.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _native_access(user: User = READER) -> ListAccess:
    return NativeImplementation().list_access(
        make_context(user, "corr"), ObjectType.ASSISTANT, "assistant.list", Assistant
    )


def test_merge_parameters_joins_disjoint_sets():
    assert merge_parameters({"a": 1}, {"b": 2}, {}) == {"a": 1, "b": 2}


def test_merge_parameters_with_repeated_name_raises():
    with pytest.raises(DuplicateParameterError, match="acs_subject"):
        merge_parameters({"acs_subject": 1}, {"acs_decision_time": 2}, {"acs_subject": 3})


def test_the_legacy_limit_bounds_an_external_user_to_the_allowed_projects():
    with patch.object(host_list_access.config, "EXTERNAL_USER_ALLOWED_PROJECTS", ["codemie"]):
        external = _sql(host_list_access.default_list_access(EXTERNAL).marketplace_limit)
        internal = _sql(host_list_access.default_list_access(READER).marketplace_limit)

    assert external.startswith("assistants.project IN (")
    assert {"'codemie'", "'beta'"} <= set(
        external.removeprefix("assistants.project IN (").removesuffix(")").split(", ")
    )
    assert internal == "true"


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        (["VIEW", "USE"], ["read"]),
        (["VIEW", "USE", "EDIT"], ["read", "write"]),
        (["VIEW", "USE", "EDIT", "MANAGE"], ["read", "write", "delete"]),
        ([], []),
        (None, []),
    ],
)
def test_the_native_page_reader_maps_the_verbs_column_to_abilities(held, expected):
    reader = _native_access().page_reader

    assert reader.user_abilities([PageRow(item=None, verbs=held)]) == [expected]


def test_the_native_page_reader_gives_the_verbs_of_the_column():
    reader = _native_access().page_reader

    [value] = reader.verbs([PageRow(item=None, verbs=["VIEW", "EDIT"])])

    assert value.verbs == frozenset({Verb.VIEW, Verb.EDIT})
