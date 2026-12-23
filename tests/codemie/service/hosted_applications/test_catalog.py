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

"""Catalog: create, open, list and patch under the platform access model.

The catalog runs its real SQL (``manageable`` / ``readable`` and the list scopes) on in-memory SQLite against the
real ``users``, ``user_projects`` and ``hosted_applications`` tables. Only the management transaction is a fake:
it records the order of the quota lock and the idempotency lookup, and replays by key like the real one.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import bindparam, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from codemie.core.models import Application
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.core.hosted_applications.access import manageable
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.core.hosted_applications.identity import VerifiedIdentityContext
from codemie.core.hosted_applications.protocol import decode_cursor
from codemie.repository import category_usage
from codemie.repository.hosted_applications.repository import (
    HostedApplicationRepository,
    HostedTransaction,
    as_uuid,
    not_found,
)
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.category import Category
from codemie.rest_api.models.hosted_application import (
    HostedApplicationJobs as Job,
    HostedApplicationStorageAttempts as Attempt,
    HostedApplicationUserInteractions as Interactions,
    HostedApplicationVersions as Version,
    HostedApplications as App,
)
from codemie.rest_api.models.hosted_application_requests import AppCreate, AppPatch
from codemie.rest_api.models.permission import Action, Permission, PrincipalType, ResourceType, ShareLink
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security.hosted_applications import HostedActor
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import ActivityEvent
from codemie.service.hosted_applications import catalog as catalog_module
from codemie.service.hosted_applications import favorites as favorites_module
from codemie.service.hosted_applications import runtime as runtime_module
from codemie.service.hosted_applications.catalog import (
    MAX_CATEGORY_FILTERS,
    HostedApplicationCatalog,
    list_scope,
)
from codemie.service.hosted_applications.categories import INVALID_CATEGORIES, PUBLISHED_NEEDS_ONE
from codemie.service.hosted_applications.grant_descriptor import MANAGERS_ONLY
from codemie.service.permission import named_grant_service, share_link_service
from tests.codemie.service.hosted_applications.conftest import PROJECT

TEAM = "team-a"
OTHER = "team-b"

# Two shared-platform categories seeded into the local sqlite engine below, mirroring the real-database
# conftest's ``SEEDED_CATEGORIES`` (a different, postgres-only fixture this module does not use).
CATEGORY_A = "category-a"
CATEGORY_B = "category-b"
SEEDED_CATEGORIES = {CATEGORY_A: "Category A", CATEGORY_B: "Category B"}


@compiles(JSONB, "sqlite")
def _jsonb_as_json(type_, compiler, **kw):
    return "JSON"


class FakeTx:
    """The real SQL session plus an in-memory stand-in for the locking, idempotency and audit steps."""

    def __init__(self, session, repository, user):
        self.session, self.repository, self.user = session, repository, user
        self.now = datetime.now(timezone.utc)
        self.quota = None

    async def lock_quota(self, principal_id):
        self.repository.events.append(("lock_quota", principal_id))
        self.quota = principal_id

    async def operation(self, action, target, payload, key=None, *, app_id=None):
        self.repository.events.append(("operation", action))
        self.repository.last_payload = payload
        stored = self.repository.replays.get((action, str(target), key))
        if stored is not None:
            return stored, stored["body"]
        record = type("Operation", (), {"app_id": app_id, "key": (action, str(target), key)})()
        return record, None

    async def finish(self, operation, response, status=200, *, details=None):
        self.repository.replays[operation.key] = {"body": response}
        return response

    async def managed_app(self, app_id, user, *, lock=False, states=("active",), action=Action.WRITE):
        self.repository.manager_actions.append(action)
        user_id = bindparam("manager_id", user.id, type_=sa.Text)
        query = select(App).where(
            App.id == as_uuid(app_id), App.lifecycle_state.in_(states), manageable(App.__table__, user_id, action)
        )
        app = (await self.session.execute(query)).scalar_one_or_none()
        if app is None:
            raise not_found()
        return app

    # The real sharing gate, its WHERE run on SQLite; the lock steps it calls are this fake's.
    sharing_app = HostedTransaction.sharing_app
    _gated_app = HostedTransaction._gated_app
    download_granted_ids = HostedTransaction.download_granted_ids

    async def set_lock_timeout(self, milliseconds):
        """CR-014: too late for open; the timeout is a transaction option, set before its first statement."""
        raise AssertionError("open must bound its lock waits through repository.transaction(lock_timeout_ms=...)")

    async def lock_app(self, query):
        """The locking select, run plainly: SQLite has no FOR UPDATE."""
        self.repository.events.append(("lock_app",))
        return (await self.session.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()


class FakeRepository:
    secret = b"s" * 48

    def __init__(self, engine):
        self.engine = engine
        self.events = []
        self.replays = {}
        self.manager_actions = []

    @asynccontextmanager
    async def transaction(
        self, user, recorded_identity=None, *, write=False, authorized_until=None, lock_timeout_ms=None
    ):
        async with AsyncSession(self.engine, expire_on_commit=False) as session, session.begin():
            if lock_timeout_ms is not None:
                # SQLite has no lock_timeout; the option is recorded so its order can be checked.
                self.events.append(("lock_timeout", lock_timeout_ms))
            tx = FakeTx(session, self, user)
            tx.eligible_versions, tx.covered = {}, set()
            yield tx


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @sa.event.listens_for(engine.sync_engine, "connect")
    def _char_length(dbapi_connection, _):
        dbapi_connection.create_function("char_length", 1, lambda value: None if value is None else len(value))

    # Jobs, attempts and share links, which delete reads and writes, without their PostgreSQL CHECK constraints.
    metadata = sa.MetaData()
    for table in (
        Job.__table__,
        Attempt.__table__,
        Version.__table__,
        Permission.__table__,
        ShareLink.__table__,
        ActivityEvent.__table__,
    ):
        sa.Table(table.name, metadata, *[column._copy() for column in table.columns])
    sa.Table(
        Application.__tablename__,
        metadata,
        *[Application.__table__.c[name]._copy() for name in ("name", "project_instance_id", "deleted_at")],
    )
    async with engine.begin() as connection:
        for table in (
            UserDB.__table__,
            UserProject.__table__,
            App.__table__,
            Category.__table__,
            Interactions.__table__,
        ):
            await connection.run_sync(table.create)
        await connection.run_sync(metadata.create_all)
        now = datetime.now(timezone.utc)
        for category_id, name in SEEDED_CATEGORIES.items():
            await connection.execute(
                Category.__table__.insert().values(id=category_id, name=name, date=now, update_date=now)
            )
    yield engine
    await engine.dispose()


@pytest.fixture
def repository(engine):
    return FakeRepository(engine)


@pytest.fixture
def catalog(repository, monkeypatch):
    # No directory: nothing in the catalog may ask it anything.
    service = HostedApplicationCatalog(repository, directory=None)

    async def no_covers(tx, apps):
        return set()

    monkeypatch.setattr(service, "_covered", no_covers)
    return service


@pytest_asyncio.fixture
async def people(engine):
    """Persona -> actor; every persona has a ``users`` row and the memberships the access SQL reads."""
    personas = {
        "creator": ("u-creator", {TEAM: False}, {}),
        "padmin": ("u-padmin", {TEAM: True}, {}),
        "member": ("u-member", {TEAM: False}, {}),
        "outsider": ("u-outsider", {OTHER: False}, {}),
        "admin": ("u-admin", {OTHER: False}, {"is_admin": True}),
        "maintainer": ("u-maintainer", {OTHER: False}, {"is_maintainer": True}),
        "oadmin": ("u-oadmin", {OTHER: True}, {}),
        "external": ("u-ext", {TEAM: False}, {"user_type": "external"}),
    }
    actors = {}
    async with engine.begin() as connection:
        for name, (user_id, memberships, flags) in personas.items():
            await connection.execute(
                UserDB.__table__.insert().values(
                    id=user_id,
                    username=name,
                    email=f"{name}@example.com",
                    user_type=flags.get("user_type", "regular"),
                    is_active=True,
                    is_admin=flags.get("is_admin", False),
                    is_maintainer=flags.get("is_maintainer", False),
                    is_auditor=False,
                    auth_source="local",
                    email_verified=False,
                )
            )
            for project, admin in memberships.items():
                await connection.execute(
                    UserProject.__table__.insert().values(
                        id=str(uuid4()), user_id=user_id, project_name=project, is_project_admin=admin, is_default=False
                    )
                )
            user = User(
                id=user_id,
                username=name,
                name=name.title(),
                project_names=list(memberships),
                admin_project_names=[project for project, admin in memberships.items() if admin],
                user_type=flags.get("user_type", "regular"),
            )
            # ENV=local forces is_admin on at construction; the persona decides here.
            user.is_admin = flags.get("is_admin", False)
            user.is_maintainer = flags.get("is_maintainer", False)
            actors[name] = HostedActor(user, None)
    return actors


def request(**changes):
    return AppCreate(**{"name": "Delivery map", "description": "A useful visual", "project": TEAM, **changes})


async def create(catalog, actor, **changes):
    return await catalog.create_app(actor, request(**changes), str(uuid4()))


async def set_app(engine, app_id, **values):
    async with engine.begin() as connection:
        await connection.execute(App.__table__.update().where(App.id == as_uuid(app_id)).values(**values))


async def names(catalog, actor, **filters):
    return [item["name"] for item in (await catalog.list_apps(actor, **filters))["items"]]


# ---- create ----


@pytest.mark.asyncio
async def test_create_in_a_project_the_caller_cannot_access_is_forbidden(catalog, people, repository):
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["outsider"])
    assert error.value.status == 403
    assert repository.events == []


@pytest.mark.asyncio
async def test_external_user_cannot_create(catalog, people):
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["external"])
    assert error.value.status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"is_active": False}, {"deleted_at": datetime(2026, 1, 1)}])
async def test_an_inactive_or_deleted_account_cannot_create(catalog, people, repository, engine, change):
    async with engine.begin() as connection:
        await connection.execute(UserDB.__table__.update().where(UserDB.__table__.c.id == "u-creator").values(**change))
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["creator"])
    assert (error.value.code, error.value.status) == ("ACCOUNT_NOT_SUPPORTED", 403)
    assert repository.events == []


@pytest.mark.asyncio
async def test_create_stores_the_project_and_the_creator(catalog, people, engine):
    created = await create(catalog, people["creator"])
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(created["id"]))
    assert row.project == TEAM
    assert (row.created_by.id, row.created_by.username, row.created_by.name) == ("u-creator", "creator", "Creator")
    assert (row.shared, row.is_global) == (False, False)
    assert "write" in created["user_abilities"] and "capabilities" not in created and "audience" not in created
    assert "can_manage" not in created and "can_launch" not in created
    assert created["publisher"] == {"display_name": "Creator"}


@pytest.mark.asyncio
async def test_create_shared_with_the_project_shows_the_app_to_members(catalog, people, engine):
    created = await create(catalog, people["creator"], shared=True)
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(created["id"]))
    assert (row.shared, row.is_global) == (True, False)
    opened = await catalog.get_app(people["member"], created["id"])
    assert opened["user_abilities"] == ["read"]
    assert await names(catalog, people["member"], scope="project") == ["Delivery map"]


@pytest.mark.asyncio
async def test_create_with_shared_off_keeps_the_app_private(catalog, people):
    await create(catalog, people["creator"], shared=False)
    assert await names(catalog, people["member"], scope="project") == []


@pytest.mark.asyncio
async def test_create_shared_in_a_project_the_caller_cannot_access_is_forbidden(catalog, people, repository):
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["outsider"], shared=True)
    assert error.value.status == 403
    assert repository.events == []


@pytest.mark.asyncio
async def test_create_locks_the_creator_quota_before_the_idempotency_lookup(catalog, people, repository):
    await create(catalog, people["creator"])
    assert repository.events == [("lock_quota", "u-creator"), ("operation", "app.create")]


@pytest.mark.asyncio
async def test_two_creates_with_one_key_return_one_app(catalog, people):
    key = str(uuid4())
    first = await catalog.create_app(people["creator"], request(), key)
    again = await catalog.create_app(people["creator"], request(), key)
    assert first == again
    assert len(await names(catalog, people["creator"], scope="mine")) == 1


@pytest.mark.asyncio
async def test_application_count_is_capped_per_creator(catalog, people, monkeypatch):
    from codemie.service.hosted_applications import catalog as catalog_module

    monkeypatch.setattr(catalog_module, "MAX_APPLICATIONS_PER_OWNER", 1)
    await create(catalog, people["creator"])
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["creator"])
    assert (error.value.code, error.value.status) == ("APPLICATION_LIMIT", 409)
    await create(catalog, people["padmin"])


# ---- categories (create) ----


@pytest.mark.asyncio
async def test_create_without_categories_defaults_to_an_empty_list(catalog, people):
    created = await create(catalog, people["creator"])
    assert created["categories"] == []


@pytest.mark.asyncio
async def test_create_with_existing_categories_stores_and_replies_with_their_names_in_sent_order(
    catalog, people, engine
):
    created = await create(catalog, people["creator"], categories=[CATEGORY_B, CATEGORY_A])
    assert created["categories"] == [
        {"id": CATEGORY_B, "name": "Category B"},
        {"id": CATEGORY_A, "name": "Category A"},
    ]
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(created["id"]))
    assert row.categories == [CATEGORY_B, CATEGORY_A]


@pytest.mark.asyncio
async def test_create_with_an_unknown_category_fails_and_creates_no_app_row(catalog, people, engine):
    with pytest.raises(HostedApplicationError) as error:
        await create(catalog, people["creator"], categories=[CATEGORY_A, "missing"])
    assert (error.value.code, error.value.status) == (INVALID_CATEGORIES, 422)
    async with AsyncSession(engine) as session:
        count = await session.scalar(sa.select(sa.func.count()).select_from(App.__table__))
    assert count == 0


@pytest.mark.asyncio
async def test_create_without_categories_keeps_the_operation_payload_free_of_a_categories_key(
    catalog, people, repository
):
    """Old clients that never send ``categories`` must not get a new idempotency digest for the same body."""
    await create(catalog, people["creator"])
    assert "categories" not in repository.last_payload


@pytest.mark.asyncio
async def test_create_with_categories_keeps_them_in_the_operation_payload(catalog, people, repository):
    await create(catalog, people["creator"], categories=[CATEGORY_A])
    assert repository.last_payload["categories"] == [CATEGORY_A]


@pytest.mark.asyncio
async def test_delete_leaves_shared_and_is_global_alone(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True, is_global=True)
    await catalog.delete(people["creator"], app["id"], app["etag"], str(uuid4()))
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(app["id"]))
    # Only PATCH changes ``shared`` and only /marketplace/* changes ``is_global``; the lifecycle state ends access.
    assert (row.lifecycle_state, row.shared, row.is_global) == ("purging", True, True)


@pytest.mark.asyncio
async def test_delete_asks_the_manager_rule_for_delete(catalog, people, repository):
    """The delete path asks ``manageable(DELETE)``, so a future WRITE grant term cannot imply delete (AR-3)."""
    app = await create(catalog, people["creator"])
    repository.manager_actions.clear()
    await catalog.delete(people["creator"], app["id"], app["etag"], str(uuid4()))
    assert repository.manager_actions == [Action.DELETE]


# ---- open by id ----


@pytest.mark.asyncio
async def test_shared_off_hides_the_app_from_members_and_on_shows_it(catalog, people):
    app = await create(catalog, people["creator"])
    with pytest.raises(HostedApplicationError) as error:
        await catalog.get_app(people["member"], app["id"])
    assert error.value.status == 404
    assert await names(catalog, people["member"], scope="project") == []

    patched = await catalog.patch_app(people["creator"], app["id"], AppPatch(shared=True), app["etag"], str(uuid4()))
    opened = await catalog.get_app(people["member"], app["id"])
    assert opened["id"] == app["id"] and opened["user_abilities"] == ["read"]
    assert await names(catalog, people["member"], scope="project") == ["Delivery map"]

    await catalog.patch_app(people["creator"], app["id"], AppPatch(shared=False), patched["etag"], str(uuid4()))
    assert await names(catalog, people["member"], scope="project") == []


@pytest.mark.asyncio
async def test_a_shared_app_without_an_active_version_still_returns_details(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True)
    opened = await catalog.get_app(people["member"], app["id"])
    assert opened["name"] == "Delivery map"
    assert opened["has_active_version"] is False


@pytest.mark.asyncio
async def test_managers_open_an_unshared_app_and_outsiders_never_do(catalog, people):
    app = await create(catalog, people["creator"])
    for persona in ("creator", "padmin", "admin"):
        assert "write" in (await catalog.get_app(people[persona], app["id"]))["user_abilities"]
    for persona in ("member", "outsider", "external"):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.get_app(people[persona], app["id"])
        assert error.value.status == 404


@pytest.mark.asyncio
async def test_suspended_app_is_open_to_managers_and_not_to_viewers(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True, security_state="suspended")
    assert (await catalog.get_app(people["padmin"], app["id"]))["id"] == app["id"]
    with pytest.raises(HostedApplicationError):
        await catalog.get_app(people["member"], app["id"])


@pytest.mark.asyncio
async def test_a_purging_application_is_not_found_by_id(catalog, people, engine):
    from datetime import datetime, timezone

    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], lifecycle_state="purging", deleted_at=datetime.now(timezone.utc))
    with pytest.raises(HostedApplicationError) as error:
        await catalog.get_app(people["creator"], app["id"])
    assert error.value.status == 404


# ---- lists ----


@pytest.mark.asyncio
async def test_project_admin_lists_the_projects_unshared_apps(catalog, people):
    await create(catalog, people["creator"], name="Private one")
    assert await names(catalog, people["padmin"], scope="project") == ["Private one"]
    assert await names(catalog, people["member"], scope="project") == []


@pytest.mark.asyncio
async def test_platform_admin_opens_and_lists_every_projects_apps_private_ones_included(catalog, people):
    app = await create(catalog, people["creator"], name="Private elsewhere")  # not shared; the admin is no member
    assert (await catalog.get_app(people["admin"], app["id"]))["id"] == app["id"]
    assert await names(catalog, people["admin"], scope="project") == ["Private elsewhere"]
    assert await names(catalog, people["admin"], scope="mine") == []


@pytest.mark.asyncio
async def test_mine_lists_only_what_the_caller_created(catalog, people):
    await create(catalog, people["creator"], name="Mine")
    await create(catalog, people["padmin"], name="Theirs")
    assert await names(catalog, people["creator"], scope="mine") == ["Mine"]
    assert await names(catalog, people["padmin"], scope="mine") == ["Theirs"]


@pytest.mark.asyncio
async def test_marketplace_lists_global_apps_for_internal_users_only(catalog, people, engine):
    shown = await create(catalog, people["creator"], name="On the marketplace")
    await create(catalog, people["creator"], name="Not published")
    await set_app(engine, shown["id"], is_global=True)
    for persona in ("outsider", "member", "admin"):
        assert await names(catalog, people[persona], scope="marketplace") == ["On the marketplace"]
    assert await names(catalog, people["external"], scope="marketplace") == []
    await set_app(engine, shown["id"], security_state="suspended")
    assert await names(catalog, people["outsider"], scope="marketplace") == []


@pytest.mark.asyncio
async def test_a_project_move_changes_which_members_see_the_app(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True)
    await set_app(engine, app["id"], project=OTHER)
    assert await names(catalog, people["member"], scope="project") == []
    assert await names(catalog, people["outsider"], scope="project") == ["Delivery map"]


@pytest.mark.asyncio
async def test_list_rejects_removed_options_and_scopes(catalog, people):
    actor = people["creator"]
    for scope in ("explore", "trash"):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.list_apps(actor, scope=scope)
        assert error.value.code == "INVALID_FILTER"
    for option in ("audience", "publication_state"):
        with pytest.raises(TypeError):
            await catalog.list_apps(actor, **{option: "private"})


@pytest.mark.asyncio
async def test_search_is_literal_and_cursor_is_actor_and_filter_bound(catalog, people):
    actor = people["creator"]
    for name in ("100% plan", "Other plan", "100_ideas"):
        await create(catalog, actor, name=name)
    assert await names(catalog, actor, q="%") == ["100% plan"]
    assert await names(catalog, actor, q="_") == ["100_ideas"]
    page = await catalog.list_apps(actor, limit=1)
    assert len(page["items"]) == 1 and page["next_cursor"]
    second = await catalog.list_apps(actor, limit=1, cursor=page["next_cursor"])
    assert second["items"][0]["id"] != page["items"][0]["id"]
    with pytest.raises(HostedApplicationError):
        await catalog.list_apps(people["padmin"], limit=1, cursor=page["next_cursor"])
    with pytest.raises(HostedApplicationError):
        await catalog.list_apps(actor, limit=1, q="different", cursor=page["next_cursor"])


@pytest.mark.asyncio
async def test_project_and_created_by_narrow_every_scope(catalog, people, engine):
    team = await create(catalog, people["creator"], name="Team app")
    other = await create(catalog, people["outsider"], name="Other app", project=OTHER)
    padmin = await create(catalog, people["padmin"], name="Padmin app")
    for app in (team, other, padmin):
        await set_app(engine, app["id"], shared=True, is_global=True)
    viewer = people["admin"]
    assert await names(catalog, viewer, scope="marketplace", project=[TEAM]) == ["Padmin app", "Team app"]
    assert await names(catalog, viewer, scope="marketplace", project=[OTHER, TEAM], created_by="Creator") == [
        "Team app"
    ]
    assert await names(catalog, viewer, scope="marketplace", created_by="Outsider") == ["Other app"]
    assert await names(catalog, people["member"], scope="project", created_by="Padmin") == ["Padmin app"]
    assert await names(catalog, people["member"], scope="project", project=[OTHER]) == []
    assert await names(catalog, people["creator"], scope="mine", project=TEAM) == ["Team app"]
    assert await names(catalog, people["creator"], scope="mine", created_by="Padmin") == []


@pytest.mark.asyncio
async def test_shared_and_status_describe_the_callers_own_apps(catalog, people, engine):
    actor = people["creator"]
    await create(catalog, actor, name="Private")
    by_name = await create(catalog, actor, name="People")
    in_project = await create(catalog, actor, name="Project")
    published = await create(catalog, actor, name="Published")
    await grant_row(engine, by_name["id"], "u-outsider")
    await set_app(engine, in_project["id"], shared=True, active_version_id=uuid4())
    await set_app(engine, published["id"], is_global=True, active_version_id=uuid4())
    assert await names(catalog, actor, shared="private") == ["Private"]
    assert await names(catalog, actor, shared="people") == ["People"]
    assert await names(catalog, actor, shared="project") == ["Project"]
    assert await names(catalog, actor, status="draft") == ["People", "Private"]
    assert await names(catalog, actor, status="published") == ["Published"]
    assert await names(catalog, actor, status="unpublished") == ["Project"]
    assert await names(catalog, actor, shared="private", status="draft") == ["Private"]
    # Published before any version is active (allowed, CORE-15): Published only, never Draft as well (S-22).
    early = await create(catalog, actor, name="Early")
    await set_app(engine, early["id"], is_global=True)
    assert await names(catalog, actor, status="draft") == ["People", "Private"]
    assert await names(catalog, actor, status="published") == ["Early", "Published"]
    assert await names(catalog, actor, status="unpublished") == ["Project"]
    # A grant of an account that can no longer sign in is not live, so the app counts as private again.
    async with engine.begin() as connection:
        await connection.execute(UserDB.__table__.update().where(UserDB.id == "u-outsider").values(is_active=False))
    assert await names(catalog, actor, shared="people") == []
    assert await names(catalog, actor, shared="private") == ["People", "Private"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters",
    [
        {"shared": "anyone"},
        {"status": "deleted"},
        {"scope": "project", "shared": "private"},
        {"scope": "marketplace", "status": "published"},
        {"scope": "shared", "status": "draft"},
        {"project": [f"p{i}" for i in range(51)]},
        {"project": ["x" * 201]},
        {"project": [1]},
        {"created_by": "x" * 201},
    ],
)
async def test_list_rejects_malformed_project_creator_sharing_and_status_filters(catalog, people, filters):
    with pytest.raises(HostedApplicationError) as error:
        await catalog.list_apps(people["creator"], **filters)
    assert error.value.code == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_the_cursor_is_bound_to_project_creator_sharing_and_status(catalog, people):
    actor = people["creator"]
    for name in ("One", "Two"):
        await create(catalog, actor, name=name)
    filters = {"project": [TEAM], "created_by": "Creator", "shared": "private", "status": "draft"}
    page = await catalog.list_apps(actor, limit=1, **filters)
    assert page["next_cursor"]
    # Order and blanks of the project list do not change the binding.
    same = {**filters, "project": ["", TEAM, TEAM]}
    assert len((await catalog.list_apps(actor, limit=1, cursor=page["next_cursor"], **same))["items"]) == 1
    for change in ({"project": [OTHER]}, {"created_by": "Padmin"}, {"shared": "people"}, {"status": "published"}):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.list_apps(actor, limit=1, cursor=page["next_cursor"], **{**filters, **change})
        assert error.value.code == "INVALID_CURSOR"


@pytest.mark.asyncio
async def test_creators_are_those_of_the_apps_the_caller_may_list(catalog, people, engine):
    team = await create(catalog, people["creator"], name="Team app")
    hidden = await create(catalog, people["outsider"], name="Hidden", project=OTHER)
    padmin = await create(catalog, people["padmin"], name="Padmin app")
    await set_app(engine, team["id"], shared=True)
    await set_app(engine, padmin["id"], shared=True)

    def ids(rows):
        return [row["id"] for row in rows]

    member = people["member"]
    assert ids(await catalog.list_creators(member)) == ["u-creator", "u-padmin"]
    assert ids(await catalog.list_creators(member, scope="mine")) == []
    assert ids(await catalog.list_creators(people["creator"], scope="mine")) == ["u-creator"]
    assert await catalog.list_creators(people["creator"], scope="mine") == [
        {"id": "u-creator", "username": "creator", "name": "Creator"}
    ]
    # Apps the caller cannot list give no creators: the outsider's, until it is in the Marketplace.
    assert "u-outsider" not in ids(await catalog.list_creators(member))
    await set_app(engine, hidden["id"], is_global=True)
    assert "u-outsider" in ids(await catalog.list_creators(member, scope="marketplace"))
    with pytest.raises(HostedApplicationError) as error:
        await catalog.list_creators(member, scope="trash")
    assert error.value.code == "INVALID_FILTER"


# ---- category filter ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    [
        [f"c{index}" for index in range(MAX_CATEGORY_FILTERS + 1)],
        ["x" * 257],
        [1],
    ],
)
async def test_list_rejects_malformed_category_filters(catalog, people, category):
    with pytest.raises(HostedApplicationError) as error:
        await catalog.list_apps(people["creator"], category=category)
    assert error.value.code == "INVALID_FILTER"


async def project_with_published_and_private_apps(catalog, people, engine):
    """Two private apps and one published app in one project; returns the published app's name."""
    for name in ("Private one", "Private two"):
        await create(catalog, people["creator"], name=name)
    published = await create(catalog, people["creator"], name="Published")
    await set_app(engine, published["id"], is_global=True)
    return published["name"]


