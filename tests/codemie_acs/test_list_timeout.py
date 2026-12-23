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

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session

from codemie.configs import config
from codemie.rest_api.models.assistant import Assistant
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.repository.list_timeout import StatementTimeoutStopped, list_settings_hook
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import NO_HOOK, ListAccess
from codemie_acs.service.errors import AcsError
from codemie_acs.service.mode import AcsMode
from codemie_acs.vocabulary import ObjectType
from tests.codemie_acs.capture import check_failure_records, set_mode, statements
from tests.codemie_acs.test_facade import READER

ACS_TIMEOUT_MS = 150
PREVIOUS_TIMEOUT = "500ms"
SHOW_TIMEOUT = text("SHOW statement_timeout")
SLEEP_LONGER_THAN_ACS_TIMEOUT = text("SELECT pg_sleep(1)")
SLEEP_SHORTER_THAN_ACS_TIMEOUT = text("SELECT pg_sleep(0.02)")
SET_PREVIOUS = text(f"SET LOCAL statement_timeout = '{PREVIOUS_TIMEOUT}'")
OPERATION = "assistant.list"
LIST_SITE = "/v1/assistants"


@pytest.fixture(autouse=True)
def acs_timeout(monkeypatch):
    monkeypatch.setattr(config, "ACS_LIST_STATEMENT_TIMEOUT_MS", ACS_TIMEOUT_MS)


@pytest.fixture
def default_timeout(sync_engine) -> str:
    with Session(sync_engine) as plain:
        return _shown(plain)


@pytest.fixture
def session(sync_engine):
    with Session(sync_engine) as opened:
        yield opened


def _extra(executed: list[str]) -> list[str]:
    return [s for s in executed if s != str(SHOW_TIMEOUT)]


def _shown(session: Session) -> str:
    return session.execute(SHOW_TIMEOUT).scalar_one()


def _native_access(sync_engine) -> ListAccess:
    set_mode(sync_engine, AcsMode.ENFORCE)
    return facade.visible(make_context(READER, "corr"), OPERATION, LIST_SITE, model=Assistant)


def test_inside_the_block_the_timeout_is_the_acs_value_and_two_statements_ran(session):
    session.execute(SET_PREVIOUS)

    with statements() as executed, list_settings_hook(session):
        inside = _shown(session)

    assert inside == f"{ACS_TIMEOUT_MS}ms"
    assert len(_extra(executed)) == 2
    assert all("set_config" in s for s in _extra(executed))


@pytest.mark.parametrize(
    ("setting", "previous", "expected"), [("jit", "on", "off"), ("max_parallel_workers_per_gather", "3", "0")]
)
def test_a_planner_setting_holds_only_inside_the_block(session, setting, previous, expected):
    session.execute(text(f"SET LOCAL {setting} = {previous}"))

    with list_settings_hook(session):
        inside = session.execute(text(f"SHOW {setting}")).scalar_one()

    assert inside == expected
    assert session.execute(text(f"SHOW {setting}")).scalar_one() == previous


def test_after_the_block_the_previous_non_default_value_holds(session):
    session.execute(SET_PREVIOUS)

    with list_settings_hook(session):
        session.execute(SLEEP_SHORTER_THAN_ACS_TIMEOUT)

    assert _shown(session) == PREVIOUS_TIMEOUT


def test_a_session_with_no_statement_run_yet_gets_the_value_and_gives_it_back(sync_engine, default_timeout):
    with Session(sync_engine) as fresh:
        assert not fresh.in_transaction()

        with list_settings_hook(fresh):
            inside = _shown(fresh)

        after = _shown(fresh)

    assert inside == f"{ACS_TIMEOUT_MS}ms"
    assert after == default_timeout


def test_the_setting_is_read_when_the_hook_is_called(session, monkeypatch):
    monkeypatch.setattr(config, "ACS_LIST_STATEMENT_TIMEOUT_MS", 321)

    with list_settings_hook(session):
        inside = _shown(session)

    assert inside == "321ms"


def test_a_write_longer_than_the_acs_value_passes_later_in_the_transaction(session, default_timeout):
    session.execute(text("CREATE TEMP TABLE slow_write (x int)"))

    with list_settings_hook(session):
        session.execute(SLEEP_SHORTER_THAN_ACS_TIMEOUT)

    session.execute(text("INSERT INTO slow_write SELECT 1 FROM (SELECT pg_sleep(0.4)) AS slept"))

    assert session.execute(text("SELECT count(*) FROM slow_write")).scalar_one() == 1
    assert _shown(session) == default_timeout


