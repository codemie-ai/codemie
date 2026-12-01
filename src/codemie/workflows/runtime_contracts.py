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


"""Runtime checks of declared workflow contracts."""

import hashlib
import logging
import threading
import time
from collections.abc import Mapping
from typing import Any

from codemie.configs import config
from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding
from codemie.workflows.constants import (
    ITERATION_NODE_NUMBER_KEY,
    OUTER_ITERATION_NODE_NUMBER_KEY,
    PREVIOUS_EXECUTION_STATE_ID,
    ContractValidationMode,
)
from codemie.workflows.contracts import runtime_check
from codemie.workflows.contracts.linker import link_workflow_contracts
from codemie.workflows.contracts.models import RecordKind
from codemie.workflows.contracts.policy import MAX_PATH_LENGTH, raw_name, resolve_state_modes
from codemie.workflows.contracts.reader import classify_output_check_contract, read_input_contract_fields
from codemie.workflows.contracts.settings import RUNTIME_VALIDATION_KEY, read_contract_settings
from codemie.workflows.exceptions import ContractViolationError

logger = logging.getLogger(__name__)

MAX_ACTUAL_LENGTH = 200


def runtime_checks_enabled() -> bool:
    """Return whether runtime contract checks are enabled on this platform.

    This is the only place that reads ``WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED``.
    """
    return config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED


def finding_identity(state_schema: Mapping[str, Any]) -> str:
    """The retry-stable `iteration_key`: "<previous state id>|<outer item number>|<item number>".

    The execution state id changes per attempt, so the key is built from what a re-run of a node keeps.
    """
    previous = state_schema.get(PREVIOUS_EXECUTION_STATE_ID) or ""
    outer = state_schema.get(OUTER_ITERATION_NODE_NUMBER_KEY) or 0
    item = state_schema.get(ITERATION_NODE_NUMBER_KEY) or 0
    return f"{previous}|{outer}|{item}"


_FIELD_DIGEST_LENGTH = 16
_DECLARED_FIELD_PATH_LENGTH = 3  # `input_schema`, `properties`, <field name>


def finding_field(name: object) -> str:
    """The stored field of a finding: the raw name when it fits, else a bounded prefix plus a digest of the full name.

    `raw_name` strips control characters and caps the length, so two names that differ only past the cap or in a
    control character would otherwise share one finding identity and one provenance entry.
    """
    text = str(name)
    shown = raw_name(text)
    if shown == text:
        return shown
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:_FIELD_DIGEST_LENGTH]
    return f"{shown[: MAX_PATH_LENGTH - _FIELD_DIGEST_LENGTH - 1]}#{digest}"


def _declared_field_name(record: Any) -> object:
    """The full name of a declared field: the report caps `record.field`, its location keeps the key as written."""
    segments = tuple(getattr(getattr(record, "location", None), "segments", None) or ())
    if len(segments) >= _DECLARED_FIELD_PATH_LENGTH and segments[-3:-1] == ("input_schema", "properties"):
        return segments[-1]
    return record.field


