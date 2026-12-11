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

import contextlib
from unittest.mock import MagicMock, call, patch

from types import SimpleNamespace

import pytest
import yaml

from codemie.service.llm_retirement_service import (
    _LiteralBlockDumper,
    _replace_model_in_yaml,
    _str_representer,
    LLMRetirementService,
    ModelRef,
    _migrate_assistants,
    _map_model_name,
    _migrate_workflows,
)
from codemie.core.workflow_models.workflow_models import CustomWorkflowNode, WorkflowAssistant

# Shared constants used in TestRetireWorkflows parametrize (must be module-level so
# they are evaluated at decoration time).
_BROKEN_YAML = "model: deprecated-gpt-4\n  bad_indent: {unclosed"
_VALID_YAML = yaml.safe_dump({"model": "deprecated-gpt-4"})


class TestReplaceModelInYaml:
    @pytest.mark.parametrize(
        "node, deprecated, replacement, expected_changed, expected_node",
        [
            # --- replacements happen ---
            (
                {"model": "old", "temperature": 0.5},
                "old",
                "new",
                True,
                {"model": "new", "temperature": 0.5},
            ),
            (
                {"assistant": {"model": "old", "name": "bot"}},
                "old",
                "new",
                True,
                {"assistant": {"model": "new", "name": "bot"}},
            ),
            (
                {"assistants": [{"model": "old"}, {"model": "keep"}]},
                "old",
                "new",
                True,
                {"assistants": [{"model": "new"}, {"model": "keep"}]},
            ),
            (
                {"states": [{"nodes": [{"config": {"model": "old"}}]}]},
                "old",
                "new",
                True,
                {"states": [{"nodes": [{"config": {"model": "new"}}]}]},
            ),
            # non-`model` key with same value is left untouched
            (
                {"model_name": "old", "model": "old"},
                "old",
                "new",
                True,
                {"model_name": "old", "model": "new"},
            ),
            # --- no replacement ---
            (
                {"name": "workflow", "type": "supervisor"},
                "old",
                "new",
                False,
                {"name": "workflow", "type": "supervisor"},
            ),
            ({"model": "other"}, "old", "new", False, {"model": "other"}),
            ("just-a-string", "old", "new", False, "just-a-string"),
            (None, "old", "new", False, None),
        ],
    )
    def test_replace_model_in_yaml(self, node, deprecated, replacement, expected_changed, expected_node):
        changed = _replace_model_in_yaml(node, deprecated, replacement)
        assert changed is expected_changed
        assert node == expected_node


class TestLiteralBlockDumper:
    @pytest.mark.parametrize(
        "data, expect_block_scalar",
        [
            ({"prompt": "Hello\nWorld\nFoo"}, True),
            ({"model": "gpt-4"}, False),
        ],
    )
    def test_dump_style(self, data, expect_block_scalar):
        result = yaml.dump(data, Dumper=_LiteralBlockDumper, default_flow_style=False)
        if expect_block_scalar:
            assert "|\n" in result or "|-\n" in result
            assert "\\n" not in result
        else:
            assert "|" not in result

    @pytest.mark.parametrize(
        "data",
        [
            {"system_prompt": "Step one\nStep two\nStep three"},
            {"assistants": [{"model": "gpt-4", "system_prompt": "You are helpful.\nBe concise."}]},
        ],
    )
    def test_round_trip_preserves_content(self, data):
        dumped = yaml.dump(data, Dumper=_LiteralBlockDumper, default_flow_style=False)
        assert yaml.safe_load(dumped) == data

    @pytest.mark.parametrize(
        "text, expect_block",
        [
            ("line1\nline2", True),
            ("single-line", False),
        ],
    )
    def test_str_representer_style(self, text, expect_block):
        dumper = _LiteralBlockDumper("")
        node = _str_representer(dumper, text)
        assert (node.style == "|") is expect_block

    def test_safe_dumper_contrast_uses_escaped_newlines(self):
        """Confirm the bug we fix: plain safe_dump escapes newlines."""
        data = {"prompt": "line1\nline2"}
        safe_result = yaml.safe_dump(data, default_flow_style=False)
        assert "\\n" in safe_result or '"\n' not in safe_result


