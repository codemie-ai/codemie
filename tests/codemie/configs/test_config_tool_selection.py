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

"""Smart Tool Selection settings (TOOL_SELECTION_*): range validation."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from codemie.configs.config import Config


@pytest.fixture
def build_config(monkeypatch):
    """Builds a Config from explicit overrides: no TOOL_SELECTION_* variable and no .env file is read."""
    for name in list(os.environ):
        if name.startswith("TOOL_SELECTION_"):
            monkeypatch.delenv(name)
    return lambda **overrides: Config(_env_file=None, **overrides)


def test_defaults_are_valid(build_config):
    c = build_config()

    assert c.TOOL_SELECTION_MAX_BOUND_TOOLS == 128
    assert c.TOOL_SELECTION_MIN_SIMILARITY == 0.3


@pytest.mark.parametrize("ceiling", [0, -1])
def test_max_bound_tools_below_one_is_rejected(build_config, ceiling):
    with pytest.raises(ValidationError, match="TOOL_SELECTION_MAX_BOUND_TOOLS"):
        build_config(TOOL_SELECTION_MAX_BOUND_TOOLS=ceiling)


def test_max_bound_tools_of_one_is_accepted(build_config):
    assert build_config(TOOL_SELECTION_MAX_BOUND_TOOLS=1).TOOL_SELECTION_MAX_BOUND_TOOLS == 1


@pytest.mark.parametrize("similarity", [-1.01, 1.01, 2.0])
def test_min_similarity_outside_cosine_range_is_rejected(build_config, similarity):
    with pytest.raises(ValidationError, match="TOOL_SELECTION_MIN_SIMILARITY"):
        build_config(TOOL_SELECTION_MIN_SIMILARITY=similarity)


@pytest.mark.parametrize("similarity", [None, -1.0, 0.0, 1.0])
def test_min_similarity_none_or_within_cosine_range_is_accepted(build_config, similarity):
    c = build_config(TOOL_SELECTION_MIN_SIMILARITY=similarity)

    assert similarity == c.TOOL_SELECTION_MIN_SIMILARITY
