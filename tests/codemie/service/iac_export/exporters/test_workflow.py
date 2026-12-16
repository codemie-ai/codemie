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

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.workflow_models import WorkflowConfig
from codemie.rest_api.security.user import User
from codemie.service.iac_export.document import ExportError, to_canonical_bytes
from codemie.service.iac_export.exporters.workflow import WorkflowExporter
from codemie.service.iac_export.references import NameEntry, NameResolver
from tests.codemie.service.iac_export.envelope.conformance import assert_conforms
from codemie.service.iac_export.workflow_converter import ENGINE_SWITCHES, render

GOLDEN = Path(__file__).parent / "workflow_golden.json"
MODULE = "codemie.service.iac_export.exporters.workflow"
SECRET = "mcp-env-secret-AAA"

YAML_CONFIG = yaml.safe_dump(
    {
        "enable_summarization_node": False,
        "assistants": [
            {"id": "a1", "assistant_id": "asst-id-1", "model": "gpt-4"},
            {
                "id": "a2",
                "model": "gpt-4",
                "effort": "low",
                "system_prompt": "Ship it",
                "skill_ids": ["skill-id-1"],
                "mcp_servers": [
                    {
                        "name": "docs",
                        "config": {"command": "npx", "env": {"TOKEN": SECRET}, "auth_token": SECRET},
                    }
                ],
            },
        ],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", "override_task": True}}],
    },
    sort_keys=False,
)
PLAIN_YAML = yaml.safe_dump(
    {"assistants": [{"id": "a1", "assistant_id": "asst-id-1"}], "states": [{"id": "s1", "assistant_id": "a1"}]},
    sort_keys=False,
)

CONTRACT_WORKFLOW_KEYS = {"save_validation": "strict", "runtime_validation": "warn", "require_input_contracts": True}
CONTRACT_STATE_KEYS = {
    "input_schema": '{"type": "object", "required": ["ticket"]}',
    "save_validation": "warn",
    "runtime_validation": "strict",
}
CONTRACT_YAML = yaml.safe_dump(
    {
        **CONTRACT_WORKFLOW_KEYS,
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}, **CONTRACT_STATE_KEYS}],
    },
    sort_keys=False,
)


EFFORT_YAML = yaml.safe_dump(
    {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1", "effort": "low"}],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", "override_task": True}}],
    },
    sort_keys=False,
)


def _workflow(yaml_config: str = YAML_CONFIG) -> WorkflowConfig:
    return WorkflowConfig(
        id="wf-uuid-1",
        name="Release Flow",
        description="Ships releases",
        project="demo",
        mode="Sequential",
        start_hint="Say go",
        yaml_config=yaml_config,
        supervisor_prompt="Supervise",
        created_by=None,
        categories=["cat-id-1"],
    )


def _resolver(entries=None) -> NameResolver:
    entries = entries or [NameEntry("asst-id-1", "Helper"), NameEntry("skill-id-1", "Release Skill")]
    return NameResolver(lookup=lambda kind, scope: entries)


def _export(workflow=None, resolver=None, can=True):
    with (
        patch(f"{MODULE}.workflow_service.get_workflow", return_value=workflow or _workflow()),
        patch(f"{MODULE}.Ability") as ability,
    ):
        ability.return_value.can.return_value = can
        return WorkflowExporter(resolver=resolver or _resolver()).export("wf-uuid-1", user=User(id="u", username="u"))


def test_export_matches_golden():
    body = to_canonical_bytes(_export())
    assert json.loads(body) == json.loads(GOLDEN.read_text())
    assert_conforms(json.loads(body))
    assert body == to_canonical_bytes(_export())


def test_conversation_starters_are_exported_when_present_and_omitted_when_empty():
    with_starters = _workflow()
    with_starters.conversation_starters = ["Summarize the release", "List open risks"]
    document = _export(with_starters)
    spec = json.loads(to_canonical_bytes(document))["spec"]
    assert spec["conversation_starters"] == ["Summarize the release", "List open risks"]
    assert_conforms(json.loads(to_canonical_bytes(document)))

    without = json.loads(to_canonical_bytes(_export()))["spec"]
    assert "conversation_starters" not in without


def test_no_ids_or_secrets_in_output():
    body = to_canonical_bytes(_export())
    assert SECRET.encode() not in body
    for forbidden in (b"wf-uuid-1", b"asst-id-1", b"cat-id-1", b"skill-id-1"):
        assert forbidden not in body