@pytest.mark.asyncio
async def test_is_global_false_excludes_published_apps_from_the_project_scope(catalog, people, engine):
    """``scope=project`` stays wide for an admin (a published app is listed) until the page sends ``is_global=false``."""
    await project_with_published_and_private_apps(catalog, people, engine)
    admin = people["admin"]
    assert sorted(await names(catalog, admin, scope="project")) == ["Private one", "Private two", "Published"]
    assert sorted(await names(catalog, admin, scope="project", is_global=None)) == [
        "Private one",
        "Private two",
        "Published",
    ]
    assert sorted(await names(catalog, admin, scope="project", is_global=False)) == ["Private one", "Private two"]
    assert await names(catalog, admin, scope="project", is_global=True) == ["Published"]


@pytest.mark.asyncio
async def test_is_global_narrows_the_marketplace_scope_too(catalog, people, engine):
    await project_with_published_and_private_apps(catalog, people, engine)
    admin = people["admin"]
    assert await names(catalog, admin, scope="marketplace", is_global=False) == []
    assert await names(catalog, admin, scope="marketplace", is_global=True) == ["Published"]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_global", ["x", "false", 0, 1, []])
async def test_list_rejects_a_non_boolean_is_global(catalog, people, is_global):
    with pytest.raises(HostedApplicationError) as error:
        await catalog.list_apps(people["creator"], is_global=is_global)
    assert error.value.code == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_a_cursor_is_bound_to_is_global(catalog, people, engine):
    await project_with_published_and_private_apps(catalog, people, engine)
    admin = people["admin"]
    page = await catalog.list_apps(admin, scope="project", is_global=False, limit=1, sort="created_desc")
    assert len(page["items"]) == 1 and page["next_cursor"]
    for replay in ({}, {"is_global": True}):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.list_apps(
                admin, scope="project", limit=1, sort="created_desc", cursor=page["next_cursor"], **replay
            )
        assert error.value.code == "INVALID_CURSOR"
    second = await catalog.list_apps(
        admin, scope="project", is_global=False, limit=1, sort="created_desc", cursor=page["next_cursor"]
    )
    assert len(second["items"]) == 1 and second["items"][0]["id"] != page["items"][0]["id"]
    assert second["next_cursor"] is None


