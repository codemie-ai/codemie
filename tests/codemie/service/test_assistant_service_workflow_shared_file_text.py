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

"""build_agent_for_workflow hands one request-scoped file-text holder to the node's tools and its sub-assistants."""

from codemie.service.assistant.subagent_build import SubagentBuildContext
from codemie.service.assistant_service import AssistantService, ToolkitService

from tests.codemie.service.test_assistant_service_workflow_headroom import _assistant, build  # noqa: F401


def test_node_tools_and_sub_assistants_share_one_holder(build):  # noqa: F811
    call, *_ = build

    call(_assistant())

    collect = ToolkitService.collect_agent_tools
    configure = AssistantService._configure_langgraph_agent
    holder = collect.call_args.kwargs["shared_file_text"]
    context = configure.call_args.kwargs["build_context"]
    assert holder is not None
    assert isinstance(context, SubagentBuildContext)
    assert context.shared_file_text is holder
