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

"""llm-sandbox closes a session with a timer started in open(); a pooled session must outlive it while a step runs."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from llm_sandbox.exceptions import NotOpenSessionError, SandboxTimeoutError

from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode
from codemie_tools.data_management.code_executor.session_manager import SandboxSessionManager

SESSION_TIMEOUT = 0.6
STEP_SECONDS = 0.25
WORKDIR = "/home/codemie/u"


class TimerSession:
    """The part of llm-sandbox's BaseSession that closes a session: a timer from open(), checked by run()."""

    def __init__(self, session_timeout: float, step_seconds: float):
        self.session_timeout = session_timeout
        self.step_seconds = step_seconds
        self.is_open = False
        self._session_timer = None
        self._session_start_time = None
        self.runs = 0

    def open(self):
        self._start_session_timer()
        self.is_open = True

    def close(self):
        self._stop_session_timer()
        self.is_open = False

    def _start_session_timer(self):
        self._session_start_time = time.time()
        self._session_timer = threading.Timer(self.session_timeout, self.close)
        self._session_timer.daemon = True
        self._session_timer.start()

    def _stop_session_timer(self):
        if self._session_timer:
            self._session_timer.cancel()
            self._session_timer = None

    def is_safe(self, code):
        return True, []

    def run(self, code, timeout=None):
        if not self.is_open:
            raise NotOpenSessionError
        if time.time() - self._session_start_time > self.session_timeout:
            raise SandboxTimeoutError("Session exceeded maximum lifetime")
        self.runs += 1
        deadline = time.time() + self.step_seconds
        while time.time() < deadline:
            time.sleep(0.01)
            if not self.is_open:  # closed under a running step, as llm-sandbox's timer does
                raise NotOpenSessionError
        return MagicMock(exit_code=0, stdout="ok", stderr="")


@pytest.fixture
def pool():
    """A real manager whose single pod holds one pooled TimerSession; the pool is at capacity."""
    SandboxSessionManager._instance = None
    config = CodeExecutorTool(file_repository=MagicMock(), execution_mode=ExecutionMode.SANDBOX).config.model_copy(
        update={
            "sandbox_mode": SandboxMode.SHARED,
            "creator_env": "codemie",
            "session_timeout": SESSION_TIMEOUT,
            "execution_timeout": 0.1,
            "max_pod_pool_size": 1,
        }
    )
    manager = SandboxSessionManager(config=config)
    manager._pod_discovery_instance = MagicMock()
    manager._pod_discovery_instance.list_available_pods.return_value = ["pod-1"]
    manager._pod_discovery_instance.list_all_executor_pods.return_value = [("pod-1", "Running")]
    session = TimerSession(SESSION_TIMEOUT, STEP_SECONDS)
    started = time.time()
    session.open()
    manager._store_session(session, "pod-1", WORKDIR, opened_at=started)
    with patch("codemie_tools.data_management.code_executor.session_manager._SESSION_TTL_MARGIN_SECONDS", 0.05):
        yield manager, session, config
    session.close()
    SandboxSessionManager._instance = None


def _tool(config) -> CodeExecutorTool:
    tool = CodeExecutorTool(file_repository=MagicMock(), execution_mode=ExecutionMode.SANDBOX)
    tool.config = config
    return tool


def _execute(tool) -> str:
    with patch.object(tool, "_get_user_workdir", return_value=WORKDIR):
        return tool.execute("print(1)")


def test_step_survives_the_library_timer_that_would_fire_mid_run(pool):
    _, session, config = pool
    time.sleep(0.35)  # age 0.35s is under the pool TTL (0.45s), but the library timer is 0.25s from firing

    assert "ok" in _execute(_tool(config))

    assert session.is_open and session.runs == 1


def test_three_users_on_one_pod_at_capacity_all_succeed(pool):
    _, session, config = pool
    outcomes = []

    def user():
        try:
            outcomes.append(_execute(_tool(config)))
        except Exception as error:  # the admin message is what Dmytro saw
            outcomes.append(error)

    threads = [threading.Thread(target=user) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert [o for o in outcomes if isinstance(o, Exception)] == []
    assert len(outcomes) == 3 and session.runs == 3


def test_refresh_restarts_the_library_timer_and_the_pool_age(pool):
    manager, session, _ = pool
    old_timer = session._session_timer
    manager._session_timestamps["pod-1"] -= 100

    assert manager.refresh_session_timer(session) is True

    assert session._session_timer is not old_timer and old_timer.finished.is_set()
    assert time.time() - manager._session_timestamps["pod-1"] < 1


def test_refresh_leaves_a_closed_or_unpooled_session_alone(pool):
    manager, session, _ = pool
    stranger = TimerSession(SESSION_TIMEOUT, 0)
    stranger._codemie_pod_name = "pod-1"
    session.close()

    assert manager.refresh_session_timer(session) is False
    assert manager.refresh_session_timer(stranger) is False
    assert session._session_timer is None
