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

from codemie.service.toolkit_governance_warnings import (
    clear_toolkit_governance_warnings,
    get_toolkit_governance_warnings,
    record_toolkit_governance_warning,
)


def test_record_and_get_clears_by_default():
    clear_toolkit_governance_warnings()
    record_toolkit_governance_warning({"toolkit": "Git", "tool": "git_clone", "reason": "not approved"})
    assert get_toolkit_governance_warnings() == [{"toolkit": "Git", "tool": "git_clone", "reason": "not approved"}]
    assert get_toolkit_governance_warnings() == []  # cleared on read


def test_get_without_clear_preserves_entries():
    clear_toolkit_governance_warnings()
    record_toolkit_governance_warning({"toolkit": "Jira", "tool": None, "reason": "not approved"})
    assert get_toolkit_governance_warnings(clear=False) == [{"toolkit": "Jira", "tool": None, "reason": "not approved"}]
    assert get_toolkit_governance_warnings(clear=True) == [{"toolkit": "Jira", "tool": None, "reason": "not approved"}]
