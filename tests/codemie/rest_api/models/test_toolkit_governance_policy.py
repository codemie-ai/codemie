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

from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicyRecord,
    ToolkitPolicyEntry,
)


def test_record_round_trips_entries():
    record = ToolkitGovernancePolicyRecord(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])],
        updated_by="user-1",
    )
    assert record.approved_toolkits[0].toolkit == "Git"
    assert record.approved_toolkits[0].tools == ["git_read_file"]


def test_entry_tools_none_means_all_approved():
    entry = ToolkitPolicyEntry(toolkit="Research")
    assert entry.tools is None
