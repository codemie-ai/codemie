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


import json
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs import config
from codemie.workflows.runtime_contracts import runtime_checks_enabled


def test_runtime_checks_disabled_by_default():
    assert config.__class__.model_fields["WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED"].default is False


@pytest.mark.parametrize("flag", [True, False])
def test_runtime_checks_enabled_follows_config(flag):
    with patch.object(config, "WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED", flag):
        assert runtime_checks_enabled() is flag


class TestContractViolationErrorRetry:
    def test_not_retried(self):
        from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy
        from codemie.workflows.exceptions import ContractViolationError

        exc = ContractViolationError(check="input", state_id="s1", findings=[{"field": "a"}])

        assert exc.RETRYABLE is False
        assert (exc.check, exc.state_id, exc.findings) == ("input", "s1", [{"field": "a"}])
        assert WorkflowRetryPolicy.custom_retry_on(exc) is False

    def test_not_retried_when_wrapped_in_task_exception(self):
        from codemie.core.exceptions import TaskException
        from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy
        from codemie.workflows.exceptions import ContractViolationError

        exc = ContractViolationError(check="output", state_id="s1", findings=[])

        assert WorkflowRetryPolicy.custom_retry_on(TaskException("boom", original_exc=exc)) is False

    def test_plain_execution_error_still_retried(self):
        from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy

        assert WorkflowRetryPolicy.custom_retry_on(ConnectionError("transient")) is True


def _packet(**kw):
    from codemie.workflows.constants import (
        ITERATION_NODE_NUMBER_KEY,
        OUTER_ITERATION_NODE_NUMBER_KEY,
        PREVIOUS_EXECUTION_STATE_ID,
    )

    schema = {}
    if "prev" in kw:
        schema[PREVIOUS_EXECUTION_STATE_ID] = kw["prev"]
    if "outer" in kw:
        schema[OUTER_ITERATION_NODE_NUMBER_KEY] = kw["outer"]
    if "item" in kw:
        schema[ITERATION_NODE_NUMBER_KEY] = kw["item"]
    return schema


class TestFindingIdentity:
    def test_defaults(self):
        from codemie.workflows.runtime_contracts import finding_identity

        assert finding_identity({}) == "|0|0"

    def test_same_packet_equal_and_differs_by_parts(self):
        from codemie.workflows.runtime_contracts import finding_identity

        base = finding_identity(_packet(prev="p1", outer=1, item=2))
        assert base == finding_identity(_packet(prev="p1", outer=1, item=2))
        assert base != finding_identity(_packet(prev="p1", outer=1, item=3))
        assert base != finding_identity(_packet(prev="p1", outer=2, item=2))
        assert base != finding_identity(_packet(prev="p2", outer=1, item=2))


class _State:
    def __init__(self, sid="s1", input_schema=None, output_schema=None, runtime_validation=None, save_validation=None):
        self.id = sid
        self.input_schema = input_schema
        self.output_schema = output_schema
        self.runtime_validation = runtime_validation
        self.save_validation = save_validation


class _Config:
    def __init__(self, states, yaml_config=None):
        self.states = states
        self.yaml_config = yaml_config
        self.custom_nodes = []
        self.tools = []


_INPUT = '{"type":"object","properties":{"a":{"type":"string"}},"required":["a"]}'
_OUTPUT = '{"type":"object","properties":{"b":{"type":"integer"}},"required":["b"]}'
_ADD = "codemie.workflows.runtime_contracts.WorkflowExecutionStateFinding.add_finding"
_LINK = "codemie.workflows.runtime_contracts.link_workflow_contracts"


def _checker(runtime_validation=None, yaml_config=None, save_validation=None):
    from codemie.workflows.runtime_contracts import RuntimeContractChecker

    state = _State(
        input_schema=_INPUT,
        output_schema=_OUTPUT,
        runtime_validation=runtime_validation,
        save_validation=save_validation,
    )
    return RuntimeContractChecker(_Config([state], yaml_config), "exec1"), state


