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

"""CodeMinions session service: start, get, list and stop during setup (spec AC2, AC7, AC10, AC14)."""

from __future__ import annotations

import copy
from uuid import UUID

import pytest
from sqlmodel import SQLModel

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, RowEnd
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.clients.codeminions_contract import contract as contract_module
from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.errors import InvalidRequest
from codemie.service.codeminions.channel.outbox import control_message_id
from codemie.service.codeminions.sessions.errors import InvalidStartSetup
from codemie.service.codeminions.sessions.egress import egress_from_config, egress_policy_from_config
from codemie.service.codeminions.sessions.service import (
    MAX_START_BYTES,
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    SessionConflict,
    SessionNotFound,
    SessionTooLarge,
    StartRequest,
)
from codemie.service.codeminions.sandbox.errors import NotFound, OutcomeUnknown, ProviderError
from codemie.service.codeminions.sandbox.naming import is_codemie_name
from codemie.service.codeminions.sandbox.values import Readiness
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.sessions.conftest import (
    FakeHostChannel,
    outbox_rows,
    watch_policy,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="admin-1", username="admin")
CONFIG = {"repository": "https://example.invalid/repo.git", "nested": {"keep": ["as", "given"]}}


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine, admit=no_admit)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


# --- start --------------------------------------------------------------------------------------------------------


async def test_start_records_binding_before_create_and_sends_session_start(service, repo, fake_port, fake_host):
    seen_at_create = {}
    original_create = fake_port.create

    async def create(name, template=None, snapshot=None):
        seen_at_create["binding"] = repo.binding_by_actor(name)
        seen_at_create["host_calls"] = list(fake_host.calls)
        return await original_create(name, template=template, snapshot=snapshot)

    fake_port.create = create

    view = await service.start(USER, StartRequest("fix the build", CONFIG, template="tpl-a"))

    assert view.state == SessionState.STARTING
    assert view.phase == SessionPhase.SETUP
    assert view.user_id == USER.id
    assert view.template == "tpl-a"
    assert view.configuration == CONFIG
    assert view.configuration_version == 1
    binding = seen_at_create["binding"]
    assert binding is not None and binding.session_id == view.id
    assert is_codemie_name(binding.actor_name)
    assert view.actor_name == binding.actor_name
    assert seen_at_create["host_calls"] == []
    assert repo.binding(view.id).actor_uid == fake_port.actors[binding.actor_name].uid
    assert fake_host.calls == [
        (
            "send",
            UUID(view.id),
            "session.start",
            {"egress": egress_from_config(), "agent_load_timeout_s": 900},
        )
    ]


REPOS_CONFIG = {
    "repositories": [
        {"name": "api", "url": "https://example.invalid/api.git"},
        {"name": "web", "url": "https://example.invalid/web.git", "branch": "dev"},
    ],
    "setup": "make deps\n",
    "nested": {"keep": ["as", "given"]},
}


async def test_start_sends_repositories_and_setup_at_the_top_and_keeps_the_stored_configuration(
    service, repo, fake_host
):
    request_config = copy.deepcopy(REPOS_CONFIG)

    view = await service.start(USER, StartRequest("fix the build", request_config))

    assert fake_host.calls == [
        (
            "send",
            UUID(view.id),
            "session.start",
            {
                "egress": egress_from_config(),
                "repositories": [
                    {"name": "api", "url": "https://example.invalid/api.git"},
                    {"name": "web", "url": "https://example.invalid/web.git", "branch": "dev"},
                ],
                "setup": "make deps\n",
                "agent_load_timeout_s": 900,
            },
        )
    ]
    assert view.configuration == REPOS_CONFIG
    assert repo.get(view.id).configuration == REPOS_CONFIG


@pytest.mark.parametrize("config_value", [{"repositories": None, "setup": None}, {"nested": 1}])
async def test_start_null_or_absent_repositories_and_setup_give_no_keys(service, fake_host, config_value):
    await service.start(USER, StartRequest("task", config_value))

    assert set(fake_host.calls[0][3]) == {"egress", "agent_load_timeout_s"}