def test_render_of_export_equals_stored_yaml_config():
    document = _export(_workflow(PLAIN_YAML))
    definition = document.spec.model_dump(mode="json")["workflow"]
    assert render(definition, {"Helper": "asst-id-1"}) == PLAIN_YAML


def test_render_of_export_keeps_assistant_effort_and_next_override_task():
    document = _export(_workflow(EFFORT_YAML))
    definition = document.spec.model_dump(mode="json")["workflow"]
    assert render(definition, {"Helper": "asst-id-1"}) == EFFORT_YAML


def test_workflow_fields_the_envelope_models_are_exported_and_the_rest_are_not():
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    assert set(spec) == {"start_hint", "workflow", "credential_values"}
    assert spec["start_hint"] == "Say go"
    assert spec["workflow"]["enable_summarization_node"] is False
    assert "supervisor_prompt" not in spec and "meta_config" not in spec
    assert spec["workflow"]["assistants"]["a2"]["skill_ids"] == ["Release Skill"]  # a name, never the id


def test_headroom_blocks_are_not_exported_because_the_envelope_has_no_field_for_them():
    stored = yaml.safe_dump(
        {
            "headroom": {"enabled": True},
            "assistants": [{"id": "a1", "assistant_id": "asst-id-1", "headroom": {"enabled": False}}],
            "states": [{"id": "s1", "assistant_id": "a1"}],
        },
        sort_keys=False,
    )

    definition = json.loads(to_canonical_bytes(_export(_workflow(stored))))["spec"]["workflow"]

    assert "headroom" not in definition
    assert "headroom" not in definition["assistants"]["a1"]


def test_workflow_next_override_task_is_exported():
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    state = next(s for s in spec["workflow"]["states"] if s["id"] == "s1")
    assert state["next"]["override_task"] is True


def test_workflow_assistant_effort_survives_export():
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    assert spec["workflow"]["assistants"]["a2"]["effort"] == "low"


def test_workflow_assistant_without_effort_has_no_effort_key():
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    assert "effort" not in spec["workflow"]["assistants"]["a1"]


def test_credential_values_list_the_assistant_mcp_auth_tokens():
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    assert spec["credential_values"] == [{"key": "Release Flow_a2_docs", "ref": "env:RELEASE_FLOW_A2_DOCS_AUTH_TOKEN"}]


def test_clashing_assistant_name_fails_naming_it():
    clash = _resolver([NameEntry("asst-id-1", "Helper"), NameEntry("asst-id-9", "Helper")])
    two = yaml.safe_dump(
        {"assistants": [{"id": "a1", "assistant_id": "asst-id-1"}, {"id": "a2", "assistant_id": "asst-id-9"}]}
    )
    with pytest.raises(ExportError, match="Helper"):
        _export(_workflow(two), resolver=clash)


# CR-008: a name shared with ANY entity of the kind in scope is ambiguous, referenced or not.
def test_clashing_assistant_name_with_an_unreferenced_entity_fails_naming_it():
    unrelated = _resolver([NameEntry("asst-id-1", "Helper"), NameEntry("asst-id-9", "Helper")])
    with pytest.raises(ExportError, match="Helper"):
        _export(resolver=unrelated)


def test_export_denied_without_write():
    with pytest.raises(ExtendedHTTPException) as exc:
        _export(can=False)
    assert exc.value.code == 401  # raise_access_denied, same code as AssistantExporter.export


def test_missing_workflow_gets_404():
    with patch(f"{MODULE}.workflow_service.get_workflow", side_effect=KeyError("nf")):
        with pytest.raises(ExtendedHTTPException) as exc:
            WorkflowExporter(resolver=_resolver()).export("x", user=User(id="u", username="u"))
    assert exc.value.code == 404


