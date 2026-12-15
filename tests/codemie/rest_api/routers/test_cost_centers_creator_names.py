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

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from codemie.rest_api.models.cost_center import CostCenterResponse
from codemie.rest_api.routers.cost_centers import get_cost_center_detail, list_cost_centers
from codemie.rest_api.security.user import User

ALICE = str(uuid4())
BOB = str(uuid4())
DELETED = str(uuid4())
PATCH_BASE = "codemie.rest_api.routers.cost_centers"
NAMES_BASE = "codemie.service.user.creator_names"


def _auditor() -> User:
    return User(id="auditor-1", username="auditor", email="auditor@example.com", is_admin=False)


def _cost_center(created_by: str, name: str = "eng-123"):
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        description=None,
        created_by=created_by,
        date=datetime(2026, 3, 19, tzinfo=UTC),
    )


def _project(name: str, created_by: str, cost_center_id):
    return SimpleNamespace(
        name=name,
        display_name=None,
        description=None,
        project_type="shared",
        created_by=created_by,
        date=datetime(2026, 3, 20, tzinfo=UTC),
        cost_center_id=cost_center_id,
    )


def _async_session_cm():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=MagicMock(name="async_session"))
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _user_row(name: str | None, username: str):
    return SimpleNamespace(name=name, username=username)


class TestListCostCentersCreatorNames:
    def test_resolves_page_creators_in_one_batched_lookup(self):
        centers = [_cost_center(ALICE, "eng-123"), _cost_center(BOB, "fin-042"), _cost_center(DELETED, "ops-007")]
        users = {ALICE: _user_row("Alice Smith", "alice"), BOB: _user_row(None, "bob")}
        lookup = AsyncMock(return_value=users)

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.list_paginated.return_value = (centers, 3)
            user_repo.aget_users_by_exact_ids = lookup

            response = asyncio.run(list_cost_centers(search=None, page=0, per_page=20, user=_auditor(), _=None))

        lookup.assert_awaited_once()
        assert lookup.await_args.args[1] == {ALICE, BOB, DELETED}
        names = {item.name: item.created_by_name for item in response.data}
        assert names == {"eng-123": "Alice Smith", "fin-042": "bob", "ops-007": None}
        assert response.data[0].created_by == ALICE

    def test_lookup_failure_still_returns_the_page_with_null_names(self):
        centers = [_cost_center(ALICE)]

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.list_paginated.return_value = (centers, 1)
            user_repo.aget_users_by_exact_ids = AsyncMock(side_effect=RuntimeError("db down"))

            response = asyncio.run(list_cost_centers(search=None, page=0, per_page=20, user=_auditor(), _=None))

        assert response.pagination.total == 1
        assert response.data[0].created_by_name is None
        assert response.data[0].created_by == ALICE

    def test_system_only_page_opens_no_async_session(self):
        centers = [_cost_center("system")]

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session") as open_session,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.list_paginated.return_value = (centers, 1)

            response = asyncio.run(list_cost_centers(search=None, page=0, per_page=20, user=_auditor(), _=None))

        open_session.assert_not_called()
        assert response.data[0].created_by_name is None


class TestCostCenterDetailCreatorNames:
    def test_combines_cost_center_and_linked_project_creators_into_one_lookup(self):
        cost_center = _cost_center(ALICE)
        projects = [
            _project("chatbot-core", ALICE, cost_center.id),
            _project("legacy-import", DELETED, cost_center.id),
            _project("pipeline", BOB, cost_center.id),
        ]
        users = {ALICE: _user_row("Alice Smith", "alice"), BOB: _user_row("", "bob")}
        lookup = AsyncMock(return_value=users)

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            service.get_for_read_or_404.return_value = cost_center
            repo.list_projects_by_cost_center_id.return_value = projects
            repo.get_project_member_counts_bulk.return_value = {}
            repo.count_active_projects_by_cost_center_id.return_value = 3
            user_repo.aget_users_by_exact_ids = lookup

            response = asyncio.run(get_cost_center_detail(cost_center_id=cost_center.id, user=_auditor(), _=None))

        lookup.assert_awaited_once()
        assert lookup.await_args.args[1] == {ALICE, BOB, DELETED}
        assert response.created_by_name == "Alice Smith"
        assert [p.created_by_name for p in response.projects] == ["Alice Smith", None, "bob"]
        assert response.projects[1].created_by == DELETED

    def test_lookup_failure_still_returns_detail_with_null_names(self):
        cost_center = _cost_center(ALICE)
        projects = [_project("chatbot-core", ALICE, cost_center.id)]

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            service.get_for_read_or_404.return_value = cost_center
            repo.list_projects_by_cost_center_id.return_value = projects
            repo.get_project_member_counts_bulk.return_value = {}
            repo.count_active_projects_by_cost_center_id.return_value = 1
            user_repo.aget_users_by_exact_ids = AsyncMock(side_effect=RuntimeError("db down"))

            response = asyncio.run(get_cost_center_detail(cost_center_id=cost_center.id, user=_auditor(), _=None))

        assert response.created_by_name is None
        assert response.projects[0].created_by_name is None
        assert response.projects[0].created_by == ALICE