async def test_start_sends_an_empty_repositories_list_as_given(service, fake_host):
    await service.start(USER, StartRequest("task", {"repositories": []}))

    assert fake_host.calls[0][3] == {
        "egress": egress_from_config(),
        "repositories": [],
        "agent_load_timeout_s": 900,
    }


async def test_start_sends_only_the_gateway_and_llm_hosts_in_the_interceptor_and_no_git_or_mirror_fields(
    service, fake_host, monkeypatch
):
    """The interceptor holds exactly the gateway and LLM hosts; no git hosts, git or mirror fields are sent."""
    calls: list[tuple] = []

    def prefixes(user_id, project, setting_ids):
        calls.append((user_id, project, setting_ids))

    monkeypatch.setattr("codemie.service.codeminions.sessions.service.check_session_prefixes", prefixes)
    setting_ids = {"setup": ["set-1"], "work": ["set-1"]}

    await service.start(USER, StartRequest("task", {}, project="p1", setting_ids=setting_ids))

    assert calls == [(USER.id, "p1", setting_ids)]
    payload = fake_host.calls[0][3]
    egress = payload["egress"]
    assert set(egress["interceptor"]) == {"gateway_host", "llm_host"}
    assert "git" not in egress
    assert "mirrors" not in egress
    assert "mirrors" not in payload
    contract_module.load(contract_module.current()).validate_settings(egress)


async def test_a_prefix_conflict_is_a_422_before_any_row_actor_or_send(
    service, repo, fake_port, fake_host, monkeypatch
):
    def conflict(user_id, project, setting_ids):
        raise ExtendedHTTPException(code=422, message="Integration settings 'a' and 'b' share the gateway address 'x'")

    monkeypatch.setattr("codemie.service.codeminions.sessions.service.check_session_prefixes", conflict)

    with pytest.raises(ExtendedHTTPException) as refused:
        await service.start(USER, StartRequest("task", CONFIG, project="p1", setting_ids={"setup": ["a", "b"]}))

    assert refused.value.code == 422
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.list() == []


class CheckingHost(FakeHostChannel):
    """Records ``check`` calls in order into ``events``; optionally raises for one kind."""

    def __init__(self, events: list[str], raises_for: dict[str, Exception] | None = None) -> None:
        super().__init__()
        self.events = events
        self.payloads: dict[str, dict] = {}
        self._raises_for = raises_for or {}

    def check(self, kind: str, payload: dict) -> None:
        self.events.append(kind)
        self.payloads[kind] = payload
        if kind in self._raises_for:
            raise self._raises_for[kind]


async def test_start_checks_both_message_kinds_before_any_write(repo, fake_runtime):
    events: list[str] = []
    host = CheckingHost(events)
    service = CodeMinionsSessionService(repo, fake_runtime, host)
    insert = service._insert_session

    def recording_insert(*args):
        events.append("insert")
        return insert(*args)

    service._insert_session = recording_insert

    await service.start(USER, StartRequest("do it", REPOS_CONFIG))

    assert events[:3] == ["session.start", "session.agent", "insert"]
    assert host.payloads["session.agent"] == {"content": [{"type": "text", "text": "do it"}], "options": {}}


async def test_start_agent_contract_failure_is_422_without_a_row(repo, fake_runtime):
    host = CheckingHost([], {"session.agent": InvalidRequest("bad task")})

    with pytest.raises(InvalidStartSetup):
        await CodeMinionsSessionService(repo, fake_runtime, host).start(USER, StartRequest("do it", {}))

    assert repo.list() == [] and host.calls == []


async def test_start_without_the_session_fields_stores_the_defaults(service, repo):
    view = await service.start(USER, StartRequest("task", {}))

    assert (view.project, view.setting_ids) == (None, {"setup": [], "work": []})
    assert view.tool_call_policy == "approve_for_me"
    row = repo.get(view.id)
    assert (row.project, row.setting_ids) == (None, {"setup": [], "work": []})
    assert row.public_hosts == {"setup": [], "work": []}
    assert row.tool_call_policy == "approve_for_me"