@pytest.mark.asyncio
async def test_a_cursor_minted_without_is_global_carries_no_is_global_key(catalog, people, engine):
    """Cursors issued before the filter existed keep working: the key joins the scope only when one is sent."""
    await project_with_published_and_private_apps(catalog, people, engine)
    admin = people["admin"]
    page = await catalog.list_apps(admin, scope="project", limit=1, sort="created_desc")
    assert page["next_cursor"]
    legacy = {
        "actor": admin.principal_id,
        "scope": "project",
        "q": "",
        "artifact": None,
        "version_state": None,
        "project": [],
        "created_by": None,
        "shared": None,
        "status": None,
        "sort": "created_desc",
    }
    assert decode_cursor(page["next_cursor"], legacy, catalog.repository.secret)["id"]
    second = await catalog.list_apps(
        admin, scope="project", is_global=None, limit=1, sort="created_desc", cursor=page["next_cursor"]
    )
    assert len(second["items"]) == 1


def test_list_filters_add_an_is_global_term_only_when_it_is_set():
    """Set means ``is not None``: ``False`` adds ``is_global IS false``, it is never read as unset."""
    from sqlalchemy.dialects import postgresql

    from codemie.service.hosted_applications.catalog import list_filters

    apps = App.__table__
    dialect = postgresql.dialect()

    def sql(terms):
        return [str(term.compile(dialect=dialect)) for term in terms]

    assert sql(list_filters(apps, is_global=False)) == sql([apps.c.is_global.is_(False)])
    assert sql(list_filters(apps, is_global=True)) == sql([apps.c.is_global.is_(True)])
    assert sql(list_filters(apps)) == []
    assert sql(list_filters(apps, is_global=None)) == []
    assert sql(list_filters(apps, is_global=False)) != sql(list_filters(apps, is_global=True))


# The behaviour of the filter itself runs on real PostgreSQL: SQLite has no JSONB ``@>`` containment.


@pytest_asyncio.fixture
async def live(database):
    """A real-PostgreSQL catalog over the directory ``conftest.py``'s ``database`` fixture.

    The ``catalog`` fixture above runs the list SQL on in-memory SQLite, which has no JSONB containment, so the
    category filter's own behaviour is exercised here. The seeded principals and categories are the directory
    conftest's.
    """
    engine, _ = database

    @asynccontextmanager
    async def sessions():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    repository = HostedApplicationRepository(sessions, secret=b"s" * 48, quota_bytes=2 * 1024**3)
    return HostedApplicationCatalog(repository, directory=None), engine


async def live_app(service, actor, name, **changes):
    request = AppCreate(name=name, description="A useful visual", project=PROJECT, **changes)
    return await service.create_app(actor, request, str(uuid4()))


async def listed(service, actor, **filters):
    """Names of the listed applications, sorted: these tests assert membership, not the sort order."""
    return sorted(item["name"] for item in (await service.list_apps(actor, **filters))["items"])


CATEGORISED = (
    ("Both", [CATEGORY_A, CATEGORY_B]),
    ("Only A", [CATEGORY_A]),
    ("Only B", [CATEGORY_B]),
    ("Uncategorized", []),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["mine", "project", "marketplace", "shared"])
async def test_the_category_filter_keeps_any_of_the_named_ids_in_every_scope(live, identity, scope):
    service, engine = live
    viewer = identity("owner")
    creator = viewer if scope == "mine" else identity("other-owner")
    for name, categories in CATEGORISED:
        app = await live_app(service, creator, name, categories=categories)
        if scope == "project":
            await set_app(engine, app["id"], shared=True)
        elif scope == "marketplace":
            await set_app(engine, app["id"], is_global=True)
        elif scope == "shared":
            await grant_row(engine, app["id"], viewer.user.id)
    assert await listed(service, viewer, scope=scope) == ["Both", "Only A", "Only B", "Uncategorized"]
    assert await listed(service, viewer, scope=scope, category=[CATEGORY_A]) == ["Both", "Only A"]
    assert await listed(service, viewer, scope=scope, category=[CATEGORY_B]) == ["Both", "Only B"]
    # Any-of, never all-of; an application carrying no category is out under any selection.
    assert await listed(service, viewer, scope=scope, category=[CATEGORY_A, CATEGORY_B]) == [
        "Both",
        "Only A",
        "Only B",
    ]


@pytest.mark.asyncio
async def test_the_category_filter_combines_with_the_project_filter(live, identity):
    service, engine = live
    owner = identity("owner")
    here = await live_app(service, owner, "Here", categories=[CATEGORY_A])
    elsewhere = await live_app(service, owner, "Elsewhere", categories=[CATEGORY_A])
    await set_app(engine, here["id"], is_global=True)
    await set_app(engine, elsewhere["id"], is_global=True, project=OTHER)
    viewer = identity("viewer")
    assert await listed(service, viewer, scope="marketplace", category=[CATEGORY_A]) == ["Elsewhere", "Here"]
    assert await listed(service, viewer, scope="marketplace", category=[CATEGORY_A], project=[PROJECT]) == ["Here"]
    assert await listed(service, viewer, scope="marketplace", category=[CATEGORY_B], project=[PROJECT]) == []


@pytest.mark.asyncio
async def test_an_unknown_category_id_is_refused_even_when_a_cursor_is_sent(live, identity):
    """The ids are checked against ``categories`` before the cursor is opened, so the filter's error wins."""
    service, _ = live
    owner = identity("owner")
    for name in ("One", "Two"):
        await live_app(service, owner, name, categories=[CATEGORY_A])
    page = await service.list_apps(owner, limit=1, category=[CATEGORY_A])
    assert page["next_cursor"]
    for category in ([CATEGORY_A, "missing"], ["missing"]):
        with pytest.raises(HostedApplicationError) as error:
            await service.list_apps(owner, limit=1, category=category, cursor=page["next_cursor"])
        assert error.value.code == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_a_cursor_is_bound_to_the_category_selection(live, identity):
    service, _ = live
    owner = identity("owner")
    for name in ("One", "Two"):
        await live_app(service, owner, name, categories=[CATEGORY_A, CATEGORY_B])
    page = await service.list_apps(owner, limit=1, category=[CATEGORY_A])
    assert page["next_cursor"]
    same = await service.list_apps(owner, limit=1, category=[CATEGORY_A], cursor=page["next_cursor"])
    assert len(same["items"]) == 1
    with pytest.raises(HostedApplicationError) as error:
        await service.list_apps(owner, limit=1, category=[CATEGORY_A, CATEGORY_B], cursor=page["next_cursor"])
    assert error.value.code == "INVALID_CURSOR"


@pytest.mark.asyncio
async def test_paging_one_category_selection_repeats_and_skips_nothing(live, identity):
    service, _ = live
    owner = identity("owner")
    wanted = set()
    for index in range(5):
        wanted.add((await live_app(service, owner, f"Wanted {index}", categories=[CATEGORY_A]))["id"])
        await live_app(service, owner, f"Other {index}", categories=[CATEGORY_B])
    seen, cursor = [], None
    for _ in range(len(wanted) + 1):
        page = await service.list_apps(owner, limit=2, category=[CATEGORY_A], cursor=cursor)
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert cursor is None and len(seen) == len(set(seen)) and set(seen) == wanted


