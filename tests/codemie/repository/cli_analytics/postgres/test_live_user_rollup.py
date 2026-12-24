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

"""Live-Postgres check that the user start-day rollup serves what the live statements give (EPMCDME-17051). Skipped when
`TEST_LOCAL_PG_URL` is not set or unreachable, or when the database has not run the revision that adds the tables."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.ports import G_USER
from codemie.repository.cli_analytics.postgres import user_rollup as ur
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for
from tests.codemie.repository.cli_analytics.postgres.live_helpers import (
    _COST_SQL,
    _MODULE,
    _REAL_WORK_SQL,
    _engine,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_users_page import _MODEL, _Seed
from tests.codemie.repository.cli_analytics.support.live_rollup_lock import live_rollup_lock
from tests.codemie.service.analytics.handlers.test_coding_agent_pricing import _HAIKU

VERSION = "test-rates-version"


async def _has_tables(engine) -> bool:
    async with engine.acquire() as conn:
        return bool(await conn.fetchval("SELECT to_regclass('user_rollup_day_state') IS NOT NULL"))


async def _forget_days(engine, days) -> None:
    async with engine.acquire() as conn:
        for table in ("user_day_rollup", "user_day_money_rollup", "user_rollup_day_state"):
            await conn.execute(f"DELETE FROM {table} WHERE start_day = ANY($1::date[])", days)  # noqa: S608


@pytest.mark.asyncio
async def test_the_rollup_serves_what_the_live_statements_give_for_the_seeded_users():
    engine = await _engine()
    if not await _has_tables(engine):
        await engine.close()
        pytest.skip("the user rollup tables are not in this database")
    seed = _Seed(real_work=True)
    now = datetime.now(timezone.utc)
    first = seed.t0.date()
    days = sorted({first, now.date()})
    try:
        a, b, c = seed.name("ra"), seed.name("rb"), seed.name("rc")
        await seed.session(engine, "1", a, input_tokens=3000, turns=2, calls=4, ok=3)
        await seed.session(engine, "2", a, input_tokens=1000)
        await seed.session(engine, "3", b, input_tokens=5000, turns=1, calls=2, ok=2)
        await seed.session(engine, "4", c, input_tokens=None, turns=1)  # a developer with nothing priced
        reader = PostgresCliAnalyticsReader(engine)
        reader.set_rates(lambda: VERSION)
        with patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]):
            async with engine.acquire() as conn:
                signatures = await ur.day_signatures(conn, days[0], days[-1])
                for day in days:
                    await ur.build_day(
                        reader, conn, day, model_rates_for, VERSION, signatures.get(day, ur._NO_SESSIONS)
                    )
            start = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
            f = LocalAnalyticsFilter(scope=ur.ROLLUP_SCOPE, start_dt=start, end_dt=datetime.now(timezone.utc))
            served = await reader.rollup_users(f, model_rates_for, 3600)
            assert served is not None

            only = LocalAnalyticsFilter(
                scope=ur.ROLLUP_SCOPE, start_dt=start, end_dt=f.end_dt, developers=[a.lower(), b.lower(), c.lower()]
            )
            async with reader.bounded() as repo:
                await repo.materialize_sel(only)
                live_users = {r["developer_name"]: r for r in await repo.get_users(only)}
                live_facts = {r["developer"]: r for r in await repo.get_developer_session_facts(only)}
                page = await repo.get_users_money_page(only, [model_rates_for(_MODEL)], None, 0)

        users = {r["developer_name"]: r for r in served.user_rows}
        facts = {r["developer"]: r for r in served.developer_facts}
        for dev in (a.lower(), b.lower(), c.lower()):
            for key in ("session_count", "input_tokens", "output_tokens", "top_model"):
                assert users[dev][key] == live_users[dev][key], (dev, key)
            for key in ("turns", "tool_calls", "tool_successes"):
                assert facts[dev][key] == live_facts[dev][key], (dev, key)
        live_cost = {g.keys["user"]: g.cost_usd for g in page.money.groups[G_USER]}
        served_cost = {g.keys["user"]: g.cost_usd for g in served.money_page.money.groups[G_USER]}
        for dev in (a.lower(), b.lower()):
            assert served_cost[dev] == pytest.approx(live_cost[dev])
        assert c.lower() not in served_cost  # nothing priced: in the ranking, not in the money
        ranking = served.money_page.developers
        assert ranking.index(b.lower()) < ranking.index(a.lower()) < ranking.index(c.lower())  # by spend
    finally:
        await seed.cleanup(engine)
        await _forget_days(engine, days)
        await engine.close()


@pytest.mark.asyncio
async def test_build_day_counts_a_session_selected_by_two_class_pairs_once_and_warns():
    """EPMCDME-17300: each subscription/origin pair of a day has its own selection; a session reclassified between two
    of them lands in both (here: the class filter ignored on every selection, as a late reclassification would do)."""
    engine = await _engine()
    if not await _has_tables(engine):
        await engine.close()
        pytest.skip("the user rollup tables are not in this database")
    seed = _Seed(real_work=True)
    day = seed.t0.date()
    original = PostgresCliAnalyticsReader.materialize_sel

    async def ignore_classes(self, f, cohort=None):
        loose = copy.copy(f)
        loose.subscription_types, loose.project_origins = None, None
        await original(self, loose, cohort)

    try:
        async with live_rollup_lock(engine):  # the live tests share one database and its day rows
            try:
                first, second = seed.name("pa"), seed.name("pb")
                sid_a = await seed.session(engine, "1", first, input_tokens=1000)
                sid_b = await seed.session(engine, "2", second, input_tokens=1000)
                async with engine.acquire() as conn:  # two class pairs on the day
                    await conn.execute(
                        "UPDATE session_dims SET subscription_type = 'codemie' WHERE session_id = $1", sid_a
                    )
                    await conn.execute(
                        "UPDATE session_dims SET subscription_type = 'corporate' WHERE session_id = $1", sid_b
                    )
                reader = PostgresCliAnalyticsReader(engine)
                reader.set_rates(lambda: VERSION)
                with (
                    patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]),
                    patch.object(PostgresCliAnalyticsReader, "materialize_sel", ignore_classes),
                    patch.object(ur.logger, "warning") as warning,
                ):
                    async with engine.acquire() as conn:
                        signatures = await ur.day_signatures(conn, day, day)
                        await ur.build_day(
                            reader, conn, day, model_rates_for, VERSION, signatures.get(day, ur._NO_SESSIONS)
                        )
                async with engine.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT usr, sum(session_count)::int AS n FROM user_day_rollup WHERE start_day = $1 "
                        "AND usr = ANY($2::text[]) GROUP BY usr",
                        day,
                        [first.lower(), second.lower()],
                    )
                assert sum(r["n"] for r in rows) == 2, "the two sessions are two sessions, not four"
                assert any(
                    "reclassified" in str(c.args[0]) and str(day) in str(c.args[0]) for c in warning.call_args_list
                )
            finally:
                await seed.cleanup(engine)
                await _forget_days(engine, [day])
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_build_day_drops_a_session_reclassified_after_its_first_pair_was_built_and_warns():
    """EPMCDME-17300: a session counted by the first pair of its day, then reclassified into the second pair before
    that pair is selected, is in both selections and of the second pair's class: only the seen-session guard keeps it
    from being counted twice in its own day."""
    engine = await _engine()
    if not await _has_tables(engine):
        await engine.close()
        pytest.skip("the user rollup tables are not in this database")
    seed = _Seed(real_work=True)
    day = seed.t0.date()
    original = ur._drop_sessions_seen

    async def reclassify_after_the_first_pair(scoped, conn, at, seen, *, remember=True):
        first_pair = not seen
        await original(scoped, conn, at, seen, remember=remember)
        if first_pair:  # the first pair's session now takes the class of the other pair's
            moved = next(iter(seen))
            other = sid_b if moved == sid_a else sid_a
            await conn.execute(
                "UPDATE session_dims SET subscription_type = "
                "(SELECT subscription_type FROM session_dims WHERE session_id = $2) WHERE session_id = $1",
                moved,
                other,
            )

    try:
        async with live_rollup_lock(engine):  # the live tests share one database and its day rows
            try:
                first, second = seed.name("ra"), seed.name("rb")
                sid_a = await seed.session(engine, "1", first, input_tokens=1000)
                sid_b = await seed.session(engine, "2", second, input_tokens=1000)
                async with engine.acquire() as conn:  # two class pairs on the day
                    await conn.execute(
                        "UPDATE session_dims SET subscription_type = 'codemie' WHERE session_id = $1", sid_a
                    )
                    await conn.execute(
                        "UPDATE session_dims SET subscription_type = 'corporate' WHERE session_id = $1", sid_b
                    )
                reader = PostgresCliAnalyticsReader(engine)
                reader.set_rates(lambda: VERSION)
                with (
                    patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]),
                    patch.object(ur, "_drop_sessions_seen", reclassify_after_the_first_pair),
                    patch.object(ur.logger, "warning") as warning,
                ):
                    async with engine.acquire() as conn:
                        signatures = await ur.day_signatures(conn, day, day)
                        await ur.build_day(
                            reader, conn, day, model_rates_for, VERSION, signatures.get(day, ur._NO_SESSIONS)
                        )
                async with engine.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT usr, sum(session_count)::int AS n FROM user_day_rollup WHERE start_day = $1 "
                        "AND usr = ANY($2::text[]) GROUP BY usr",
                        day,
                        [first.lower(), second.lower()],
                    )
                assert (
                    sum(r["n"] for r in rows) == 2
                ), "the moved session is counted once, by the pair that built it first"
                messages = [str(c.args[0]) for c in warning.call_args_list]
                assert any("repeated session" in m and str(day) in m for m in messages), messages
                assert not any("reclassified" in m for m in messages), "the class guard is not what caught it"
            finally:
                await seed.cleanup(engine)
                await _forget_days(engine, [day])
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_a_window_with_a_day_the_rollup_lacks_takes_the_live_path():
    engine = await _engine()
    if not await _has_tables(engine):
        await engine.close()
        pytest.skip("the user rollup tables are not in this database")
    try:
        reader = PostgresCliAnalyticsReader(engine)
        reader.set_rates(lambda: VERSION)
        now = datetime.now(timezone.utc)
        long_ago = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=400)
        f = LocalAnalyticsFilter(scope=ur.ROLLUP_SCOPE, start_dt=long_ago, end_dt=now)

        assert await reader.rollup_users(f, model_rates_for, 3600) is None
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_build_day_drops_a_session_that_did_not_start_in_the_day_and_warns():
    """EPMCDME-17300: the start-day cohort is bounded in `materialize_sel`; this is the second line of defence, so a
    session that slips through (here: the cohort ignored) is dropped rather than written into two day rows."""
    engine = await _engine()
    if not await _has_tables(engine):
        await engine.close()
        pytest.skip("the user rollup tables are not in this database")
    seed = _Seed(real_work=True)
    day = seed.t0.date()
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    early = _Seed(real_work=False)
    early.t0 = midnight - timedelta(hours=1)  # started the day before, still active in `day`
    original = PostgresCliAnalyticsReader.materialize_sel

    async def ignore_cohort(self, f, cohort=None):
        await original(self, f, None)

    try:
        async with live_rollup_lock(engine):  # the live tests share one database and its day rows
            try:
                inside, outside = seed.name("in"), early.name("out")
                await seed.session(engine, "1", inside, input_tokens=1000)
                sid = await early.session(
                    engine, "2", outside, input_tokens=1000, last_event=seed.t0 + timedelta(minutes=1)
                )
                async with engine.acquire() as conn:
                    await conn.execute(_REAL_WORK_SQL, midnight + timedelta(minutes=30), sid)
                    await conn.execute(
                        _COST_SQL, day, sid, outside, _MODEL, 1000, 0, 0, 0, None, None
                    )  # spend on `day`
                reader = PostgresCliAnalyticsReader(engine)
                reader.set_rates(lambda: VERSION)
                with (
                    patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]),
                    patch.object(PostgresCliAnalyticsReader, "materialize_sel", ignore_cohort),
                    patch.object(ur.logger, "warning") as warning,
                ):
                    async with engine.acquire() as conn:
                        signatures = await ur.day_signatures(conn, day, day)
                        await ur.build_day(
                            reader, conn, day, model_rates_for, VERSION, signatures.get(day, ur._NO_SESSIONS)
                        )
                async with engine.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT usr, session_count FROM user_day_rollup WHERE start_day = $1 AND usr = ANY($2::text[])",
                        day,
                        [inside.lower(), outside.lower()],
                    )
                assert {r["usr"]: r["session_count"] for r in rows} == {inside.lower(): 1}
                assert any("outside" in str(c.args[0]) and str(day) in str(c.args[0]) for c in warning.call_args_list)
            finally:
                await seed.cleanup(engine)
                await early.cleanup(engine)
                await _forget_days(engine, [day])
    finally:
        await engine.close()