async def test_start_stores_the_public_host_group_ids_and_sends_no_mirror(service, repo, fake_host):
    """The ids are stored as given (an unknown one kept); the start payload carries no package mirror."""
    public_hosts = {"setup": ["npm"], "work": ["pip", "gone"]}

    view = await service.start(USER, StartRequest("task", {}, public_hosts=public_hosts))

    assert repo.get(view.id).public_hosts == public_hosts
    egress = fake_host.calls[0][3]["egress"]
    assert "mirrors" not in egress
    contract_module.load(contract_module.current()).validate_settings(egress)


@pytest.mark.parametrize("policy", ["auto_approve", "approve_for_me", "ask_for_approval"])
async def test_start_stores_the_policy(service, repo, policy):
    view = await service.start(USER, StartRequest("task", {}, tool_call_policy=policy))

    assert view.tool_call_policy == policy
    assert repo.get(view.id).tool_call_policy == policy
    assert not hasattr(view, "auto_approve")


async def test_start_stores_the_given_session_fields_outside_the_configuration(service, repo, fake_host):
    ids = {"setup": ["s-1"], "work": ["w-1", "w-2"]}

    view = await service.start(
        USER, StartRequest("task", CONFIG, project="proj-a", setting_ids=ids, tool_call_policy="auto_approve")
    )

    assert (view.project, view.setting_ids, view.tool_call_policy) == ("proj-a", ids, "auto_approve")
    assert repo.get(view.id).setting_ids == ids
    assert view.configuration == CONFIG
    sent = fake_host.calls[0][3]
    assert set(sent) == {"egress", "agent_load_timeout_s"}


async def test_start_records_template_reported_by_actor(service, fake_port):
    view = await service.start(USER, StartRequest("task", {}))
    assert view.template == "fake-template"


async def test_start_unavailable_runtime_is_503_without_port_calls(service, repo, fake_runtime, fake_port, fake_host):
    fake_runtime.available = False
    with pytest.raises(CodeMinionsUnavailable):
        await service.start(USER, StartRequest("task", CONFIG))
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.list() == []


@pytest.mark.parametrize("setting", ["CODEMINIONS_GATEWAY_BASE_URL", "CODEMINIONS_LLM_BASE_URL"])
async def test_start_without_egress_settings_is_503_naming_them_with_no_row(
    service, repo, fake_port, fake_host, monkeypatch, setting
):
    monkeypatch.setattr(config, setting, "")

    with pytest.raises(CodeMinionsUnavailable) as refused:
        await service.start(USER, StartRequest("task", CONFIG))

    assert setting in refused.value.detail
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.list() == []


async def test_start_whose_message_breaks_the_contract_is_503_with_no_row(service, repo, fake_port, fake_host):
    def check(kind, payload):
        raise InvalidRequest("egress gateway_base")

    fake_host.check = check

    with pytest.raises(CodeMinionsUnavailable):
        await service.start(USER, StartRequest("task", CONFIG))

    assert fake_port.calls == []
    assert repo.list() == []


async def test_start_without_runtime_is_503(repo, fake_host):
    service = CodeMinionsSessionService(repo, None, fake_host)
    with pytest.raises(CodeMinionsUnavailable):
        await service.start(USER, StartRequest("task", CONFIG))
    assert repo.list() == []


async def test_start_too_large_is_422_without_port_calls(service, repo, fake_runtime, fake_port, fake_host):
    checked = []
    original = fake_runtime.availability

    async def availability():
        checked.append(True)
        return await original()

    fake_runtime.availability = availability
    big = {"blob": "x" * MAX_START_BYTES}
    with pytest.raises(SessionTooLarge):
        await service.start(USER, StartRequest("task", big))
    assert checked == []
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.list() == []


