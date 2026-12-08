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

from unittest.mock import patch

import pytest

from codemie.service.external_agent import kinds

TEST_KIND_TYPE = "test_refusing_kind"
TEST_KIND_REASON = "test kind does not run on this path"


@pytest.fixture
def refusing_kind():
    """Factory fixture: register a test-only external agent kind.

    Call ``refusing_kind(paths)`` with the set of ``RunPath`` values the kind runs on. It registers a kind under
    the type value ``"test_refusing_kind"`` (reason ``"test kind does not run on this path"``) and returns the
    ``ExternalAgentKind``; use ``kind.name`` as an assistant's ``type``. Every path outside ``paths`` is refused.
    The registry is restored when the test ends.
    """
    with patch.dict(kinds._KINDS):

        def _register(paths):
            kind = kinds.ExternalAgentKind(name=TEST_KIND_TYPE, runs_on=frozenset(paths), reason=TEST_KIND_REASON)
            kinds._KINDS[TEST_KIND_TYPE] = kind
            return kind

        yield _register


@pytest.fixture
def kind_registry():
    """Snapshot the process-global kind registry and restore it when the test ends; yields the live dict."""
    with patch.dict(kinds._KINDS):
        yield kinds._KINDS


@pytest.fixture
def empty_registry(kind_registry):
    """The kind registry with every kind removed (A2A included), restored when the test ends."""
    kind_registry.clear()
    yield kind_registry
