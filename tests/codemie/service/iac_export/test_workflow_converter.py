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

import pytest
import yaml

from codemie.core.workflow_models import WorkflowNextState
from codemie.service.iac_export.document import ExportError
from codemie.service.iac_export.workflow_converter import (
    ENVELOPE_FIELDS,
    ENGINE_SWITCHES,
    UNRESOLVED_ID_FIELDS,
    exported_fields,
    load,
    render,
    to_definition,
    unknown_fields,
)

STORED = yaml.safe_dump(
    {
        "enable_summarization_node": False,
        "assistants": [
            {"id": "a1", "assistant_id": "asst-1", "model": "gpt-4"},
            {"id": "a2", "model": "gpt-4", "system_prompt": "inline"},
        ],
        "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}}],
    },
    sort_keys=False,
)
HEADER = {"name": "Flow", "mode": "Sequential", "shared": True}


def _definition(stored: str = STORED, integrations=None, skills=None, datasources=None):
    return to_definition(load(stored), {"asst-1": "Helper"}, integrations or {}, HEADER, skills, datasources)


def test_assistants_become_a_mapping_keyed_by_id_with_the_catalog_assistant_named():
    definition = _definition()
    assert list(definition["assistants"]) == ["a1", "a2"]
    assert definition["assistants"]["a1"] == {"id": "a1", "assistant_id": "Helper", "model": "gpt-4"}
    assert definition["states"][0]["assistant_id"] == "a1"  # state refs are workflow-local ids
    assert definition["name"] == "Flow"


def test_keys_the_envelope_does_not_model_are_dropped():
    assert _definition()["enable_summarization_node"] is False  # an engine switch the envelope models is carried
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p", "skill_ids": ["s"], "datasource_ids": ["d"]}],
            "tools": [{"id": "t", "tool": "x", "tool_access": [{"name": "n", "integration_alias": "A", "extra": 1}]}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", "unmodeled": True}}],
        }
    )
    definition = _definition(stored, skills={"s": "Skill S"}, datasources={"d": "Docs D"})
    # skills and datasources are exported as names (EPMCDME-16198 makes the engine resolve them on apply)
    assert definition["assistants"]["a1"] == {
        "id": "a1",
        "system_prompt": "p",
        "skill_ids": ["Skill S"],
        "datasource_ids": ["Docs D"],
    }
    assert definition["tools"] == [{"id": "t", "tool": "x", "tool_access": [{"name": "n", "integration_alias": "A"}]}]
    assert definition["states"][0]["next"] == {"state_id": "end"}


@pytest.mark.parametrize(
    ("stored_next", "expected"),
    [
        ({"keep_history": False}, {"include_in_llm_history": False}),
        ({"keep_history": True}, {"include_in_llm_history": True}),
        ({"keep_history": False, "include_in_llm_history": True}, {"include_in_llm_history": True}),
        ({"keep_history": True, "include_in_llm_history": False}, {"include_in_llm_history": False}),
        ({"keep_history": False, "include_in_llm_history": None}, {"include_in_llm_history": False}),
        ({"keep_history": None}, {}),
        ({}, {}),
    ],
)
def test_deprecated_keep_history_stands_in_for_include_in_llm_history(stored_next, expected):
    """The stored yaml skips `WorkflowNextState`, so its `keep_history` backward-compatibility rule is applied here:
    the old key fills the new one only when the new one is not set; the old key itself is never exported."""
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p"}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", **stored_next}}],
        }
    )
    exported_next = _definition(stored)["states"][0]["next"]
    assert exported_next == {"state_id": "end", **expected}
    assert "keep_history" not in exported_next
    assert unknown_fields(_definition(stored)) == []


@pytest.mark.parametrize(
    "stored_next", [{"keep_history": False}, {"keep_history": False, "include_in_llm_history": True}]
)
def test_exported_next_state_keeps_the_history_setting_the_engine_reads(stored_next):
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p"}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", **stored_next}}],
        }
    )
    exported_next = _definition(stored)["states"][0]["next"]
    assert (
        WorkflowNextState(**exported_next).include_in_llm_history
        == WorkflowNextState(state_id="end", **stored_next).include_in_llm_history
    )