def test_non_not_found_errors_are_not_masked_as_404():
    with patch(f"{MODULE}.workflow_service.get_workflow", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            WorkflowExporter(resolver=_resolver()).export("x", user=User(id="u", username="u"))


def test_extended_http_exception_from_read_path_is_reraised():
    err = ExtendedHTTPException(code=403, message="denied")
    with patch(f"{MODULE}.workflow_service.get_workflow", side_effect=err):
        with pytest.raises(ExtendedHTTPException) as exc:
            WorkflowExporter(resolver=_resolver()).export("x", user=User(id="u", username="u"))
    assert exc.value.code == 403


def _mcp_yaml(server: dict) -> str:
    return yaml.safe_dump(
        {"assistants": [{"id": "a2", "model": "m", "system_prompt": "p", "mcp_servers": [server]}]}, sort_keys=False
    )


def test_unnamed_mcp_server_with_secrets_is_an_export_error():
    wf = _workflow(_mcp_yaml({"config": {"env": {"T": SECRET}}}))
    with pytest.raises(ExportError, match="name"):
        _export(wf)


def test_workflow_mcp_url_and_args_credentials_are_redacted():
    server = {
        "name": "docs",
        "config": {"url": "https://u:pw-LEAK@h/x", "args": ["--token", "tok-LEAK"], "command": "npx"},
        "mcp_connect_url": "https://mcp:pw-LEAK2@h/x",
    }
    body = to_canonical_bytes(_export(_workflow(_mcp_yaml(server))))
    assert b"pw-LEAK" not in body
    assert b"tok-LEAK" not in body
    assert_conforms(json.loads(body))


def test_explicit_null_that_overrides_an_envelope_default_is_preserved():
    wf = _workflow(
        yaml.safe_dump({"assistants": [{"id": "a1", "assistant_id": "asst-id-1", "limit_tool_output_tokens": None}]})
    )
    spec = json.loads(to_canonical_bytes(_export(wf)))["spec"]
    assert spec["workflow"]["assistants"]["a1"]["limit_tool_output_tokens"] is None


def test_tool_mcp_server_secrets_are_refused_not_referenced():
    # The engine's credential resolver walks only an assistant's mcp_servers, never a tool-level one, so a
    # reference written there is never substituted on apply; refuse instead (CR 2aca0289).
    stored = yaml.safe_dump(
        {"tools": [{"id": "t1", "tool": "x", "mcp_server": {"name": "docs", "config": {"auth_token": SECRET}}}]}
    )
    with pytest.raises(ExportError, match="t1") as exc:
        _export(_workflow(stored))
    assert SECRET not in exc.value.message


# MR 4545 review (auto_epmd-edp_vcs): an unrecognized env/header name with a value matching no token shape
# (DB_PASS: hunter2) passed the name/shape scan unchanged; env/headers are refused by position instead, same
# judgement an assistant's MCP config already applies to them (CR dfcf1994), just scoped to those two fields.
def test_tool_mcp_server_env_secret_with_an_unrecognized_name_is_still_refused():
    stored = yaml.safe_dump(
        {
            "tools": [
                {
                    "id": "t1",
                    "tool": "x",
                    "mcp_server": {"name": "docs", "config": {"command": "server", "env": {"DB_PASS": "hunter2"}}},
                }
            ]
        }
    )
    with pytest.raises(ExportError, match="t1") as exc:
        _export(_workflow(stored))
    assert "hunter2" not in exc.value.message


def test_tool_mcp_server_with_only_a_benign_command_still_exports():
    stored = yaml.safe_dump(
        {"tools": [{"id": "t1", "tool": "x", "mcp_server": {"name": "docs", "config": {"command": "npx"}}}]}
    )
    body = to_canonical_bytes(_export(_workflow(stored)))
    assert json.loads(body)["spec"]["workflow"]["tools"][0]["mcp_server"]["config"] == {"command": "npx"}


# MR 4545 review (auto_epmd-edp_vcs): a flag and its value as separate args list elements (["--password",
# "hunter2"]) evaded the per-element scan, which has no memory of the flag preceding each element.
def test_tool_mcp_server_arg_value_following_a_secret_flag_is_still_refused():
    stored = yaml.safe_dump(
        {
            "tools": [
                {
                    "id": "t1",
                    "tool": "x",
                    "mcp_server": {
                        "name": "docs",
                        "config": {"command": "npx", "args": ["server", "--password", "hunter2"]},
                    },
                }
            ]
        }
    )
    with pytest.raises(ExportError, match="t1") as exc:
        _export(_workflow(stored))
    assert "hunter2" not in exc.value.message


def test_tool_mcp_server_with_only_benign_args_still_exports():
    stored = yaml.safe_dump(
        {
            "tools": [
                {
                    "id": "t1",
                    "tool": "x",
                    "mcp_server": {"name": "docs", "config": {"command": "npx", "args": ["--max-tokens", "4096"]}},
                }
            ]
        }
    )
    body = to_canonical_bytes(_export(_workflow(stored)))
    config = json.loads(body)["spec"]["workflow"]["tools"][0]["mcp_server"]["config"]
    assert config["args"] == ["--max-tokens", "4096"]


# CR-005 (final review)
def _yaml_with(**parts) -> str:
    base = {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}}],
    }
    base.update(parts)
    return yaml.safe_dump(base, sort_keys=False)