class TestRuntimeContractChecker:
    def test_warn_records_and_returns(self):
        checker, state = _checker()
        with patch(_ADD, return_value="stored") as add, patch(_LINK, side_effect=RuntimeError("x")):
            checker.check_input(state, {}, "es1", "k")
        kwargs = add.call_args.kwargs
        assert (kwargs["execution_id"], kwargs["state_id"], kwargs["mode"], kwargs["field"]) == (
            "exec1",
            "s1",
            "warn",
            "a",
        )
        assert kwargs["provenance"] == {"available": False}

    def test_strict_raises(self):
        from codemie.workflows.exceptions import ContractViolationError

        checker, state = _checker(runtime_validation="strict")
        with patch(_ADD, return_value="stored"), patch(_LINK, side_effect=RuntimeError("x")):
            with pytest.raises(ContractViolationError) as exc:
                checker.check_output(state, {"b": "text"}, "es1", "k")
        assert exc.value.check == "output" and exc.value.state_id == "s1"

    def test_strict_insert_error_does_not_raise(self):
        checker, state = _checker(runtime_validation="strict")
        with patch(_ADD, side_effect=RuntimeError("db")), patch(_LINK, side_effect=RuntimeError("x")):
            checker.check_input(state, {}, "es1", "k")

    def test_no_findings_no_call(self):
        checker, state = _checker(runtime_validation="strict")
        with patch(_ADD) as add:
            checker.check_output(state, {"b": 1}, "es1", "k")
        add.assert_not_called()

    def test_actual_truncated(self):
        checker, state = _checker()
        with patch(_ADD, return_value="stored") as add:
            checker.check_output(state, {"b": "x" * 500}, "es1", "k")
        assert add.call_args.kwargs["actual"] == "string"

    def test_provenance_analysis_runs_once(self):
        from codemie.workflows.contracts.models import (
            ContractLinkReport,
            ContractAnalysisStatus,
            ContractRecord,
            Outcome,
            Provenance,
            RecordKind,
            ReportedAs,
        )

        record = ContractRecord(
            kind=RecordKind.DECLARED,
            outcome=Outcome.ERROR,
            reported_as=ReportedAs.WARNING,
            consumer_state_id="s1",
            path="p",
            field="a",
            provenance=Provenance(producers=("s0",)),
        )
        report = ContractLinkReport(status=ContractAnalysisStatus.ANALYSED, records=(record,))
        from codemie.workflows.runtime_contracts import RuntimeContractChecker

        state = _State(input_schema=_INPUT)
        checker = RuntimeContractChecker(_Config([state]), "exec1")
        with patch(_ADD, return_value="stored") as add, patch(_LINK, return_value=report) as link:
            checker.check_input(state, {}, "es1", "k")
            checker.check_input(state, {}, "es2", "k")
        assert add.call_args.kwargs["provenance"]["producers"] == ["s0"]
        assert add.call_args.kwargs["provenance"]["available"] is True
        link.assert_called_once()


def _record(kind, field="a", producers=(), removed_by=None, mechanism=None, location=None):
    from codemie.workflows.contracts.models import ContractRecord, Outcome, Provenance, ReportedAs

    return ContractRecord(
        location=location,
        kind=kind,
        outcome=Outcome.ERROR,
        reported_as=ReportedAs.WARNING,
        consumer_state_id="s1",
        path="p",
        field=field,
        provenance=Provenance(producers=producers, removed_by=removed_by, mechanism=mechanism),
    )


