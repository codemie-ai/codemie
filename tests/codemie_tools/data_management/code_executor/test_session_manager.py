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

"""Tests for SandboxSessionManager."""

import time
import unittest
from unittest.mock import MagicMock, patch

import pytest

from langchain_core.tools import ToolException

from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxRunObserver
from codemie_tools.data_management.code_executor.models import CodeExecutorConfig
from codemie_tools.data_management.code_executor.session_manager import SandboxSessionManager


class TestSandboxSessionManager(unittest.TestCase):
    """Test suite for SandboxSessionManager."""

    def setUp(self):
        """Set up test fixtures."""
        # Reset singleton instance before each test
        SandboxSessionManager._instance = None

        self.config = CodeExecutorConfig(
            namespace="test-namespace",
            max_pod_pool_size=3,
            pod_name_prefix="test-executor-",
            docker_image="test-image:latest",
            creator_env="codemie",
        )

    def tearDown(self):
        """Clean up after tests."""
        # Reset singleton
        SandboxSessionManager._instance = None

    def test_singleton_pattern(self):
        """Test that SandboxSessionManager is a singleton."""
        manager1 = SandboxSessionManager(config=self.config)
        manager2 = SandboxSessionManager(config=self.config)

        assert manager1 is manager2, "SandboxSessionManager should be a singleton"

    def test_init_only_once(self):
        """Test that initialization only happens once."""
        manager1 = SandboxSessionManager(config=self.config)
        original_sessions = manager1._sessions

        manager2 = SandboxSessionManager(config=self.config)
        assert manager2._sessions is original_sessions, "Second init should not reset internal state"

    def test_init_k8s_client_with_kubeconfig(self):
        """Test Kubernetes client initialization with custom kubeconfig path."""
        config_with_kubeconfig = CodeExecutorConfig(
            namespace="test-namespace",
            max_pod_pool_size=3,
            pod_name_prefix="test-executor-",
            docker_image="test-image:latest",
            kubeconfig_path="/path/to/kubeconfig",
        )

        with patch('kubernetes.config.load_kube_config') as mock_load_kube:
            with patch('kubernetes.config.load_incluster_config') as mock_load_incluster:
                with patch('kubernetes.client.CoreV1Api'):
                    manager = SandboxSessionManager(config=config_with_kubeconfig)
                    _ = manager._k8s_client

                    mock_load_kube.assert_called_once_with(config_file="/path/to/kubeconfig")
                    mock_load_incluster.assert_not_called()

    def test_init_k8s_client_incluster(self):
        """Test Kubernetes client initialization for in-cluster environment (no kubeconfig)."""
        with patch('kubernetes.config.load_kube_config') as mock_load_kube:
            with patch('kubernetes.config.load_incluster_config') as mock_load_incluster:
                with patch('kubernetes.client.CoreV1Api'):
                    manager = SandboxSessionManager(config=self.config)
                    _ = manager._k8s_client

                    mock_load_incluster.assert_called_once()
                    mock_load_kube.assert_not_called()

    def test_check_pod_exists_running(self):
        """Test checking if pod exists and is running."""
        manager = SandboxSessionManager(config=self.config)
        mock_client = MagicMock()
        manager._k8s_client_instance = mock_client

        # Mock pod with Running status
        mock_pod = MagicMock()
        mock_pod.status.phase = "Running"
        mock_client.read_namespaced_pod.return_value = mock_pod

        result = manager._check_pod_exists("test-pod")

        assert result is True
        mock_client.read_namespaced_pod.assert_called_once_with(name="test-pod", namespace="test-namespace")

    def test_check_pod_exists_not_running(self):
        """Test checking if pod exists but is not running."""
        manager = SandboxSessionManager(config=self.config)
        mock_client = MagicMock()
        manager._k8s_client_instance = mock_client

        # Mock pod with Pending status
        mock_pod = MagicMock()
        mock_pod.status.phase = "Pending"
        mock_client.read_namespaced_pod.return_value = mock_pod

        result = manager._check_pod_exists("test-pod")

        assert result is False

    def test_check_pod_not_found(self):
        """Test checking if pod does not exist."""
        manager = SandboxSessionManager(config=self.config)
        mock_client = MagicMock()
        manager._k8s_client_instance = mock_client

        mock_client.read_namespaced_pod.side_effect = Exception("Pod not found")

        result = manager._check_pod_exists("non-existent-pod")

        assert result is False

    def test_list_available_pods(self):
        """Test listing available running pods."""
        manager = SandboxSessionManager(config=self.config)
        mock_client = MagicMock()
        manager._k8s_client_instance = mock_client

        # Mock pod list
        mock_pod1 = MagicMock()
        mock_pod1.metadata.name = "test-executor-1"
        mock_pod1.status.phase = "Running"

        mock_pod2 = MagicMock()
        mock_pod2.metadata.name = "test-executor-2"
        mock_pod2.status.phase = "Running"

        mock_pod3 = MagicMock()
        mock_pod3.metadata.name = "test-executor-3"
        mock_pod3.status.phase = "Pending"

        mock_pod_list = MagicMock()
        mock_pod_list.items = [mock_pod1, mock_pod2, mock_pod3]
        mock_client.list_namespaced_pod.return_value = mock_pod_list

        result = manager._list_available_pods()

        assert len(result) == 2
        assert "test-executor-1" in result
        assert "test-executor-2" in result
        assert "test-executor-3" not in result

    def test_get_available_pod_name_reuse_existing(self):
        """Test that existing pods are randomly selected for reuse when at capacity."""
        manager = SandboxSessionManager(config=self.config)

        # At max capacity (3 pods), should reuse existing pod
        available_pods = ["existing-pod-1", "existing-pod-2", "existing-pod-3"]
        all_pods = [(p, "Running") for p in available_pods]
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=available_pods):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=all_pods):
                pod_name = manager._get_available_pod_name_or_wait()

                assert pod_name in available_pods, "Should randomly select one of the existing pods when at capacity"

    def test_get_available_pod_name_create_new(self):
        """Test that None is returned when no pods exist and we can create new."""
        manager = SandboxSessionManager(config=self.config)

        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=[]):
            # Use the new method name
            pod_name = manager._get_available_pod_name_or_wait()

            # Should return None to signal new pod creation - llm_sandbox will generate actual name
            assert pod_name is None, "Should return None to signal new pod creation"

    def test_get_available_pod_name_at_capacity(self):
        """Test that existing pod is randomly selected when at max capacity."""
        manager = SandboxSessionManager(config=self.config)

        # All 3 pods running (max capacity)
        existing_pods = ["test-executor-1", "test-executor-2", "test-executor-3"]
        all_pods = [(p, "Running") for p in existing_pods]
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=existing_pods):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=all_pods):
                with patch.object(manager._config, 'max_pod_pool_size', 3):
                    pod_name = manager._get_available_pod_name_or_wait()

                    # Should randomly select one of the existing pods instead of creating new one
                    assert pod_name in existing_pods

    def test_a_pool_with_room_is_a_request_without_a_wait(self):
        manager = SandboxSessionManager(config=self.config)
        sandbox_run = SandboxRunObserver()
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=[]):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=[]):
                manager._select_or_wait_for_pod(sandbox_run)

        assert (sandbox_run.requested, sandbox_run.waited, sandbox_run.rejected) == (True, False, False)

    def test_reusing_a_running_pod_of_a_full_pool_is_not_a_wait(self):
        manager = SandboxSessionManager(config=self.config)
        sandbox_run = SandboxRunObserver()
        pods = ["pod-1", "pod-2", "pod-3"]
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=pods):
            with patch.object(
                manager._pod_discovery, 'list_all_executor_pods', return_value=[(p, "Running") for p in pods]
            ):
                with patch.object(manager._config, 'max_pod_pool_size', 3):
                    manager._select_or_wait_for_pod(sandbox_run)

        assert (sandbox_run.requested, sandbox_run.waited, sandbox_run.rejected) == (True, False, False)

    def test_a_full_pool_with_no_running_pod_is_a_wait_that_ends_when_one_is_ready(self):
        manager = SandboxSessionManager(config=self.config)
        sandbox_run = SandboxRunObserver()
        pods = [("pod-1", "Pending"), ("pod-2", "Pending"), ("pod-3", "Pending")]
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=[]):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=pods):
                with patch.object(manager._pod_discovery, 'wait_for_available_pods', return_value=["pod-1"]):
                    with patch.object(manager._config, 'max_pod_pool_size', 3):
                        assert manager._select_or_wait_for_pod(sandbox_run) == "pod-1"

        assert (sandbox_run.requested, sandbox_run.waited, sandbox_run.rejected) == (True, True, False)

    def test_a_full_pool_that_never_gets_a_running_pod_is_a_wait_and_a_rejection(self):
        manager = SandboxSessionManager(config=self.config)
        sandbox_run = SandboxRunObserver()
        pods = [("pod-1", "Pending"), ("pod-2", "Pending"), ("pod-3", "Pending")]
        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=[]):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=pods):
                with patch.object(manager._pod_discovery, 'wait_for_available_pods', return_value=[]):
                    with patch.object(manager._config, 'max_pod_pool_size', 3):
                        with pytest.raises(ToolException) as raised:
                            manager._select_or_wait_for_pod(sandbox_run)

        assert (sandbox_run.requested, sandbox_run.waited, sandbox_run.rejected) == (True, True, True)
        assert raised.value.outcome is RunOutcome.CAPACITY_REJECTED

    def test_get_available_pod_name_respects_max_limit(self):
        """Test that new pod is not created beyond max limit."""
        manager = SandboxSessionManager(config=self.config)

        # 3 pods already running (at max)
        existing_pods = ["pod-1", "pod-2", "pod-3"]
        all_pods = [(p, "Running") for p in existing_pods]

        with patch.object(manager._pod_discovery, 'list_available_pods', return_value=existing_pods):
            with patch.object(manager._pod_discovery, 'list_all_executor_pods', return_value=all_pods):
                with patch.object(manager._config, 'max_pod_pool_size', 3):
                    pod_name = manager._get_available_pod_name_or_wait()

                    # Should return existing pod, not None (since pods are available)
                    assert pod_name in existing_pods

    def test_get_or_create_lock(self):
        """Test dynamic lock creation."""
        manager = SandboxSessionManager(config=self.config)

        lock1 = manager._get_or_create_lock("pod-1")
        lock2 = manager._get_or_create_lock("pod-1")
        lock3 = manager._get_or_create_lock("pod-2")

        assert lock1 is lock2, "Should return same lock for same pod"
        assert lock1 is not lock3, "Should return different lock for different pod"

    def test_try_reuse_session_returns_session_when_workdir_matches(self):
        manager = SandboxSessionManager(config=self.config)
        session = MagicMock()
        session._codemie_pod_name = "pod-1"
        session._codemie_workdir = "/home/codemie/a"
        manager._sessions["pod-1"] = session

        with patch.object(manager, "_is_session_healthy", return_value=True):
            reused = manager._try_reuse_session("pod-1", "/home/codemie/a")

        assert reused is session

    def test_try_reuse_session_rejects_session_when_workdir_differs(self):
        manager = SandboxSessionManager(config=self.config)
        session = MagicMock()
        session._codemie_pod_name = "pod-1"
        session._codemie_workdir = "/home/codemie/old"
        manager._sessions["pod-1"] = session

        with patch.object(manager, "_is_session_healthy", return_value=True):
            with patch("codemie_tools.data_management.code_executor.session_manager.logger.info") as info:
                reused = manager._try_reuse_session("pod-1", "/home/codemie/new")

        assert reused is None
        info.assert_called_once()
        assert "created_by_env=codemie" in info.call_args[0][0]

    def test_try_reuse_session_rejects_session_without_workdir_metadata(self):
        manager = SandboxSessionManager(config=self.config)
        session = MagicMock()
        session._codemie_pod_name = "pod-1"
        del session._codemie_workdir
        manager._sessions["pod-1"] = session

        with patch.object(manager, "_is_session_healthy", return_value=True):
            reused = manager._try_reuse_session("pod-1", "/home/codemie/requested")

        assert reused is None
        assert not hasattr(session, "_codemie_workdir")

    def _aged_session(self, manager: SandboxSessionManager, age_seconds: float) -> MagicMock:
        session = MagicMock()
        session._codemie_pod_name = "pod-1"
        session._codemie_workdir = "/home/codemie/a"
        manager._sessions["pod-1"] = session
        manager._session_timestamps["pod-1"] = time.time() - age_seconds
        return session

    def test_try_reuse_session_reuses_aged_session(self):
        manager = SandboxSessionManager(config=self.config)
        session = self._aged_session(manager, 200)

        reused = manager._try_reuse_session("pod-1", "/home/codemie/a")

        assert reused is session
        session.close.assert_not_called()

    @patch('codemie_tools.data_management.code_executor.session_factory.ArtifactSandboxSession')
    def test_connect_to_existing_pod(self, mock_session_class):
        """Test connecting to an existing pod."""
        from llm_sandbox.security import SecurityPolicy

        manager = SandboxSessionManager(config=self.config)
        mock_client = MagicMock()
        manager._k8s_client_instance = mock_client
        mock_session = MagicMock()
        mock_session._session.container_name = "existing-pod"
        mock_session_class.return_value = mock_session

        # Create a real SecurityPolicy instance
        mock_security_policy = SecurityPolicy()

        # Mock the health check run result
        mock_run_result = MagicMock()
        mock_run_result.exit_code = 0
        mock_run_result.stdout = "health_check_ok"
        mock_run_result.stderr = ""
        mock_session.run.return_value = mock_run_result

        session = manager._connect_to_existing_pod(
            pod_name="existing-pod", workdir="/test/workdir", security_policy=mock_security_policy
        )

        assert session is mock_session
        mock_session.open.assert_called_once()
        mock_session_class.assert_called_once()

    def _pooled(self, manager, pod="test-pod", **attrs):
        session = MagicMock()
        session._codemie_pod_name = pod
        for key, value in attrs.items():
            setattr(session, key, value)
        manager._sessions[pod] = session
        manager._session_timestamps[pod] = time.time()
        return session

    def test_session_healthy_without_running_code(self):
        manager = SandboxSessionManager(config=self.config)
        mock_session = self._pooled(manager)

        assert manager._is_session_healthy("test-pod") is True
        mock_session.run.assert_not_called()

    def test_closed_session_is_evicted_and_unhealthy(self):
        manager = SandboxSessionManager(config=self.config)
        mock_session = self._pooled(manager, is_open=False)

        assert manager._is_session_healthy("test-pod") is False
        mock_session.close.assert_called_once()
        assert "test-pod" not in manager._sessions

    def test_closed_session_in_use_is_left_alone(self):
        manager = SandboxSessionManager(config=self.config)
        mock_session = self._pooled(manager, is_open=False)

        with manager._get_or_create_lock("test-pod"):
            assert manager._is_session_healthy("test-pod") is True

        mock_session.close.assert_not_called()
        assert manager._sessions["test-pod"] is mock_session

    def test_expired_session_is_evicted(self):
        manager = SandboxSessionManager(config=self.config)
        mock_session = self._pooled(manager)
        manager._session_timestamps["test-pod"] = time.time() - 10_000

        assert manager._is_session_healthy("test-pod") is False
        mock_session.close.assert_called_once()

    def test_default_ttl_is_session_timeout_minus_execution_timeout_and_margin(self):
        manager = SandboxSessionManager(config=self.config)
        self._pooled(manager)

        manager._session_timestamps["test-pod"] = time.time() - 239
        assert manager._is_session_healthy("test-pod") is True

        manager._session_timestamps["test-pod"] = time.time() - 241
        assert manager._is_session_healthy("test-pod") is False

    def test_ttl_follows_config(self):
        manager = SandboxSessionManager(
            config=CodeExecutorConfig(namespace="n", session_timeout=100, execution_timeout=30)
        )
        self._pooled(manager)
        manager._session_timestamps["test-pod"] = time.time() - 50

        assert manager._is_session_healthy("test-pod") is False

    def test_misconfigured_ttl_is_unhealthy_with_warning_and_no_exception(self):
        manager = SandboxSessionManager(
            config=CodeExecutorConfig(namespace="n", session_timeout=30, execution_timeout=30)
        )
        self._pooled(manager)

        with patch("codemie_tools.data_management.code_executor.session_manager.logger.warning") as warning:
            assert manager._is_session_healthy("test-pod") is False

        warning.assert_called_once()

    def test_creating_a_session_stamps_the_time_before_open(self):
        manager = SandboxSessionManager(config=self.config)
        session = MagicMock()
        now = [1000.0]

        def create(*_args):
            now[0] += 100  # open() takes time
            return session, "pod-new"

        with patch.object(manager._session_factory, "create_new_pod_session", side_effect=create):
            with patch(
                "codemie_tools.data_management.code_executor.session_manager.time.time",
                side_effect=lambda: now[0],
            ):
                manager._create_new_pod_session("/w", {}, MagicMock())

        assert manager._session_timestamps["pod-new"] == 1000.0

    def test_connecting_to_a_pod_stamps_the_time_before_open(self):
        manager = SandboxSessionManager(config=self.config)
        session = MagicMock()
        now = [2000.0]

        def connect(*_args):
            now[0] += 100  # open() takes time
            return session

        with patch.object(manager._pod_discovery, "check_pod_exists_and_ready", return_value=True):
            with patch.object(manager._session_factory, "connect_to_existing_pod", side_effect=connect):
                with patch(
                    "codemie_tools.data_management.code_executor.session_manager.time.time",
                    side_effect=lambda: now[0],
                ):
                    manager._connect_to_pod_session(
                        "pod-1", "/w", {}, MagicMock(), manager._get_or_create_lock("pod-1")
                    )

        assert manager._session_timestamps["pod-1"] == 2000.0

    def test_store_session_without_opened_at_stamps_now(self):
        manager = SandboxSessionManager(config=self.config)
        before = time.time()

        manager._store_session(MagicMock(), "pod-1", "/w")

        assert before <= manager._session_timestamps["pod-1"] <= time.time()

    def test_closed_pooled_session_is_not_reused(self):
        manager = SandboxSessionManager(config=self.config)
        self._pooled(manager, pod="pod-1", is_open=False, _codemie_workdir="/w")

        assert manager._try_reuse_session("pod-1", "/w") is None

    def test_evict_leaves_replacement_in_pool(self):
        manager = SandboxSessionManager(config=self.config)
        stale = self._pooled(manager, pod="pod-1")
        replacement = self._pooled(manager, pod="pod-1")

        manager.evict(stale)

        replacement.close.assert_not_called()
        stale.close.assert_not_called()
        assert manager._sessions["pod-1"] is replacement

    def test_evict_closes_the_pooled_session(self):
        manager = SandboxSessionManager(config=self.config)
        session = self._pooled(manager, pod="pod-1")

        assert manager.evict(session) is True

        session.close.assert_called_once()
        assert "pod-1" not in manager._sessions

    def test_evict_skips_a_session_whose_pod_lock_is_held(self):
        manager = SandboxSessionManager(config=self.config)
        session = self._pooled(manager, pod="pod-1")

        with manager._get_or_create_lock("pod-1"):
            assert manager.evict(session) is False

        session.close.assert_not_called()
        assert manager._sessions["pod-1"] is session

    def test_evict_waits_for_the_pool_lock(self):
        import threading

        manager = SandboxSessionManager(config=self.config)
        session = self._pooled(manager, pod="pod-1")
        done = threading.Event()

        def evict():
            manager.evict(session)
            done.set()

        with manager._pod_management_lock:
            thread = threading.Thread(target=evict)
            thread.start()
            assert not done.wait(0.2), "evict mutated the pool without the global lock"
            assert manager._sessions["pod-1"] is session
        thread.join(timeout=5)
        assert done.is_set() and "pod-1" not in manager._sessions

    def test_health_check_of_an_unpooled_pod_is_unhealthy_not_a_key_error(self):
        manager = SandboxSessionManager(config=self.config)

        assert manager._is_session_healthy("gone") is False

    def test_session_without_timestamp_is_unhealthy(self):
        manager = SandboxSessionManager(config=self.config)
        self._pooled(manager)
        del manager._session_timestamps["test-pod"]

        assert manager._is_session_healthy("test-pod") is False

    def test_misconfigured_ttl_warns_once_not_on_every_check(self):
        manager = SandboxSessionManager(
            config=CodeExecutorConfig(namespace="n", session_timeout=30, execution_timeout=30)
        )

        with patch("codemie_tools.data_management.code_executor.session_manager.logger.warning") as warning:
            for _ in range(3):
                self._pooled(manager)
                manager._is_session_healthy("test-pod")

        warning.assert_called_once()

    def test_store_session_does_not_close_the_session_it_replaces(self):
        manager = SandboxSessionManager(config=self.config)
        old = self._pooled(manager, pod="pod-1")
        new = MagicMock()

        with patch.object(manager._client_manager, "get_client") as get_client:
            manager._store_session(new, "pod-1", "/w")

        old.close.assert_not_called()
        get_client.return_value.delete_namespaced_pod.assert_not_called()
        assert manager._sessions["pod-1"] is new

    def test_fallback_acquire_runs_with_pod_lock_released(self):
        manager = SandboxSessionManager(config=self.config)
        pod_lock = manager._get_or_create_lock("pod-1")
        observer = SandboxRunObserver()
        seen = {}

        def fake_get_session(**kwargs):
            seen["locked"] = pod_lock.locked()
            seen["observer"] = kwargs["sandbox_run"]
            return "fallback"

        with patch.object(manager._pod_discovery, "check_pod_exists_and_ready", return_value=False):
            with patch.object(manager, "get_session", side_effect=fake_get_session):
                result = manager._connect_to_pod_session("pod-1", "/w", {}, MagicMock(), pod_lock, observer)

        assert result == "fallback"
        assert seen == {"locked": False, "observer": observer}

    def test_concurrent_get_session_and_evict_do_not_deadlock(self):
        import threading

        manager = SandboxSessionManager(config=self.config)
        busy = self._pooled(manager, pod="pod-1", _codemie_workdir="/w")
        errors = []

        def reader():
            try:
                for _ in range(50):
                    manager.get_session("pod-1", "/w", {}, MagicMock())
            except Exception as e:  # pragma: no cover
                errors.append(e)

        def evictor():
            for _ in range(50):
                manager.evict(busy)

        with manager._get_or_create_lock("pod-1"):
            threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=evictor)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            assert not any(t.is_alive() for t in threads), "deadlock"

        assert errors == []
        busy.close.assert_not_called()
        assert manager._sessions["pod-1"] is busy

    def test_close_session(self):
        """Test closing a session."""
        manager = SandboxSessionManager(config=self.config)
        mock_session = MagicMock()
        manager._sessions["test-pod"] = mock_session

        manager._close_session("test-pod")

        mock_session.close.assert_called_once()
        assert "test-pod" not in manager._sessions

    def test_close_all_sessions(self):
        """Test closing all sessions."""
        manager = SandboxSessionManager(config=self.config)
        mock_session1 = MagicMock()
        mock_session2 = MagicMock()
        manager._sessions["pod-1"] = mock_session1
        manager._sessions["pod-2"] = mock_session2

        manager.close_all()

        mock_session1.close.assert_called_once()
        mock_session2.close.assert_called_once()
        assert len(manager._sessions) == 0


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