class WireCheckingHost(FakeHostChannel):
    """``check`` is the real channel client's pre-send check: envelope, schema and wire size."""

    def check(self, kind: str, payload: dict) -> None:
        FakeRouter().client().check_message("m-1", kind, payload, version=contract_module.current())


async def test_start_just_under_limit_is_accepted(repo, fake_runtime):
    service = CodeMinionsSessionService(repo, fake_runtime, WireCheckingHost())
    view = await service.start(USER, StartRequest("t", {"setup": "x" * (MAX_START_BYTES - 1024)}))
    assert view.state == SessionState.STARTING


async def test_start_wire_over_the_limit_is_422_without_a_row(repo, fake_runtime):
    service = CodeMinionsSessionService(repo, fake_runtime, WireCheckingHost())
    # the stored configuration is under the byte cap, the wire (envelope and egress added) is over it
    with pytest.raises(SessionTooLarge):
        await service.start(USER, StartRequest("t", {"setup": "x" * (MAX_START_BYTES - 40)}))
    assert repo.list() == []


async def test_failed_create_marks_session_failed(service, repo, fake_port, fake_host):
    fake_port.fail("create", ProviderError("boom"))
    view = await service.start(USER, StartRequest("task", CONFIG))
    assert view.state == SessionState.FAILED
    assert fake_host.calls == []


async def test_create_outcome_unknown_keeps_recorded_name(service, repo, fake_port, fake_host):
    fake_port.fail("create", OutcomeUnknown("x"))
    view = await service.start(USER, StartRequest("task", CONFIG))
    assert view.state == SessionState.FAILED
    binding = repo.binding(view.id)
    assert binding is not None and is_codemie_name(binding.actor_name)
    assert binding.ended_at is None
    assert fake_host.calls == []


async def test_start_applies_the_egress_policy_after_create_before_the_bind_write_and_session_start(
    service, repo, fake_port, fake_host
):
    seen = watch_policy(fake_port, fake_host)
    original = fake_port.ensure_egress_policy
    uid_at_policy = {}

    async def ensure(actor_name, policy):
        uid_at_policy["uid"] = repo.binding_by_actor(actor_name).actor_uid
        return await original(actor_name, policy)

    fake_port.ensure_egress_policy = ensure

    view = await service.start(USER, StartRequest("task", CONFIG))

    assert view.state == SessionState.STARTING
    assert seen == [(view.actor_name, [])]
    assert uid_at_policy == {"uid": None}
    methods = [c[0] for c in fake_port.calls]
    assert methods == ["create", "ensure_egress_policy"]
    assert fake_port.egress_policies[view.actor_name] == egress_policy_from_config()
    assert fake_host.kinds() == ["session.start"]


@pytest.mark.parametrize("failure", ["port", "unset"])
async def test_start_policy_failure_deletes_the_actor_by_uid_then_fails(
    service, repo, fake_port, fake_host, monkeypatch, failure
):
    if failure == "port":
        fake_port.fail("ensure_egress_policy", ProviderError("boom"))
    else:
        original_create = fake_port.create

        async def create(name, template=None, snapshot=None):
            monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", "")
            return await original_create(name, template=template, snapshot=snapshot)

        fake_port.create = create
    deleted_uid = {}
    original_delete = fake_port.delete

    async def delete(name, uid=None):
        deleted_uid[name] = uid
        return await original_delete(name, uid=uid)

    fake_port.delete = delete

    view = await service.start(USER, StartRequest("task", CONFIG))

    assert view.state == SessionState.FAILED
    assert fake_port.actors == {}
    assert deleted_uid == {view.actor_name: "actor-uid-1"}
    assert [c[0] for c in fake_port.calls][-1] == "delete"
    assert repo.binding(view.id).actor_uid is None
    assert fake_host.calls == []