def test_nested_models_are_projected():
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p"}],
            "states": [
                {
                    "id": "s1",
                    "assistant_id": "a1",
                    "retry_policy": {"initial_interval": 1, "backoff_factor": 2, "max_interval": 3, "max_attempts": 4},
                    "next": {
                        "switch": {"cases": [{"condition": "x", "state_id": "e", "other": 1}], "default": "end"},
                    },
                }
            ],
        }
    )
    state = _definition(stored)["states"][0]
    assert state["next"]["switch"] == {"cases": [{"condition": "x", "state_id": "e"}], "default": "end"}
    assert state["retry_policy"]["max_attempts"] == 4


def test_mcp_server_alias_comes_from_the_snapshot_when_not_set():
    stored = yaml.safe_dump(
        {
            "assistants": [
                {
                    "id": "a1",
                    "system_prompt": "p",
                    "mcp_servers": [
                        {"name": "m", "command": "npx", "mcp_config_id": "cat-1", "settings": {"id": "i1"}},
                    ],
                }
            ]
        }
    )
    server = _definition(stored, {"i1": "Env"})["assistants"]["a1"]["mcp_servers"][0]
    assert server == {"name": "m", "command": "npx", "integration_alias": "Env"}


def test_catalog_only_enabled_mcp_server_cannot_be_exported():
    stored = yaml.safe_dump(
        {"assistants": [{"id": "a1", "system_prompt": "p", "mcp_servers": [{"name": "m", "mcp_config_id": "cat-1"}]}]}
    )
    with pytest.raises(ExportError, match="catalog link"):
        _definition(stored)


def test_sub_workflow_state_cannot_be_exported():
    stored = yaml.safe_dump({"states": [{"id": "s1", "workflow_id": "w1", "next": {"state_id": "end"}}]})
    with pytest.raises(ExportError, match="s1"):
        _definition(stored)


def test_assistant_without_identity_or_id_is_an_export_error():
    with pytest.raises(ExportError, match="a1"):
        _definition(yaml.safe_dump({"assistants": [{"id": "a1", "model": "m"}]}))
    with pytest.raises(ExportError, match="missing or duplicated"):
        _definition(yaml.safe_dump({"assistants": [{"system_prompt": "p"}]}))


def test_render_inverts_to_stored_text_for_the_modelled_subset():
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "assistant_id": "asst-1", "model": "gpt-4"}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end"}}],
        },
        sort_keys=False,
    )
    assert render(_definition(stored), {"Helper": "asst-1"}) == stored


def test_empty_yaml_gives_an_empty_definition():
    assert _definition("") == {**HEADER, "assistants": {}, "tools": [], "custom_nodes": [], "states": []}


def test_field_tables_exclude_exactly_the_unresolved_id_fields():
    for model, skipped in UNRESOLVED_ID_FIELDS.items():
        assert skipped <= set(ENVELOPE_FIELDS[model])


def test_top_level_engine_settings_are_exported():
    stored = yaml.safe_dump(
        {
            "max_concurrency": 3,
            "recursion_limit": 50,
            "verbose": True,
            "type": "supervisor",
            "max_nesting_level": 2,
            "retry_policy": {"initial_interval": 1, "backoff_factor": 2, "max_interval": 3, "max_attempts": 4},
            "pool_config": {"enabled": True, "min_size": 2, "max_size": 10, "refill_interval_seconds": 15},
        },
        sort_keys=False,
    )
    definition = _definition(stored)
    assert definition["max_concurrency"] == 3
    assert definition["recursion_limit"] == 50
    assert definition["verbose"] is True
    assert definition["type"] == "supervisor"
    assert definition["max_nesting_level"] == 2
    assert definition["retry_policy"] == {
        "initial_interval": 1,
        "backoff_factor": 2,
        "max_interval": 3,
        "max_attempts": 4,
    }
    assert definition["pool_config"] == {
        "enabled": True,
        "min_size": 2,
        "max_size": 10,
        "refill_interval_seconds": 15,
    }