class TestProvenanceIndex:
    def _index(self, *records):
        from codemie.workflows.contracts.models import ContractAnalysisStatus, ContractLinkReport

        checker, _ = _checker()
        report = ContractLinkReport(status=ContractAnalysisStatus.ANALYSED, records=tuple(records))
        with patch(_LINK, return_value=report):
            return checker._build_provenance_index()

    def test_declared_record_wins_over_an_earlier_convergence_record(self):
        from codemie.workflows.contracts.models import RecordKind

        index = self._index(
            _record(RecordKind.CONVERGENCE, producers=("p2",)),
            _record(RecordKind.DECLARED, producers=("p2",), removed_by="p1", mechanism="reset_keys_in_context_store"),
        )

        entry = index[("a", "s1")]
        assert (entry["removed_by"], entry["mechanism"]) == ("p1", "reset_keys_in_context_store")

    def test_nobody_produces_the_field_is_not_available(self):
        from codemie.workflows.contracts.models import RecordKind

        assert self._index(_record(RecordKind.DECLARED))[("a", "s1")]["available"] is False

    def test_long_field_name_is_found_under_its_finding_field(self):
        from codemie.workflows.contracts.models import ContractLocation, RecordKind
        from codemie.workflows.contracts.policy import raw_name
        from codemie.workflows.runtime_contracts import finding_field

        long_name = "f" * 300
        location = ContractLocation.state("s1", "input_schema", "properties", long_name)
        index = self._index(
            _record(RecordKind.DECLARED, field=raw_name(long_name), producers=("s0",), location=location)
        )
        assert index[(finding_field(long_name), "s1")]["available"] is True

    def test_two_long_names_sharing_the_capped_prefix_keep_their_own_producers(self):
        from codemie.workflows.contracts.models import ContractLocation, RecordKind
        from codemie.workflows.contracts.policy import raw_name
        from codemie.workflows.runtime_contracts import finding_field

        alpha, beta = "x" * 200 + "_alpha", "x" * 200 + "_beta"
        index = self._index(
            *(
                _record(
                    RecordKind.DECLARED,
                    field=raw_name(name),
                    producers=(producer,),
                    location=ContractLocation.state("s1", "input_schema", "properties", name),
                )
                for name, producer in ((alpha, "p-alpha"), (beta, "p-beta"))
            )
        )
        assert index[(finding_field(alpha), "s1")]["producers"] == ["p-alpha"]
        assert index[(finding_field(beta), "s1")]["producers"] == ["p-beta"]


class TestRuntimeValidationMode:
    """The checker reads `runtime_validation` (state, then workflow, then warn) and never `save_validation`."""

    @staticmethod
    def _mode_after_input_violation(checker, state):
        from codemie.workflows.exceptions import ContractViolationError

        with patch(_ADD, return_value="stored") as add, patch(_LINK, side_effect=RuntimeError("x")):
            try:
                checker.check_input(state, {}, "es1", "k")
            except ContractViolationError:
                return add.call_args.kwargs["mode"], True
        return add.call_args.kwargs["mode"], False

    @pytest.mark.parametrize(
        "workflow_yaml, state_save",
        [("save_validation: strict", None), (None, "strict"), ("save_validation: strict", "strict")],
    )
    def test_save_strict_without_runtime_mode_records_warn_and_continues(self, workflow_yaml, state_save):
        checker, state = _checker(yaml_config=workflow_yaml, save_validation=state_save)
        assert self._mode_after_input_violation(checker, state) == ("warn", False)

    @pytest.mark.parametrize(
        "workflow_yaml, state_runtime",
        [
            ("save_validation: warn\nruntime_validation: strict", None),
            ("save_validation: warn", "strict"),
        ],
    )
    def test_runtime_strict_with_save_warn_fails_the_node(self, workflow_yaml, state_runtime):
        checker, state = _checker(runtime_validation=state_runtime, yaml_config=workflow_yaml)
        assert self._mode_after_input_violation(checker, state) == ("strict", True)

    @pytest.mark.parametrize(
        "workflow_yaml, state_runtime, expected",
        [
            ("runtime_validation: strict", "warn", ("warn", False)),
            ("runtime_validation: warn", "strict", ("strict", True)),
            ("runtime_validation: strict", None, ("strict", True)),
            ("runtime_validation: strict", "bogus", ("strict", True)),
            (None, None, ("warn", False)),
        ],
    )
    def test_state_value_wins_over_workflow_value(self, workflow_yaml, state_runtime, expected):
        checker, state = _checker(runtime_validation=state_runtime, yaml_config=workflow_yaml)
        assert self._mode_after_input_violation(checker, state) == expected


class TestStrictRecordFailure:
    def test_error_is_logged_with_context_when_strict_was_not_enforced(self):
        checker, state = _checker(runtime_validation="strict")
        with (
            patch(_ADD, side_effect=RuntimeError("db")),
            patch(_LINK, side_effect=RuntimeError("x")),
            patch("codemie.workflows.runtime_contracts.logger") as log,
        ):
            checker.check_input(state, {}, "es1", "k")
        message = log.error.call_args.args[0] % log.error.call_args.args[1:]
        assert "strict mode was NOT enforced" in message and "'s1'" in message and "['a']" in message

    def test_field_is_sanitised_before_the_insert(self):
        checker, state = _checker()
        with patch(_ADD, return_value="stored") as add, patch(_LINK, side_effect=RuntimeError("x")):
            checker.check_output(state, "not an object", "es1", "k")
        assert add.call_args.kwargs["field"] == ""