def test_after_a_stopped_statement_and_a_rollback_to_an_earlier_savepoint_the_previous_value_holds(session):
    session.execute(SET_PREVIOUS)
    savepoint = session.begin_nested()

    with pytest.raises(StatementTimeoutStopped), list_settings_hook(session):
        session.execute(SLEEP_LONGER_THAN_ACS_TIMEOUT)

    savepoint.rollback()

    assert _shown(session) == PREVIOUS_TIMEOUT


def test_a_stopped_statement_tries_no_restore(session):
    with statements() as executed, pytest.raises(StatementTimeoutStopped), list_settings_hook(session):
        session.execute(SLEEP_LONGER_THAN_ACS_TIMEOUT)

    assert len([s for s in executed if "set_config" in s]) == 1
    assert len(_extra(executed)) == 2


def test_an_error_that_is_not_a_database_error_restores_the_previous_value_and_passes_unchanged(session):
    session.execute(SET_PREVIOUS)

    with pytest.raises(RuntimeError, match="stopped"), list_settings_hook(session):
        raise RuntimeError("stopped")

    assert _shown(session) == PREVIOUS_TIMEOUT


def test_another_database_error_passes_unchanged(session):
    with pytest.raises(ProgrammingError) as caught, list_settings_hook(session):
        session.execute(text("SELECT * FROM table_that_does_not_exist"))

    assert isinstance(caught.value, DBAPIError)
    assert caught.value.orig.pgcode == "42P01"


def test_the_native_hook_turns_a_stop_into_the_acs_500_with_one_log_line(session, sync_engine, captured_logs):
    access = _native_access(sync_engine)

    with pytest.raises(AcsError) as caught, access.hook(session):
        session.execute(SLEEP_LONGER_THAN_ACS_TIMEOUT)

    assert caught.value.code == 500
    assert len(check_failure_records(captured_logs)) == 1
    assert f"site={LIST_SITE}," in check_failure_records(captured_logs)[0].message
    assert len([r for r in captured_logs if r.level >= logging.ERROR]) == 1


def test_the_native_hook_passes_another_database_error_unchanged(session, sync_engine, captured_logs):
    access = _native_access(sync_engine)

    with pytest.raises(ProgrammingError), access.hook(session):
        session.execute(text("SELECT * FROM table_that_does_not_exist"))

    assert check_failure_records(captured_logs) == []


def _abort_the_transaction(session: Session) -> None:
    with pytest.raises(DBAPIError):
        session.execute(text("SELECT 1 / 0"))


def test_the_native_hook_turns_a_failed_set_statement_into_the_acs_500_with_one_log_line(
    session, sync_engine, captured_logs
):
    access = _native_access(sync_engine)
    _abort_the_transaction(session)

    with pytest.raises(AcsError) as caught, access.hook(session):
        pass

    assert caught.value.code == 500
    assert len(check_failure_records(captured_logs)) == 1
    assert f"site={LIST_SITE}," in check_failure_records(captured_logs)[0].message


def test_the_native_hook_turns_a_failed_restore_statement_into_the_acs_500_with_one_log_line(
    session, sync_engine, captured_logs
):
    access = _native_access(sync_engine)

    with pytest.raises(AcsError) as caught, access.hook(session):
        _abort_the_transaction(session)

    assert caught.value.code == 500
    assert len(check_failure_records(captured_logs)) == 1
    assert f"site={LIST_SITE}," in check_failure_records(captured_logs)[0].message


def test_the_native_hook_sets_the_acs_value_for_the_statement_it_wraps(session, sync_engine, default_timeout):
    access = _native_access(sync_engine)

    with access.hook(session):
        inside = _shown(session)

    assert inside == f"{ACS_TIMEOUT_MS}ms"
    assert _shown(session) == default_timeout


def test_the_legacy_access_carries_a_hook_that_issues_no_statement(session):
    access = LegacyAdapter().list_access(make_context(READER, "corr"), ObjectType.ASSISTANT, OPERATION, Assistant)

    with statements() as executed, access.hook(session):
        pass

    assert access.hook is NO_HOOK
    assert executed == []