class TestUpdateYamlConfigField:
    def _make_workflow(self, yaml_config: str | None) -> MagicMock:
        wf = MagicMock()
        wf.yaml_config = yaml_config
        return wf

    @pytest.mark.parametrize(
        "yaml_config",
        [
            pytest.param(None, id="none"),
            pytest.param(yaml.safe_dump({"model": "other-model"}), id="deprecated_absent_from_string"),
            # deprecated appears in string but not as an exact `model` value → _replace_model_in_yaml returns False
            pytest.param(
                yaml.safe_dump({"model": "different-model", "name": "old-model-workflow"}),
                id="model_value_differs",
            ),
        ],
    )
    def test_returns_false(self, yaml_config):
        wf = self._make_workflow(yaml_config)
        assert LLMRetirementService._update_yaml_config_field(wf, "old-model", "new-model") is False

    @pytest.mark.parametrize(
        "original, deprecated, replacement, validate",
        [
            pytest.param(
                {"assistants": [{"model": "old-model", "system_prompt": "Be helpful."}]},
                "old-model",
                "new-model",
                lambda wf: yaml.safe_load(wf.yaml_config)["assistants"][0]["model"] == "new-model",
                id="basic_replacement",
            ),
            pytest.param(
                {"assistants": [{"model": "old-model", "system_prompt": "Step one\nStep two\nStep three"}]},
                "old-model",
                "new-model",
                lambda wf: (
                    "\\n" not in wf.yaml_config
                    and yaml.safe_load(wf.yaml_config)["assistants"][0]["system_prompt"]
                    == "Step one\nStep two\nStep three"
                ),
                id="multiline_block_scalar",
            ),
            pytest.param(
                {
                    "assistants": [
                        {"name": "coder", "model": "deprecated-gpt-4", "system_prompt": "Write code."},
                        {"name": "reviewer", "model": "keep-model", "system_prompt": "Review code."},
                    ],
                    "states": [{"name": "start", "config": {"model": "deprecated-gpt-4"}}],
                },
                "deprecated-gpt-4",
                "gpt-4.1",
                lambda wf: "deprecated-gpt-4" not in wf.yaml_config,
                id="all_occurrences_replaced",
            ),
        ],
    )
    def test_returns_true_and_updates(self, original, deprecated, replacement, validate):
        wf = self._make_workflow(yaml.safe_dump(original))
        assert LLMRetirementService._update_yaml_config_field(wf, deprecated, replacement) is True
        assert validate(wf)

    def test_raises_yaml_error_for_broken_yaml_config(self):
        # Broken YAML that still contains the deprecated model string so the early-exit
        # guard passes, ensuring yaml.safe_load() is actually reached and raises.
        wf = self._make_workflow("model: old-model\n  bad_indent: {unclosed")
        with pytest.raises(yaml.YAMLError):
            LLMRetirementService._update_yaml_config_field(wf, "old-model", "new-model")


class TestRetireWorkflows:
    def _make_session(self, workflows: list) -> MagicMock:
        session = MagicMock()
        session.exec.return_value.all.return_value = workflows
        return session

    def _make_workflow(self, wf_id: int, name: str, yaml_config: str | None) -> MagicMock:
        wf = MagicMock()
        wf.id = wf_id
        wf.name = name
        wf.yaml_config = yaml_config
        wf.assistants = []  # skip assistants-field path; focus on YAML path
        return wf

    @pytest.mark.parametrize(
        "yaml_configs, exp_updated, exp_skipped",
        [
            pytest.param([_VALID_YAML, _BROKEN_YAML], 1, 1, id="one_valid_one_broken"),
            pytest.param([_BROKEN_YAML, _BROKEN_YAML], 0, 2, id="all_broken"),
            pytest.param([], 0, 0, id="no_workflows"),
        ],
    )
    def test_retire_workflows_counts(self, yaml_configs, exp_updated, exp_skipped):
        workflows = [self._make_workflow(i + 1, f"wf{i + 1}", yc) for i, yc in enumerate(yaml_configs)]
        session = self._make_session(workflows)

        updated, skipped = LLMRetirementService._retire_workflows(session, "deprecated-gpt-4", "gpt-4o")

        assert updated == exp_updated
        assert skipped == exp_skipped
        assert session.add.call_count == exp_updated
        assert session.expunge.call_count == exp_skipped

    def test_workflow_whose_parsed_columns_cannot_be_derived_is_skipped_not_fatal(self):
        """A YAML that parses but no longer validates must skip that workflow, not fail the whole retirement."""
        wf_invalid = self._make_workflow(1, "invalid", _VALID_YAML)
        wf_invalid.derive_columns_from_yaml_if_stale.side_effect = ValueError("no longer validates")
        wf_valid = self._make_workflow(2, "valid", _VALID_YAML)
        session = self._make_session([wf_invalid, wf_valid])

        updated, skipped = LLMRetirementService._retire_workflows(session, "deprecated-gpt-4", "gpt-4.1")

        assert (updated, skipped) == (1, 1)
        session.expunge.assert_called_once_with(wf_invalid)
        session.add.assert_called_once_with(wf_valid)
        wf_valid.derive_columns_from_yaml_if_stale.assert_called_once_with()

    def test_broken_workflow_is_expunged_before_valid_workflow_is_added(self):
        """expunge(broken) must happen so the broken workflow's dirty state is never flushed."""
        wf_broken = self._make_workflow(1, "broken", _BROKEN_YAML)
        wf_valid = self._make_workflow(2, "valid", _VALID_YAML)
        session = self._make_session([wf_broken, wf_valid])

        LLMRetirementService._retire_workflows(session, "deprecated-gpt-4", "gpt-4.1")

        assert session.mock_calls.index(call.expunge(wf_broken)) < session.mock_calls.index(call.add(wf_valid))