async def test_start_losing_post_create_update_to_stop_deletes_actor_by_uid(service, repo, fake_port, fake_host):
    original_create = fake_port.create

    async def create(name, template=None, snapshot=None):
        actor = await original_create(name, template=template, snapshot=snapshot)
        session_id = repo.binding_by_actor(name).session_id
        session = repo.get(session_id)
        assert repo.transition(session_id, session.version, [SessionState.STARTING], SessionState.STOPPING)
        return actor

    fake_port.create = create
    view = await service.start(USER, StartRequest("task", CONFIG))

    assert view.state == SessionState.STOPPING
    assert fake_port.count("delete") == 1
    assert fake_port.actors == {}
    assert fake_host.calls == []


# --- get / list ---------------------------------------------------------------------------------------------------


async def test_get_returns_latest_snapshot_without_port_calls(service, repo, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    session = repo.get(view.id)
    snap_id = repo.begin_snapshot(view.id, session.version, SnapshotReason.PHASE_SWITCH, "cm-tag-1")
    repo.end_step(
        view.id, control_message_id(snap_id), SessionState.STARTING, RowEnd(snap_id, SnapshotRowState.PENDING, "uid-1")
    )
    fake_port.calls.clear()

    got = service.get(view.id)

    assert got.id == view.id
    assert got.latest_snapshot_reason == SnapshotReason.PHASE_SWITCH
    assert got.latest_snapshot_state == SnapshotRowState.PENDING
    assert fake_port.calls == []


async def test_get_unknown_is_404(service):
    with pytest.raises(SessionNotFound):
        service.get("no-such-id")


async def test_list_returns_sessions_without_port_calls(service, fake_port):
    a = await service.start(USER, StartRequest("a", {}))
    b = await service.start(USER, StartRequest("b", {}))
    fake_port.calls.clear()
    views = service.list()
    assert {v.id for v in views} == {a.id, b.id}
    assert all(v.latest_snapshot_reason is None for v in views)
    assert fake_port.calls == []


# --- stop during setup --------------------------------------------------------------------------------------------


async def test_stop_during_setup_sends_stop_deletes_and_takes_no_snapshot(service, repo, engine, fake_port, fake_host):
    view = await service.start(USER, StartRequest("task", CONFIG))
    name = view.actor_name
    fake_host.calls.clear()
    fake_port.calls.clear()

    stopped = await service.stop(view.id)

    assert stopped.state == SessionState.STOPPED
    assert stopped.phase == SessionPhase.SETUP
    assert stopped.stop_reason == "admin"
    # No marker and the sandbox is deleted next: a direct send that writes no outbox row.
    assert fake_host.calls == [("send_unrecorded", UUID(view.id), "session.stop", {})]
    assert outbox_rows(engine, view.id) == []
    assert fake_port.calls == [("delete", name)]
    assert name not in fake_port.actors
    assert repo.latest_snapshot(view.id) is None
    assert repo.binding(view.id).ended_at is not None


async def test_a_continue_landing_right_after_a_stop_during_setup_keeps_its_new_binding_open(service, repo, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    transition = repo.transition

    def transition_then_continue(*args, **kwargs):
        # The session reads ``stopped`` the moment this write commits: a continue's binding writes land here, before
        # the stop step goes on.
        won = transition(*args, **kwargs)
        if won and repo.get(view.id).state == SessionState.STOPPED:
            repo.end_binding_by_id(repo.open_binding(view.id).id)
            repo.insert_binding(view.id, "cm-continued", token_enc="sealed")
        return won

    repo.transition = transition_then_continue
    await service.stop(view.id)

    assert view.actor_name not in fake_port.actors
    assert repo.open_binding(view.id).actor_name == "cm-continued"


async def test_stop_during_setup_treats_not_found_as_deleted(service, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    fake_port.fail("delete", NotFound(view.actor_name))
    stopped = await service.stop(view.id)
    assert stopped.state == SessionState.STOPPED


async def test_stop_during_setup_failed_delete_leaves_stopping(service, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    fake_port.fail("delete", ProviderError("boom"))
    stopped = await service.stop(view.id)
    assert stopped.state == SessionState.STOPPING


async def test_stop_during_setup_rereads_pending_rows(service, repo, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    session = repo.get(view.id)
    snap_id = repo.begin_snapshot(view.id, session.version, SnapshotReason.PHASE_SWITCH, "cm-tag-p")
    repo.end_step(
        view.id, control_message_id(snap_id), SessionState.STARTING, RowEnd(snap_id, SnapshotRowState.PENDING, None)
    )
    await fake_port.snapshot("cm-tag-p", fake_port.actors[view.actor_name])
    fake_port.set_snapshot_readiness("cm-tag-p", Readiness.READY)
    fake_port.calls.clear()

    await service.stop(view.id)

    assert ("get_snapshot", "cm-tag-p") in fake_port.calls
    assert fake_port.count("snapshot") == 0
    assert repo.latest_snapshot(view.id).state == SnapshotRowState.READY


async def test_stop_unknown_session_is_404(service):
    with pytest.raises(SessionNotFound):
        await service.stop("no-such-id")


async def test_stop_of_stopped_session_is_409(service, fake_port):
    view = await service.start(USER, StartRequest("task", CONFIG))
    await service.stop(view.id)
    fake_port.calls.clear()
    with pytest.raises(SessionConflict):
        await service.stop(view.id)
    assert fake_port.calls == []


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------


async def test_start_keeps_db_work_and_the_token_seal_off_the_loop(service, repo, fake_port, fake_host):
    with watch_loop() as guard:
        view = await service.start(USER, StartRequest("task", CONFIG, template="tpl-a"))

    guard.assert_clean()
    assert view.state == SessionState.STARTING


async def test_a_failed_create_and_a_stop_during_setup_keep_db_work_off_the_loop(service, repo, fake_port, fake_host):
    fake_port.fail("create", ProviderError("boom"))
    with watch_loop() as guard:
        failed = await service.start(USER, StartRequest("task", CONFIG, template="tpl-a"))
    guard.assert_clean()
    assert failed.state == SessionState.FAILED

    started = await service.start(USER, StartRequest("task", CONFIG, template="tpl-a"))
    with watch_loop() as guard:
        stopped = await service.stop(started.id)
    guard.assert_clean()
    assert stopped.state == SessionState.STOPPED


# --- egress policy admission (AC8) --------------------------------------------------------------------------------

BAD_POLICIES = [
    ("CODEMINIONS_GATEWAY_BASE_URL", "https://10.0.0.5"),
    ("CODEMINIONS_LLM_BASE_URL", "https://LLM.example.invalid"),
    ("CODEMINIONS_LLM_BASE_URL", "https://gateway.example.invalid"),  # the gateway's host and port again
]


@pytest.mark.parametrize(("setting", "value"), BAD_POLICIES)
async def test_start_with_an_invalid_egress_policy_is_503_with_no_row_and_no_create(
    service, repo, fake_port, fake_host, monkeypatch, setting, value
):
    monkeypatch.setattr(config, setting, value)

    with pytest.raises(CodeMinionsUnavailable):
        await service.start(USER, StartRequest("task", CONFIG))

    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.list() == []


async def test_start_zero_repositories_sends_an_empty_list_and_the_setup_script(service, fake_host):
    await service.start(USER, StartRequest("task", {"repositories": [], "setup": "make deps"}))

    payload = fake_host.calls[0][3]
    assert payload["repositories"] == []
    assert payload["setup"] == "make deps"


async def test_start_oversized_instructions_is_422_naming_the_field_without_a_row(service, repo, fake_host):
    secret_text = "é" * MAX_START_BYTES
    with pytest.raises(SessionTooLarge) as caught:
        await service.start(USER, StartRequest("task", {}, instructions=secret_text))

    assert "instructions" in str(caught.value)
    assert "é" not in str(caught.value)
    assert fake_host.calls == []
    assert repo.list() == []