def _server_yaml(servers):
    return _yaml_with(assistants=[{"id": "a1", "model": "gpt-4", "system_prompt": "p", "mcp_servers": servers}])


def test_duplicate_mcp_server_names_in_one_assistant_are_refused():
    twin = {"name": "docs", "config": {"command": "npx", "auth_token": SECRET}}
    with pytest.raises(ExportError, match="docs"):
        _export(_workflow(_server_yaml([twin, {**twin, "config": {"auth_token": "other"}}])))


@pytest.mark.parametrize(
    "config",
    [
        {"headers": ["Authorization: Bearer LEAK-1"]},
        {"env": "TOKEN=LEAK-1"},
        {"url": ["https://u:LEAK-1@h/x"]},
        {"command": {"run": "LEAK-1"}},
        {"args": "--token LEAK-1"},
    ],
)
def test_unexpectedly_typed_mcp_config_fields_are_never_exported_raw(config):
    body = to_canonical_bytes(_export(_workflow(_server_yaml([{"name": "docs", "config": config}]))))
    assert b"LEAK-1" not in body


def test_tool_level_mcp_token_is_refused():
    tools = [{"id": "t1", "tool": "mcp", "mcp_server": {"name": "docs", "config": {"auth_token": SECRET}}}]
    with pytest.raises(ExportError, match="t1") as exc:
        _export(_workflow(_yaml_with(tools=tools)))
    assert SECRET not in exc.value.message


@pytest.mark.parametrize(
    "part,where",
    [
        ({"tools": [{"id": "t1", "tool": "http", "tool_args": {"headers": {"Authorization": "Bearer LEAK-2"}}}]}, "t1"),
        ({"custom_nodes": [{"id": "c1", "custom_node_id": "x", "config": {"api_key": "LEAK-2"}}]}, "c1"),
        (
            {
                "states": [
                    {"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}, "tool_args": {"password": "LEAK-2"}}
                ]
            },
            "s1",
        ),
    ],
)
def test_credentials_in_free_form_parts_are_refused_naming_the_location(part, where):
    with pytest.raises(ExportError, match=where) as exc:
        _export(_workflow(_yaml_with(**part)))
    assert "LEAK-2" not in exc.value.message


def test_non_secret_free_form_values_and_placeholders_are_exported_as_stored():
    tools = [{"id": "t1", "tool": "http", "tool_args": {"n": 3}}]
    states = [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}, "tool_args": {"q": "{{ var }}"}}]
    workflow = json.loads(to_canonical_bytes(_export(_workflow(_yaml_with(tools=tools, states=states)))))["spec"][
        "workflow"
    ]
    assert workflow["tools"][0]["tool_args"]["n"] == 3
    assert workflow["states"][0]["tool_args"]["q"] == "{{ var }}"


# MR 4545 review: reference keys of MCP owners must not coincide
def test_assistant_and_tool_sharing_an_id_with_mcp_servers_fail():
    from codemie.service.iac_export.exporters.workflow import _redact_secrets

    server = {"name": "docs", "config": {"auth_token": "t"}}
    definition = {
        "assistants": {"x": {"mcp_servers": [server]}},
        "tools": [{"id": "x", "mcp_server": server}],
        "states": [],
        "custom_nodes": [],
    }
    with pytest.raises(ExportError, match="'x'"):
        _redact_secrets(definition, "wf")


def test_server_with_non_object_config_does_not_break_credential_entries():
    from codemie.service.iac_export.exporters.workflow import _credential_entries

    definition = {
        "assistants": {"a": {"mcp_servers": [{"name": "docs", "config": "env:WF_A_DOCS_CONFIG"}]}},
        "tools": [{"id": "t", "mcp_server": {"name": "docs", "config": "env:WF_T_DOCS_CONFIG"}}],
    }
    assert _credential_entries(definition, "wf") == []


def _definition(stored: dict) -> dict:
    return json.loads(to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored, sort_keys=False)))))["spec"][
        "workflow"
    ]


