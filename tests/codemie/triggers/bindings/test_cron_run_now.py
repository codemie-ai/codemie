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
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.triggers.bindings.cron import Cron, Job, _tracked_run, _tracked_run_sync
from codemie.triggers.bindings.manual_runs import (
    execute_manual_run,
    fail_interrupted_runs,
    fail_stale_runs,
    pickup_manual_runs,
)
from codemie.triggers.bindings.run_tracking import ActorInvocationError, in_flight, in_flight_run_ids

MANUAL_RUNS = "codemie.triggers.bindings.manual_runs"
REPO_PATH = "codemie.repository.scheduler_run_repository.SchedulerRunRepository"
RUN_PATH = "codemie.rest_api.models.scheduler_run.SchedulerRun"


@pytest.fixture
def cron_instance():
    return Cron()


def _job(func, kwargs=None):
    return Job(job_id="sched-1", modified_at=None, instance=MagicMock(func=func, kwargs=kwargs or {"a": 1}))


async def _pickup(cron):
    await pickup_manual_runs(cron.jobs, cron._manual_run_tasks, cron._manual_run_executor)


async def _drain(cron):
    await asyncio.gather(*list(cron._manual_run_tasks))
    await asyncio.sleep(0)


# ── _tracked_run / _tracked_run_sync with run_id ─────────────────────────────


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_with_run_id_updates_existing_row(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    actor = AsyncMock(return_value={"conversation_id": "c1"})

    await _tracked_run(actor, scheduler_id="s1", run_id="run-9", assistant_id="a1", task="t")

    repo.create.assert_not_called()
    mock_run_cls.assert_not_called()
    repo.update.assert_called_once()
    assert repo.update.call_args[0][0] == "run-9"
    fields = repo.update.call_args[0][1]
    assert fields["status"] == "completed"
    assert fields["conversation_id"] == "c1"
    assert "input_data" not in fields
    actor.assert_awaited_once_with(assistant_id="a1", task="t")


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_with_run_id_failure_marks_existing_row_failed(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    actor = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await _tracked_run(actor, scheduler_id="s1", run_id="run-9")

    repo.create.assert_not_called()
    assert repo.update.call_args[0][0] == "run-9"
    assert repo.update.call_args[0][1]["status"] == "failed"


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_without_run_id_still_creates_scheduled_run(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    repo.create_run_guarded.return_value = None
    mock_run_cls.return_value = MagicMock(id="new-1")

    await _tracked_run(AsyncMock(return_value=None), scheduler_id="s1", task="t")

    assert mock_run_cls.call_args[1]["trigger"] == "scheduled"
    repo.create_run_guarded.assert_called_once()
    assert repo.update.call_args[0][0] == "new-1"


@patch(RUN_PATH)
@patch(REPO_PATH)
def test_tracked_run_sync_with_run_id_updates_existing_row(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    actor = MagicMock(return_value=None)

    _tracked_run_sync(actor, scheduler_id="s1", resource_id="r1", run_id="run-9", payload="p")

    repo.create.assert_not_called()
    mock_run_cls.assert_not_called()
    assert repo.update.call_args[0][0] == "run-9"
    fields = repo.update.call_args[0][1]
    assert fields["status"] == "completed"
    assert "input_data" not in fields
    actor.assert_called_once_with(payload="p")


@patch(RUN_PATH)
@patch(REPO_PATH)
def test_tracked_run_sync_without_run_id_still_creates_scheduled_run(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    repo.create_run_guarded.return_value = None
    mock_run_cls.return_value = MagicMock(id="new-1")

    _tracked_run_sync(MagicMock(return_value=None), scheduler_id="s1", resource_id="r1")

    assert mock_run_cls.call_args[1]["trigger"] == "scheduled"
    repo.create_run_guarded.assert_called_once()


# ── watcher pickup ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_claims_and_runs_coroutine_job_with_run_id(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    func = AsyncMock()
    cron_instance.jobs["sched-1"] = _job(func, {"actor_fn": "x", "scheduler_id": "sched-1"})
    cron_instance.scheduler = MagicMock()

    await _pickup(cron_instance)
    await _drain(cron_instance)

    assert repo.claim_manual_run.call_args[0][0] == "run-1"
    func.assert_awaited_once_with(actor_fn="x", scheduler_id="sched-1", run_id="run-1")
    assert not cron_instance._manual_run_tasks
    cron_instance.scheduler.add_job.assert_not_called()
    cron_instance.scheduler.modify_job.assert_not_called()
    cron_instance.scheduler.reschedule_job.assert_not_called()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_runs_sync_job_in_thread_with_run_id(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    func = MagicMock()
    cron_instance.jobs["sched-1"] = _job(func, {"scheduler_id": "sched-1", "payload": "p"})

    await _pickup(cron_instance)
    await _drain(cron_instance)

    func.assert_called_once_with(scheduler_id="sched-1", payload="p", run_id="run-1")


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_registers_the_run_in_flight_from_before_the_claim_until_its_task_ends(
    mock_repo_cls, cron_instance
):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    seen_at_claim = []

    def claim(*_):
        seen_at_claim.append("run-1" in in_flight_run_ids())
        return True

    repo.claim_manual_run.side_effect = claim
    cron_instance.jobs["sched-1"] = _job(AsyncMock())

    await _pickup(cron_instance)
    assert "run-1" in in_flight_run_ids()  # the task has not started yet
    await _drain(cron_instance)

    assert seen_at_claim == [True]
    assert "run-1" not in in_flight_run_ids()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_lost_claim_does_not_leave_the_run_in_flight(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = False
    cron_instance.jobs["sched-1"] = _job(AsyncMock())

    await _pickup(cron_instance)

    assert "run-1" not in in_flight_run_ids()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_claim_error_does_not_leave_the_run_in_flight(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.side_effect = RuntimeError("db down")
    cron_instance.jobs["sched-1"] = _job(AsyncMock())

    await _pickup(cron_instance)

    assert "run-1" not in in_flight_run_ids()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_lost_claim_launches_nothing(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = False
    func = AsyncMock()
    cron_instance.jobs["sched-1"] = _job(func)

    await _pickup(cron_instance)

    func.assert_not_called()
    assert not cron_instance._manual_run_tasks


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_run_without_job_stays_unclaimed(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="missing")]

    await _pickup(cron_instance)

    repo.claim_manual_run.assert_not_called()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_swallows_and_logs_errors(mock_repo_cls, cron_instance):
    mock_repo_cls.return_value.list_unclaimed_manual_runs.side_effect = RuntimeError("db down")

    with patch(f"{MANUAL_RUNS}.logger") as mock_logger:
        await _pickup(cron_instance)

    mock_logger.error.assert_called_once()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_task_failure_is_logged_and_task_discarded(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    cron_instance.jobs["sched-1"] = _job(AsyncMock(side_effect=RuntimeError("boom")))

    with patch(f"{MANUAL_RUNS}.logger") as mock_logger:
        await _pickup(cron_instance)
        await asyncio.gather(*list(cron_instance._manual_run_tasks), return_exceptions=True)
        await asyncio.sleep(0)

    mock_logger.error.assert_called_once()
    assert not cron_instance._manual_run_tasks


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_one_failing_run_does_not_skip_the_rest(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [
        MagicMock(id="run-1", scheduler_id="sched-1"),
        MagicMock(id="run-2", scheduler_id="sched-1"),
    ]
    repo.claim_manual_run.side_effect = [RuntimeError("db blip"), True]
    func = AsyncMock()
    cron_instance.jobs["sched-1"] = _job(func, {"scheduler_id": "sched-1"})

    await _pickup(cron_instance)
    await _drain(cron_instance)

    func.assert_awaited_once_with(scheduler_id="sched-1", run_id="run-2")


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_failure_after_claim_marks_run_failed(mock_repo_cls, cron_instance):
    """A job func that never reaches _tracked_run (e.g. rejects run_id) must not leave the run orphaned."""
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    cron_instance.jobs["sched-1"] = _job(MagicMock(side_effect=TypeError("unexpected keyword run_id")))

    await _pickup(cron_instance)
    await _drain(cron_instance)

    run_id, fields = repo.update.call_args[0]
    assert run_id == "run-1"
    assert fields["status"] == "failed"
    assert fields["error_data"] == {"message": "unexpected keyword run_id", "type": "TypeError"}


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_sync_job_runs_on_dedicated_bounded_executor(mock_repo_cls, cron_instance):
    import threading

    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    seen: list[str] = []
    cron_instance.jobs["sched-1"] = _job(lambda **_: seen.append(threading.current_thread().name))

    await _pickup(cron_instance)
    await _drain(cron_instance)

    assert seen and seen[0].startswith("manual-run")


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_pickup_sync_job_still_runs_after_shutdown_and_restart_on_same_instance(mock_repo_cls, cron_instance):
    """NodeController reuses one Cron across leadership cycles: shutdown() then start_async() again."""
    repo = mock_repo_cls.return_value
    repo.list_unclaimed_manual_runs.return_value = [MagicMock(id="run-1", scheduler_id="sched-1")]
    repo.claim_manual_run.return_value = True
    seen: list[str] = []

    with patch("codemie.triggers.bindings.cron.AsyncIOScheduler"):
        await cron_instance.start_async()
        cron_instance.shutdown()
        await cron_instance.start_async()

    cron_instance.jobs["sched-1"] = _job(lambda **_: seen.append("ran"))
    await _pickup(cron_instance)
    await _drain(cron_instance)

    assert seen == ["ran"]
    repo.update.assert_not_called()  # no executor RuntimeError -> row not force-failed
    assert not cron_instance._manual_run_tasks


@pytest.mark.asyncio
async def test_watch_settings_calls_pickup_after_actualize(cron_instance):
    order = []
    with (
        patch(f"{MANUAL_RUNS}.fail_stale_runs", new=AsyncMock()),
        patch.object(cron_instance, "_Cron__get_settings", return_value=[]),
        patch.object(cron_instance, "_Cron__actualize_jobs", side_effect=lambda **_: order.append("actualize")),
        patch(f"{MANUAL_RUNS}.pickup_manual_runs", new=AsyncMock(side_effect=lambda *_: order.append("pickup"))),
    ):
        await cron_instance._Cron__watch_settings()

    assert order == ["actualize", "pickup"]


# ── stale sweeps ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_start_async_fails_interrupted_runs_once(mock_repo_cls, cron_instance):
    with patch("codemie.triggers.bindings.cron.AsyncIOScheduler"):
        await cron_instance.start_async()

    mock_repo_cls.return_value.fail_interrupted_runs.assert_called_once_with(frozenset())


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_start_async_spares_runs_still_executing_in_this_process(mock_repo_cls, cron_instance):
    with in_flight("run-alive"), patch("codemie.triggers.bindings.cron.AsyncIOScheduler"):
        await cron_instance.start_async()

    mock_repo_cls.return_value.fail_interrupted_runs.assert_called_once_with(frozenset({"run-alive"}))


def test_in_flight_is_reference_counted():
    with in_flight("run-1"):
        with in_flight("run-1"):
            assert "run-1" in in_flight_run_ids()
        assert "run-1" in in_flight_run_ids()  # the outer registration still holds
    assert "run-1" not in in_flight_run_ids()


@pytest.mark.asyncio
async def test_manual_run_is_in_flight_while_its_sync_job_waits_for_an_executor_worker():
    import threading

    release = threading.Event()

    def sync_job(**_):
        release.wait(5)

    executor = MagicMock()
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(execute_manual_run(MagicMock(), "run-5", sync_job, {}, executor))
    executor.submit.side_effect = lambda fn, *a: loop.run_in_executor(None, fn, *a)
    await asyncio.sleep(0)
    assert "run-5" in in_flight_run_ids()
    release.set()
    await task
    assert "run-5" not in in_flight_run_ids()


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_scheduled_run_is_in_flight_when_its_row_is_inserted(mock_repo_cls, mock_run_cls):
    mock_run_cls.return_value.id = "run-s1"
    seen = []
    mock_repo_cls.return_value.create_run_guarded.side_effect = lambda run, *a: seen.append(in_flight_run_ids()) or None

    await _tracked_run(AsyncMock(return_value=None), scheduler_id="s1", assistant_id="a1", task="t")

    assert seen == [frozenset({"run-s1"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
@patch(REPO_PATH)
async def test_tracked_run_is_in_flight_only_while_the_actor_runs(_repo_cls, fails):
    seen = []

    async def actor(**_):
        seen.append(set(in_flight_run_ids()))
        if fails:
            raise RuntimeError("boom")

    if fails:
        with pytest.raises(RuntimeError):
            await _tracked_run(actor, scheduler_id="s1", run_id="run-9")
    else:
        await _tracked_run(actor, scheduler_id="s1", run_id="run-9")

    assert seen == [{"run-9"}]
    assert "run-9" not in in_flight_run_ids()


@patch(REPO_PATH)
def test_tracked_run_sync_is_in_flight_only_while_the_actor_runs(_repo_cls):
    seen = []
    _tracked_run_sync(lambda **_: seen.append(set(in_flight_run_ids())), scheduler_id="s1", run_id="run-9")

    assert seen == [{"run-9"}]
    assert "run-9" not in in_flight_run_ids()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_start_async_swallows_interrupted_sweep_errors(mock_repo_cls, cron_instance):
    mock_repo_cls.return_value.fail_interrupted_runs.side_effect = RuntimeError("db down")

    with patch("codemie.triggers.bindings.cron.AsyncIOScheduler") as scheduler_cls:
        with patch(f"{MANUAL_RUNS}.logger") as mock_logger:
            await cron_instance.start_async()

    mock_logger.error.assert_called_once()
    scheduler_cls.return_value.start.assert_called_once()


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_watch_settings_runs_timeout_sweeps_with_configured_values(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    with (
        patch.object(cron_instance, "_Cron__get_settings", return_value=[]),
        patch.object(cron_instance, "_Cron__actualize_jobs"),
        patch(f"{MANUAL_RUNS}.pickup_manual_runs", new=AsyncMock()),
        patch(f"{MANUAL_RUNS}.config") as mock_config,
    ):
        mock_config.SCHEDULER_RUN_QUEUED_TIMEOUT = 111
        mock_config.SCHEDULER_RUN_MAX_DURATION = 222
        await cron_instance._Cron__watch_settings()

    repo.fail_stale_unclaimed.assert_called_once_with(111)
    repo.fail_overlong.assert_called_once_with(222)


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_stale_sweep_error_does_not_stop_other_sweep(mock_repo_cls, cron_instance):
    repo = mock_repo_cls.return_value
    repo.fail_stale_unclaimed.side_effect = RuntimeError("db down")

    with patch(f"{MANUAL_RUNS}.logger") as mock_logger:
        await fail_stale_runs()

    repo.fail_overlong.assert_called_once()
    mock_logger.error.assert_called_once()


# ── cron fires share the "Run now" admission guard ───────────────────────────


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_skips_scheduled_fire_while_a_run_is_active(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    repo.create_run_guarded.return_value = "Scheduler is already running"
    actor = AsyncMock()

    await _tracked_run(actor, scheduler_id="s1", task="t")

    actor.assert_not_awaited()
    skipped = mock_run_cls.return_value
    assert skipped.status == "skipped"
    repo.create.assert_called_once_with(skipped)
    repo.update.assert_not_called()


@patch(RUN_PATH)
@patch(REPO_PATH)
def test_tracked_run_sync_skips_scheduled_fire_while_a_run_is_active(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    repo.create_run_guarded.return_value = "Scheduler is already running"
    actor = MagicMock()

    _tracked_run_sync(actor, scheduler_id="s1", resource_id="r1", payload=MagicMock())

    actor.assert_not_called()
    assert mock_run_cls.return_value.status == "skipped"
    repo.update.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.triggers.bindings.cron.is_trigger_owner_active", return_value=False)
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_manual_run_of_inactive_owner_is_skipped(mock_repo_cls, mock_run_cls, _active):
    repo = mock_repo_cls.return_value
    actor = AsyncMock()

    await _tracked_run(actor, scheduler_id="s1", run_id="run-9", user_id="owner-1")

    actor.assert_not_awaited()
    assert repo.update.call_args[0][0] == "run-9"
    assert repo.update.call_args[0][1]["status"] == "skipped"


# ── workflow runs stay running until the workflow execution finishes ─────────

WORKFLOW_EXECUTION = "codemie.core.workflow_models.workflow_execution.WorkflowExecution"


def _execution(status):
    from codemie.core.workflow_models.workflow_execution import WorkflowExecution, WorkflowExecutionStatusEnum

    return [WorkflowExecution(workflow_id="wf", execution_id="ex", overall_status=WorkflowExecutionStatusEnum(status))]


async def _run_workflow(repo_cls, statuses):
    """Run a workflow job whose execution reports `statuses` on successive polls."""
    actor = AsyncMock(return_value={"resource_execution_id": "exec-1"})
    with (
        patch(f"{WORKFLOW_EXECUTION}.get_by_execution_id", side_effect=statuses) as lookup,
        patch("codemie.triggers.bindings.run_tracking.WORKFLOW_POLL_INTERVAL_SECONDS", 0),
    ):
        await _tracked_run(actor, scheduler_id="s1", run_id="run-9", workflow_id="w1")
    return repo_cls.return_value.update.call_args_list, lookup


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_stays_running_until_execution_succeeds(mock_repo_cls, _run_cls):
    updates, lookup = await _run_workflow(
        mock_repo_cls, [_execution("In Progress"), _execution("In Progress"), _execution("Succeeded")]
    )

    assert lookup.call_count == 3
    assert updates[0][0][1] == {"resource_execution_id": "exec-1"}  # linked while still running
    assert len(updates) == 2  # the terminal write comes only after the last poll
    assert updates[1][0][1]["status"] == "completed"
    assert updates[1][0][1]["resource_execution_id"] == "exec-1"


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_stays_running_while_execution_is_not_started(mock_repo_cls, _run_cls):
    updates, lookup = await _run_workflow(mock_repo_cls, [_execution("Not Started"), _execution("Succeeded")])

    assert lookup.call_count == 2
    assert len(updates) == 2  # the terminal write comes only after the second poll
    assert updates[1][0][1]["status"] == "completed"


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_stays_running_while_execution_is_recovering(mock_repo_cls, _run_cls):
    updates, lookup = await _run_workflow(
        mock_repo_cls, [_execution("RECOVERING"), _execution("RECOVERING"), _execution("Succeeded")]
    )

    assert lookup.call_count == 3
    assert len(updates) == 2  # the terminal write comes only after the recovery ended
    assert updates[1][0][1]["status"] == "completed"


@pytest.mark.parametrize("status", ["In Progress", "Not Started", "RECOVERING"])
def test_workflow_execution_is_active_while_waiting_or_running(status):
    assert _execution(status)[0].is_active()


@pytest.mark.parametrize(
    "status", ["Interrupted", "Failed", "Succeeded", "Aborted", "AUTHENTICATION_REQUIRED", "NEEDS_TRIAGE"]
)
def test_workflow_execution_is_not_active_once_it_stopped(status):
    assert not _execution(status)[0].is_active()


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_survives_a_transient_poll_error(mock_repo_cls, _run_cls):
    updates, lookup = await _run_workflow(
        mock_repo_cls, [RuntimeError("db blip"), _execution("In Progress"), _execution("Succeeded")]
    )

    assert lookup.call_count == 3
    assert updates[-1][0][1]["status"] == "completed"


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_gives_up_after_consecutive_poll_errors(mock_repo_cls, _run_cls):
    from codemie.triggers.bindings.run_tracking import WORKFLOW_POLL_MAX_CONSECUTIVE_ERRORS

    with pytest.raises(RuntimeError, match="db down"):
        await _run_workflow(mock_repo_cls, [RuntimeError("db down")] * WORKFLOW_POLL_MAX_CONSECUTIVE_ERRORS)

    fields = mock_repo_cls.return_value.update.call_args_list[-1][0][1]
    assert fields["status"] == "failed"
    assert fields["error_data"]["message"] == "db down"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Failed", "Aborted"])
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_failed_execution_fails_the_run(mock_repo_cls, _run_cls, status):
    updates, _ = await _run_workflow(mock_repo_cls, [_execution(status)])

    fields = updates[-1][0][1]
    assert fields["status"] == "failed"
    assert fields["error_data"] == {"message": f"Workflow execution {status}", "type": "WorkflowExecutionError"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("Interrupted", "Workflow was interrupted before completing"),
        (
            "AUTHENTICATION_REQUIRED",
            "Workflow requires authentication: renew the integration credentials and run again",
        ),
        ("NEEDS_TRIAGE", "Workflow needs manual triage after recovery"),
    ],
)
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_stopped_before_completing_fails_the_run(mock_repo_cls, _run_cls, status, message):
    updates, _ = await _run_workflow(mock_repo_cls, [_execution(status)])

    fields = updates[-1][0][1]
    assert fields["status"] == "failed"
    assert fields["error_data"] == {"message": message, "type": "WorkflowExecutionError"}
    assert _messages(fields["logs"]) == [
        ("INFO", "Run started"),
        ("ERROR", "Run failed"),
    ]  # the reason is in error_data


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_missing_execution_row_completes_instead_of_hanging(mock_repo_cls, _run_cls):
    updates, lookup = await _run_workflow(mock_repo_cls, [[]])

    assert lookup.call_count == 1
    assert updates[-1][0][1]["status"] == "completed"


@pytest.mark.asyncio
@patch("codemie.triggers.bindings.cron.config.SCHEDULER_RUN_MAX_DURATION", 0)
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_workflow_still_running_past_max_duration_fails_the_run(mock_repo_cls, _run_cls):
    actor = AsyncMock(return_value={"resource_execution_id": "exec-1"})
    with patch(f"{WORKFLOW_EXECUTION}.get_by_execution_id", return_value=_execution("In Progress")):
        with pytest.raises(TimeoutError):
            await _tracked_run(actor, scheduler_id="s1", run_id="run-9", workflow_id="w1")

    fields = mock_repo_cls.return_value.update.call_args[0][1]
    assert fields["status"] == "failed"
    assert fields["error_data"]["type"] == "TimeoutError"


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_assistant_run_does_not_wait_for_a_workflow(mock_repo_cls, _run_cls):
    actor = AsyncMock(return_value={"resource_execution_id": "exec-1"})
    with patch(f"{WORKFLOW_EXECUTION}.get_by_execution_id") as lookup:
        await _tracked_run(actor, scheduler_id="s1", run_id="run-9", assistant_id="a1")

    lookup.assert_not_called()


# ── run logs shown in Run Details ────────────────────────────────────────────


def _messages(logs):
    return [(entry["level"], entry["message"]) for entry in logs]


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_completed_run_persists_lifecycle_logs(mock_repo_cls, _run_cls):
    await _tracked_run(AsyncMock(return_value=None), scheduler_id="s1", run_id="run-9", assistant_id="a1")

    logs = mock_repo_cls.return_value.update.call_args[0][1]["logs"]
    assert _messages(logs) == [("INFO", "Run started"), ("INFO", "Run completed")]


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_failed_run_persists_error_level_log(mock_repo_cls, _run_cls):
    with pytest.raises(RuntimeError):
        await _tracked_run(AsyncMock(side_effect=RuntimeError("boom")), scheduler_id="s1", run_id="run-9")

    logs = mock_repo_cls.return_value.update.call_args[0][1]["logs"]
    assert _messages(logs) == [("INFO", "Run started"), ("ERROR", "Run failed")]


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_failed_workflow_keeps_the_execution_status_in_error_data_not_the_log(
    mock_repo_cls, _run_cls
):
    updates, _ = await _run_workflow(mock_repo_cls, [_execution("Failed")])

    fields = updates[-1][0][1]
    assert fields["error_data"]["message"] == "Workflow execution Failed"
    assert _messages(fields["logs"])[-1] == ("ERROR", "Run failed")


@pytest.mark.asyncio
@patch("codemie.triggers.bindings.cron.is_trigger_owner_active", return_value=False)
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_skipped_run_persists_a_single_warning_log(mock_repo_cls, _run_cls, _active):
    await _tracked_run(AsyncMock(), scheduler_id="s1", run_id="run-9", user_id="owner-1")

    logs = mock_repo_cls.return_value.update.call_args[0][1]["logs"]
    assert _messages(logs) == [("WARNING", "Run skipped: the owner of this scheduler is not active")]


@patch(RUN_PATH)
@patch(REPO_PATH)
def test_tracked_run_sync_persists_lifecycle_logs_for_each_outcome(mock_repo_cls, _run_cls):
    repo = mock_repo_cls.return_value
    outcomes = [
        (None, [("INFO", "Run started"), ("INFO", "Run completed")]),
        ({"status": "failed", "reason": "x"}, [("INFO", "Run started"), ("ERROR", "Run failed")]),
        ({"status": "skipped", "reason": "busy"}, [("WARNING", "Run skipped: busy")]),
    ]
    for outcome, expected in outcomes:
        _tracked_run_sync(MagicMock(return_value=outcome), scheduler_id="s1", run_id="run-9", payload="p")
        assert _messages(repo.update.call_args[0][1]["logs"]) == expected

    with pytest.raises(RuntimeError):
        _tracked_run_sync(MagicMock(side_effect=RuntimeError("boom")), scheduler_id="s1", run_id="run-9")
    assert _messages(repo.update.call_args[0][1]["logs"]) == [("INFO", "Run started"), ("ERROR", "Run failed")]


@patch(RUN_PATH)
@patch(REPO_PATH)
def test_scheduled_fire_skipped_for_active_run_records_a_warning_log(mock_repo_cls, mock_run_cls):
    repo = mock_repo_cls.return_value
    repo.create_run_guarded.return_value = MagicMock()
    run = mock_run_cls.return_value = MagicMock(id="new-1")

    _tracked_run_sync(MagicMock(), scheduler_id="s1", resource_id="r1")

    assert _messages(run.logs) == [("WARNING", "Run skipped: previous run still in progress")]


@pytest.mark.asyncio
@patch(RUN_PATH)
@patch(REPO_PATH)
async def test_tracked_run_rejected_invocation_fails_the_run_with_the_reason(mock_repo_cls, _run_cls):
    actor = AsyncMock(return_value={"status": "failed", "reason": "Failed to invoke assistant: HTTP 401"})

    with pytest.raises(ActorInvocationError):
        await _tracked_run(actor, scheduler_id="s1", run_id="run-9", assistant_id="a1")

    fields = mock_repo_cls.return_value.update.call_args[0][1]
    assert fields["status"] == "failed"
    assert fields["error_data"] == {"message": "Failed to invoke assistant: HTTP 401", "type": "ActorInvocationError"}
    assert _messages(fields["logs"]) == [("INFO", "Run started"), ("ERROR", "Run failed")]


# ── a run of the previous leader whose workflow is still active (pod loss) ───


RECOVERY_ENABLED = "codemie.triggers.bindings.manual_runs.is_workflow_recovery_enabled"


def _orphan(run_id="run-orphan"):
    from datetime import datetime, UTC

    return MagicMock(
        id=run_id,
        started_at=datetime.now(UTC),
        resource_execution_id="exec-1",
        input_data={"workflowId": "w1"},
    )


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_leadership_start_fails_every_interrupted_run_when_workflow_recovery_is_off(mock_repo_cls):
    repo = mock_repo_cls.return_value
    repo.list_interrupted_runs_of_active_workflows.return_value = [_orphan()]
    tasks: set = set()
    with patch(RECOVERY_ENABLED, return_value=False):
        await fail_interrupted_runs(lambda: frozenset({"run-alive"}), tasks)

    repo.list_interrupted_runs_of_active_workflows.assert_not_called()
    repo.fail_interrupted_runs.assert_called_once_with(frozenset({"run-alive"}))
    assert not tasks


@pytest.mark.asyncio
@patch(REPO_PATH)
async def test_leadership_start_does_not_fail_a_run_whose_workflow_is_still_active(mock_repo_cls):
    repo = mock_repo_cls.return_value
    repo.list_interrupted_runs_of_active_workflows.return_value = [_orphan()]
    tasks: set = set()
    with (
        patch(RECOVERY_ENABLED, return_value=True),
        patch(f"{WORKFLOW_EXECUTION}.get_by_execution_id", return_value=_execution("Succeeded")),
        patch("codemie.triggers.bindings.run_tracking.WORKFLOW_POLL_INTERVAL_SECONDS", 0),
    ):
        await fail_interrupted_runs(frozenset, tasks)
        await asyncio.gather(*tasks)

    repo.fail_interrupted_runs.assert_called_once_with(frozenset({"run-orphan"}))


@pytest.mark.asyncio
@pytest.mark.parametrize(("final", "status"), [("Succeeded", "completed"), ("Failed", "failed")])
@patch(REPO_PATH)
async def test_reattached_run_closes_with_the_real_outcome_of_its_workflow(mock_repo_cls, final, status):
    repo = mock_repo_cls.return_value
    repo.list_interrupted_runs_of_active_workflows.return_value = [_orphan()]
    tasks: set = set()
    polls = [_execution("RECOVERING"), _execution("In Progress"), _execution(final)]
    with (
        patch(RECOVERY_ENABLED, return_value=True),
        patch(f"{WORKFLOW_EXECUTION}.get_by_execution_id", side_effect=polls),
        patch("codemie.triggers.bindings.run_tracking.WORKFLOW_POLL_INTERVAL_SECONDS", 0),
    ):
        await fail_interrupted_runs(frozenset, tasks)
        # Still tracked as in flight while the workflow runs.
        await asyncio.gather(*tasks)

    closing = repo.update.call_args_list[-1][0]
    assert closing[0] == "run-orphan"
    assert closing[1]["status"] == status
    assert in_flight_run_ids() == frozenset()
