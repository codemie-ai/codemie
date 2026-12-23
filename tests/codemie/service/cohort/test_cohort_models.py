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

"""Cohort allowed models, user lookup and orphans against a real (sqlite) database (EPMCDME-19240)."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, event, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.configs.llm_config import (
    LiteLLMRouterConfig,
    LLMModel,
    LLMRouter,
    ModelStatus,
    RouterTier,
    RouterTiers,
    RoutingMode,
    SwitchyardConfig,
)
from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import KIND_CUSTOM, KIND_PREDEFINED, Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.service.catalog_helpers import catalog_entry
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_key import predefined_id
from codemie.service.cohort.cohort_service import CohortValidationError


def _row(email: str, **kw) -> dict:
    base = dict.fromkeys(("first_name", "last_name", "job_title", "primary_skill", "country", "job_title_group"))
    return {"email": email, "user_id": f"id-{email}", **base, **kw}


ROWS = [
    _row("a1@x.com", country="PL", job_title="Dev"),
    _row("a2@x.com", country="PL", job_title="QA"),
    _row("b1@x.com", country="DE", job_title="Dev"),
    _row("Jane_Doe@x.com", country="ES", job_title="Lead", first_name="Jane"),
]


def _model(name: str, **kw) -> LLMModel:
    return LLMModel(base_name=name, deployment_name=f"{name}-deploy", enabled=True, **kw)


def _auto(name: str, simple: str | None, complex_: str | None = None, classifier: str | None = None) -> LLMModel:
    tiers = None
    if simple is not None:
        low, high = RouterTier(model=simple), RouterTier(model=complex_)
        tiers = RouterTiers(simple=low, medium=low, complex=high, reasoning=high)
    return _model(name, litellm_router=LiteLLMRouterConfig(tiers=tiers, classifier_model=classifier))


def _switchyard(name: str, capable: str, efficient: str, classifier: str | None = None, **kw) -> LLMRouter:
    mode = RoutingMode.CLASSIFIER if classifier else RoutingMode.SIGNAL
    config = SwitchyardConfig(capable_model=capable, efficient_model=efficient, mode=mode, classifier_model=classifier)
    return LLMRouter(base_name=name, switchyard=config, **kw)


MODELS = [
    _model("gpt-5"),
    _model("claude"),
    _model("haiku"),
    _model("cli", forbidden_for_web=True),
    _model("image", supports_image_generation=True),
    _model("off", status=ModelStatus.DISABLED),
    _model("gone", status=ModelStatus.RETIRED),
    _model("old", status=ModelStatus.DEPRECATED),
    _auto("auto", "haiku", "claude", classifier="gpt-5"),
    _auto("auto-unknown", None),
]
ROUTERS = {
    r.base_name: r
    for r in (
        _switchyard("sy", "claude", "haiku", classifier="gpt-5"),
        _switchyard("sy-cli", "claude", "haiku", forbidden_for_web=True),
        _switchyard("sy-old", "old", "haiku"),
        _switchyard("sy-old-classifier", "claude", "haiku", classifier="old"),
    )
}


@pytest.fixture(autouse=True)
def catalog():
    with (
        patch.object(cohort_service, "_catalog_entry", lambda name: catalog_entry(name, MODELS)),
        patch.object(cohort_service, "_switchyard_router", ROUTERS.get),
        patch.object(cohort_service.llm_service, "get_all_llm_model_info", return_value=MODELS),
        patch.object(cohort_service.llm_service, "get_llm_routers", return_value=list(ROUTERS.values())),
    ):
        yield


def _create_tables(connection) -> None:
    metadata = MetaData()
    Table(
        "users",
        metadata,
        Column("id", String, primary_key=True),
        Column("email", String, unique=True),
        schema="codemie",
    )
    UserEnrichment.__table__.to_metadata(metadata)
    for model in (Cohort, CohortMember, CohortModelAssignment):
        model.__table__.to_metadata(metadata)
    metadata.create_all(connection)


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
        await s.execute(insert(users), [{"id": r["user_id"], "email": r["email"]} for r in ROWS])
        await s.execute(insert(UserEnrichment.__table__), ROWS)
        await s.commit()
        yield s
    await engine.dispose()


async def _custom(session, name, emails, ready=True):
    cohort = await cohort_repository.create(session, name)
    await cohort_repository.add_members_batch(session, cohort.id, emails)
    if ready:
        await cohort_repository.mark_ready(session, cohort.id, len(emails))
    return cohort


# --- saving -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_list_is_rejected(session):
    cohort = await _custom(session, "t", ["a1@x.com"])
    with pytest.raises(CohortValidationError):
        await cohort_service.set_models(session, cohort.id, [])


@pytest.mark.asyncio
async def test_name_not_in_catalog_is_rejected_and_nothing_saved(session):
    cohort = await _custom(session, "t", ["a1@x.com"])
    with pytest.raises(CohortValidationError, match="nope"):
        await cohort_service.set_models(session, cohort.id, ["gpt-5", "nope"])
    assert await cohort_repository.get_assignment(session, KIND_CUSTOM, cohort.id, None) is None


async def _custom_with_saved(session, models, default=None):
    cohort = await _custom(session, "t", ["a1@x.com"])
    await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort.id, None, models, default)
    return cohort


@pytest.mark.asyncio
async def test_saved_model_that_left_the_catalog_is_dropped_on_the_next_save(session):
    cohort = await _custom_with_saved(session, ["retired", "gpt-5-deploy"])

    saved = await cohort_service.set_models(session, cohort.id, ["retired", "claude"], "claude")

    assert saved.models == ["claude-deploy"]


@pytest.mark.asyncio
async def test_new_unknown_model_is_rejected_next_to_a_dropped_one(session):
    cohort = await _custom_with_saved(session, ["retired"])

    with pytest.raises(CohortValidationError, match="Unknown models: nope"):
        await cohort_service.set_models(session, cohort.id, ["retired", "nope", "claude"])


@pytest.mark.asyncio
async def test_a_list_of_only_dropped_models_is_rejected_and_the_saved_one_kept(session):
    cohort = await _custom_with_saved(session, ["retired"])

    with pytest.raises(CohortValidationError, match="available"):
        await cohort_service.set_models(session, cohort.id, ["retired"], "retired")
    stored = await cohort_repository.get_assignment(session, KIND_CUSTOM, cohort.id, None)
    assert stored.models == ["retired"]


@pytest.mark.asyncio
async def test_member_with_a_mixed_case_enrichment_email_shows_their_attributes(session):
    cohort = await _custom(session, "t", ["jane_doe@x.com"])

    members = await cohort_service.list_members(session, cohort.id)
    listed = await cohort_service.get_cohort(session, cohort.id)

    assert [(m.email, m.first_name, m.country) for m in members.items] == [("jane_doe@x.com", "Jane", "ES")]
    assert listed.attributes["country"] == "ES"


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [False])
async def test_creating_cohort_is_rejected(session, ready):
    cohort = await _custom(session, "t", ["a1@x.com"], ready=False)
    with pytest.raises(CohortValidationError):
        await cohort_service.set_models(session, cohort.id, ["gpt-5"])


@pytest.mark.asyncio
async def test_failed_cohort_is_rejected(session):
    cohort = await _custom(session, "t", ["a1@x.com"], ready=False)
    await cohort_repository.mark_failed(session, cohort.id, "boom")
    with pytest.raises(CohortValidationError):
        await cohort_service.set_models(session, cohort.id, ["gpt-5"])


@pytest.mark.asyncio
async def test_saved_list_is_stored_as_deployment_names_deduped(session):
    cohort = await _custom(session, "t", ["a1@x.com"])
    saved = await cohort_service.set_models(session, cohort.id, ["gpt-5", "claude", "claude-deploy"], "claude")
    assert saved == cohort_service.SavedModels(["gpt-5-deploy", "claude-deploy"], "claude-deploy")
    stored = await cohort_repository.get_assignment(session, KIND_CUSTOM, cohort.id, None)
    assert stored.models == ["gpt-5-deploy", "claude-deploy"]
    assert stored.default_model == "claude-deploy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("models", "saved"),
    [
        pytest.param(["sy", "gpt-5"], ["sy", "gpt-5-deploy"], id="switchyard-ticked-without-its-models"),
        pytest.param(["auto", "gpt-5"], ["auto", "gpt-5-deploy"], id="auto-router-ticked-without-its-models"),
    ],
)
async def test_a_router_is_stored_under_its_own_name(session, models, saved):
    cohort = await _custom(session, "t", ["a1@x.com"])

    assert (await cohort_service.set_models(session, cohort.id, models, "gpt-5")).models == saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("models", "default", "stored"),
    [
        pytest.param(["sy", "claude", "haiku", "gpt-5"], "sy", "sy", id="switchyard"),
        pytest.param(["sy", "gpt-5"], "sy", "sy", id="switchyard-without-its-models"),
        pytest.param(
            ["sy-old-classifier", "gpt-5"], "sy-old-classifier", "sy-old-classifier", id="deprecated-classifier"
        ),
        pytest.param(["auto", "claude", "haiku", "gpt-5"], "auto", "auto", id="auto-router"),
        pytest.param(["auto", "gpt-5"], "auto", "auto", id="auto-router-without-its-models"),
        pytest.param(["auto-unknown"], "auto-unknown", "auto-unknown", id="auto-router-without-tiers"),
        pytest.param(["gpt-5", "image"], "image", "image-deploy", id="image"),
    ],
)
async def test_a_selected_web_model_or_router_can_be_the_default(session, models, default, stored):
    cohort = await _custom(session, "t", ["a1@x.com"])

    assert (await cohort_service.set_models(session, cohort.id, models, default)).default_model == stored


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("models", "default", "message"),
    [
        pytest.param(["gpt-5"], None, "A default model is required", id="missing"),
        pytest.param(["gpt-5"], "", "A default model is required", id="empty"),
        pytest.param(["gpt-5"], "nope", "Unknown default model: nope", id="unknown"),
        pytest.param(["gpt-5"], "claude", "must be one of the selected models", id="not-selected"),
        pytest.param(["gpt-5", "cli"], "cli", "'cli' is CLI only", id="cli-only"),
        pytest.param(["gpt-5", "sy-cli", "claude", "haiku"], "sy-cli", "'sy-cli' is CLI only", id="cli-only-router"),
        pytest.param(["gpt-5", "off"], "off", "'off' cannot be used (model is not available)", id="disabled"),
        pytest.param(["gpt-5", "gone"], "gone", "'gone' cannot be used (model is not available)", id="retired"),
        pytest.param(["gpt-5", "old"], "old", "'old' cannot be used (model is deprecated)", id="deprecated"),
        pytest.param(
            ["sy-old", "old", "haiku"],
            "sy-old",
            "'sy-old' cannot be used (model is deprecated)",
            id="router-calls-a-deprecated",
        ),
    ],
)
async def test_an_unusable_default_is_rejected_and_nothing_saved(session, models, default, message):
    cohort = await _custom(session, "t", ["a1@x.com"])

    with pytest.raises(CohortValidationError, match=re.escape(message)):
        await cohort_service.set_models(session, cohort.id, models, default)
    assert await cohort_repository.get_assignment(session, KIND_CUSTOM, cohort.id, None) is None


@pytest.mark.asyncio
async def test_a_saved_default_that_left_the_catalog_needs_a_new_one(session):
    cohort = await _custom_with_saved(session, ["retired", "gpt-5-deploy"], "retired")

    with pytest.raises(CohortValidationError, match="'retired' is no longer available; choose a new default"):
        await cohort_service.set_models(session, cohort.id, ["retired", "gpt-5"], "retired")
    saved = await cohort_service.set_models(session, cohort.id, ["retired", "gpt-5"], "gpt-5")
    assert saved == cohort_service.SavedModels(["gpt-5-deploy"], "gpt-5-deploy")


@pytest.mark.asyncio
async def test_an_unchanged_deprecated_default_is_kept(session):
    cohort = await _custom_with_saved(session, ["old-deploy", "gpt-5-deploy"], "old-deploy")

    saved = await cohort_service.set_models(session, cohort.id, ["old", "gpt-5"], "old")

    assert saved.default_model == "old-deploy"


@pytest.mark.asyncio
async def test_predefined_cohort_saves_through_the_same_store(session):
    pid = predefined_id("country", "PL")
    await cohort_service.set_models(session, pid, ["gpt-5"], "gpt-5")
    stored = await cohort_repository.get_assignment(session, KIND_PREDEFINED, "country", "PL")
    assert stored.models == ["gpt-5-deploy"]


@pytest.mark.asyncio
async def test_predefined_cohort_without_live_members_is_rejected(session):
    with pytest.raises(NotFoundException):
        await cohort_service.set_models(session, predefined_id("country", "FR"), ["gpt-5"])


@pytest.mark.asyncio
async def test_unknown_cohort_is_not_found(session):
    with pytest.raises(NotFoundException):
        await cohort_service.set_models(session, "missing", ["gpt-5"])


# --- clearing ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_clear_removes_the_assignment(session):
    cohort = await _custom(session, "t", ["a1@x.com"])
    await cohort_service.set_models(session, cohort.id, ["gpt-5"], "gpt-5")
    await cohort_service.clear_models(session, cohort.id)
    assert await cohort_repository.get_assignment(session, KIND_CUSTOM, cohort.id, None) is None
    assert (await cohort_service.get_cohort(session, cohort.id)).default_model is None


@pytest.mark.asyncio
async def test_clear_without_assignment_is_fine_and_unknown_is_not_found(session):
    cohort = await _custom(session, "t", ["a1@x.com"])
    await cohort_service.clear_models(session, cohort.id)
    with pytest.raises(NotFoundException):
        await cohort_service.clear_models(session, "missing")


# --- orphans ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_orphaned_predefined_assignment_is_listed_and_clearable(session):
    await cohort_repository.upsert_assignment(session, KIND_PREDEFINED, "country", "FR", ["gpt-5-deploy"])
    result = await cohort_service.list_cohorts(session)
    assert [(o.attribute, o.value, o.models) for o in result.orphaned] == [("country", "FR", ["gpt-5-deploy"])]

    await cohort_service.clear_models(session, result.orphaned[0].id)
    assert (await cohort_service.list_cohorts(session)).orphaned == []


# --- user lookup ------------------------------------------------------------


@pytest.mark.asyncio
async def test_by_user_returns_custom_and_predefined_cohorts_with_models(session):
    mine = await _custom(session, "mine", ["a1@x.com"])
    await _custom(session, "other", ["b1@x.com"])
    await _custom(session, "pending", ["a1@x.com"], ready=False)
    await cohort_service.set_models(session, mine.id, ["claude"], "claude")
    await cohort_service.set_models(session, predefined_id("country", "PL"), ["gpt-5"], "gpt-5")

    items = await cohort_service.cohorts_for_user(session, " A1@X.com ")

    got = {(i.name, i.type): (i.id, i.models) for i in items}
    assert got == {
        ("mine", "custom"): (mine.id, ["claude-deploy"]),
        ("PL", "predefined"): (predefined_id("country", "PL"), ["gpt-5-deploy"]),
        ("Dev", "predefined"): (predefined_id("job_title", "Dev"), None),
    }


@pytest.mark.asyncio
async def test_every_read_of_a_cohort_returns_its_default(session):
    mine = await _custom(session, "mine", ["a1@x.com"])
    await cohort_service.set_models(session, mine.id, ["claude", "gpt-5"], "gpt-5")
    await cohort_repository.upsert_assignment(
        session, KIND_PREDEFINED, "country", "FR", ["claude-deploy"], "claude-deploy"
    )

    listed = await cohort_service.list_cohorts(session, types=["custom"])
    detail = await cohort_service.get_cohort(session, mine.id)
    by_user = await cohort_service.cohorts_for_user(session, "a1@x.com")

    assert [(i.name, i.default_model) for i in listed.items] == [("mine", "gpt-5-deploy")]
    assert [o.default_model for o in listed.orphaned] == ["claude-deploy"]
    assert detail.default_model == "gpt-5-deploy"
    assert {i.name: i.default_model for i in by_user}["mine"] == "gpt-5-deploy"


@pytest.mark.asyncio
async def test_by_user_unknown_email_returns_nothing(session):
    assert await cohort_service.cohorts_for_user(session, "ghost@x.com") == []