def test_contract_keys_are_exported_with_unchanged_values():
    document = _export(_workflow(CONTRACT_YAML))
    body = json.loads(to_canonical_bytes(document))
    definition = body["spec"]["workflow"]

    assert {k: definition[k] for k in CONTRACT_WORKFLOW_KEYS} == CONTRACT_WORKFLOW_KEYS
    assert {k: definition["states"][0][k] for k in CONTRACT_STATE_KEYS} == CONTRACT_STATE_KEYS
    assert_conforms(body)
    assert render(document.spec.model_dump(mode="json")["workflow"], {"Helper": "asst-id-1"}) == CONTRACT_YAML


def test_engine_switches_end_with_the_contract_keys_in_order():
    assert ENGINE_SWITCHES[-3:] == tuple(CONTRACT_WORKFLOW_KEYS)


def test_explicit_null_contract_keys_are_not_exported():
    stored = {
        **dict.fromkeys(CONTRACT_WORKFLOW_KEYS),
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", **dict.fromkeys(CONTRACT_STATE_KEYS)}],
    }

    definition = _definition(stored)

    assert not set(CONTRACT_WORKFLOW_KEYS) & set(definition)
    assert not set(CONTRACT_STATE_KEYS) & set(definition["states"][0])


def test_format_fields_the_exporter_does_not_carry_stay_out_of_the_export():
    base = {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}}],
    }
    extra = {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1", "top_p": 0.5}],
    }

    assert _definition({**base, **extra}) == _definition(base)


def test_state_input_schema_holding_a_credential_aborts_the_export():
    stored = {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", "input_schema": '{"default": "ghp_' + "a1B2c3D4" * 5 + '"}'}],
    }
    with pytest.raises(ExportError):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


def test_state_input_schema_without_a_credential_is_exported_unchanged():
    schema = '{"type": "object", "properties": {"ticket": {"type": "string"}}}'
    stored = {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", "input_schema": schema}],
    }
    assert _definition(stored)["states"][0]["input_schema"] == schema


def _state_with_schema(field, schema):
    return {
        "assistants": [{"id": "a1", "assistant_id": "asst-id-1"}],
        "states": [{"id": "s1", "assistant_id": "a1", field: schema}],
    }


@pytest.mark.parametrize(
    "schema_fragment",
    [
        {"properties": {"db_password": {"type": "string", "default": "LEAK-3"}}},
        {"properties": {"api_key": {"type": "string", "allOf": [{"const": "LEAK-3"}]}}},
        {"properties": {"api_key": {"type": "string", "example": "LEAK-3"}}},
        {"properties": {"api_key": {"type": "string", "examples": ["LEAK-3"]}}},
        {"properties": {"api_key": {"type": "string", "enum": ["LEAK-3"]}}},
        {"examples": [{"config": {"api_key": "LEAK-3"}}]},
        {"$defs": {"config": {"properties": {"api_key": {"default": "LEAK-3"}}}}},
        {"x-config": {"api_key": "LEAK-3"}},
    ],
)
def test_state_input_schema_with_a_key_name_secret_aborts_the_export(schema_fragment):
    schema = json.dumps({"type": "object", "properties": {}, **schema_fragment})
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="input_schema of state 's1'") as exc:
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))
    assert "LEAK-3" not in exc.value.message


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
def test_state_schema_with_a_credential_named_property_exports_unchanged(field):
    schema = '{"type": "object", "properties": {"api_key": {"type": "string"}}, "required": ["api_key"]}'
    assert _definition(_state_with_schema(field, schema))["states"][0][field] == schema


def test_state_input_schema_with_credential_references_exports_unchanged():
    schema = json.dumps(
        {"type": "object", "properties": {"api_key": {"type": "string", "examples": ["env:SAMPLE", "${SAMPLE}"]}}}
    )
    assert _definition(_state_with_schema("input_schema", schema))["states"][0]["input_schema"] == schema


def test_legacy_state_output_schema_keeps_a_key_name_value():
    schema = '{"type": "object", "properties": {"api_key": {"type": "string", "default": "example"}}}'
    assert _definition(_state_with_schema("output_schema", schema))["states"][0]["output_schema"] == schema


def test_legacy_state_output_schema_is_still_checked_for_token_shapes():
    schema = '{"default": "ghp_' + "a1B2c3D4" * 5 + '"}'
    stored = _state_with_schema("output_schema", schema)
    with pytest.raises(ExportError, match=r"credential at .*output_schema"):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