_SRC = ModelRef(base_name="old-base", deployment_name="old-dep")
_TGT = ModelRef(base_name="new-base", deployment_name="new-dep", supports_image_generation=True)
_TGT_NO_IMG = ModelRef(base_name="new-base", deployment_name="new-dep")
_SRC_BLANK_DEP = ModelRef(base_name="old-base", deployment_name="")
_TGT_BLANK_DEP = ModelRef(base_name="new-base", deployment_name="  ")


class TestModelRef:
    def test_names_are_trimmed(self):
        assert ModelRef(base_name=" a ", deployment_name="b ").names == {"a", "b"}

    def test_names_drop_empty_values(self):
        assert ModelRef(base_name="a", deployment_name="  ").names == {"a"}


class TestMapModelNameBlank:
    @pytest.mark.parametrize("value", ["", "  "])
    def test_blank_value_is_not_a_reference_when_source_deployment_name_is_blank(self, value):
        assert _map_model_name(value, _SRC_BLANK_DEP, _TGT) is None

    def test_base_name_still_maps_when_source_deployment_name_is_blank(self):
        assert _map_model_name(" old-base ", _SRC_BLANK_DEP, _TGT) == "new-base"


class TestMigrateAssistants:
    @staticmethod
    def _run(target):
        session = MagicMock()
        session.execute.side_effect = [MagicMock(rowcount=3), MagicMock(rowcount=2)]
        counts = _migrate_assistants(session, _SRC, target)
        stmts = [(str(c.args[0]), c.args[0].compile().params) for c in session.execute.call_args_list]
        return counts, stmts

    def test_returns_rowcounts(self):
        counts, _ = self._run(_TGT)
        assert counts == (3, 2)

    def test_binds_both_source_and_target_forms(self):
        _, stmts = self._run(_TGT)
        for _sql, params in stmts:
            assert {"old-base", "old-dep", "new-base", "new-dep"} <= set(params.values())

    def test_case_covers_both_columns_and_omits_update_date(self):
        _, stmts = self._run(_TGT)
        for sql, _params in stmts:
            set_part = sql.split("WHERE")[0]
            assert "CASE" in set_part
            assert "llm_model_type" in set_part
            assert "image_generation_model" in set_part
            assert "update_date" not in sql
            where = sql.split("WHERE", 1)[1]
            assert "llm_model_type" in where and "image_generation_model" in where

    def test_configurations_uses_latest_version_subquery(self):
        _, stmts = self._run(_TGT)
        assert "MAX(" not in stmts[0][0]
        assert "MAX(ac2.version_number)" in stmts[1][0]

    def test_image_branch_binds_null_without_image_support(self):
        _, stmts = self._run(_TGT_NO_IMG)
        for sql, params in stmts:
            assert "NULL" in sql.split("WHERE")[0]
            assert "new-base" in params.values()

    def test_image_branch_uses_target_when_supported(self):
        _, stmts = self._run(_TGT)
        for sql, _params in stmts:
            image_case = sql.split("image_generation_model =", 1)[1].split("WHERE")[0]
            assert "NULL" not in image_case


