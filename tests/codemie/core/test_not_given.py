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


import pytest

from codemie.core.not_given import NOT_GIVEN, resolve_tool_selection_limit


@pytest.mark.parametrize(
    ("limit", "default", "expected"),
    [(NOT_GIVEN, 3, 3), (0, 3, 3), (-1, 3, 3), (None, 3, None), (5, 3, 5)],
    ids=["not-given", "zero", "negative", "uncapped", "positive"],
)
def test_resolve_tool_selection_limit(limit, default, expected):
    assert resolve_tool_selection_limit(limit, default) == expected