@pytest.mark.asyncio
async def test_a_cursor_minted_without_a_category_filter_carries_no_category_key(live, identity):
    """Cursors issued before this filter existed keep working: the key joins the scope only when one is sent."""
    service, _ = live
    owner = identity("owner")
    for name in ("One", "Two"):
        await live_app(service, owner, name)
    page = await service.list_apps(owner, limit=1)
    legacy = {
        "actor": "owner",
        "scope": "mine",
        "q": "",
        "artifact": None,
        "version_state": None,
        "project": [],
        "created_by": None,
        "shared": None,
        "status": None,
        "sort": "updated_desc",
    }
    assert decode_cursor(page["next_cursor"], legacy, service.repository.secret)["id"]
    for category in (None, []):
        second = await service.list_apps(owner, limit=1, category=category, cursor=page["next_cursor"])
        assert len(second["items"]) == 1


@pytest.mark.asyncio
async def test_the_unfiltered_marketplace_still_lists_a_published_app_without_categories(live, identity):
    """Applications published before this feature carry ``[]``; only a category filter may hide them."""
    service, engine = live
    legacy = await live_app(service, identity("owner"), "Legacy")
    await set_app(engine, legacy["id"], is_global=True)
    viewer = identity("viewer")
    assert await listed(service, viewer, scope="marketplace") == ["Legacy"]
    assert await listed(service, viewer, scope="marketplace", category=[CATEGORY_A]) == []


# ---- the lists behind a category's counts hold the same apps as the counts (real PostgreSQL) ----


async def add_admin(engine, identity):
    """A platform admin whose ``users`` row is eligible (active, regular): the list reads that row, not the token.

    A row that is not eligible gives an empty list for an admin, which the equality tests would read as "0 = 0";
    they therefore also assert the list is not empty whenever the count is above zero.
    """
    async with engine.begin() as connection:
        await connection.execute(
            UserDB.__table__.insert().values(
                id="admin",
                username="admin",
                email="admin@example.com",
                user_type="regular",
                is_active=True,
                is_admin=True,
                is_maintainer=False,
                is_auditor=False,
                auth_source="local",
                email_verified=False,
            )
        )
        await connection.execute(
            UserProject.__table__.insert().values(
                id=uuid4().hex, user_id="admin", project_name=PROJECT, is_project_admin=False, is_default=False
            )
        )
    actor = identity("admin")
    actor.user.is_admin = True  # ENV=local forces it on at construction; the fixture's factory turns it off
    return actor


async def hosted_counts(engine, category_id):
    """(marketplace, project) hosted-app counts of one category, from the public ``count_category_usage``.

    ``count_category_usage`` also counts assistants and workflows, so their (empty) tables are created beside the
    hosted schema first; the hosted numbers are then read off the same result the category endpoints serve.
    """

    def count(sync):
        for table in (Assistant.__table__, WorkflowConfig.__table__):
            table.create(sync, checkfirst=True)
        with Session(bind=sync) as session:
            usage = category_usage.count_category_usage(session, [category_id])[category_id]
        return usage.marketplace_hosted_apps, usage.project_hosted_apps

    async with engine.begin() as connection:
        return await connection.run_sync(count)


async def all_ids(service, actor, **filters):
    """Every id of a list, following ``next_cursor``; ``created_desc`` because the default sort key is mutable."""
    ids, cursor = [], None
    for _ in range(50):
        page = await service.list_apps(actor, limit=2, sort="created_desc", cursor=cursor, **filters)
        ids += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return ids
    raise AssertionError("the list did not end")


def seeded_actor(principal):
    """A seeded principal as an actor, for helpers that cannot request the ``identity`` fixture."""
    now = datetime.now(timezone.utc)
    sign_in = VerifiedIdentityContext(
        principal, "local_jwt", now - timedelta(seconds=10), now + timedelta(hours=1), b"a" * 32
    )
    user = User(id=principal, username=principal, name=principal, project_names=[PROJECT])
    user.is_admin = False
    return HostedActor(user, sign_in)


async def categorised_apps(service, engine, *, published, private, uncategorised=1):
    """``published`` marketplace apps and ``private`` project apps in category A, plus uncategorised ones."""
    creator = seeded_actor("other-owner")
    made = {"published": [], "private": []}
    for index in range(published):
        app = await live_app(service, creator, f"Published {index}", categories=[CATEGORY_A])
        await set_app(engine, app["id"], is_global=True)
        made["published"].append(app["id"])
    for index in range(private):
        app = await live_app(service, creator, f"Private {index}", categories=[CATEGORY_A])
        made["private"].append(app["id"])
    for index in range(uncategorised):
        await live_app(service, creator, f"Uncategorised {index}")
    return made


@pytest.mark.asyncio
async def test_marketplace_list_equals_marketplace_count(live, identity):
    service, engine = live
    admin = await add_admin(engine, identity)
    made = await categorised_apps(service, engine, published=3, private=2)
    marketplace, _ = await hosted_counts(engine, CATEGORY_A)
    listed_ids = await all_ids(service, admin, scope="marketplace", category=[CATEGORY_A])
    assert marketplace == 3 and listed_ids, "an ineligible admin row would give an empty list"
    assert len(listed_ids) == marketplace and set(listed_ids) == set(made["published"])


@pytest.mark.asyncio
async def test_project_list_with_is_global_false_equals_project_count(live, identity):
    service, engine = live
    admin = await add_admin(engine, identity)
    made = await categorised_apps(service, engine, published=3, private=2)
    _, project = await hosted_counts(engine, CATEGORY_A)
    listed_ids = await all_ids(service, admin, scope="project", is_global=False, category=[CATEGORY_A])
    assert project == 2 and listed_ids, "an ineligible admin row would give an empty list"
    assert len(listed_ids) == project and set(listed_ids) == set(made["private"])
    # A published app is in neither this list nor the project count.
    assert not set(listed_ids) & set(made["published"])
    # Without is_global the project scope stays wide for an admin (CORE-18): published apps are listed too.
    wide = await all_ids(service, admin, scope="project", category=[CATEGORY_A])
    assert set(wide) == set(made["private"]) | set(made["published"])


@pytest.mark.asyncio
async def test_deleted_apps_are_in_no_list_and_no_count(live, identity):
    service, engine = live
    admin = await add_admin(engine, identity)
    made = await categorised_apps(service, engine, published=1, private=1)
    gone = []
    for name, is_global in (("Gone private", False), ("Gone published", True)):
        app = await live_app(service, seeded_actor("other-owner"), name, categories=[CATEGORY_A])
        # A purging app keeps its category ids until the purge clears the row.
        await set_app(
            engine, app["id"], is_global=is_global, lifecycle_state="purging", deleted_at=datetime.now(timezone.utc)
        )
        gone.append(app["id"])
    assert await hosted_counts(engine, CATEGORY_A) == (1, 1)
    marketplace = await all_ids(service, admin, scope="marketplace", category=[CATEGORY_A])
    project = await all_ids(service, admin, scope="project", is_global=False, category=[CATEGORY_A])
    assert marketplace == made["published"] and project == made["private"]
    assert not set(gone) & (set(marketplace) | set(project))


@pytest.mark.asyncio
async def test_a_deleted_category_id_is_refused_as_an_invalid_filter(live, identity):
    """An id that no longer exists in ``categories`` is a malformed filter on a hosted list, answered 422
    ``INVALID_FILTER`` (the plan and spec say 400; ``HostedApplicationError`` defaults to 422). The workflow list
    answers an empty 200 instead; the difference is reported, not changed here."""
    service, engine = live
    admin = await add_admin(engine, identity)
    with pytest.raises(HostedApplicationError) as error:
        await service.list_apps(admin, scope="project", is_global=False, category=["missing"])
    assert error.value.code == "INVALID_FILTER" and error.value.status == 422


@pytest.mark.asyncio
async def test_is_global_is_not_null_on_hosted_apps(live):
    """AC6: the usage count reads ``is_global IS TRUE`` and the list reads ``is_global IS false``; neither would
    see a NULL, so the column must not hold one."""
    _, engine = live
    app = await live_app(live[0], seeded_actor("owner"), "Never null")
    with pytest.raises(IntegrityError):
        await set_app(engine, app["id"], is_global=None)


# ---- no moderation scope (S-28, supersedes S-20) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", ["admin", "creator"])
async def test_there_is_no_moderation_scope(catalog, people, persona):
    """No Moderation tab: suspend, reinstate and link revoke stay in the app's actions, found by the app's URL."""
    for call in (
        catalog.list_apps(people[persona], scope="moderation"),
        catalog.list_creators(people[persona], scope="moderation"),
    ):
        with pytest.raises(HostedApplicationError) as error:
            await call
        assert error.value.code == "INVALID_FILTER"


def test_the_list_takes_no_security_state_filter():
    import inspect

    from codemie.rest_api.routers import hosted_applications as router

    assert "security_state" not in inspect.signature(HostedApplicationCatalog.list_apps).parameters
    assert "security_state" not in inspect.signature(router.catalog).parameters
    assert not hasattr(catalog_module, "MODERATION_SCOPE") and not hasattr(catalog_module, "SECURITY_FILTERS")


@pytest.mark.asyncio
async def test_an_admin_finds_and_opens_a_suspended_app_of_another_project(catalog, people, engine):
    other = await create(catalog, people["creator"], name="Team suspended")  # the admin is not a TEAM member
    await set_app(engine, other["id"], security_state="suspended")
    assert "Team suspended" in await names(catalog, people["admin"], scope="project")
    detail = await catalog.get_app(people["admin"], other["id"])
    assert detail["suspended"] is True and "write" in detail["user_abilities"]


# ---- patch ----


@pytest.mark.asyncio
async def test_shared_on_and_a_move_are_refused_while_suspended_but_shared_off_is_allowed(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=False, security_state="suspended")
    etag = app["etag"]
    for change in ({"shared": True}, {"project": TEAM + "-moved"}):
        actor = people["admin"]  # a platform admin has access to any project
        with pytest.raises(HostedApplicationError) as error:
            await catalog.patch_app(actor, app["id"], AppPatch(**change), etag, str(uuid4()))
        assert (error.value.code, error.value.status) == ("APP_SUSPENDED", 409)
    await set_app(engine, app["id"], shared=True)
    off = await catalog.patch_app(people["creator"], app["id"], AppPatch(shared=False), etag, str(uuid4()))
    assert off["revision"] == 2


@pytest.mark.asyncio
async def test_an_edit_that_resends_an_unchanged_shared_true_is_allowed_while_suspended(catalog, people, engine):
    """CR-013: only a real share-on transition is gated; a full-form edit re-sends ``shared=true``."""
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True, security_state="suspended")
    patched = await catalog.patch_app(
        people["creator"], app["id"], AppPatch(name="Renamed", shared=True), app["etag"], str(uuid4())
    )
    assert (patched["name"], patched["revision"]) == ("Renamed", 2)


@pytest.mark.asyncio
async def test_a_move_needs_access_to_the_target_project(catalog, people):
    app = await create(catalog, people["padmin"])
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["padmin"], app["id"], AppPatch(project=OTHER), app["etag"], str(uuid4()))
    assert error.value.status == 403


@pytest.mark.asyncio
async def test_a_move_changes_the_project_and_keeps_the_access_revision(catalog, people, engine):
    app = await create(catalog, people["admin"])
    moved = await catalog.patch_app(people["admin"], app["id"], AppPatch(project=OTHER), app["etag"], str(uuid4()))
    assert moved["revision"] == 2
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(app["id"]))
    # Only delete and purge bump the access revision; the gateway re-evaluates the rule on every request.
    assert (row.project, row.access_revision) == (OTHER, 1)


@pytest.mark.asyncio
async def test_project_members_cannot_patch(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], shared=True)
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["member"], app["id"], AppPatch(name="Renamed"), app["etag"], str(uuid4()))
    assert error.value.status == 404


@pytest.mark.asyncio
async def test_patch_replays_by_key_and_checks_the_revision(catalog, people):
    app = await create(catalog, people["creator"])
    key = str(uuid4())
    updated = await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Updated"), app["etag"], key)
    assert updated["revision"] == 2 and updated["name"] == "Updated"
    assert await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Updated"), app["etag"], key) == updated
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Again"), app["etag"], str(uuid4()))
    assert error.value.code == "REVISION_CONFLICT"