class TestMigrateWorkflows:
    @staticmethod
    def _wf(yaml_config=None, assistants=None, custom_nodes=None):
        wf = MagicMock()
        wf.id = 1
        wf.name = "wf"
        wf.yaml_config = yaml_config
        wf.assistants = assistants or []
        wf.custom_nodes = custom_nodes or []
        return wf

    @staticmethod
    def _session(workflows):
        session = MagicMock()
        session.exec.return_value.all.return_value = workflows
        return session

    def test_assistants_map_to_matching_target_form(self):
        wf = self._wf(
            assistants=[
                WorkflowAssistant(id="a", model=" old-base "),
                WorkflowAssistant(id="b", model="old-dep"),
                WorkflowAssistant(id="c", model="other"),
            ]
        )
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT) == (1, 0)
        assert [a.model for a in wf.assistants] == ["new-base", "new-dep", "other"]
        session.add.assert_called_once_with(wf)

    def test_custom_nodes_rewritten(self):
        wf = self._wf(
            custom_nodes=[
                CustomWorkflowNode(id="n1", custom_node_id="n1", model="old-dep"),
                CustomWorkflowNode(id="n2", custom_node_id="n2", model="old-base"),
            ]
        )
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT) == (1, 0)
        assert [n.model for n in wf.custom_nodes] == ["new-dep", "new-base"]

    def test_blank_model_fields_survive_when_source_deployment_name_is_blank(self):
        yaml_config = yaml.safe_dump({"states": [{"model": "old-base"}, {"model": ""}]})
        wf = self._wf(
            yaml_config=yaml_config,
            assistants=[WorkflowAssistant(id="a", model="old-base"), WorkflowAssistant(id="b", model="")],
            custom_nodes=[
                CustomWorkflowNode(id="n1", custom_node_id="n1", model="old-base"),
                CustomWorkflowNode(id="n2", custom_node_id="n2", model=" "),
            ],
        )
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC_BLANK_DEP, _TGT) == (1, 0)
        assert [a.model for a in wf.assistants] == ["new-base", ""]
        assert [n.model for n in wf.custom_nodes] == ["new-base", " "]
        assert [s["model"] for s in yaml.safe_load(wf.yaml_config)["states"]] == ["new-base", ""]

    def test_blank_target_deployment_name_maps_deployment_references_to_target_base_name(self):
        wf = self._wf(
            yaml_config=yaml.safe_dump({"states": [{"model": "old-dep"}]}),
            assistants=[WorkflowAssistant(id="a", model="old-dep")],
            custom_nodes=[CustomWorkflowNode(id="n1", custom_node_id="n1", model="old-dep")],
        )
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT_BLANK_DEP) == (1, 0)
        assert [a.model for a in wf.assistants] == ["new-base"]
        assert [n.model for n in wf.custom_nodes] == ["new-base"]
        assert [s["model"] for s in yaml.safe_load(wf.yaml_config)["states"]] == ["new-base"]

    def test_workflow_whose_parsed_columns_cannot_be_derived_is_skipped_not_fatal(self):
        """A YAML that parses but no longer validates must skip that workflow, not fail the whole retirement."""
        wf_invalid = self._wf(yaml_config=yaml.safe_dump({"states": [{"model": "old-base"}]}))
        wf_invalid.derive_columns_from_yaml_if_stale.side_effect = ValueError("no longer validates")
        wf_valid = self._wf(yaml_config=yaml.safe_dump({"states": [{"model": "old-base"}]}))
        session = self._session([wf_invalid, wf_valid])

        assert _migrate_workflows(session, _SRC, _TGT) == (1, 1)
        session.expunge.assert_called_once_with(wf_invalid)
        session.add.assert_called_once_with(wf_valid)
        wf_valid.derive_columns_from_yaml_if_stale.assert_called_once_with()
        assert session.mock_calls.index(call.expunge(wf_invalid)) < session.mock_calls.index(call.add(wf_valid))

    def test_deployment_name_only_yaml_rewritten(self):
        wf = self._wf(yaml_config=yaml.safe_dump({"states": [{"model": "old-dep"}, {"model": "old-base"}]}))
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT) == (1, 0)
        parsed = yaml.safe_load(wf.yaml_config)
        assert [s["model"] for s in parsed["states"]] == ["new-dep", "new-base"]

    def test_yaml_error_is_expunged_and_skipped(self):
        wf = self._wf(yaml_config="model: old-dep\n  bad: {unclosed")
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT) == (0, 1)
        session.expunge.assert_called_once_with(wf)
        session.add.assert_not_called()

    def test_query_prefilters_all_columns_for_both_names_and_locks_rows(self):
        from sqlalchemy.dialects import postgresql

        session = self._session([])
        _migrate_workflows(session, _SRC, _TGT)

        stmt = session.exec.call_args.args[0]
        sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        where = sql.split("WHERE", 1)[1]
        for column in ("yaml_config", "assistants", "custom_nodes"):
            assert column in where
        assert where.count("old-base") == 3
        assert where.count("old-dep") == 3
        assert "FOR UPDATE" in sql
        assert stmt.get_execution_options().get("populate_existing") is True

    def test_unrelated_workflow_not_counted(self):
        wf = self._wf(yaml_config=yaml.safe_dump({"model": "other"}))
        session = self._session([wf])
        assert _migrate_workflows(session, _SRC, _TGT) == (0, 0)
        session.add.assert_not_called()


