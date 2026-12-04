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


from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.service.budget.active_project_budget_restore_service import (
    ActiveProjectBudgetRestoreService,
)

MODULE = "codemie.service.budget.active_project_budget_restore_service"


def _admin_session(emails):
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = emails
    session.execute.return_value = result
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("cost_center", [None, "CC-1"])
async def test_notify_passes_cost_center_name(cost_center):
    email = AsyncMock()
    with patch("codemie.service.email_service.email_service", email):
        await ActiveProjectBudgetRestoreService._notify_project_admins(
            _admin_session(["a@x.com", "b@x.com"]), "proj", cost_center_name=cost_center
        )

    assert email.send_budget_restored_email.await_count == 2
    email.send_budget_restored_email.assert_any_await("a@x.com", "proj", cost_center_name=cost_center)
    email.send_email.assert_not_called()


@pytest.mark.asyncio
async def test_notify_continues_after_send_error_and_logs():
    email = AsyncMock()
    email.send_budget_restored_email.side_effect = [RuntimeError("smtp"), True]
    with (
        patch("codemie.service.email_service.email_service", email),
        patch(f"{MODULE}.logger") as mock_logger,
    ):
        await ActiveProjectBudgetRestoreService._notify_project_admins(_admin_session(["a@x.com", "b@x.com"]), "proj")

    assert email.send_budget_restored_email.await_count == 2
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs.get("exc_info") is True
