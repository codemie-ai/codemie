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

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.service.budget.inactive_cost_center_budget_stop_service import (
    InactiveCostCenterBudgetStopService,
)

MODULE = "codemie.service.budget.inactive_cost_center_budget_stop_service"


def _admin_session(emails):
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = emails
    session.execute.return_value = result
    return session


@pytest.mark.asyncio
async def test_run_threads_cost_center_name_to_email():
    session = _admin_session(["admin@example.com"])
    budget = SimpleNamespace(budget_id="b-1", name="Budget A", project_name="proj-a", is_active=True)
    enrichment = AsyncMock()
    enrichment.get_inactive_cost_center_names.return_value = ["CC-1"]
    applications = AsyncMock()
    applications.aget_project_names_by_cost_center_name.return_value = ["proj-a"]
    budgets = AsyncMock()
    budgets.list_active_project_budgets.return_value = [budget]
    email = AsyncMock()

    with (
        patch(f"{MODULE}.project_enrichment_repository", enrichment),
        patch(f"{MODULE}.application_repository", applications),
        patch(f"{MODULE}.budget_repository", budgets),
        patch(f"{MODULE}.activity_event_repository", AsyncMock()),
        patch(f"{MODULE}.clear_budget_resolution_cache"),
        patch("codemie.service.email_service.email_service", email),
    ):
        await InactiveCostCenterBudgetStopService().run(session)

    assert budget.is_active is False
    email.send_budget_stopped_email.assert_awaited_once_with(
        "admin@example.com", "proj-a", cause="cost_center", cost_center_name="CC-1"
    )
    email.send_email.assert_not_called()


@pytest.mark.asyncio
async def test_notify_continues_after_send_error_and_logs():
    email = AsyncMock()
    email.send_budget_stopped_email.side_effect = [RuntimeError("smtp"), True]
    with (
        patch("codemie.service.email_service.email_service", email),
        patch(f"{MODULE}.logger") as mock_logger,
    ):
        await InactiveCostCenterBudgetStopService._notify_project_admins(
            _admin_session(["a@x.com", "b@x.com"]), "proj", "CC"
        )

    assert email.send_budget_stopped_email.await_count == 2
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs.get("exc_info") is True