class TestFindingField:
    def test_a_name_that_fits_is_kept_as_written(self):
        from codemie.workflows.runtime_contracts import finding_field

        assert finding_field("customer name") == "customer name"
        assert finding_field("") == ""

    def test_names_that_differ_past_the_cap_or_in_a_control_character_stay_distinct_and_bounded(self):
        from codemie.workflows.contracts.policy import MAX_PATH_LENGTH
        from codemie.workflows.runtime_contracts import finding_field

        names = ["x" * 200 + "_alpha", "x" * 200 + "_beta", "a\x01b", "ab"]
        fields = [finding_field(name) for name in names]

        assert len(set(fields)) == len(names)
        assert all(len(field) <= MAX_PATH_LENGTH for field in fields)
        assert finding_field(names[0]) == fields[0]

    def test_two_required_fields_sharing_the_capped_prefix_are_two_findings(self):
        from codemie.workflows.runtime_contracts import RuntimeContractChecker

        alpha, beta = "x" * 200 + "_alpha", "x" * 200 + "_beta"
        schema = json.dumps(
            {
                "type": "object",
                "properties": {alpha: {"type": "string"}, beta: {"type": "string"}},
                "required": [alpha, beta],
            }
        )
        state = _State(input_schema=schema)
        checker = RuntimeContractChecker(_Config([state]), "exec1")
        with patch(_ADD, return_value="stored") as add, patch(_LINK, side_effect=RuntimeError("x")):
            checker.check_input(state, {}, "es1", "k")

        fields = [call.kwargs["field"] for call in add.call_args_list]
        assert len(fields) == 2 and len(set(fields)) == 2


class TestProvenance:
    def test_provenance_only_for_missing_input(self):
        checker, state = _checker()
        with patch(_ADD, return_value="stored") as add, patch(_LINK, side_effect=RuntimeError("x")):
            checker.check_input(state, {"a": 1}, "es1", "k")
        assert add.call_args.kwargs["provenance"] is None


def test_contract_violation_error_names_the_first_fields():
    from codemie.workflows.exceptions import ContractViolationError

    findings = [{"field": f"f{i}", "message": f"m{i}"} for i in range(5)]
    text = str(ContractViolationError("output", "s1", findings))

    assert "(5 finding(s))" in text
    assert "f0: m0" in text and "f2: m2" in text and "f3" not in text
    assert "and 2 more" in text


class TestExecutorContractFailureFlag:
    @staticmethod
    def _flag_after(exc: Exception) -> bool:
        from codemie.workflows.workflow import WorkflowExecutor

        executor = WorkflowExecutor.__new__(WorkflowExecutor)
        executor.thought_queue = MagicMock()
        executor.workflow_execution_service = MagicMock()
        executor._handle_task_exception(exc, [])
        return executor.contract_failure

    def test_contract_violation_sets_the_flag(self):
        from codemie.workflows.exceptions import ContractViolationError

        assert self._flag_after(ContractViolationError("input", "s1", [])) is True

    def test_grandchild_failure_sets_the_flag(self):
        from codemie.workflows.exceptions import SubWorkflowContractViolationError

        assert self._flag_after(SubWorkflowContractViolationError("child", "msg")) is True

    def test_wrapped_contract_violation_sets_the_flag(self):
        from codemie.core.exceptions import TaskException
        from codemie.workflows.exceptions import ContractViolationError

        exc = TaskException("boom", original_exc=ContractViolationError("output", "s1", []))
        assert self._flag_after(exc) is True

    def test_other_failures_leave_the_flag_off(self):
        from codemie.workflows.exceptions import SubWorkflowExecutionError

        assert self._flag_after(SubWorkflowExecutionError("child")) is False
        assert self._flag_after(ConnectionError("transient")) is False