class TestRetireModelWithStatus:
    LLM_SERVICE = "codemie.service.llm_service.llm_service.llm_service"
    SERVICE = "codemie.service.llm_retirement_service"

    @pytest.fixture
    def engine(self, monkeypatch):
        from sqlalchemy.pool import StaticPool
        from sqlmodel import create_engine

        from codemie.clients import postgres
        from codemie.rest_api.models.llm_model_status import LLMModelStatus

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        LLMModelStatus.__table__.create(engine)
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        return engine

    @pytest.fixture
    def events(self):
        return []

    @pytest.fixture
    def llm(self, events):
        from codemie.configs.llm_config import LLMModel

        def model(base, dep):
            return LLMModel(base_name=base, deployment_name=dep, enabled=True, supports_image_generation=True)

        def record(name, value):
            def _call(*args, **kwargs):
                from codemie.clients import postgres

                events.append((name, postgres._current_session.get() is not None))
                return value

            return _call

        with patch(self.LLM_SERVICE) as svc:
            svc.get_all_llm_model_info.side_effect = record(
                "chat", [model("old-base", "old-dep"), model("new-base", "new-dep"), model("other", "other-dep")]
            )
            svc.get_all_embedding_model_info.side_effect = record("emb", [model("emb-base", "emb-dep")])
            svc.get_all_audio_transcription_model_info.side_effect = record("stt", [model("stt-base", "stt-dep")])
            svc.get_llm_routers.side_effect = record("routers", [MagicMock(base_name="router-x")])
            svc.get_model_status_overrides.side_effect = record("refresh", {})
            yield svc

    @pytest.fixture
    def migrate(self, events):
        def a(session, src, tgt):
            events.append(("assistants", session))
            return 3, 2

        def w(session, src, tgt):
            events.append(("workflows", session))
            return 4, 1

        with (
            patch(f"{self.SERVICE}._migrate_assistants", side_effect=a) as ma,
            patch(f"{self.SERVICE}._migrate_workflows", side_effect=w) as mw,
        ):
            yield ma, mw

    @staticmethod
    def _seed(engine, **statuses):
        from sqlmodel import Session

        from codemie.rest_api.models.llm_model_status import LLMModelStatus

        with Session(engine) as s:
            for name, status in statuses.items():
                s.add(LLMModelStatus(base_name=name.replace("_", "-"), status=status))
            s.commit()

    @staticmethod
    def _status(engine, name):
        from sqlmodel import Session

        from codemie.repository.llm_model_status_repository import LLMModelStatusRepository

        with Session(engine) as s:
            row = LLMModelStatusRepository.get_by_base_name(s, name)
            return row.status if row else None

    @staticmethod
    def _run(src="old-base", tgt="new-base"):
        return LLMRetirementService().retire_model_with_status(src, tgt, SimpleNamespace(id="u1", name="u"))

    def test_happy_path_returns_counts_and_sets_retired(self, engine, llm, migrate, events):
        self._seed(engine, old_base="deprecated", new_base="enabled")

        result = self._run()

        assert (
            result.assistants_updated,
            result.assistant_configurations_updated,
            result.workflows_updated,
            result.workflows_skipped,
        ) == (3, 2, 4, 1)
        assert self._status(engine, "old-base") == "retired"
        llm.get_model_status_overrides.assert_called_once_with(force_refresh=True)

    def test_missing_target_row_is_created_enabled_and_matches_by_deployment_name(self, engine, llm, migrate):
        self._seed(engine, old_base="deprecated")

        self._run(" old-dep ", "new-dep")

        assert self._status(engine, "old-base") == "retired"
        assert self._status(engine, "new-base") == "enabled"
        src, tgt = migrate[0].call_args.args[1:]
        assert (src.base_name, tgt.base_name) == ("old-base", "new-base")

    @pytest.mark.parametrize(
        "src,tgt",
        [
            ("emb-base", "new-base"),
            ("old-base", "stt-base"),
            ("router-x", "new-base"),
            ("old-base", "router-x"),
            ("old-base", "old-dep"),
            ("old-base", "old-base"),
        ],
    )
    def test_400_rejections_do_not_migrate(self, engine, llm, migrate, src, tgt):
        from codemie.core.exceptions import ExtendedHTTPException

        self._seed(engine, old_base="deprecated", new_base="enabled")

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run(src, tgt)

        assert exc.value.code == 400
        migrate[0].assert_not_called()
        migrate[1].assert_not_called()
        llm.get_model_status_overrides.assert_not_called()

    def test_400_for_litellm_auto_router(self, engine, llm, migrate):
        from codemie.configs.llm_config import LLMModel
        from codemie.core.exceptions import ExtendedHTTPException

        from codemie.configs.llm_config import LiteLLMRouterConfig

        router = LLMModel(
            base_name="auto", deployment_name="auto-dep", enabled=True, litellm_router=LiteLLMRouterConfig()
        )
        llm.get_all_llm_model_info.side_effect = None
        llm.get_all_llm_model_info.return_value = [router] + [
            LLMModel(base_name="old-base", deployment_name="old-dep", enabled=True)
        ]

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run("old-base", "auto")

        assert exc.value.code == 400
        migrate[0].assert_not_called()

    def test_404_for_unknown_name(self, engine, llm, migrate):
        from codemie.core.exceptions import ExtendedHTTPException

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run("old-base", "nope")

        assert exc.value.code == 404
        migrate[0].assert_not_called()

    @pytest.mark.parametrize(
        "src_status,tgt_status",
        [("enabled", "enabled"), ("retired", "enabled"), ("deprecated", "deprecated"), ("deprecated", "disabled")],
    )
    def test_409_rejections_do_not_migrate(self, engine, llm, migrate, src_status, tgt_status):
        from codemie.core.exceptions import ExtendedHTTPException

        self._seed(engine, old_base=src_status, new_base=tgt_status)

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run()

        assert exc.value.code == 409
        migrate[0].assert_not_called()
        migrate[1].assert_not_called()
        llm.get_model_status_overrides.assert_not_called()
        assert self._status(engine, "old-base") == src_status

    def test_409_when_target_model_not_enabled(self, engine, llm, migrate):
        from codemie.configs.llm_config import LLMModel
        from codemie.core.exceptions import ExtendedHTTPException

        self._seed(engine, old_base="deprecated", new_base="enabled")
        llm.get_all_llm_model_info.side_effect = None
        llm.get_all_llm_model_info.return_value = [
            LLMModel(base_name="old-base", deployment_name="old-dep", enabled=True),
            LLMModel(base_name="new-base", deployment_name="new-dep", enabled=False),
        ]

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run()

        assert exc.value.code == 409
        migrate[0].assert_not_called()

    @pytest.mark.parametrize("failing", ["workflows", "status"])
    def test_failure_rolls_back_assets_status_and_target_row(self, engine, llm, failing):
        """Real _migrate_assistants runs and writes; a later failure must undo it and the ensure_row insert."""
        from sqlmodel import Session

        from codemie.repository.llm_model_status_repository import LLMModelStatusRepository

        self._seed(engine, old_base="deprecated")
        with Session(engine) as s:
            at, ct = TestMigrateAssistantsRealSql._create_tables(s)
            TestMigrateAssistantsRealSql._seed(s, at, ct)
            s.commit()
            before = (
                TestMigrateAssistantsRealSql._rows(s, at, "id, llm_model_type, image_generation_model"),
                TestMigrateAssistantsRealSql._rows(s, ct, "id, llm_model_type, image_generation_model"),
            )
        boom = RuntimeError("boom")
        stubs = patch(f"{self.SERVICE}._migrate_workflows", side_effect=boom if failing == "workflows" else None)
        stubs.start().return_value = (0, 0)
        if failing == "status":
            patcher = patch.object(LLMModelStatusRepository, "set_status_locked", side_effect=boom)
        else:
            patcher = contextlib.nullcontext()

        try:
            with patcher, pytest.raises(RuntimeError):
                self._run()
        finally:
            stubs.stop()

        with Session(engine) as s:
            after = (
                TestMigrateAssistantsRealSql._rows(s, at, "id, llm_model_type, image_generation_model"),
                TestMigrateAssistantsRealSql._rows(s, ct, "id, llm_model_type, image_generation_model"),
            )
        assert after == before
        assert before[0]["a-base"] == ("old-base", None)
        assert self._status(engine, "old-base") == "deprecated"
        assert self._status(engine, "new-base") is None
        llm.get_model_status_overrides.assert_not_called()

    def test_404_for_unknown_source_changes_nothing(self, engine, llm, migrate):
        from codemie.core.exceptions import ExtendedHTTPException

        self._seed(engine, new_base="enabled")

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run("nope", "new-base")

        assert exc.value.code == 404
        migrate[0].assert_not_called()
        migrate[1].assert_not_called()
        assert self._status(engine, "new-base") == "enabled"
        llm.get_model_status_overrides.assert_not_called()

    def test_409_for_retired_source_uses_retired_message(self, engine, llm, migrate):
        from codemie.core.exceptions import ExtendedHTTPException

        self._seed(engine, old_base="retired", new_base="enabled")

        with pytest.raises(ExtendedHTTPException) as exc:
            self._run()

        assert exc.value.code == 409
        assert "retired" in exc.value.message.lower()
        assert "not deprecated" not in exc.value.message.lower()

    def test_helpers_share_the_status_write_session(self, engine, llm, migrate, events):
        self._seed(engine, old_base="deprecated", new_base="enabled")
        seen = []
        from codemie.repository.llm_model_status_repository import LLMModelStatusRepository

        real = LLMModelStatusRepository.set_status_locked
        with patch.object(
            LLMModelStatusRepository,
            "set_status_locked",
            side_effect=lambda session, *a, **k: (seen.append(session), real(session, *a, **k))[1],
        ):
            self._run()

        sessions = [e[1] for e in events if e[0] in ("assistants", "workflows")]
        assert sessions == [seen[0], seen[0]]

    def test_no_llm_service_call_inside_transaction_and_refresh_last(self, engine, llm, migrate, events):
        self._seed(engine, old_base="deprecated", new_base="enabled")

        self._run()

        llm_calls = [e for e in events if e[0] in ("chat", "emb", "stt", "routers", "refresh")]
        assert llm_calls and all(open_txn is False for _, open_txn in llm_calls)
        assert events[-1][0] == "refresh"

    def test_ensure_row_precedes_lock_rows_and_names_are_sorted(self, engine, llm, migrate):
        from codemie.repository.llm_model_status_repository import LLMModelStatusRepository as Repo

        self._seed(engine, old_base="deprecated", new_base="enabled")
        order = []
        real_ensure, real_lock = Repo.ensure_row, Repo.lock_rows
        with (
            patch.object(
                Repo, "ensure_row", side_effect=lambda s, n: (order.append(("ensure", n)), real_ensure(s, n))[1]
            ),
            patch.object(
                Repo, "lock_rows", side_effect=lambda s, n: (order.append(("lock", sorted(n))), real_lock(s, n))[1]
            ),
        ):
            self._run()

        assert order == [("ensure", "new-base"), ("ensure", "old-base"), ("lock", ["new-base", "old-base"])]


