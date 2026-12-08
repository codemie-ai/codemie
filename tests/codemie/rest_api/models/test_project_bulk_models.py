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

from codemie.rest_api.models.project import BulkAssignmentRequest, BulkAssignmentResultItem

_USER = {"user_id": "u-1", "is_project_admin": False}


def test_set_as_default_defaults_to_false():
    assert BulkAssignmentRequest(users=[_USER]).set_as_default is False


def test_set_as_default_true_parses():
    assert BulkAssignmentRequest(users=[_USER], set_as_default=True).set_as_default is True


def test_result_item_is_default_defaults_to_false():
    assert BulkAssignmentResultItem(user_id="u-1", action="assigned").is_default is False