def test_patch_request_accepts_project_and_shared_and_rejects_nulls():
    assert AppPatch(project="team-a").project == "team-a"
    assert AppPatch(shared=False).shared is False
    for bad in ({}, {"shared": None}, {"project": None}, {"shared": "yes"}):
        with pytest.raises(ValueError):
            AppPatch(**bad)
    with pytest.raises(ValueError):
        AppCreate(name="n", description="d")


# ---- categories (patch) ----


@pytest.mark.asyncio
async def test_patch_stores_sent_categories_and_replies_with_their_names_in_sent_order(catalog, people):
    app = await create(catalog, people["creator"])
    patched = await catalog.patch_app(
        people["creator"], app["id"], AppPatch(categories=[CATEGORY_B, CATEGORY_A]), app["etag"], str(uuid4())
    )
    assert patched["categories"] == [
        {"id": CATEGORY_B, "name": "Category B"},
        {"id": CATEGORY_A, "name": "Category A"},
    ]


@pytest.mark.asyncio
async def test_patch_with_an_unknown_category_fails_and_leaves_the_stored_row_unchanged(catalog, people, engine):
    app = await create(catalog, people["creator"], categories=[CATEGORY_A])
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(
            people["creator"], app["id"], AppPatch(categories=[CATEGORY_B, "missing"]), app["etag"], str(uuid4())
        )
    assert (error.value.code, error.value.status) == (INVALID_CATEGORIES, 422)
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(app["id"]))
    assert row.categories == [CATEGORY_A] and row.revision == 1


@pytest.mark.asyncio
async def test_patch_clearing_categories_on_a_published_app_is_refused(catalog, people, engine):
    app = await create(catalog, people["creator"], categories=[CATEGORY_A])
    await set_app(engine, app["id"], is_global=True)
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["creator"], app["id"], AppPatch(categories=[]), app["etag"], str(uuid4()))
    assert (error.value.code, error.value.message) == (INVALID_CATEGORIES, PUBLISHED_NEEDS_ONE)
    async with AsyncSession(engine) as session:
        row = await session.get(App, as_uuid(app["id"]))
    assert row.categories == [CATEGORY_A] and row.revision == 1


@pytest.mark.asyncio
async def test_patch_not_touching_categories_on_a_published_app_with_only_stale_stored_ids_is_refused(
    catalog, people, engine
):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], is_global=True, categories=["stale"])
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Renamed"), app["etag"], str(uuid4()))
    assert (error.value.code, error.value.message) == (INVALID_CATEGORIES, PUBLISHED_NEEDS_ONE)


@pytest.mark.asyncio
async def test_patch_not_touching_categories_on_a_published_app_with_legacy_empty_categories_is_refused(
    catalog, people, engine
):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], is_global=True)
    with pytest.raises(HostedApplicationError) as error:
        await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Renamed"), app["etag"], str(uuid4()))
    assert (error.value.code, error.value.message) == (INVALID_CATEGORIES, PUBLISHED_NEEDS_ONE)


@pytest.mark.asyncio
async def test_patch_not_touching_categories_succeeds_when_one_stored_id_still_exists_stale_ids_never_checked(
    catalog, people, engine
):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], is_global=True, categories=[CATEGORY_A, "stale"])
    patched = await catalog.patch_app(people["creator"], app["id"], AppPatch(name="Renamed"), app["etag"], str(uuid4()))
    assert patched["name"] == "Renamed"
    # The stale id is read back (resolved by ``_project``'s own ``categories_by_id``) but never rejected.
    assert patched["categories"] == [{"id": CATEGORY_A, "name": "Category A"}]


# ---- named view-only grants ----


async def grant_row(engine, app_id, principal, level=Action.READ):
    async with engine.begin() as connection:
        await connection.execute(
            Permission.__table__.insert().values(
                id=str(uuid4()),
                resource_type=ResourceType.HOSTED_APPLICATION,
                resource_id=as_uuid(app_id),
                principal_type=PrincipalType.USER,
                principal_id=principal,
                permission_level=level,
            )
        )


@pytest.mark.asyncio
async def test_a_grantee_reads_the_app_and_lists_it_under_shared(catalog, people, engine):
    app = await create(catalog, people["creator"], name="Granted")
    assert await names(catalog, people["outsider"], scope="shared") == []
    await grant_row(engine, app["id"], "u-outsider")
    opened = await catalog.get_app(people["outsider"], app["id"])
    assert opened["user_abilities"] == ["read"] and opened["can_share"] is False
    assert await names(catalog, people["outsider"], scope="shared") == ["Granted"]
    assert await names(catalog, people["outsider"], scope="project") == []
    # The creator's own app is not "shared with me"; a non-grantee sees nothing.
    await grant_row(engine, app["id"], "u-creator")
    assert await names(catalog, people["creator"], scope="shared") == []
    assert await names(catalog, people["member"], scope="shared") == []
    await set_app(engine, app["id"], security_state="suspended")
    assert await names(catalog, people["outsider"], scope="shared") == []


def test_shared_scope_is_active_and_grant_and_not_creator_and_readable_without_project_or_global_terms():
    from sqlalchemy import and_
    from sqlalchemy.dialects import postgresql

    from codemie.core.hosted_applications.access import grant_recipient, readable
    from codemie.rest_api.models.permission import grant_exists

    apps = App.__table__
    user = User(id="u-1", username="u", project_names=["p"])
    viewer = bindparam("viewer_id", "u-1", type_=sa.Text)
    expected = and_(
        apps.c.lifecycle_state == "active",
        grant_exists(ResourceType.HOSTED_APPLICATION, apps.c.id, viewer, Action.READ, recipient=grant_recipient),
        apps.c.created_by["id"].as_string() != "u-1",
        readable(apps, viewer),
    )
    dialect = postgresql.dialect()
    actual = list_scope(apps, "shared", user)
    assert str(actual.compile(dialect=dialect)) == str(expected.compile(dialect=dialect))


def test_project_scope_lists_every_project_for_a_platform_admin_and_member_projects_otherwise():
    from sqlalchemy import and_
    from sqlalchemy.dialects import postgresql

    from codemie.core.hosted_applications.access import readable

    apps = App.__table__
    dialect = postgresql.dialect()
    viewer = bindparam("viewer_id", "u-1", type_=sa.Text)
    active = apps.c.lifecycle_state == "active"
    # ``platform_user`` copies: roles set after construction, as the catalog sees them (ENV=local forces is_admin).
    base = User(id="u-1", username="u", project_names=["p"])
    member = base.model_copy(update={"is_admin": False, "is_maintainer": False})
    admin = base.model_copy(update={"is_admin": True})

    def sql(term):
        return str(term.compile(dialect=dialect))

    assert sql(list_scope(apps, "project", admin)) == sql(and_(active, readable(apps, viewer)))
    assert sql(list_scope(apps, "project", member)) == sql(
        and_(active, apps.c.project.in_(["p"]), readable(apps, viewer))
    )


@pytest.mark.asyncio
async def test_grants_are_preloaded_once_per_transaction_and_reach_every_ability(catalog, people, engine, monkeypatch):
    for index in range(3):
        app = await create(catalog, people["creator"], name=f"App {index}")
        await grant_row(engine, app["id"], "u-outsider")
    real, calls, abilities = named_grant_service.apreload, [], []

    async def counting(session, resource_type, user, resource_ids=None):
        calls.append(user.id)
        return await real(session, resource_type, user, resource_ids)

    monkeypatch.setattr(named_grant_service, "apreload", counting)
    original = catalog_module.app_projection

    def spying(app, user, **kwargs):
        abilities.append(kwargs.get("grants"))
        return original(app, user, **kwargs)

    monkeypatch.setattr(catalog_module, "app_projection", spying)
    page = await catalog.list_apps(people["outsider"], scope="shared")
    assert [item["user_abilities"] for item in page["items"]] == [["read"]] * 3
    assert calls == ["u-outsider"]
    assert len(abilities) == 3 and all(item is not None for item in abilities)


@pytest.mark.asyncio
async def test_rows_the_share_writes_are_the_rows_the_grant_terms_read(catalog, people, engine):
    """Writer/reader contract: the rows agrant upserts make the grantee a reader and list the app as shared."""
    app = await create(catalog, people["creator"], name="Round trip")
    rows = named_grant_service.grant_rows(
        ResourceType.HOSTED_APPLICATION, app["id"], people["creator"].user, ["u-outsider"]
    )
    async with engine.begin() as connection:
        await connection.execute(Permission.__table__.insert().values(rows))
    opened = await catalog.get_app(people["outsider"], app["id"])
    assert opened["user_abilities"] == ["read"]
    assert await names(catalog, people["outsider"], scope="shared") == ["Round trip"]


# A locking sharing operation: the gate, then the creator's quota row, then the app row (the hosted lock order).
LOCKED_SHARING = [("transaction", True), ("sharing_app", True), ("lock_quota", "u-creator"), ("lock_app",)]


class RecordingTx(FakeTx):
    """Records ``sharing_app`` calls so the share operations can be checked to run on the locked row."""

    async def sharing_app(self, app_id, user, *, lock=False):
        self.repository.events.append(("sharing_app", lock))
        return await super().sharing_app(app_id, user, lock=lock)


@pytest.fixture
def share_calls(repository, monkeypatch):
    calls = []

    @asynccontextmanager
    async def transaction(user, recorded_identity=None, *, write=False, authorized_until=None, lock_timeout_ms=None):
        async with AsyncSession(repository.engine, expire_on_commit=False) as session, session.begin():
            repository.events.append(("transaction", write))
            if lock_timeout_ms is not None:
                repository.events.append(("lock_timeout", lock_timeout_ms))
            tx = RecordingTx(session, repository, user)
            tx.eligible_versions, tx.covered = {}, set()
            yield tx

    repository.transaction = transaction

    async def agrant(session, **kwargs):
        calls.append(("grant", kwargs))
        return kwargs["user_ids"]

    async def arevoke(session, **kwargs):
        calls.append(("revoke", kwargs))
        return kwargs["user_ids"]

    async def listed(session, resource_type, resource_id):
        calls.append(("list", resource_id))
        return [{"id": "u-outsider"}]

    async def search(session, resource_type, query, exclude_ids=()):
        assert resource_type == ResourceType.HOSTED_APPLICATION
        calls.append(("search", (query, list(exclude_ids))))
        return [{"id": "u-member"}]

    monkeypatch.setattr(named_grant_service, "agrant", agrant)
    monkeypatch.setattr(named_grant_service, "arevoke", arevoke)
    monkeypatch.setattr(named_grant_service, "alist_shared_with", listed)
    monkeypatch.setattr(named_grant_service, "search_sharable_users", search)
    return calls


