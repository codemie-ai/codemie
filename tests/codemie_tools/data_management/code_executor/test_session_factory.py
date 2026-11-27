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

"""Tests for SessionFactory cleanup of sessions that fail after open()."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.data_management.code_executor.models import CodeExecutorConfig
from codemie_tools.data_management.code_executor.session_factory import SessionFactory

SESSION_CLS = "codemie_tools.data_management.code_executor.session_factory.ArtifactSandboxSession"


@pytest.fixture
def factory():
    config = CodeExecutorConfig(
        namespace="ns", max_pod_pool_size=3, pod_name_prefix="p-", docker_image="img:latest", creator_env="codemie"
    )
    return SessionFactory(config, MagicMock())


def test_existing_pod_validation_failure_closes_session_once(factory):
    session = MagicMock()
    with patch(SESSION_CLS, return_value=session):
        with patch.object(factory, "_validate_session", side_effect=ToolException("boom")):
            with patch.object(SessionFactory.connect_to_existing_pod.retry, "wait", lambda *_: 0):
                with patch.object(SessionFactory.connect_to_existing_pod.retry, "stop", lambda *_: True):
                    with pytest.raises(ToolException, match="boom"):
                        factory.connect_to_existing_pod("pod-1", "/w", MagicMock())

    session.close.assert_called_once()


def test_existing_pod_close_error_is_swallowed(factory):
    session = MagicMock()
    session.close.side_effect = RuntimeError("close failed")
    with patch(SESSION_CLS, return_value=session):
        with patch.object(factory, "_validate_session", side_effect=ToolException("boom")):
            with patch.object(SessionFactory.connect_to_existing_pod.retry, "stop", lambda *_: True):
                with pytest.raises(ToolException, match="boom"):
                    factory.connect_to_existing_pod("pod-1", "/w", MagicMock())


def test_new_pod_without_name_closes_session_once(factory):
    session = MagicMock()
    session._session.container_name = None
    with patch(SESSION_CLS, return_value=session):
        with pytest.raises(ToolException, match="Failed to retrieve pod name"):
            factory.create_new_pod_session("/w", {}, MagicMock())

    session.close.assert_called_once()


def test_new_pod_success_does_not_close(factory):
    session = MagicMock()
    session._session.container_name = "pod-9"
    with patch(SESSION_CLS, return_value=session):
        assert factory.create_new_pod_session("/w", {}, MagicMock()) == (session, "pod-9")

    session.close.assert_not_called()
