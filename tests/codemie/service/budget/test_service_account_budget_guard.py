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
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine

from codemie.clients import postgres

from codemie.core.exceptions import (
    ExtendedHTTPException,
    ServiceAccountBudgetCheckUnavailable,
    ServiceAccountPersonalChargeRejected,
)
from codemie.service.budget import service_account_budget_guard as guard
from codemie.service.budget.budget_enums import BudgetCategory
from codemie.service.budget.service_account_budget_guard import (
    clear_service_account_guard_cache,
    guard_personal_charge,
    guard_personal_charge_sync,
)

GUARD = "codemie.service.budget.service_account_budget_guard"
PERSONAL_BUDGET_MESSAGE = "Request blocked: this service account can't use its personal budget."
SET_DEFAULT_PROJECT_HINT = "Set a default project with a budget."
LOOKUP_FAILED_MESSAGE = "Request blocked: project budgets could not be verified. Try again later."


@pytest.fixture(autouse=True)
def enforcement_on():
    clear_service_account_guard_cache()
    with patch("codemie.service.budget.feature_gate.is_budget_enforcement_active", return_value=True) as gate:
        yield gate
    clear_service_account_guard_cache()


@pytest.fixture
def blocked_sync():
    with patch(f"{GUARD}._load_personal_charge_blocked_sync", return_value=True) as loader:
        yield loader


@pytest.fixture
def blocked_async():
    with patch(f"{GUARD}._load_personal_charge_blocked", new_callable=AsyncMock, return_value=True) as loader:
        yield loader


@pytest.fixture
def categories_sync():
    with patch(f"{GUARD}._load_project_categories_sync", return_value=set()) as loader:
        yield loader


@pytest.fixture
def categories_async():
    with patch(f"{GUARD}._load_project_categories", new_callable=AsyncMock, return_value=set()) as loader:
        yield loader


def _call_kwargs(**overrides):
    kwargs = {
        "user_id": "sa-1",
        "project": "team-a",
        "project_named": True,
        "personal_project": None,
        "resolve_category": lambda categories: BudgetCategory.PLATFORM,
        "component": "proxy_router",
    }
    kwargs.update(overrides)
    return kwargs


def _rejection_sync(**overrides) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as exc_info:
        guard_personal_charge_sync(**_call_kwargs(**overrides))
    return exc_info.value


class TestGuardSkipsLookup:
    def test_gate_off_never_queries(self, enforcement_on, blocked_sync, categories_sync):
        enforcement_on.return_value = False

        assert guard_personal_charge_sync(**_call_kwargs()) is None

        blocked_sync.assert_not_called()
        categories_sync.assert_not_called()

    def test_no_user_id_never_queries(self, blocked_sync, categories_sync):
        assert guard_personal_charge_sync(**_call_kwargs(user_id=None)) is None

        blocked_sync.assert_not_called()
        categories_sync.assert_not_called()


class TestBlockedLookupCache:
    @pytest.mark.asyncio
    async def test_not_blocked_is_cached_across_sync_and_async(self, blocked_sync, blocked_async, categories_sync):
        blocked_sync.return_value = False

        guard_personal_charge_sync(**_call_kwargs())
        result = await guard_personal_charge(**_call_kwargs())

        assert result is None
        blocked_sync.assert_called_once_with("sa-1")
        blocked_async.assert_not_called()
        categories_sync.assert_not_called()

    def test_blocked_is_cached(self, blocked_sync, categories_sync):
        _rejection_sync()
        _rejection_sync()

        blocked_sync.assert_called_once_with("sa-1")

    def test_blocked_lookup_failure_is_503_and_not_cached(self, blocked_sync, categories_sync):
        blocked_sync.side_effect = RuntimeError("db down")

        first = _rejection_sync()
        second = _rejection_sync()

        assert (first.code, first.message, first.details, first.help) == (503, LOOKUP_FAILED_MESSAGE, None, None)
        assert isinstance(first, ServiceAccountBudgetCheckUnavailable)
        assert (second.code, second.message) == (503, LOOKUP_FAILED_MESSAGE)
        assert blocked_sync.call_count == 2
        categories_sync.assert_not_called()


