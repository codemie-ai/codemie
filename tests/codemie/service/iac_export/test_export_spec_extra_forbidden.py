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

"""The repo's own export spec models are the new source of truth for shape conformance (replacing the vendored
envelope schema, EPMCDME-16402): each must reject an unexpected field the same way the envelope's own models do."""

import pytest
from pydantic import ValidationError

from codemie.service.iac_export.document import ExportDocument, ExportMeta
from codemie.service.iac_export.exporters.assistant import (
    AssistantSpec,
    CodeMinionPluginSpec,
    CodeMinionRepositorySpec,
    CodeMinionSpec,
    ContextSpec,
    McpConfigSpec,
    McpServerSpec,
    PromptVariableSpec,
    ToolkitSpec,
    ToolPermissionsSpec,
    ToolSpec,
)
from codemie.service.iac_export.exporters.datasource.base import DatasourceSpec
from codemie.service.iac_export.exporters.integration import CredentialRefEntry as IntegrationCredentialRefEntry
from codemie.service.iac_export.exporters.integration import IntegrationSpec
from codemie.service.iac_export.exporters.skill import SkillSpec
from codemie.service.iac_export.exporters.workflow import CredentialRefEntry as WorkflowCredentialRefEntry
from codemie.service.iac_export.exporters.workflow import WorkflowSpec

_CASES = {
    "DatasourceSpec": (DatasourceSpec, {"type": "code", "name": "n", "project_name": "p"}),
    "IntegrationSpec": (
        IntegrationSpec,
        {"project_name": "p", "alias": "a", "credential_type": "Jira", "setting_type": "project"},
    ),
    "SkillSpec": (
        SkillSpec,
        {"name": "n", "description": "d", "content": "c", "project": "p", "visibility": "project"},
    ),
    "WorkflowSpec": (WorkflowSpec, {"workflow": {}}),
    "ExportMeta": (ExportMeta, {"kind": "skill", "name": "n"}),
    "AssistantSpec": (
        AssistantSpec,
        {"name": "n", "description": "d", "system_prompt": "s", "project": "p", "llm_model_type": "m"},
    ),
    "ContextSpec": (ContextSpec, {"context_type": "code", "name": "n"}),
    "ToolSpec": (ToolSpec, {"name": "n"}),
    "ToolkitSpec": (ToolkitSpec, {"toolkit": "t"}),
    "McpConfigSpec": (McpConfigSpec, {}),
    "McpServerSpec": (McpServerSpec, {"name": "n"}),
    "PromptVariableSpec": (PromptVariableSpec, {"key": "k"}),
    "ToolPermissionsSpec": (ToolPermissionsSpec, {"tool_call_policy": "ask"}),
    "CodeMinionRepositorySpec": (CodeMinionRepositorySpec, {"url": "u"}),
    "CodeMinionPluginSpec": (CodeMinionPluginSpec, {"marketplace": "m", "plugin": "p"}),
    "CodeMinionSpec": (CodeMinionSpec, {"agent": "a"}),
    "IntegrationCredentialRefEntry": (IntegrationCredentialRefEntry, {"key": "k", "ref": "env:A_K"}),
    "WorkflowCredentialRefEntry": (WorkflowCredentialRefEntry, {"key": "k", "ref": "env:A_K"}),
}


@pytest.mark.parametrize("model,fields", _CASES.values(), ids=_CASES.keys())
def test_export_spec_model_rejects_an_unexpected_field(model, fields):
    model(**fields)  # the declared fields alone construct cleanly
    with pytest.raises(ValidationError):
        model(**fields, unexpected_field="x")


def test_export_document_rejects_an_unexpected_field():
    meta = ExportMeta(kind="skill", name="n")
    spec = SkillSpec(name="n", description="d", content="c", project="p", visibility="project")
    ExportDocument(meta=meta, spec=spec)
    with pytest.raises(ValidationError):
        ExportDocument(meta=meta, spec=spec, unexpected_field="x")


@pytest.mark.parametrize(
    "workflow",
    [
        {"unexpected_field": "x"},
        {"states": [{"id": "a", "unexpected_field": "x"}]},
        {"states": [{"id": "a", "next": {"state_id": "b", "unexpected_field": "x"}}]},
        {"retry_policy": {"max_attempts": 2, "unexpected_field": "x"}},
    ],
    ids=["top level", "state", "next state", "engine retry policy"],
)
def test_workflow_spec_rejects_an_unknown_field_inside_the_definition(workflow):
    with pytest.raises(ValidationError, match="unexpected_field"):
        WorkflowSpec(workflow=workflow)


@pytest.mark.parametrize(
    "workflow",
    [
        {"retry_policy": [{"max_atempts": 4}]},
        {"assistants": [{"id": "a", "system_prompt": "p"}]},
        {"states": [{"id": "a", "next": ["b"]}]},
    ],
    ids=["retry policy as a list", "assistants as a list", "next state as a list"],
)
def test_workflow_spec_rejects_a_setting_of_the_wrong_shape(workflow):
    with pytest.raises(ValidationError, match="expected"):
        WorkflowSpec(workflow=workflow)


def test_workflow_spec_accepts_declared_engine_settings_and_free_form_payloads():
    WorkflowSpec(
        workflow={
            "name": "w",
            "max_concurrency": 4,
            "pool_config": {"enabled": True, "max_size": 3},
            "states": [{"id": "a", "tool_args": {"any": "thing"}, "next": {"state_id": "b", "override_task": "t"}}],
        }
    )