def test_state_schema_that_is_not_json_does_not_crash_the_check(field):
    assert _definition(_state_with_schema(field, "not json {"))["states"][0][field] == "not json {"


def test_state_input_schema_that_is_not_json_still_gets_the_credential_scan():
    schema = '{"default": "ghp_' + "a1B2c3D4" * 5 + '", '
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="input_schema"):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


def test_state_input_schema_with_a_repeated_key_is_refused_without_the_value():
    schema = '{"type": "object", "properties": {"note": {"default": "LEAK-3", "default": "x"}}}'
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="repeated key in input_schema of state 's1'") as exc:
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))
    assert "LEAK-3" not in exc.value.message


def test_state_input_schema_with_a_repeated_key_is_refused_without_the_key_name():
    schema = '{"type": "object", "examples": [{"LEAK-3": 1, "LEAK-3": 2}]}'
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="repeated key in input_schema of state 's1'") as exc:
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))
    assert "LEAK-3" not in exc.value.message


@pytest.mark.parametrize("literal", [{"enum": ["US", "DE"]}, {"default": "US"}, {"const": "US"}, {"examples": ["US"]}])
def test_state_input_schema_with_a_plain_code_property_exports_unchanged(literal):
    schema = json.dumps({"type": "object", "properties": {"code": {"type": "string", **literal}}})
    assert _definition(_state_with_schema("input_schema", schema))["states"][0]["input_schema"] == schema


@pytest.mark.parametrize("literal", ["ghp_" + "a1B2c3D4" * 5, {"password": "LEAK-3"}])
def test_state_input_schema_with_a_credential_under_a_code_property_aborts_the_export(literal):
    schema = json.dumps({"type": "object", "properties": {"code": {"default": literal}}})
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="credential in input_schema of state 's1'"):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "examples": [{"code": "US"}]},
        {"type": "object", "default": {"code": "US", "value": "x"}},
        {"type": "object", "enum": [{"code": 404}]},
        {"type": "object", "properties": {"address": {"type": "object", "default": {"code": "US"}}}},
        {"type": "object", "properties": {"rows": {"type": "array", "examples": [[{"code": "US"}]]}}},
        {"type": "object", "properties": {"code": {"type": "object", "default": {"code": "US"}}}},
    ],
)
def test_state_input_schema_with_a_plain_code_key_in_an_object_value_exports_unchanged(schema):
    text = json.dumps(schema)
    assert _definition(_state_with_schema("input_schema", text))["states"][0]["input_schema"] == text


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "examples": [{"code": "ghp_" + "a1B2c3D4" * 5}]},
        {"type": "object", "examples": [{"code": "US", "password": "LEAK-3"}]},
        {"type": "object", "default": {"code": {"password": "LEAK-3"}}},
        {"type": "object", "default": {"credentials": {"code": "LEAK-3"}}},
        {"type": "object", "properties": {"token": {"type": "object", "default": {"code": "LEAK-3"}}}},
    ],
)
def test_state_input_schema_with_a_credential_near_a_code_key_aborts_the_export(schema):
    stored = _state_with_schema("input_schema", json.dumps(schema))
    with pytest.raises(ExportError, match="credential in input_schema of state 's1'"):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


def test_state_input_schema_nested_too_deeply_aborts_the_export_with_an_export_error():
    schema = '{"properties":{"a":' * 5000 + "{}" + "}}" * 5000
    stored = _state_with_schema("input_schema", schema)
    with pytest.raises(ExportError, match="input_schema of state 's1' nested too deeply"):
        to_canonical_bytes(_export(_workflow(yaml.safe_dump(stored))))


@pytest.mark.parametrize(
    "schema_fragment",
    [
        {"dependentRequired": {"password": ["confirm_password"]}},
        {"properties": {"password": {"type": "string", "dependencies": {"password": ["confirm_password"]}}}},
        {"properties": {"password": {"type": "string"}}, "dependentRequired": {"password": ["confirm_password"]}},
    ],
)
def test_state_input_schema_with_a_credential_named_dependency_list_exports_unchanged(schema_fragment):
    schema = json.dumps({"type": "object", **schema_fragment})
    assert _definition(_state_with_schema("input_schema", schema))["states"][0]["input_schema"] == schema