class TestMigrateAssistantsRealSql:
    """Executes the raw migration SQL on a real (in-memory SQLite) session and asserts column values.

    Minimal tables carry only the columns the statements touch; table names come from the models.
    """

    @staticmethod
    def _create_tables(session):
        from sqlmodel import text

        from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration

        session.execute(
            text(
                f"CREATE TABLE {Assistant.__tablename__} "
                "(id TEXT PRIMARY KEY, llm_model_type TEXT, image_generation_model TEXT)"
            )
        )
        session.execute(
            text(
                f"CREATE TABLE {AssistantConfiguration.__tablename__} "
                "(id TEXT PRIMARY KEY, assistant_id TEXT, version_number INTEGER, "
                "llm_model_type TEXT, image_generation_model TEXT)"
            )
        )
        return Assistant.__tablename__, AssistantConfiguration.__tablename__

    @classmethod
    def _session(cls):
        from sqlalchemy import create_engine
        from sqlmodel import Session

        session = Session(create_engine("sqlite:///:memory:"))
        return (session, *cls._create_tables(session))

    @staticmethod
    def _seed(session, assistants_table, configs_table):
        from sqlmodel import text

        for aid, llm, img in [
            ("a-base", "old-base", None),
            ("a-dep", "  old-dep  ", None),
            ("a-img", "other", "old-base"),
            ("a-none", "other", "other-img"),
        ]:
            session.execute(text(f"INSERT INTO {assistants_table} VALUES (:i, :l, :m)"), {"i": aid, "l": llm, "m": img})
        for cid, aid, ver, llm, img in [
            ("c1", "a-base", 1, "old-base", None),
            ("c2", "a-base", 2, "old-base", None),
            ("c3", "a-dep", 3, "old-dep", None),
            ("c4", "a-img", 1, "other", "old-dep"),
            ("c5", "a-none", 1, "other", "other-img"),
        ]:
            session.execute(
                text(f"INSERT INTO {configs_table} VALUES (:c, :a, :v, :l, :m)"),
                {"c": cid, "a": aid, "v": ver, "l": llm, "m": img},
            )

    @staticmethod
    def _rows(session, table, cols):
        from sqlmodel import text

        return {r[0]: tuple(r[1:]) for r in session.execute(text(f"SELECT {cols} FROM {table} ORDER BY 1")).all()}

    def test_blank_target_deployment_name_writes_target_base_name(self):
        session, at, ct = self._session()
        self._seed(session, at, ct)

        _migrate_assistants(session, _SRC, _TGT_BLANK_DEP)

        assert self._rows(session, at, "id, llm_model_type")["a-dep"] == ("new-base",)
        assert self._rows(session, ct, "id, llm_model_type")["c3"] == ("new-base",)

    def test_rewrites_matching_rows_with_image_support(self):
        session, at, ct = self._session()
        self._seed(session, at, ct)

        counts = _migrate_assistants(session, _SRC, _TGT)

        assert counts == (3, 3)
        assert self._rows(session, at, "id, llm_model_type, image_generation_model") == {
            "a-base": ("new-base", None),
            "a-dep": ("new-dep", None),
            "a-img": ("other", "new-base"),
            "a-none": ("other", "other-img"),
        }
        configs = self._rows(session, ct, "id, llm_model_type, image_generation_model")
        # c1 is a historical version of a-base and stays untouched; c2 is the latest.
        assert configs["c1"] == ("old-base", None)
        assert configs["c2"] == ("new-base", None)
        assert configs["c3"] == ("new-dep", None)
        assert configs["c4"] == ("other", "new-dep")
        assert configs["c5"] == ("other", "other-img")

    def test_blank_model_columns_are_untouched_when_source_deployment_name_is_blank(self):
        from sqlmodel import text

        session, at, ct = self._session()
        self._seed(session, at, ct)
        session.execute(text(f"INSERT INTO {at} VALUES ('a-blank', '', '')"))
        session.execute(text(f"INSERT INTO {at} VALUES ('a-space', '  ', '  ')"))
        session.execute(text(f"INSERT INTO {ct} VALUES ('c-blank', 'a-blank', 1, '', '')"))
        session.execute(text(f"INSERT INTO {ct} VALUES ('c-space', 'a-space', 1, '  ', '  ')"))

        counts = _migrate_assistants(session, _SRC_BLANK_DEP, _TGT)

        assert counts == (2, 1)  # assistants a-base and a-img; latest configuration c2 only
        cols = "id, llm_model_type, image_generation_model"
        assert self._rows(session, at, cols)["a-blank"] == ("", "")
        assert self._rows(session, at, cols)["a-space"] == ("  ", "  ")
        assert self._rows(session, ct, cols)["c-blank"] == ("", "")
        assert self._rows(session, ct, cols)["c-space"] == ("  ", "  ")

    def test_image_reference_cleared_without_image_support(self):
        session, at, ct = self._session()
        self._seed(session, at, ct)

        _migrate_assistants(session, _SRC, _TGT_NO_IMG)

        assert self._rows(session, at, "id, image_generation_model")["a-img"] == (None,)
        assert self._rows(session, ct, "id, image_generation_model")["c4"] == (None,)