class TestCreatorNameContract:
    def test_created_by_name_defaults_to_none_and_keeps_raw_id(self):
        item = CostCenterResponse(
            id=uuid4(),
            name="eng-123",
            created_by=ALICE,
            created_at=datetime(2026, 3, 19, tzinfo=UTC),
            project_count=0,
        )

        assert item.created_by_name is None
        assert item.model_dump()["created_by"] == ALICE
        assert "created_by_name" in item.model_dump()


class TestListCostCentersSingleBatch:
    def test_hundred_rows_issue_one_lookup_with_the_distinct_creators(self):
        creators = [str(uuid4()) for _ in range(5)]
        centers = [_cost_center(creators[i % 5], f"cc-{i:03d}") for i in range(100)]
        lookup = AsyncMock(return_value={})

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{PATCH_BASE}.lookup_creator_names", new=lookup),
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.list_paginated.return_value = (centers, 100)

            response = asyncio.run(list_cost_centers(search=None, page=0, per_page=100, user=_auditor(), _=None))

        lookup.assert_awaited_once()
        assert set(lookup.await_args.args[0]) == set(creators)
        assert len(response.data) == 100


class TestWriteResponsesCarryNoName:
    def test_create_and_update_responses_have_no_name_and_make_no_lookup(self):
        from codemie.rest_api.models.cost_center import CostCenterCreateRequest, CostCenterUpdateRequest
        from codemie.rest_api.routers.cost_centers import create_cost_center, update_cost_center

        admin = User(id="admin-1", username="admin", email="admin@example.com", is_admin=True)
        center = _cost_center(ALICE, "eng-123")
        lookup = AsyncMock(return_value={})

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{PATCH_BASE}.lookup_creator_names", new=lookup),
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.create.return_value = center
            service.update.return_value = center

            created = create_cost_center(CostCenterCreateRequest(name="eng-123"), user=admin, _=None)
            updated = update_cost_center(
                CostCenterUpdateRequest(description="new"), cost_center_id=center.id, user=admin, _=None
            )

        lookup.assert_not_awaited()
        assert created.created_by_name is None and created.created_by == ALICE
        assert updated.created_by_name is None and updated.created_by == ALICE


LOCAL = "local-dev-user"  # a local-auth User.id that is not a UUID


class TestNonUuidLocalCreators:
    def test_list_resolves_name_for_local_user_with_non_uuid_id(self):
        centers = [_cost_center(LOCAL, "eng-123")]
        lookup = AsyncMock(return_value={LOCAL: _user_row("Local Developer", "devuser")})

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            repo.count_active_projects_by_cost_center_id.return_value = 0
            service.list_paginated.return_value = (centers, 1)
            user_repo.aget_users_by_exact_ids = lookup

            response = asyncio.run(list_cost_centers(search=None, page=0, per_page=20, user=_auditor(), _=None))

        lookup.assert_awaited_once()
        assert response.data[0].created_by == LOCAL
        assert response.data[0].created_by_name == "Local Developer"

    def test_detail_resolves_cost_center_and_linked_project_creators_with_non_uuid_ids(self):
        cost_center = _cost_center(LOCAL)
        projects = [_project("chatbot-core", LOCAL, cost_center.id), _project("pipeline", ALICE, cost_center.id)]
        lookup = AsyncMock(
            return_value={LOCAL: _user_row("Local Developer", "devuser"), ALICE: _user_row("Alice Smith", "alice")}
        )

        with (
            patch(f"{PATCH_BASE}.get_session") as get_session,
            patch(f"{PATCH_BASE}.application_repository") as repo,
            patch(f"{PATCH_BASE}.cost_center_service") as service,
            patch(f"{NAMES_BASE}.get_async_session", return_value=_async_session_cm()),
            patch(f"{NAMES_BASE}.user_repository") as user_repo,
        ):
            get_session.return_value.__enter__.return_value = MagicMock()
            service.get_for_read_or_404.return_value = cost_center
            repo.list_projects_by_cost_center_id.return_value = projects
            repo.get_project_member_counts_bulk.return_value = {}
            repo.count_active_projects_by_cost_center_id.return_value = 2
            user_repo.aget_users_by_exact_ids = lookup

            response = asyncio.run(get_cost_center_detail(cost_center_id=cost_center.id, user=_auditor(), _=None))

        lookup.assert_awaited_once()
        assert lookup.await_args.args[1] == {LOCAL, ALICE}
        assert response.created_by_name == "Local Developer"
        assert [p.created_by_name for p in response.projects] == ["Local Developer", "Alice Smith"]


class TestBudgetsStaysUuidOnly:
    def test_budget_creator_with_non_uuid_id_gets_no_name_and_no_query(self):
        from codemie.service.budget.budget_service import budget_service

        session = MagicMock()
        session.execute = AsyncMock()
        budgets = [SimpleNamespace(created_by=LOCAL), SimpleNamespace(created_by="dana@example.com")]

        names = asyncio.run(budget_service.resolve_creator_names(session, budgets))

        session.execute.assert_not_awaited()
        assert names == {}
