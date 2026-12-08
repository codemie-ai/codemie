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


from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

from langfuse.langchain import CallbackHandler

from codemie.enterprise.langfuse.cost_callback import LangfuseCostCallback
from codemie.enterprise.langfuse.dependencies import with_langfuse_cost_callback

SRC = Path(__file__).resolve().parents[3] / "src" / "codemie"


def test_cost_callback_inserted_before_langfuse_handler():
    a, b = MagicMock(), MagicMock()
    handler = MagicMock(spec=CallbackHandler)
    result = with_langfuse_cost_callback([a, handler, b], "m")
    assert len(result) == 4
    assert result[0] is a and result[2] is handler and result[3] is b
    assert isinstance(result[1], LangfuseCostCallback)
    assert result[1].run_inline is True
    assert result[1].langfuse_handler is handler
    assert result[1].llm_model == "m"


def test_list_without_langfuse_handler_unchanged():
    items = [MagicMock(), MagicMock()]
    result = with_langfuse_cost_callback(list(items), "m")
    assert result == items


def test_empty_list_unchanged():
    assert with_langfuse_cost_callback([], None) == []


def test_workflow_graph_config_has_cost_callback_before_handler():
    from codemie.workflows.workflow import WorkflowExecutor

    handler = MagicMock(spec=CallbackHandler)
    provider = MagicMock()
    provider.get_callback_handler.return_value = handler
    provider.is_enabled.return_value = False
    wf = MagicMock()
    wf.workflow_config.recursion_limit = 10
    wf.workflow_config.get_max_concurrency.return_value = 1
    wf.execution_id = "e"
    with patch("codemie.workflows.workflow.get_observability_provider", return_value=provider):
        cfg = WorkflowExecutor._build_graph_config(wf)
    callbacks = cfg["callbacks"]
    assert callbacks[-1] is handler
    assert isinstance(callbacks[-2], LangfuseCostCallback)
    assert callbacks[-2].llm_model is None


def test_every_builder_adding_a_handler_uses_the_helper():
    skip = (SRC / "enterprise" / "observability", SRC / "enterprise" / "langfuse")
    offenders = []
    for path in SRC.rglob("*.py"):
        if any(parent in skip for parent in path.parents):
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\.get_callback_handler\(", text) and "with_langfuse_cost_callback" not in text:
            offenders.append(str(path.relative_to(SRC)))
    assert not offenders, f"add with_langfuse_cost_callback to: {offenders}"
