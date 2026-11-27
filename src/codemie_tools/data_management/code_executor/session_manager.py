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

"""
Sandbox session manager for maintaining persistent code execution sessions.

This module provides the SandboxSessionManager singleton that manages
a pool of reusable sandbox sessions with automatic health checking and
intelligent pod discovery.
"""

import logging
import random
import threading
import time
from typing import Dict, Optional

from langchain_core.tools import ToolException
from llm_sandbox import SandboxSession
from llm_sandbox.security import SecurityPolicy

from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxFailure, SandboxRunObserver
from codemie_tools.data_management.code_executor.k8s_client_manager import (
    KubernetesClientManager,
)
from codemie_tools.data_management.code_executor.models import CodeExecutorConfig
from codemie_tools.data_management.code_executor.pod_discovery import PodDiscoveryService
from codemie_tools.data_management.code_executor.session_factory import SessionFactory

logger = logging.getLogger(__name__)

# Room kept before the library session timer fires, for the upload and export around a step.
_SESSION_TTL_MARGIN_SECONDS = 30.0


class SandboxSessionManager:
    """
    Singleton manager for maintaining persistent sandbox sessions.

    Manages a pool of reusable sessions mapped to pod names, providing
    thread-safe access and automatic session lifecycle management with
    protection against race conditions.

    Sessions are automatically refreshed after 5 minutes (300 seconds) to prevent
    resource accumulation and ensure fresh execution environments.

    Attributes:
        _sessions: Dictionary mapping pod names to active sandbox sessions
        _session_locks: Per-pod locks for thread-safe session access
        _session_timestamps: Dictionary tracking session creation times for TTL enforcement
        _config: Configuration for sandbox execution
        _initialized: Flag indicating whether the singleton has been initialized
        _pods_being_created: Set tracking pods currently being created (prevents over-provisioning)
        _pod_management_lock: Global lock for all pod selection/creation decisions
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, config: CodeExecutorConfig):
        """Implement thread-safe singleton pattern with double-checked locking."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, config: CodeExecutorConfig):
        """
        Initialize session storage and per-pod locks.

        Args:
            config: Configuration for sandbox execution
        """
        if self._initialized:
            return

        self._config = config
        self._sessions: Dict[str, SandboxSession] = {}
        self._session_locks: Dict[str, threading.Lock] = {}
        self._session_timestamps: Dict[str, float] = {}
        self._pods_being_created: set = set()
        self._pod_management_lock = threading.Lock()
        self._ttl_warned = False

        # Service components (lazy initialization)
        self._client_manager_instance = None
        self._pod_discovery_instance = None
        self._session_factory_instance = None

        self._initialized = True

    @property
    def _client_manager(self) -> KubernetesClientManager:
        """Get or create client manager (lazy initialization)."""
        if self._client_manager_instance is None:
            self._client_manager_instance = KubernetesClientManager(self._config.kubeconfig_path)
        return self._client_manager_instance

    @property
    def _pod_discovery(self) -> PodDiscoveryService:
        """Get or create pod discovery service (lazy initialization)."""
        if self._pod_discovery_instance is None:
            self._pod_discovery_instance = PodDiscoveryService(self._client_manager, self._config.namespace)
        return self._pod_discovery_instance

    @property
    def _session_factory(self) -> SessionFactory:
        """Get or create session factory (lazy initialization)."""
        if self._session_factory_instance is None:
            self._session_factory_instance = SessionFactory(self._config, self._client_manager)
        return self._session_factory_instance

    @property
    def _k8s_client(self):
        """
        Get Kubernetes client (backward compatibility property).

        Returns:
            kubernetes.client.CoreV1Api: Kubernetes API client
        """
        return self._client_manager.get_client()

    @property
    def _k8s_client_instance(self):
        """Get client instance (backward compatibility)."""
        return self._client_manager._client_instance

    @_k8s_client_instance.setter
    def _k8s_client_instance(self, value):
        """Set client instance (backward compatibility for tests)."""
        self._client_manager._client_instance = value

    def _check_pod_exists(self, pod_name: str) -> bool:
        """
        Check if pod exists (backward compatibility method).

        Args:
            pod_name: Name of the pod to check

        Returns:
            bool: True if pod exists, is running, and containers are ready
        """
        return self._pod_discovery.check_pod_exists_and_ready(pod_name)

    def _list_available_pods(self):
        """
        List available pods (backward compatibility method).

        Returns:
            List[str]: Names of available pods
        """
        return self._pod_discovery.list_available_pods()

    def _get_available_pod_name_or_wait(self) -> Optional[str]:
        """
        Get available pod (backward compatibility method).

        Returns:
            Optional[str]: Pod name or None
        """
        return self._select_or_wait_for_pod()

    def _connect_to_existing_pod(self, pod_name: str, workdir: str, security_policy: SecurityPolicy) -> SandboxSession:
        """
        Connect to existing pod (backward compatibility method).

        Args:
            pod_name: Name of the existing pod
            workdir: Working directory
            security_policy: Security policy

        Returns:
            SandboxSession: Connected session
        """
        return self._session_factory.connect_to_existing_pod(pod_name, workdir, security_policy)

    def _get_or_create_lock(self, pod_name: str) -> threading.Lock:
        """
        Get or create a lock for the specified pod in a thread-safe manner.

        Args:
            pod_name: Name of the pod

        Returns:
            threading.Lock: Lock for the pod
        """
        return self._session_locks.setdefault(pod_name, threading.Lock())

    def get_session(
        self,
        pod_name: Optional[str],
        workdir: str,
        pod_manifest: dict,
        security_policy: SecurityPolicy,
        sandbox_run: SandboxRunObserver | None = None,
    ) -> SandboxSession:
        """
        Get or create a persistent session for the specified pod.

        This method provides thread-safe session acquisition with global pod management
        locking to prevent race conditions and over-provisioning.

        Args:
            pod_name: Name of the pod to connect to, or None to let system decide
            workdir: Working directory for the session
            pod_manifest: Pod manifest for creating new pods
            security_policy: Security policy for code validation
            sandbox_run: Learns whether the pool was full with no pod ready (the call waited) and whether it was refused

        Returns:
            SandboxSession: Active session for the pod

        Raises:
            ToolException: If session creation fails
        """
        with self._pod_management_lock:
            # Try to reuse existing session
            session = self._try_reuse_session(pod_name, workdir)
            if session:
                return session

            # Determine which pod to use
            selected_pod_name = pod_name if pod_name else self._select_or_wait_for_pod(sandbox_run)

            # Try to reuse session for selected pod
            session = self._try_reuse_session(selected_pod_name, workdir)
            if session:
                return session

            # Track new pod creation
            create_new_pod = selected_pod_name is None
            if create_new_pod:
                temp_pod_id = f"__creating_pod_{id(threading.current_thread())}__"
                self._pods_being_created.add(temp_pod_id)
            else:
                pod_lock = self._get_or_create_lock(selected_pod_name)
                temp_pod_id = None

        # Create or connect to session outside global lock
        try:
            if create_new_pod:
                return self._create_new_pod_session(workdir, pod_manifest, security_policy)
            else:
                return self._connect_to_pod_session(
                    selected_pod_name, workdir, pod_manifest, security_policy, pod_lock, sandbox_run
                )
        finally:
            if create_new_pod and temp_pod_id:
                with self._pod_management_lock:
                    self._pods_being_created.discard(temp_pod_id)

    def _try_reuse_session(self, pod_name: Optional[str], workdir: str) -> Optional[SandboxSession]:
        """
        Try to reuse an existing healthy session for the given pod.

        Args:
            pod_name: Name of the pod to check for existing session
            workdir: Working directory the session must be bound to

        Returns:
            SandboxSession if a healthy session exists, None otherwise
        """
        if not pod_name or pod_name not in self._sessions:
            return None

        if not self._is_session_healthy(pod_name):
            return None

        session = self._sessions[pod_name]

        bound_workdir = getattr(session, "_codemie_workdir", None)
        if bound_workdir != workdir:
            logger.info(
                f"session_workdir_mismatch: pod={pod_name}, bound_workdir={bound_workdir}, "
                f"requested_workdir={workdir}, created_by_env={self._config.creator_env}, domain=code_executor"
            )
            return None

        logger.debug(f"Reusing existing session for pod: {pod_name}")

        # Ensure pod name attribute is set
        if not hasattr(session, "_codemie_pod_name"):
            session._codemie_pod_name = pod_name

        return session

    def _select_or_wait_for_pod(self, sandbox_run: SandboxRunObserver | None = None) -> str | None:
        """
        Select an available pod or wait if at capacity.

        Strategy:
        1. Count ALL pods (running + non-running + being created) for capacity enforcement
        2. If under capacity, return None to signal new pod creation
        3. If at capacity with running pods, randomly select one for reuse
        4. If at capacity without running pods, wait then raise with per-pod status in logs

        Returns:
            str: Available pod name for reuse
            None: Needs new pod creation (only when under capacity)

        Raises:
            ToolException: When at capacity but no pods reached Running state
        """
        running_pods = self._pod_discovery.list_available_pods()
        all_pods = self._pod_discovery.list_all_executor_pods()
        # Use max() to avoid double-counting: when session.open() blocks waiting for a pod
        # to reach Running state, the pod is already visible in K8s (counted in all_pods)
        # AND its temp ID is still in _pods_being_created. Adding them would overcount.
        total_pods = max(len(all_pods), len(self._pods_being_created))

        if sandbox_run is not None:
            sandbox_run.mark_requested()

        # Under capacity: create new pod
        if total_pods < self._config.max_pod_pool_size:
            logger.debug(
                f"Scaling up: Will create new pod "
                f"(in_cluster: {len(all_pods)}, running: {len(running_pods)}, "
                f"in_flight: {len(self._pods_being_created)}, "
                f"effective_total: {total_pods}, max: {self._config.max_pod_pool_size})"
            )
            return None

        # At capacity with running pods: randomly select one
        if running_pods:
            pod_name = random.choice(running_pods)  # NOSONAR
            logger.debug(f"At capacity: Selected pod {pod_name} from {len(running_pods)} available")
            return pod_name

        # At capacity without running pods: wait
        if sandbox_run is not None:
            sandbox_run.mark_waited()
        logger.warning(
            f"At capacity ({total_pods}/{self._config.max_pod_pool_size} pod(s)) but none are Running "
            f"in namespace '{self._config.namespace}'. Waiting..."
        )
        available_pods = self._pod_discovery.wait_for_available_pods()

        if available_pods:
            pod_name = random.choice(available_pods)  # NOSONAR
            logger.debug(f"Using pod: {pod_name} (from {len(available_pods)} available after waiting)")
            return pod_name

        # Still no running pods — log details for operators, keep user message clean
        if sandbox_run is not None:
            sandbox_run.mark_rejected()
        for pod_name, status in all_pods:
            logger.error(f"Code executor pod not ready: {pod_name} [{status}]")
        raise SandboxFailure(
            "Code execution is currently unavailable: executor pods are not ready. ", RunOutcome.CAPACITY_REJECTED
        )

    def _create_new_pod_session(
        self, workdir: str, pod_manifest: dict, security_policy: SecurityPolicy
    ) -> SandboxSession:
        """
        Create a new pod with session.

        Args:
            workdir: Working directory
            pod_manifest: Pod manifest
            security_policy: Security policy

        Returns:
            SandboxSession: Newly created session
        """
        logger.debug("Creating new pod")

        started = time.time()
        session, actual_pod_name = self._session_factory.create_new_pod_session(workdir, pod_manifest, security_policy)

        self._store_session(session, actual_pod_name, workdir, opened_at=started)
        logger.info(f"New pod created: {actual_pod_name}")

        return session

    def _connect_to_pod_session(  # noqa: PLR0913  # pod, policy, lock and observer are all needed
        self,
        pod_name: str,
        workdir: str,
        pod_manifest: dict,
        security_policy: SecurityPolicy,
        pod_lock: threading.Lock,
        sandbox_run: SandboxRunObserver | None = None,
    ) -> SandboxSession:
        """
        Connect to existing pod with error handling.

        Args:
            pod_name: Name of the pod
            workdir: Working directory
            pod_manifest: Pod manifest
            security_policy: Security policy
            pod_lock: Lock for this pod
            sandbox_run: Observer passed on to the fallback acquisition

        Returns:
            SandboxSession: Connected session

        Raises:
            ToolException: If connection fails
        """
        try:
            with pod_lock:
                # Check if pod exists and is ready
                if not self._pod_discovery.check_pod_exists_and_ready(pod_name):
                    raise ToolException(f"Pod {pod_name} does not exist or is not ready")

                started = time.time()
                session = self._session_factory.connect_to_existing_pod(pod_name, workdir, security_policy)

                self._store_session(session, pod_name, workdir, opened_at=started)
                logger.debug(f"Connected to existing pod: {pod_name}")

                return session

        except ToolException as conn_error:
            logger.warning(
                f"Failed to use pod {pod_name}: {conn_error}. Will retry with different pod or create new one."
            )
        # Fresh selection, outside the pod lock
        return self.get_session(
            pod_name=None,
            workdir=workdir,
            pod_manifest=pod_manifest,
            security_policy=security_policy,
            sandbox_run=sandbox_run,
        )

    def _store_session(
        self, session: SandboxSession, pod_name: str, workdir: str, opened_at: float | None = None
    ) -> None:
        """
        Store session in the pool with timestamp tracking.

        A different session already pooled for the pod is only dropped from the pool, not closed: it may be
        in use, and it ends by its own library timer.

        Args:
            session: Session to store
            pod_name: Name of the pod
            workdir: Working directory the session is bound to
            opened_at: When the library session timer started (before open()); defaults to now
        """
        self._sessions[pod_name] = session
        self._session_timestamps[pod_name] = opened_at if opened_at is not None else time.time()
        session._codemie_pod_name = pod_name
        session._codemie_workdir = workdir

    def _pool_ttl_seconds(self) -> float:
        """Pool lifetime: the library session timeout minus one step's execution time and the margin."""
        return self._config.session_timeout - self._config.execution_timeout - _SESSION_TTL_MARGIN_SECONDS

    def _is_session_healthy(self, pod_name: str) -> bool:
        """
        Check if an existing session is still usable, without running anything in it.

        A session is healthy while younger than the TTL and open. An expired or closed session is evicted
        unless its pod lock is held (it is in use), in which case it is reported healthy and left alone.

        Args:
            pod_name: Name of the pod to check

        Returns:
            bool: True if session is healthy, False otherwise
        """
        session = self._sessions.get(pod_name)
        opened_at = self._session_timestamps.get(pod_name)
        if session is None or opened_at is None:
            return False
        session_age = time.time() - opened_at
        ttl = self._pool_ttl_seconds()
        if ttl <= 0 and not self._ttl_warned:
            self._ttl_warned = True
            logger.warning(
                f"Session timeout {self._config.session_timeout}s leaves no pool TTL after execution timeout "
                f"{self._config.execution_timeout}s and margin {_SESSION_TTL_MARGIN_SECONDS}s, sessions are not reused"
            )
        expired = ttl <= 0 or session_age >= ttl
        if not expired and getattr(session, "is_open", True):
            return True

        reason = f"exceeded pool TTL ({session_age:.0f}s >= {ttl:.0f}s)" if expired else "is not open"
        if not self._evict_if_idle(pod_name, session):
            logger.debug(f"Session for {pod_name} {reason} but is in use, leaving it")
            return True
        logger.info(f"Session for {pod_name} {reason}, will recreate")
        return False

    def _evict_if_idle(self, pod_name: str, session: SandboxSession) -> bool:
        """Close `session` and drop it from the pool unless its pod lock is held. True when the lock was free."""
        pod_lock = self._get_or_create_lock(pod_name)
        if not pod_lock.acquire(blocking=False):
            return False
        try:
            self._close_session(pod_name, expected=session)
        finally:
            pod_lock.release()
        return True

    def evict(self, session: SandboxSession) -> bool:
        """
        Close a session and remove it from the pool, only if it is still the pooled one and not in use.

        Takes the global pod management lock; never call it from code already holding that lock.

        Args:
            session: The session to evict

        Returns:
            bool: False when the session has no pod or its pod lock is held, True otherwise
        """
        pod_name = getattr(session, "_codemie_pod_name", None)
        if not pod_name:
            return False
        # Same lock as session selection, so the pool is never mutated between its check and its use.
        with self._pod_management_lock:
            return self._evict_if_idle(pod_name, session)

    def refresh_session_timer(self, session: SandboxSession) -> bool:
        """
        Restart the library's session timer and the pool age of a session a step is using.

        llm-sandbox starts a threading.Timer in open() that closes the session when session_timeout passes,
        even mid-step, and run() also rejects a session older than that. The library has no public hook to
        extend it, so this calls BaseSession's own _stop_session_timer/_start_session_timer pair, which also
        resets the start time run() checks. The tool calls it holding the pod lock, at the start and the end
        of a step, so a step never starts on a nearly expired session and a queue behind it keeps it alive.

        ponytail: a single step longer than session_timeout (execution_timeout >= session_timeout, a
        misconfiguration the TTL warning already flags) is still closed by the timer; the library gives no
        way to pause it, only to restart it. Per-step upper bound is execution_timeout, so not guarded.

        Args:
            session: The session the caller holds the pod lock of

        Returns:
            bool: True when the timer and age were restarted, False for a closed, unpooled or non-library session
        """
        pod_name = getattr(session, "_codemie_pod_name", None)
        stop = getattr(session, "_stop_session_timer", None)
        start = getattr(session, "_start_session_timer", None)
        if not pod_name or not callable(stop) or not callable(start) or not getattr(session, "is_open", True):
            return False
        with self._pod_management_lock:
            if self._sessions.get(pod_name) is not session:
                return False
            refreshed_at = time.time()
            stop()
            start()
            self._session_timestamps[pod_name] = refreshed_at
        return bool(getattr(session, "is_open", True))

    def _close_session(self, pod_name: str, expected: "SandboxSession | None" = None) -> None:
        """
        Close and remove a session from the pool.

        Args:
            pod_name: Name of the pod
            expected: When given, act only if this exact session is the pooled one
        """
        current = self._sessions.get(pod_name)
        if current is None or (expected is not None and current is not expected):
            return
        try:
            current.close()
        except Exception as e:
            logger.warning(f"Error closing session for {pod_name}: {e}")
        finally:
            del self._sessions[pod_name]
            self._session_timestamps.pop(pod_name, None)

    def close_all(self) -> None:
        """Close all managed sessions. Useful for cleanup."""
        for pod_name in list(self._sessions.keys()):
            self._close_session(pod_name)
        logger.info("All sessions closed")