def test_editor_layout_data_stays_excluded():
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p"}],
            "meta_states": {"a1": {"x": 1, "y": 2}},
            "orphaned_states": ["s9"],
            "meta_iterator_id": "iter-1",
        }
    )
    definition = _definition(stored)
    assert "meta_states" not in definition
    assert "orphaned_states" not in definition
    assert "meta_iterator_id" not in definition


def test_next_state_override_task_is_exported():
    stored = yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "p"}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", "override_task": True}}],
        }
    )
    definition = _definition(stored)
    assert definition["states"][0]["next"]["override_task"] is True


def test_render_inverts_the_new_engine_settings_and_override_task():
    stored = yaml.safe_dump(
        {
            "max_concurrency": 3,
            "recursion_limit": 50,
            "verbose": True,
            "type": "supervisor",
            "max_nesting_level": 2,
            "retry_policy": {"initial_interval": 1, "backoff_factor": 2, "max_interval": 3, "max_attempts": 4},
            "pool_config": {"enabled": True, "min_size": 2, "max_size": 10, "refill_interval_seconds": 15},
            "assistants": [{"id": "a1", "assistant_id": "asst-1", "model": "gpt-4"}],
            "states": [{"id": "s1", "assistant_id": "a1", "next": {"state_id": "end", "override_task": True}}],
        },
        sort_keys=False,
    )
    assert render(_definition(stored), {"Helper": "asst-1"}) == stored


def _full(model: str, **override):
    """An entry that sets every field the envelope table lists for `model` (the unresolved id fields included)."""
    return {**{f: f"v-{f}" for f in ENVELOPE_FIELDS[model]}, **override}


def _every_field_stored() -> dict:
    server = _full("mcp_server", config=_full("mcp_config"))
    nxt = _full(
        "next",
        condition=_full("condition"),
        switch=_full("switch", cases=[_full("switch_case")]),
    )
    no_target = {"assistant_id": None, "custom_node_id": None, "tool_id": None, "workflow_id": None}
    states = [
        _full("state", **{**no_target, target: "x"}, next=nxt, retry_policy=_full("retry_policy"))
        for target in ("assistant_id", "custom_node_id", "tool_id")
    ]
    return {
        **{k: 1 for k in ENGINE_SWITCHES},
        "retry_policy": _full("retry_policy"),
        "pool_config": _full("pool_config"),
        "assistants": [
            _full(
                "assistant",
                assistant_id="asst-1",
                skill_ids=["s1"],
                datasource_ids=["d1"],
                tools=[_full("assistant_tool")],
                mcp_servers=[server],
            )
        ],
        "tools": [_full("tool", tool_access=[_full("assistant_tool")], mcp_server=server)],
        "custom_nodes": [_full("custom_node")],
        "states": states,
    }


def _keys(entries) -> set[str]:
    return {k for e in entries for k in e}


def test_exported_definition_keys_match_the_envelope_field_tables():
    definition = to_definition(
        _every_field_stored(), {"asst-1": "Helper"}, {}, HEADER, {"s1": "Skill"}, {"d1": "Source"}
    )
    assistant, tool, state = definition["assistants"]["v-id"], definition["tools"][0], definition["states"]
    nxt = state[0]["next"]
    sections = ("assistants", "tools", "custom_nodes", "states")
    assert set(definition) == {*HEADER, *ENGINE_SWITCHES, "retry_policy", "pool_config", *sections}
    assert set(definition["retry_policy"]) == set(ENVELOPE_FIELDS["retry_policy"])
    assert set(definition["pool_config"]) == set(ENVELOPE_FIELDS["pool_config"])
    assert set(assistant) == set(exported_fields("assistant"))
    assert _keys(assistant["tools"]) == set(ENVELOPE_FIELDS["assistant_tool"])
    assert _keys(assistant["mcp_servers"]) == set(exported_fields("mcp_server"))
    assert _keys(s["config"] for s in assistant["mcp_servers"]) == set(exported_fields("mcp_config"))
    assert set(tool) == set(exported_fields("tool"))
    assert _keys(tool["tool_access"]) == set(ENVELOPE_FIELDS["assistant_tool"])
    assert set(tool["mcp_server"]) == set(exported_fields("mcp_server"))
    assert set(definition["custom_nodes"][0]) == set(exported_fields("custom_node"))
    assert _keys(state) == set(exported_fields("state"))
    assert set(nxt) == set(exported_fields("next"))
    assert set(nxt["condition"]) == set(ENVELOPE_FIELDS["condition"])
    assert set(nxt["switch"]) == set(ENVELOPE_FIELDS["switch"])
    assert _keys(nxt["switch"]["cases"]) == set(ENVELOPE_FIELDS["switch_case"])
    assert _keys(s["retry_policy"] for s in state) == set(ENVELOPE_FIELDS["retry_policy"])


