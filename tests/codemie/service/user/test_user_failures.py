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

from unittest.mock import MagicMock, patch

from codemie.service.user.user_failures import UserFailureReason, classify_unavailable_users

_REPO = "codemie.service.user.user_failures.user_repository"


@patch(_REPO)
def test_classifies_every_id_sorted_with_label_rule(mock_repo):
    named, email_only, bare, missing = "id-c", "id-b", "id-a", "id-d"
    mock_repo.get_inactive_users.return_value = {
        named: ("Alice", "alice@example.com"),
        email_only: ("", "bob@example.com"),
        bare: (None, None),
    }
    session = MagicMock()

    failures, message_labels = classify_unavailable_users(session, [named, missing, email_only, bare])

    assert failures == [
        {"user_id": "id-a", "reason": "deactivated", "label": None},
        {"user_id": "id-b", "reason": "deactivated", "label": "bob@example.com"},
        {"user_id": "id-c", "reason": "deactivated", "label": "Alice"},
        {"user_id": "id-d", "reason": "not_found", "label": None},
    ]
    assert failures[0]["reason"] == UserFailureReason.DEACTIVATED
    assert failures[3]["reason"] == UserFailureReason.NOT_FOUND
    assert message_labels == ["alice@example.com", "bob@example.com", "id-a"]
    mock_repo.get_inactive_users.assert_called_once_with(session, [named, missing, email_only, bare])


@patch(_REPO)
def test_only_missing_ids_have_no_message_labels(mock_repo):
    mock_repo.get_inactive_users.return_value = {}

    failures, message_labels = classify_unavailable_users(MagicMock(), ["b", "a"])

    assert [f["user_id"] for f in failures] == ["a", "b"]
    assert {f["reason"] for f in failures} == {"not_found"}
    assert message_labels == []