class TestRejectionMessages:
    @pytest.mark.parametrize(
        ("project", "project_named", "categories", "resolved", "message"),
        [
            (
                "team-a",
                True,
                {BudgetCategory.PREMIUM_MODELS},
                BudgetCategory.PLATFORM,
                "Request blocked: project 'team-a' has no platform-models budget.",
            ),
            (
                "team-d",
                False,
                set(),
                BudgetCategory.CLI,
                "Request blocked: default project 'team-d' has no CLI budget.",
            ),
            (
                "team-a",
                True,
                {BudgetCategory.PLATFORM},
                BudgetCategory.PLATFORM,
                "Request blocked: no allocation in the platform-models budget of project 'team-a'.",
            ),
            (
                "team-d",
                False,
                {BudgetCategory.CLI},
                BudgetCategory.CLI,
                "Request blocked: no allocation in the CLI budget of default project 'team-d'.",
            ),
            (
                "team-a",
                True,
                {BudgetCategory.PLATFORM},
                BudgetCategory.PREMIUM_MODELS,
                "Request blocked: project 'team-a' has no premium-models budget.",
            ),
        ],
    )
    def test_message_names_project_and_category(
        self, blocked_sync, categories_sync, project, project_named, categories, resolved, message
    ):
        categories_sync.return_value = categories
        seen: list[set[BudgetCategory]] = []

        def resolve(project_categories):
            seen.append(project_categories)
            return resolved

        exc = _rejection_sync(project=project, project_named=project_named, resolve_category=resolve)

        assert (exc.code, exc.message, exc.details, exc.help) == (403, message, None, None)
        assert seen == [categories]
        categories_sync.assert_called_once_with(project)

    def test_personal_default_project_explains_the_personal_budget(self, blocked_sync, categories_sync):
        exc = _rejection_sync(project=None, project_named=False, personal_project="svc@example.com")

        assert (exc.code, exc.message, exc.details, exc.help) == (
            403,
            PERSONAL_BUDGET_MESSAGE,
            f"Its default project 'svc@example.com' is personal. {SET_DEFAULT_PROJECT_HINT}",
            None,
        )
        assert isinstance(exc, ServiceAccountPersonalChargeRejected)
        categories_sync.assert_not_called()

    def test_no_project_explains_the_personal_budget(self, blocked_sync, categories_sync):
        exc = _rejection_sync(project=None, project_named=False)

        assert (exc.code, exc.message, exc.details, exc.help) == (
            403,
            PERSONAL_BUDGET_MESSAGE,
            SET_DEFAULT_PROJECT_HINT,
            None,
        )
        categories_sync.assert_not_called()

    def test_categories_lookup_failure_gives_the_message_without_details(self, blocked_sync, categories_sync):
        categories_sync.side_effect = RuntimeError("db down")

        exc = _rejection_sync()

        assert (exc.code, exc.message, exc.details) == (403, PERSONAL_BUDGET_MESSAGE, None)

    def test_resolver_failure_gives_the_message_without_details(self, blocked_sync, categories_sync):
        def resolve(categories):
            raise RuntimeError("budget ids unavailable")

        exc = _rejection_sync(resolve_category=resolve)

        assert (exc.code, exc.message, exc.details) == (403, PERSONAL_BUDGET_MESSAGE, None)

    def test_unknown_label_falls_back_to_raw_value(self, blocked_sync, categories_sync):
        with patch.dict(guard._CATEGORY_LABELS, {}, clear=True):
            exc = _rejection_sync()

        assert exc.message == "Request blocked: project 'team-a' has no platform budget."

    @pytest.mark.asyncio
    async def test_async_rejection_names_allocation(self, blocked_async, categories_async):
        categories_async.return_value = {BudgetCategory.CLI}

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await guard_personal_charge(
                **_call_kwargs(project="team-d", project_named=False, resolve_category=lambda c: BudgetCategory.CLI)
            )

        assert (exc_info.value.code, exc_info.value.message) == (
            403,
            "Request blocked: no allocation in the CLI budget of default project 'team-d'.",
        )
        blocked_async.assert_awaited_once_with("sa-1")
        categories_async.assert_awaited_once_with("team-d")

    @pytest.mark.asyncio
    async def test_async_lookup_failure_is_503(self, blocked_async, categories_async):
        blocked_async.side_effect = RuntimeError("db down")

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await guard_personal_charge(**_call_kwargs())

        assert (exc_info.value.code, exc_info.value.message) == (503, LOOKUP_FAILED_MESSAGE)
        categories_async.assert_not_called()


class TestErrorText:
    @pytest.mark.parametrize(
        ("error", "text"),
        [
            (
                ServiceAccountPersonalChargeRejected(PERSONAL_BUDGET_MESSAGE, "Set a default project with a budget."),
                "Request blocked: this service account can't use its personal budget. "
                "Set a default project with a budget.",
            ),
            (
                ServiceAccountPersonalChargeRejected("Request blocked: project 'team-a' has no CLI budget.", None),
                "Request blocked: project 'team-a' has no CLI budget.",
            ),
            (
                ServiceAccountBudgetCheckUnavailable(LOOKUP_FAILED_MESSAGE),
                "Request blocked: project budgets could not be verified. Try again later.",
            ),
        ],
        ids=["rejected_with_details", "rejected_without_details", "check_unavailable"],
    )
    def test_str_is_the_readable_message(self, error, text):
        assert str(error) == text