class RuntimeContractChecker:
    """Checks live state input/output against declared contracts and records findings.

    Every internal error is logged and skipped in all modes; only the deliberate STRICT raise escapes.
    The findings are written with `WorkflowExecutionStateFinding.add_finding`. One checker is built per executor
    and shared by its nodes, so the provenance analysis runs once.
    """

    def __init__(self, workflow_config: Any, execution_id: str):
        self._config = workflow_config
        self._execution_id = execution_id
        self._modes: dict[str, ContractValidationMode] | None = None
        self._provenance_index: dict[tuple[str, str], dict[str, Any]] | None = None
        self._lock = threading.Lock()

    def check_input(self, state: Any, context: Mapping[str, Any], execution_state_id: str, iteration_key: str) -> None:
        self._run(
            runtime_check.CHECK_INPUT,
            state,
            execution_state_id,
            iteration_key,
            lambda: self._input_findings(state, context),
        )

    def check_output(self, state: Any, parsed: object, execution_state_id: str, iteration_key: str) -> None:
        self._run(
            runtime_check.CHECK_OUTPUT,
            state,
            execution_state_id,
            iteration_key,
            lambda: runtime_check.check_output(
                classify_output_check_contract(getattr(state, "output_schema", None)), parsed
            ),
        )

    def _input_findings(self, state: Any, context: Mapping[str, Any]) -> list[runtime_check.RuntimeFinding]:
        fields = read_input_contract_fields(getattr(state, "input_schema", None))
        return runtime_check.check_input(fields, context) if fields else []

    def _run(self, check: str, state: Any, execution_state_id: str, iteration_key: str, compute) -> None:
        state_id = str(getattr(state, "id", ""))
        recorded: list[dict[str, str]] = []
        mode = ContractValidationMode.WARN
        try:
            findings = compute()
            if not findings:
                return
            mode = self._mode_of(state_id)
            for finding in findings:
                if self._record(check, state_id, execution_state_id, iteration_key, mode, finding):
                    recorded.append({"field": raw_name(finding.field), "message": finding.message})
        except Exception:
            logger.warning(
                "Runtime contract %s check failed and was skipped for state '%s'", check, state_id, exc_info=True
            )
            return
        if recorded and mode is ContractValidationMode.STRICT:
            raise ContractViolationError(check, state_id, recorded)
        if findings and mode is ContractValidationMode.STRICT:
            logger.error(
                "Runtime contract %s check found %d violation(s) in state '%s' (execution '%s', fields %s) but none "
                "could be recorded; strict mode was NOT enforced and the node continues",
                check,
                len(findings),
                state_id,
                self._execution_id,
                [raw_name(finding.field) for finding in findings[:5]],
            )

    def _mode_of(self, state_id: str) -> ContractValidationMode:
        """The `runtime_validation` mode of a state: its own value, else the workflow value, else `warn`.

        `save_validation` is the save-time linker's setting and is never read here.
        """
        try:
            if self._modes is None:
                settings = read_contract_settings(self._config)
                self._modes = resolve_state_modes(
                    getattr(self._config, "states", None) or [], settings.runtime_mode, RUNTIME_VALIDATION_KEY
                )
            return self._modes.get(state_id, ContractValidationMode.WARN)
        except Exception:
            logger.warning("Runtime contract mode could not be resolved, using warn", exc_info=True)
            return ContractValidationMode.WARN

    def _record(self, check, state_id, execution_state_id, iteration_key, mode, finding) -> bool:  # noqa: PLR0913  # one finding row and its identity
        try:
            field = finding_field(finding.field)
            is_missing_input = check == runtime_check.CHECK_INPUT and finding.actual == "missing"
            provenance = self._provenance(state_id, field) if is_missing_input else None
            WorkflowExecutionStateFinding.add_finding(
                execution_id=self._execution_id,
                execution_state_id=execution_state_id,
                state_id=state_id,
                iteration_key=iteration_key,
                check=check,
                field=field,
                expected=finding.expected,
                actual=str(finding.actual)[:MAX_ACTUAL_LENGTH],
                mode=mode.value,
                message=finding.message,
                provenance=provenance,
            )
            return True
        except Exception:
            logger.warning("Runtime contract finding could not be recorded", exc_info=True)
            return False

    def _provenance(self, state_id: str, field: str) -> dict[str, Any]:
        unavailable = {"available": False}
        try:
            with self._lock:
                if self._provenance_index is None:
                    self._provenance_index = self._build_provenance_index()
            return self._provenance_index.get((field, state_id), unavailable)
        except Exception:
            logger.warning("Runtime contract provenance lookup failed", exc_info=True)
            return unavailable

    def _build_provenance_index(self) -> dict[tuple[str, str], dict[str, Any]]:
        started = time.monotonic()
        index: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            report = link_workflow_contracts(self._config, resolver=None)
            for record in report.records:
                if record.field and record.kind is RecordKind.DECLARED:
                    entry = record.provenance.model_dump(mode="json")
                    entry["available"] = bool(entry.get("producers") or entry.get("removed_by"))
                    index.setdefault((finding_field(_declared_field_name(record)), record.consumer_state_id), entry)
        except Exception:
            logger.warning("Runtime contract provenance analysis failed", exc_info=True)
        logger.info("Runtime contract link report built in %.1f ms", (time.monotonic() - started) * 1000)
        return index
