# Copyright 2026 EPAM Systems, Inc. ("EPAM")
# Licensed under the Apache License, Version 2.0
"""JOBS-mode policy denial message: located bullets, safe audit log, no-policy passthrough."""

import unittest
from unittest.mock import MagicMock, patch

from llm_sandbox.security import SecurityIssueSeverity

from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode
from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxFailure
from codemie_tools.data_management.code_executor.security_policies import get_codemie_security_policy

_TOOL_MODULE = "codemie_tools.data_management.code_executor.code_executor_tool"
_DENIED_CODE = 'import os\nos.system("ls")'


def _make_jobs_tool() -> CodeExecutorTool:
    tool = CodeExecutorTool(file_repository=MagicMock(name="file_repository"), execution_mode=ExecutionMode.SANDBOX)
    tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.JOBS, "creator_env": "codemie"})
    tool.security_policy = get_codemie_security_policy(severity_threshold=SecurityIssueSeverity.HIGH)
    return tool


class TestJobsValidationMessage(unittest.TestCase):
    def test_denial_is_policy_denied_with_located_bullet(self):
        tool = _make_jobs_tool()

        with self.assertRaises(SandboxFailure) as ctx:
            tool._validate_code_security_policy(_DENIED_CODE)

        assert ctx.exception.outcome == RunOutcome.POLICY_DENIED
        message = str(ctx.exception)
        assert "line 2, column 1" in message
        assert "(rendered code)" in message

    def test_warning_log_has_description_and_position_but_not_fragment(self):
        tool = _make_jobs_tool()

        with patch(f"{_TOOL_MODULE}.logger") as log:
            with self.assertRaises(SandboxFailure) as ctx:
                tool._validate_code_security_policy(_DENIED_CODE)

        log.warning.assert_called_once()
        logged = log.warning.call_args.args[0]
        assert "created_by_env=codemie" in logged
        assert "code_execution_blocked" in logged
        assert "2:1" in logged
        # Description text of the first violation is in the log; the matched code is not.
        first_line = str(ctx.exception).splitlines()[1]
        description = first_line.split("] ", 1)[1].split(" at line ", 1)[0]
        assert description in logged
        fragment = first_line.rsplit("(rendered code): ", 1)[1]
        assert fragment
        assert fragment not in logged
        assert "os.system" not in logged

    def test_no_security_policy_returns_without_checking(self):
        tool = _make_jobs_tool()
        tool.security_policy = None

        with patch(f"{_TOOL_MODULE}.check_security_policy") as check:
            assert tool._validate_code_security_policy(_DENIED_CODE) is None

        check.assert_not_called()