class TestRejectionLogging:
    def test_rejection_is_logged(self, blocked_sync, categories_sync):
        categories_sync.return_value = {BudgetCategory.PLATFORM}

        with patch(f"{GUARD}.logger", MagicMock()) as logger:
            _rejection_sync()

        assert logger.info.call_count == 1
        line = logger.info.call_args.args[0]
        assert "budget_event=service_account_personal_charge_rejected" in line
        assert "component=proxy_router" in line
        assert "reason=no_allocation" in line

    def test_lookup_failure_is_logged_as_warning(self, blocked_sync, categories_sync):
        blocked_sync.side_effect = RuntimeError("db down")

        with patch(f"{GUARD}.logger", MagicMock()) as logger:
            _rejection_sync()

        assert logger.warning.call_count == 1
        line = logger.warning.call_args.args[0]
        assert "budget_event=service_account_guard_lookup_failed" in line
        assert "service_account_personal_charge_rejected" not in line
        logger.info.assert_not_called()


_SCHEMA = (
    "CREATE TABLE users (id TEXT PRIMARY KEY, user_type TEXT NOT NULL)",
    "CREATE TABLE user_projects (user_id TEXT NOT NULL, project_name TEXT NOT NULL)",
    "CREATE TABLE budgets (budget_id TEXT PRIMARY KEY, is_active BOOLEAN NOT NULL)",
    "CREATE TABLE project_budget_assignments ("
    " project_name TEXT NOT NULL, budget_id TEXT NOT NULL, budget_category TEXT NOT NULL, deleted_at TIMESTAMP)",
)

_ROWS = (
    "INSERT INTO users VALUES ('sa-funded', 'service_account'), ('human', 'regular'),"
    " ('sa-inactive', 'service_account'), ('sa-deleted', 'service_account'), ('sa-alone', 'service_account')",
    "INSERT INTO user_projects VALUES ('sa-funded', 'team-a'), ('human', 'team-a'),"
    " ('sa-inactive', 'team-inactive'), ('sa-deleted', 'team-deleted')",
    "INSERT INTO budgets VALUES ('b-active', TRUE), ('b-inactive', FALSE), ('b-active-2', TRUE)",
    "INSERT INTO project_budget_assignments VALUES"
    " ('team-a', 'b-active', 'platform', NULL),"
    " ('team-a', 'b-inactive', 'premium_models', NULL),"
    " ('team-a', 'b-active-2', 'cli', '2026-01-01 00:00:00'),"
    " ('team-inactive', 'b-inactive', 'platform', NULL),"
    " ('team-deleted', 'b-active', 'platform', '2026-01-01 00:00:00')",
)


@pytest.fixture
def budget_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as connection:
        for statement in (*_SCHEMA, *_ROWS):
            connection.execute(text(statement))
    monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
    return engine


class TestGuardAgainstDatabase:
    @pytest.mark.parametrize(
        "user_id",
        [
            pytest.param("human", id="regular_user_in_budgeted_project"),
            pytest.param("sa-inactive", id="only_inactive_budget"),
            pytest.param("sa-deleted", id="only_deleted_assignment"),
            pytest.param("sa-alone", id="no_projects"),
            pytest.param("missing", id="unknown_user"),
        ],
    )
    def test_personal_charge_allowed(self, budget_db, user_id):
        assert guard_personal_charge_sync(**_call_kwargs(user_id=user_id)) is None

    @pytest.mark.parametrize(
        ("resolved", "message"),
        [
            pytest.param(
                BudgetCategory.PLATFORM,
                "Request blocked: no allocation in the platform-models budget of project 'team-a'.",
                id="active_category",
            ),
            pytest.param(
                BudgetCategory.PREMIUM_MODELS,
                "Request blocked: project 'team-a' has no premium-models budget.",
                id="inactive_budget_ignored",
            ),
            pytest.param(
                BudgetCategory.CLI,
                "Request blocked: project 'team-a' has no CLI budget.",
                id="deleted_assignment_ignored",
            ),
        ],
    )
    def test_service_account_in_live_budgeted_project_is_rejected(self, budget_db, resolved, message):
        exc = _rejection_sync(user_id="sa-funded", resolve_category=lambda categories: resolved)

        assert (exc.code, exc.message) == (403, message)

    def test_project_with_only_deleted_assignments_has_no_budget(self, budget_db):
        exc = _rejection_sync(user_id="sa-funded", project="team-deleted")

        assert (exc.code, exc.message) == (
            403,
            "Request blocked: project 'team-deleted' has no platform-models budget.",
        )