def _exported_every_field() -> dict:
    return to_definition(_every_field_stored(), {"asst-1": "Helper"}, {}, HEADER, {"s1": "Skill"}, {"d1": "Source"})


def test_a_fully_populated_export_has_no_unknown_fields():
    assert unknown_fields(_exported_every_field()) == []


@pytest.mark.parametrize(
    "path,place",
    [
        ("unexpected", lambda d: d),
        ("retry_policy.unexpected", lambda d: d["retry_policy"]),
        ("pool_config.unexpected", lambda d: d["pool_config"]),
        ("assistants.v-id.unexpected", lambda d: d["assistants"]["v-id"]),
        ("assistants.v-id.tools[0].unexpected", lambda d: d["assistants"]["v-id"]["tools"][0]),
        (
            "assistants.v-id.mcp_servers[0].config.unexpected",
            lambda d: d["assistants"]["v-id"]["mcp_servers"][0]["config"],
        ),
        ("tools[0].mcp_server.unexpected", lambda d: d["tools"][0]["mcp_server"]),
        ("custom_nodes[0].unexpected", lambda d: d["custom_nodes"][0]),
        ("states[0].unexpected", lambda d: d["states"][0]),
        ("states[0].retry_policy.unexpected", lambda d: d["states"][0]["retry_policy"]),
        ("states[0].next.unexpected", lambda d: d["states"][0]["next"]),
        ("states[0].next.condition.unexpected", lambda d: d["states"][0]["next"]["condition"]),
        ("states[0].next.switch.unexpected", lambda d: d["states"][0]["next"]["switch"]),
        ("states[0].next.switch.cases[0].unexpected", lambda d: d["states"][0]["next"]["switch"]["cases"][0]),
    ],
)
def test_an_unknown_field_is_reported_at_any_level(path, place):
    definition = _exported_every_field()
    place(definition)["unexpected"] = "x"
    assert unknown_fields(definition) == [path]


@pytest.mark.parametrize(
    ("definition", "reported"),
    [
        ({"retry_policy": [{"max_atempts": 4}]}, ["retry_policy (expected an object)"]),
        ({"pool_config": "on"}, ["pool_config (expected an object)"]),
        ({"assistants": [{"id": "a"}]}, ["assistants (expected a mapping)"]),
        ({"states": {"s1": {"id": "s1"}}}, ["states (expected a list)"]),
        ({"states": [1]}, ["states[0] (expected an object)"]),
        ({"states": [{"id": "s1", "next": ["s2"]}]}, ["states[0].next (expected an object)"]),
        (
            {"states": [{"id": "s1", "next": {"switch": {"cases": {"a": 1}}}}]},
            ["states[0].next.switch.cases (expected a list)"],
        ),
        ({"assistants": {"a": {"mcp_servers": {"x": 1}}}}, ["assistants.a.mcp_servers (expected a list)"]),
    ],
)
def test_a_child_that_is_not_the_declared_shape_is_reported(definition, reported):
    assert unknown_fields(definition) == reported


def test_unset_children_are_not_reported():
    assert unknown_fields({"retry_policy": None, "states": [{"id": "s1", "next": None, "retry_policy": None}]}) == []


def test_free_form_payloads_are_not_checked():
    definition = _exported_every_field()
    definition["states"][0]["tool_args"] = {"anything": {"goes": 1}}
    definition["states"][0]["output_schema"] = {"not": "a model"}
    definition["custom_nodes"][0]["config"] = {"free": "form"}
    assert unknown_fields(definition) == []