@pytest.mark.asyncio
async def test_share_and_unshare_run_on_the_locked_app(catalog, people, repository, share_calls):
    app = await create(catalog, people["creator"])
    repository.events.clear()
    shared = await catalog.share(people["creator"], app["id"], ["u-outsider"])
    assert shared == {"shared_with": [{"id": "u-outsider", "can_download": False}]}
    assert repository.events == LOCKED_SHARING
    kinds = [kind for kind, _ in share_calls]
    assert kinds == ["grant", "list"]
    assert share_calls[0][1]["project"] == TEAM and share_calls[0][1]["resource"].id == as_uuid(app["id"])
    assert share_calls[0][1]["resource_type"] == ResourceType.HOSTED_APPLICATION
    assert share_calls[0][1]["owner"].id == "u-creator"
    await catalog.unshare(people["creator"], app["id"], ["u-outsider"])
    assert [kind for kind, _ in share_calls][2:] == ["revoke", "list"]
    assert await catalog.shared_with(people["creator"], app["id"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert await catalog.sharable_users(people["creator"], app["id"], "ab") == {"users": [{"id": "u-member"}]}


MANAGERS = ("creator", "padmin", "admin", "maintainer")


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", MANAGERS)
async def test_people_search_excludes_the_creator_and_only_the_creator(catalog, people, share_calls, persona):
    app = await create(catalog, people["creator"])
    await catalog.sharable_users(people[persona], app["id"], "ab")
    assert share_calls == [("search", ("ab", ["u-creator"]))]


@pytest.mark.asyncio
async def test_people_search_returns_20_others_when_the_creator_is_among_21_matches(catalog, people, engine):
    app = await create(catalog, people["creator"])
    async with engine.begin() as connection:
        for number in range(14):
            await connection.execute(
                UserDB.__table__.insert().values(
                    id=f"u-match-{number}",
                    username=f"aaa{number:02}",
                    email=f"aaa{number:02}@example.com",
                    name=f"Aaa {number:02}",
                    user_type="regular",
                    is_active=True,
                    is_admin=False,
                    is_maintainer=False,
                    is_auditor=False,
                    auth_source="local",
                    email_verified=False,
                )
            )
    # The 7 eligible personas (the creator among them) and 14 more make 21 matches; the limit is 20.
    found = (await catalog.sharable_users(people["padmin"], app["id"], "@example.com"))["users"]
    ids = [user["id"] for user in found]
    assert "u-creator" not in ids and len(ids) == 20


@pytest.mark.asyncio
async def test_a_manager_naming_the_creator_is_refused_and_nothing_is_written(catalog, people, share_calls):
    app = await create(catalog, people["creator"])
    with pytest.raises(HostedApplicationError) as refused:
        await catalog.share(people["padmin"], app["id"], ["u-creator", "u-member"])
    assert (refused.value.code, refused.value.message, refused.value.status) == (
        "CREATOR_ALREADY_HAS_ACCESS",
        "The app's creator already has access",
        400,
    )
    assert share_calls == []


@pytest.mark.asyncio
async def test_the_creator_naming_themselves_is_still_dropped_silently(catalog, people, share_calls):
    app = await create(catalog, people["creator"])
    await catalog.share(people["creator"], app["id"], ["u-creator", "u-member"])
    assert [kind for kind, _ in share_calls] == ["grant", "list"]


def another_manager(persona):
    """A manager other than ``persona``, whose grant or link ``persona`` then manages."""
    return "padmin" if persona == "creator" else "creator"


def sharing_operations(catalog, app_id):
    """Every sharing operation, by name, as ``call(actor)``."""
    return {
        "share": lambda who: catalog.share(who, app_id, ["u-member"]),
        "unshare": lambda who: catalog.unshare(who, app_id, ["u-member"]),
        "shared_with": lambda who: catalog.shared_with(who, app_id),
        "sharable_users": lambda who: catalog.sharable_users(who, app_id, "ab"),
        "get_link": lambda who: catalog.get_share_link(who, app_id),
        "create_link": lambda who: catalog.create_share_link(who, app_id),
        "revoke_link": lambda who: catalog.revoke_share_link(who, app_id),
    }


@pytest.fixture
def activity(link_calls, monkeypatch):
    """Link activity events as ``(event_type, actor_id)``."""
    recorded = []

    async def insert(items, session):
        recorded.extend((item.event_type, item.actor_id) for item in items)

    monkeypatch.setattr(share_link_service.activity_event_repository, "async_insert_many_strict", insert)
    return recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", MANAGERS)
async def test_every_manager_shares_and_manages_links(catalog, people, engine, share_calls, activity, persona):
    manager, other = people[persona], people[another_manager(persona)]
    me = manager.user.id
    app = await create(catalog, people["creator"])
    # Another manager shares the app and makes its link; this manager then manages both.
    await catalog.share(other, app["id"], ["u-member"])
    made = await catalog.create_share_link(other, app["id"])
    share_calls.clear()
    activity.clear()

    assert await catalog.share(manager, app["id"], ["u-outsider"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert await catalog.unshare(manager, app["id"], ["u-member"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert await catalog.shared_with(manager, app["id"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert await catalog.sharable_users(manager, app["id"], "ab") == {"users": [{"id": "u-member"}]}
    changes = [(kind, call["owner"].id) for kind, call in share_calls if kind in ("grant", "revoke")]
    assert changes == [("grant", me), ("revoke", me)]

    assert same_link(await catalog.get_share_link(manager, app["id"]), made)
    assert await catalog.revoke_share_link(manager, app["id"]) == {"link": None}
    created = await catalog.create_share_link(manager, app["id"])
    assert created["link"]["id"] != made["link"]["id"]
    assert activity == [
        ("hosted_application.share_link.revoked", me),
        ("hosted_application.share_link.created", me),
    ]
    async with AsyncSession(engine) as session:
        revoked = await session.get(ShareLink, as_uuid(made["link"]["id"]))
        fresh = await session.get(ShareLink, as_uuid(created["link"]["id"]))
    assert revoked.revoked_by.id == me and fresh.created_by.id == me


# case -> (persona, app columns, grant level for the persona or None, readable)
NON_MANAGERS = {
    "member": ("member", {"shared": True}, None, True),
    "recipient_read": ("outsider", {}, Action.READ, True),
    "recipient_write": ("outsider", {}, Action.WRITE, True),
    "marketplace_viewer": ("outsider", {"is_global": True}, None, True),
    "other_project_admin_on_a_published_app": ("oadmin", {"is_global": True}, None, True),
    "other_project_admin_on_an_unshared_app": ("oadmin", {}, None, False),
    "outsider": ("outsider", {}, None, False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(NON_MANAGERS))
@pytest.mark.parametrize("operation", list(sharing_operations(None, None)))
async def test_non_managers_are_refused_on_every_sharing_operation(
    catalog, people, engine, share_calls, link_calls, case, operation
):
    events, removed = link_calls
    persona, columns, level, can_read = NON_MANAGERS[case]
    app = await create(catalog, people["creator"])
    await catalog.create_share_link(people["creator"], app["id"])
    if columns:
        await set_app(engine, app["id"], **columns)
    if level is not None:
        await grant_row(engine, app["id"], people[persona].user.id, level)
    share_calls.clear()
    events.clear()
    with pytest.raises(HostedApplicationError) as error:
        await sharing_operations(catalog, app["id"])[operation](people[persona])
    if can_read:
        assert (error.value.status, error.value.message) == (403, MANAGERS_ONLY)
    else:
        assert error.value.status == 404
    assert share_calls == [] and events == [] and removed == []


GONE = datetime(2026, 1, 1, tzinfo=timezone.utc)

# case -> (persona, app columns, grant level for the persona or None, admitted by the sharing gate)
SHARING_GATE = {
    "creator": ("creator", {}, None, True),
    "project_admin": ("padmin", {}, None, True),
    "platform_admin": ("admin", {}, None, True),
    "maintainer": ("maintainer", {}, None, True),
    "recipient_read": ("outsider", {}, Action.READ, False),
    "recipient_write": ("outsider", {}, Action.WRITE, False),
    "member": ("member", {"shared": True}, None, False),
    "marketplace_viewer": ("outsider", {"is_global": True}, None, False),
    "other_project_admin": ("oadmin", {"is_global": True}, None, False),
    "creator_on_a_purging_app": ("creator", {"lifecycle_state": "purging", "deleted_at": GONE}, None, False),
    "project_admin_on_a_purging_app": ("padmin", {"lifecycle_state": "purging", "deleted_at": GONE}, None, False),
    "platform_admin_on_a_purging_app": ("admin", {"lifecycle_state": "purging", "deleted_at": GONE}, None, False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("lock", [False, True])
@pytest.mark.parametrize("case", list(SHARING_GATE))
async def test_the_real_sharing_gate_admits_only_sharing_managers_on_an_active_app(
    catalog, people, engine, repository, case, lock
):
    persona, columns, level, admitted = SHARING_GATE[case]
    app = await create(catalog, people["creator"])
    if columns:
        await set_app(engine, app["id"], **columns)
    if level is not None:
        await grant_row(engine, app["id"], people[persona].user.id, level)
    user = people[persona].user
    async with repository.transaction(user, write=True) as tx:
        if admitted:
            assert (await tx.sharing_app(app["id"], user, lock=lock)).id == as_uuid(app["id"])
        else:
            with pytest.raises(HostedApplicationError) as error:
                await tx.sharing_app(app["id"], user, lock=lock)
            assert error.value.status == 404


REAL_AGRANT = named_grant_service.agrant
REAL_LIST_SHARED_WITH = named_grant_service.alist_shared_with


@pytest.mark.asyncio
async def test_share_checks_before_grant_and_unshare_does_not(catalog, people, engine, share_calls, monkeypatch):
    # The shared agrant runs the descriptor's before_grant, so the real one is used for the share.
    monkeypatch.setattr(named_grant_service, "agrant", REAL_AGRANT)
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], security_state="suspended")
    with pytest.raises(HostedApplicationError) as error:
        await catalog.share(people["creator"], app["id"], ["u-outsider"])
    assert (error.value.code, error.value.status) == ("APP_SUSPENDED", 409)
    assert share_calls == []
    await catalog.unshare(people["creator"], app["id"], ["u-outsider"])
    assert [kind for kind, _ in share_calls] == ["revoke", "list"]


@pytest.mark.asyncio
async def test_delete_removes_every_grant_in_the_same_transaction(catalog, people, monkeypatch):
    app = await create(catalog, people["creator"])
    seen = []

    async def removed(actor, resource_type, resource_id, project, session, label=None):
        seen.append((actor.id, resource_type, resource_id, project))

    monkeypatch.setattr(named_grant_service, "aremove_all_grants", removed)
    await catalog.delete(people["creator"], app["id"], app["etag"], str(uuid4()))
    assert seen == [("u-creator", ResourceType.HOSTED_APPLICATION, as_uuid(app["id"]), TEAM)]


# ---- share link ----


@pytest.fixture
def link_calls(share_calls, monkeypatch):
    """Real link rows on SQLite; the activity insert and the grant removal only record."""
    events, removed = [], []

    async def insert(items, session):
        events.extend(item.event_type for item in items)

    async def remove_link_grants(actor, resource_type, resource_id, link_id, project, session, label=None):
        share_calls.append(("remove_link_grants", link_id))
        removed.append((actor.id, resource_type, resource_id, link_id, project))

    monkeypatch.setattr(share_link_service.activity_event_repository, "async_insert_many_strict", insert)
    monkeypatch.setattr(named_grant_service, "aremove_link_grants", remove_link_grants)
    return events, removed


def same_link(left, right):
    """Equal links; SQLite hands timestamps back without the zone the first, unflushed read still has."""

    def plain(payload):
        link = payload["link"]
        return {**link, "created_at": link["created_at"].removesuffix("+00:00")}

    return plain(left) == plain(right)


@pytest.mark.asyncio
async def test_owner_creates_one_link_and_reads_it_back(catalog, people, repository, share_calls, link_calls):
    events, _ = link_calls
    app = await create(catalog, people["creator"])
    assert await catalog.get_share_link(people["creator"], app["id"]) == {"link": None}
    repository.events.clear()
    first = await catalog.create_share_link(people["creator"], app["id"])
    assert repository.events == LOCKED_SHARING
    second = await catalog.create_share_link(people["creator"], app["id"])
    link = first["link"]
    assert set(link) == {"id", "token", "created_at"} and isinstance(link["id"], str) and link["token"]
    assert same_link(second, first)
    assert same_link(await catalog.get_share_link(people["creator"], app["id"]), first)
    assert events == ["hosted_application.share_link.created"]


@pytest.mark.asyncio
async def test_creating_a_link_is_refused_while_suspended_but_reading_and_revoking_are_not(
    catalog, people, engine, share_calls, link_calls
):
    app = await create(catalog, people["creator"])
    created = await catalog.create_share_link(people["creator"], app["id"])
    await set_app(engine, app["id"], security_state="suspended")
    with pytest.raises(HostedApplicationError) as error:
        await catalog.create_share_link(people["creator"], app["id"])
    assert (error.value.code, error.value.status) == ("APP_SUSPENDED", 409)
    assert "share_on" in error.value.message
    assert same_link(await catalog.get_share_link(people["creator"], app["id"]), created)
    assert await catalog.revoke_share_link(people["creator"], app["id"]) == {"link": None}
    assert await catalog.get_share_link(people["creator"], app["id"]) == {"link": None}


@pytest.mark.asyncio
async def test_revoke_tombstones_then_removes_that_links_grants(catalog, people, repository, share_calls, link_calls):
    events, removed = link_calls
    app = await create(catalog, people["creator"])
    created = await catalog.create_share_link(people["creator"], app["id"])
    share_calls.clear()
    repository.events.clear()
    assert await catalog.revoke_share_link(people["creator"], app["id"]) == {"link": None}
    assert repository.events == LOCKED_SHARING
    assert events == ["hosted_application.share_link.created", "hosted_application.share_link.revoked"]
    assert [(r[0], r[1], r[2], str(r[3]), r[4]) for r in removed] == [
        ("u-creator", ResourceType.HOSTED_APPLICATION, as_uuid(app["id"]), created["link"]["id"], TEAM)
    ]
    # A new link is a different link; the revoked token never comes back.
    again = (await catalog.create_share_link(people["creator"], app["id"]))["link"]
    assert again["id"] != created["link"]["id"] and again["token"] != created["link"]["token"]


@pytest.mark.asyncio
async def test_revoke_without_a_live_link_is_a_no_op(catalog, people, share_calls, link_calls):
    events, removed = link_calls
    app = await create(catalog, people["creator"])
    assert await catalog.revoke_share_link(people["creator"], app["id"]) == {"link": None}
    assert events == [] and removed == []


@pytest.mark.asyncio
async def test_a_platform_admin_revokes_a_live_link_without_suspending_the_app(
    catalog, people, engine, repository, link_calls
):
    """AR-1: an admin stops a leaked link in one step (tombstone plus link grants), audited as the admin."""
    events, removed = link_calls
    app = await create(catalog, people["creator"])
    created = await catalog.create_share_link(people["creator"], app["id"])
    repository.events.clear()
    assert await catalog.revoke_share_link(people["admin"], app["id"]) == {"link": None}
    assert repository.events == LOCKED_SHARING
    assert events[-1] == "hosted_application.share_link.revoked"
    assert [(r[0], str(r[3])) for r in removed] == [("u-admin", created["link"]["id"])]
    async with AsyncSession(engine) as session:
        link = await session.get(ShareLink, as_uuid(created["link"]["id"]))
        row = await session.get(App, as_uuid(app["id"]))
    assert link.revoked_at is not None and link.revoked_by.id == "u-admin"
    assert row.security_state == "clear"
    # The owner sees no live link either.
    assert await catalog.get_share_link(people["creator"], app["id"]) == {"link": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", MANAGERS)
async def test_every_manager_on_a_suspended_app(catalog, people, engine, share_calls, link_calls, monkeypatch, persona):
    # The shared agrant runs the descriptor's before_grant, so the real one answers the suspended share.
    monkeypatch.setattr(named_grant_service, "agrant", REAL_AGRANT)
    manager = people[persona]
    app = await create(catalog, people["creator"])
    made = await catalog.create_share_link(people[another_manager(persona)], app["id"])
    await set_app(engine, app["id"], security_state="suspended")
    for refused in (
        lambda: catalog.share(manager, app["id"], ["u-member"]),
        lambda: catalog.create_share_link(manager, app["id"]),
    ):
        with pytest.raises(HostedApplicationError) as error:
            await refused()
        assert (error.value.code, error.value.status) == ("APP_SUSPENDED", 409)
    assert await catalog.unshare(manager, app["id"], ["u-member"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert await catalog.shared_with(manager, app["id"]) == {
        "shared_with": [{"id": "u-outsider", "can_download": False}]
    }
    assert same_link(await catalog.get_share_link(manager, app["id"]), made)
    assert await catalog.revoke_share_link(manager, app["id"]) == {"link": None}
    assert await catalog.get_share_link(manager, app["id"]) == {"link": None}


@pytest.mark.asyncio
async def test_read_sharing_paths_take_no_lock(catalog, people, repository, share_calls, link_calls):
    app = await create(catalog, people["creator"])
    await catalog.create_share_link(people["creator"], app["id"])
    for read in (
        lambda: catalog.shared_with(people["padmin"], app["id"]),
        lambda: catalog.sharable_users(people["padmin"], app["id"], "ab"),
        lambda: catalog.get_share_link(people["padmin"], app["id"]),
    ):
        repository.events.clear()
        await read()
        assert repository.events == [("transaction", True), ("sharing_app", False)]
    for write in (
        lambda: catalog.share(people["padmin"], app["id"], ["u-member"]),
        lambda: catalog.unshare(people["padmin"], app["id"], ["u-member"]),
        lambda: catalog.create_share_link(people["padmin"], app["id"]),
        lambda: catalog.revoke_share_link(people["padmin"], app["id"]),
    ):
        repository.events.clear()
        await write()
        assert repository.events == LOCKED_SHARING


@pytest.mark.asyncio
async def test_delete_revokes_the_link_before_removing_every_grant(catalog, people, monkeypatch):
    app = await create(catalog, people["creator"])
    order = []

    async def revoke(session, resource_type, app_id, actor, project, label=None):
        order.append(("revoke_link", resource_type, actor.id, app_id, project))

    async def removed(actor, resource_type, resource_id, project, session, label=None):
        order.append(("remove_all",))

    monkeypatch.setattr(share_link_service, "arevoke", revoke)
    monkeypatch.setattr(named_grant_service, "aremove_all_grants", removed)
    await catalog.delete(people["creator"], app["id"], app["etag"], str(uuid4()))
    assert order == [
        ("revoke_link", ResourceType.HOSTED_APPLICATION, "u-creator", as_uuid(app["id"]), TEAM),
        ("remove_all",),
    ]


@pytest.fixture
def open_calls(link_calls, engine, monkeypatch):
    """Real link and app rows; ``alink_grant`` is faked (its ON CONFLICT ON CONSTRAINT insert is PostgreSQL only).

    The fake inserts the plain link ``permissions`` row the real statement would and records its call.
    """
    calls = []

    async def alink_grant(session, resource_type, resource, user, link_id, project, granted_by):
        calls.append((resource_type, resource.id, user.id, link_id, project, granted_by))
        await session.execute(
            Permission.__table__.insert().values(
                id=str(uuid4()),
                resource_type=resource_type,
                resource_id=resource.id,
                principal_type=PrincipalType.USER,
                principal_id=user.id,
                permission_level=Action.READ,
                grant_source="link",
                source_link_id=link_id,
                created_by=granted_by,
            )
        )
        return True

    monkeypatch.setattr(named_grant_service, "alink_grant", alink_grant)
    monkeypatch.setattr(named_grant_service, "alist_shared_with", REAL_LIST_SHARED_WITH)
    return calls


async def permission_rows(engine):
    async with engine.begin() as connection:
        return (await connection.execute(sa.select(Permission.__table__))).all()


async def live_token(catalog, people, name="Linked"):
    app = await create(catalog, people["creator"], name=name)
    link = (await catalog.create_share_link(people["creator"], app["id"]))["link"]
    return app, link


@pytest.mark.asyncio
async def test_an_eligible_outsider_opening_a_live_link_becomes_a_view_only_recipient(
    catalog, people, engine, open_calls
):
    app, link = await live_token(catalog, people)
    assert await names(catalog, people["outsider"], scope="shared") == []
    opened = await catalog.open_share_link(people["outsider"], link["token"])
    assert opened == {"app_id": app["id"]} and link["token"] not in str(opened)
    (row,) = await permission_rows(engine)
    assert (row.principal_id, row.grant_source, str(row.source_link_id)) == ("u-outsider", "link", link["id"])
    assert [call[1:3] for call in open_calls] == [(as_uuid(app["id"]), "u-outsider")]
    assert open_calls[0][3] == as_uuid(link["id"]) and open_calls[0][4] == TEAM
    # AR-6: the link's owner creates the row; the opener is only its principal.
    assert open_calls[0][5].id == "u-creator" and row.created_by.id == "u-creator"
    assert await names(catalog, people["outsider"], scope="shared") == ["Linked"]
    shared = await catalog.shared_with(people["creator"], app["id"])
    assert [(u["id"], u["grant_source"]) for u in shared["shared_with"]] == [("u-outsider", "link")]


@pytest.mark.asyncio
async def test_a_caller_who_can_already_read_the_app_gets_it_and_nothing_is_written(
    catalog, people, engine, open_calls
):
    app, link = await live_token(catalog, people)
    await set_app(engine, app["id"], shared=True)
    for persona in ("creator", "member", "padmin"):
        assert await catalog.open_share_link(people[persona], link["token"]) == {"app_id": app["id"]}
    await grant_row(engine, app["id"], "u-outsider")
    assert await catalog.open_share_link(people["outsider"], link["token"]) == {"app_id": app["id"]}
    assert open_calls == [] and len(await permission_rows(engine)) == 1


@pytest.mark.asyncio
async def test_an_external_or_inactive_caller_gets_403_and_no_row(catalog, people, engine, open_calls):
    _, link = await live_token(catalog, people)
    await set_user(engine, "u-outsider", is_active=False)
    for persona in ("external", "outsider"):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.open_share_link(people[persona], link["token"])
        assert error.value.status == 403
    assert open_calls == [] and await permission_rows(engine) == []


@pytest.mark.asyncio
async def test_opening_a_link_bounds_its_lock_wait_before_anything_else(catalog, people, repository, open_calls):
    """AR-9: a long revoke holding the app row cannot stall link opens past the lock timeout."""
    _, link = await live_token(catalog, people)
    repository.events.clear()
    await catalog.open_share_link(people["outsider"], link["token"])
    assert repository.events[:2] == [
        ("transaction", True),
        ("lock_timeout", catalog_module.SHARE_LINK_OPEN_LOCK_TIMEOUT_MS),
    ]
    assert catalog_module.SHARE_LINK_OPEN_LOCK_TIMEOUT_MS == 400
    # Waiting opens must give up well before a hosted pool checkout does, or they can hold the whole pool.
    assert catalog_module.SHARE_LINK_OPEN_LOCK_TIMEOUT_MS < runtime_module.DB_POOL_TIMEOUT_SECONDS * 1000 / 2


@pytest.mark.asyncio
async def test_a_lock_timeout_on_open_answers_a_retryable_busy(catalog, people, monkeypatch):
    from sqlalchemy.exc import DBAPIError

    _, link = await live_token(catalog, people)

    class LockNotAvailable(Exception):
        sqlstate = "55P03"

    async def stalled(*args, **kwargs):
        raise DBAPIError("SELECT ... FOR NO KEY UPDATE", {}, LockNotAvailable())

    monkeypatch.setattr(share_link_service, "aopen", stalled)
    with pytest.raises(HostedApplicationError) as error:
        await catalog.open_share_link(people["outsider"], link["token"])
    assert (error.value.code, error.value.status) == ("SERVICE_BUSY", 503)


@pytest.mark.asyncio
async def test_other_database_errors_on_open_are_not_turned_into_busy(catalog, people, monkeypatch):
    from sqlalchemy.exc import DBAPIError

    _, link = await live_token(catalog, people)

    async def broken(*args, **kwargs):
        raise DBAPIError("SELECT 1", {}, Exception("boom"))

    monkeypatch.setattr(share_link_service, "aopen", broken)
    with pytest.raises(DBAPIError):
        await catalog.open_share_link(people["outsider"], link["token"])


async def set_user(engine, user_id, **values):
    async with engine.begin() as connection:
        await connection.execute(UserDB.__table__.update().where(UserDB.id == user_id).values(**values))


async def assert_not_available(catalog, actor, token):
    with pytest.raises(HostedApplicationError) as error:
        await catalog.open_share_link(actor, token)
    return (error.value.code, error.value.status, error.value.message)


@pytest.mark.asyncio
async def test_every_unavailable_link_gives_the_same_404(catalog, people, engine, open_calls):
    app, live = await live_token(catalog, people, "Live")
    revoked_app, revoked = await live_token(catalog, people, "Revoked")
    await catalog.revoke_share_link(people["creator"], revoked_app["id"])
    purging_app, purging = await live_token(catalog, people, "Purging")
    await set_app(engine, purging_app["id"], lifecycle_state="purging", deleted_at=datetime.now(timezone.utc))
    suspended_app, suspended = await live_token(catalog, people, "Suspended")
    await set_app(engine, suspended_app["id"], security_state="suspended")
    answers = {
        await assert_not_available(catalog, people["outsider"], token)
        for token in ("not-a-token", "", revoked["token"], purging["token"], suspended["token"])
    }
    assert len(answers) == 1
    ((code, status, message),) = answers
    assert (code, status) == ("SHARE_LINK_NOT_AVAILABLE", 404)
    assert all(word not in message for word in (revoked["token"], "revoked", "suspended", "purging"))
    assert open_calls == [] and await permission_rows(engine) == []


@pytest.mark.asyncio
async def test_a_link_revoked_between_lookup_and_lock_gives_404_and_no_row(
    catalog, people, engine, open_calls, monkeypatch
):
    _, link = await live_token(catalog, people)
    plain_lock = FakeTx.lock_app

    async def revoking_lock(self, query):
        await self.session.execute(
            ShareLink.__table__.update().where(ShareLink.id == as_uuid(link["id"])).values(revoked_at=datetime.now())
        )
        return await plain_lock(self, query)

    monkeypatch.setattr(FakeTx, "lock_app", revoking_lock)
    code, status, _ = await assert_not_available(catalog, people["outsider"], link["token"])
    assert (code, status) == ("SHARE_LINK_NOT_AVAILABLE", 404)
    assert open_calls == [] and await permission_rows(engine) == []


@pytest.mark.asyncio
async def test_open_takes_the_app_lock_but_no_quota_lock(catalog, people, repository, open_calls):
    _, link = await live_token(catalog, people)
    repository.events.clear()
    await catalog.open_share_link(people["outsider"], link["token"])
    assert not any(event[0] == "lock_quota" for event in repository.events)


# ---- unique users count ----


async def open_by(engine, app_id, *users):
    async with engine.begin() as connection:
        for user in users:
            await connection.execute(
                Interactions.__table__.insert().values(
                    app_id=as_uuid(app_id), user_id=user, last_opened_at=datetime.now(timezone.utc)
                )
            )


@pytest.mark.asyncio
async def test_details_show_the_distinct_user_count_of_a_published_app_and_none_otherwise(catalog, people, engine):
    published = await create(catalog, people["creator"], name="Published")
    private = await create(catalog, people["creator"], name="Private")
    await set_app(engine, published["id"], is_global=True, shared=True)
    await open_by(engine, published["id"], "a", "b")
    await open_by(engine, private["id"], "a")
    assert (await catalog.get_app(people["outsider"], published["id"]))["unique_users_count"] == 2
    assert (await catalog.get_app(people["creator"], private["id"]))["unique_users_count"] is None


@pytest.mark.asyncio
async def test_a_published_app_nobody_opened_shows_zero(catalog, people, engine):
    app = await create(catalog, people["creator"])
    await set_app(engine, app["id"], is_global=True, shared=True)
    assert (await catalog.get_app(people["outsider"], app["id"]))["unique_users_count"] == 0


@pytest.mark.asyncio
async def test_a_page_of_cards_counts_users_in_one_query(catalog, people, engine):
    ids = []
    for index in range(3):
        app = await create(catalog, people["creator"], name=f"App {index}")
        await set_app(engine, app["id"], is_global=True, shared=True)
        await open_by(engine, app["id"], *[f"user-{n}" for n in range(index + 1)])
        ids.append(app["id"])
    await create(catalog, people["creator"], name="Private")
    statements = []

    @sa.event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record(connection, cursor, statement, *rest):
        if "hosted_application_user_interactions" in statement:
            statements.append(statement)

    items = (await catalog.list_apps(people["creator"], scope="mine"))["items"]
    counts = {item["name"]: item["unique_users_count"] for item in items}
    assert counts == {"App 0": 1, "App 1": 2, "App 2": 3, "Private": None}
    assert len(statements) == 1


# ---- favorites ----


def _favorites(catalog, monkeypatch, ids, expect_user=None):
    async def read_ids(user_id):
        if expect_user is not None:
            assert user_id == expect_user
        return list(ids)

    monkeypatch.setattr(catalog, "_favorite_ids", read_ids)


def test_favorite_uuids_reads_only_the_first_capped_ids_without_repeats():
    ids = [str(uuid4()) for _ in range(favorites_module.MAX_FAVORITE_IDS + 5)]

    kept = favorites_module.favorite_uuids([ids[0], ids[0], "not-a-uuid", *ids[1:]])

    assert [str(item) for item in kept] == ids[: favorites_module.MAX_FAVORITE_IDS - 2]


@pytest.mark.asyncio
async def test_list_favorites_returns_catalog_cards_paged(catalog, people, engine, monkeypatch):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    old = await create(catalog, people["creator"], name="Old")
    first = await create(catalog, people["creator"], name="First")
    second = await create(catalog, people["creator"], name="Second")
    for app, when in ((old, stamp), (first, stamp.replace(year=2027)), (second, stamp.replace(year=2027))):
        await set_app(engine, app["id"], shared=True, updated_at=when)
    _favorites(catalog, monkeypatch, [old["id"], first["id"], second["id"]])

    page0 = await catalog.list_favorites(people["member"], "u-member", 0, 2)
    page1 = await catalog.list_favorites(people["member"], "u-member", 1, 2)

    tied = sorted([first, second], key=lambda app: app["id"])
    assert [item["id"] for item in page0["data"]] == [tied[0]["id"], tied[1]["id"]]
    assert [item["id"] for item in page1["data"]] == [old["id"]]
    assert (page0["page"], page0["per_page"], page0["total"], page0["pages"]) == (0, 2, 3, 2)
    catalog_card = next(
        i for i in (await catalog.list_apps(people["member"], scope="project"))["items"] if i["id"] == old["id"]
    )
    assert page1["data"][0] == catalog_card


@pytest.mark.asyncio
async def test_list_favorites_excludes_unreadable_deleted_purged_from_data_and_total(
    catalog, people, engine, monkeypatch
):
    shown = await create(catalog, people["creator"], name="Shown")
    private = await create(catalog, people["creator"], name="Private")
    gone = await create(catalog, people["creator"], name="Gone")
    not_favorited = await create(catalog, people["creator"], name="Not favorited")
    await set_app(engine, shown["id"], shared=True)
    await set_app(engine, not_favorited["id"], shared=True)
    await set_app(engine, gone["id"], shared=True, lifecycle_state="purging", deleted_at=datetime.now(timezone.utc))
    _favorites(catalog, monkeypatch, [shown["id"], private["id"], gone["id"], str(uuid4())])

    result = await catalog.list_favorites(people["member"], "u-member", 0, 12)

    assert [item["name"] for item in result["data"]] == ["Shown"]
    assert result["total"] == 1 and result["pages"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "persona, sees", [("creator", True), ("padmin", True), ("admin", True), ("member", False), ("outsider", False)]
)
async def test_list_favorites_suspended_visible_only_to_managers(catalog, people, engine, monkeypatch, persona, sees):
    app = await create(catalog, people["creator"], name="Suspended")
    await set_app(engine, app["id"], shared=True, security_state="suspended")
    _favorites(catalog, monkeypatch, [app["id"]])
    identity = people[persona]

    result = await catalog.list_favorites(identity, identity.user.id, 0, 12)

    assert [item["name"] for item in result["data"]] == (["Suspended"] if sees else [])
    if sees:
        assert result["data"][0]["suspended"] is True


@pytest.mark.asyncio
async def test_list_favorites_skips_non_uuid_ids_and_handles_empty_list(catalog, people, engine, monkeypatch):
    app = await create(catalog, people["creator"], name="Valid")
    await set_app(engine, app["id"], shared=True)

    _favorites(catalog, monkeypatch, ["not-a-uuid", "", app["id"]])
    mixed = await catalog.list_favorites(people["member"], "u-member", 0, 12)
    _favorites(catalog, monkeypatch, [])
    empty = await catalog.list_favorites(people["member"], "u-member", 0, 12)

    assert [item["name"] for item in mixed["data"]] == ["Valid"]
    assert empty == {"data": [], "page": 0, "per_page": 12, "total": 0, "pages": 0}


@pytest.mark.asyncio
async def test_list_favorites_own_empty_list_takes_no_hosted_connection(catalog, people, monkeypatch):
    def refuse(*identity):
        raise AssertionError("the hosted pool must not be used for an empty own list")

    monkeypatch.setattr(catalog.repository, "transaction", refuse)
    _favorites(catalog, monkeypatch, [])

    result = await catalog.list_favorites(people["member"], "u-member", 0, 12)

    assert result == {"data": [], "page": 0, "per_page": 12, "total": 0, "pages": 0}


@pytest.mark.asyncio
async def test_list_favorites_page_past_end_is_empty_with_total(catalog, people, engine, monkeypatch):
    app = await create(catalog, people["creator"], name="Only")
    await set_app(engine, app["id"], shared=True)
    _favorites(catalog, monkeypatch, [app["id"]])

    result = await catalog.list_favorites(people["member"], "u-member", 5, 12)

    assert result["data"] == [] and result["total"] == 1 and result["pages"] == 1 and result["page"] == 5


@pytest.mark.asyncio
async def test_list_favorites_admin_sees_target_view(catalog, people, engine, monkeypatch):
    shared = await create(catalog, people["creator"], name="Shared")
    private = await create(catalog, people["creator"], name="Private")
    admin_favorite = await create(catalog, people["creator"], name="Admin favorite")
    await set_app(engine, shared["id"], shared=True)
    await set_app(engine, admin_favorite["id"], shared=True)
    favorites_by_user = {
        people["admin"].user.id: [admin_favorite["id"]],
        people["member"].user.id: [shared["id"], private["id"]],
    }

    async def read_ids(user_id):
        return favorites_by_user[user_id]

    monkeypatch.setattr(catalog, "_favorite_ids", read_ids)

    seen = await catalog.list_favorites(people["admin"], "u-member", 0, 12)
    own = await catalog.list_favorites(people["member"], "u-member", 0, 12)
    admin_own = await catalog.list_favorites(people["admin"], people["admin"].user.id, 0, 12)

    assert [item["name"] for item in seen["data"]] == ["Shared"]
    assert seen["total"] == 1
    assert seen["data"] == own["data"]
    assert [item["name"] for item in admin_own["data"]] == ["Admin favorite"]
    assert "write" not in seen["data"][0]["user_abilities"]


@pytest.mark.asyncio
async def test_list_favorites_non_db_admin_other_user_forbidden(catalog, people, monkeypatch):
    _favorites(catalog, monkeypatch, [])
    # The request user claims admin (IdP / ENV=local); the users row says otherwise.
    people["member"].user.is_admin = True

    with pytest.raises(HostedApplicationError) as error:
        await catalog.list_favorites(people["member"], "u-creator", 0, 12)

    assert error.value.status == 403 and error.value.message == "Access denied"


@pytest.mark.asyncio
async def test_list_favorites_applies_project_search_created_by_and_shared_filters(
    catalog, people, engine, monkeypatch
):
    story = await create(catalog, people["creator"], name="Storybook tour")
    plain = await create(catalog, people["padmin"], name="Delivery map")
    other = await create(catalog, people["outsider"], name="Storybook other", project=OTHER)
    for app in (story, plain, other):
        await set_app(engine, app["id"], shared=True)
    await set_app(engine, plain["id"], shared=False, is_global=True)
    _favorites(catalog, monkeypatch, [story["id"], plain["id"], other["id"]])
    viewer = people["admin"]

    async def listed(**filters):
        result = await catalog.list_favorites(viewer, viewer.user.id, 0, 12, **filters)
        return sorted(item["name"] for item in result["data"]), result["total"]

    assert (await listed())[1] == 3
    assert await listed(project=[OTHER]) == (["Storybook other"], 1)
    assert await listed(project=[TEAM]) == (["Delivery map", "Storybook tour"], 2)
    assert await listed(search="STORYBOOK") == (["Storybook other", "Storybook tour"], 2)
    assert await listed(search="storybook", project=[TEAM]) == (["Storybook tour"], 1)
    assert await listed(created_by="Padmin") == (["Delivery map"], 1)
    assert await listed(created_by="Nobody") == ([], 0)
    assert await listed(shared=False) == (["Delivery map"], 1)
    assert await listed(shared=True) == (["Storybook other", "Storybook tour"], 2)


@pytest.mark.asyncio
async def test_list_favorites_filters_never_widen_access(catalog, people, engine, monkeypatch):
    app = await create(catalog, people["creator"], name="Hidden")  # private to its creator
    _favorites(catalog, monkeypatch, [app["id"]])

    result = await catalog.list_favorites(people["outsider"], people["outsider"].user.id, 0, 12, project=[TEAM])

    assert result["data"] == [] and result["total"] == 0


@pytest.mark.asyncio
async def test_list_favorites_rejects_malformed_filters(catalog, people, monkeypatch):
    _favorites(catalog, monkeypatch, [])
    identity = people["member"]

    for filters in ({"project": [f"p{n}" for n in range(51)]}, {"created_by": "x" * 201}, {"search": "x" * 201}):
        with pytest.raises(HostedApplicationError) as error:
            await catalog.list_favorites(identity, identity.user.id, 0, 12, **filters)
        assert error.value.code == "INVALID_FILTER"
