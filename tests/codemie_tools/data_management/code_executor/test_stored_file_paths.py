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

"""`stored_file_paths` of CodeExecutorTool: stored workspace files are uploaded to the sandbox by name."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.base.file_object import FileObject
from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode

STORED_PATH = "attachments/10001/report.xlsx"


def _tool(reader=None, input_files=None, repo=None) -> CodeExecutorTool:
    tool = CodeExecutorTool(
        file_repository=repo or MagicMock(),
        user_id="user",
        input_files=input_files,
        execution_mode=ExecutionMode.SANDBOX,
    )
    tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.JOBS})
    tool.generated_files = reader
    return tool


def _run(tool: CodeExecutorTool, **kwargs) -> dict:
    fake_result = MagicMock(stdout="ok", stderr="", exit_code=0, exported_files={})
    with patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls:
        runner_cls.return_value.run.return_value = fake_result
        tool.execute(code="print(1)", **kwargs)
    return runner_cls.return_value.run.call_args.kwargs["input_files"]


def _reader(content: bytes = b"xlsx-bytes") -> MagicMock:
    reader = MagicMock()
    reader.read_stored.side_effect = lambda path: (path.rsplit("/", 1)[-1], content)
    return reader


def test_stored_file_is_uploaded_by_name_and_bytes():
    reader = _reader()

    uploaded = _run(_tool(reader), stored_file_paths=[STORED_PATH])

    assert uploaded == {"report.xlsx": b"xlsx-bytes"}
    reader.read_stored.assert_called_once_with(STORED_PATH)


def test_stored_file_is_uploaded_next_to_request_inputs():
    repo = MagicMock()
    repo.read_file.return_value.bytes_content.return_value = b"csv"
    tool = _tool(_reader(), input_files=[FileObject(name="in.csv", mime_type="text/csv", owner="user")], repo=repo)

    uploaded = _run(tool, stored_file_paths=[STORED_PATH])

    assert uploaded == {"in.csv": b"csv", "report.xlsx": b"xlsx-bytes"}


def test_name_clash_with_request_input_is_an_error():
    repo = MagicMock()
    repo.read_file.return_value.bytes_content.return_value = b"csv"
    tool = _tool(_reader(), input_files=[FileObject(name="report.xlsx", mime_type="x", owner="user")], repo=repo)

    with pytest.raises(ToolException, match="report.xlsx"):
        _run(tool, stored_file_paths=[STORED_PATH])


def test_two_stored_files_with_the_same_name_is_an_error():
    with pytest.raises(ToolException, match="report.xlsx"):
        _run(_tool(_reader()), stored_file_paths=[STORED_PATH, "attachments/10002/report.xlsx"])


def test_no_reader_bound_gives_a_clear_error():
    with pytest.raises(ToolException, match="stored_file_paths"):
        _run(_tool(None), stored_file_paths=[STORED_PATH])


def test_reader_refusal_propagates():
    reader = MagicMock()
    reader.read_stored.side_effect = ToolException("File not found")

    with pytest.raises(ToolException, match="File not found"):
        _run(_tool(reader), stored_file_paths=[STORED_PATH])


@pytest.mark.parametrize("paths", [None, []])
def test_omitting_the_argument_leaves_behavior_unchanged(paths):
    reader = _reader()

    uploaded = _run(_tool(reader), stored_file_paths=paths)

    assert uploaded == {}
    reader.read_stored.assert_not_called()


def test_no_reader_is_fine_without_the_argument():
    assert _run(_tool(None)) == {}


def test_args_schema_exposes_stored_file_paths():
    assert "stored_file_paths" in _tool(None).args_schema.model_fields


def test_toolkit_service_binds_reader_to_code_executor_only_with_a_conversation():
    from codemie.service.tools.toolkit_service import ToolkitService

    with_conv = _tool(None)
    without_conv = _tool(None)
    ToolkitService._bind_code_executor_stored_files([with_conv], "user", "conv-1")
    ToolkitService._bind_code_executor_stored_files([without_conv], "user", None)

    assert with_conv.generated_files is not None
    assert without_conv.generated_files is None


def test_code_executor_description_documents_stored_file_paths():
    from codemie_tools.data_management.code_executor.tools_vars import CODE_EXECUTOR_TOOL

    assert "stored_file_paths" in CODE_EXECUTOR_TOOL.description
    assert "attachments/<id>/<uuid>/<name>" in CODE_EXECUTOR_TOOL.description
    assert "never build it" in CODE_EXECUTOR_TOOL.description


def test_too_many_stored_paths_are_refused_before_any_read():
    from codemie_tools.data_management.code_executor.code_executor_tool import MAX_STORED_FILE_PATHS

    reader = _reader()
    paths = [f"attachments/{i}/f{i}.csv" for i in range(MAX_STORED_FILE_PATHS + 1)]
    with pytest.raises(ToolException, match="At most"):
        _tool(reader).execute(code="print(1)", stored_file_paths=paths)
    reader.read_stored.assert_not_called()


def test_total_stored_bytes_over_the_cap_are_refused():
    with patch("codemie_tools.data_management.code_executor.code_executor_tool.MAX_STORED_FILES_TOTAL_BYTES", 10):
        reader = _reader(b"x" * 6)
        with pytest.raises(ToolException, match="too large"):
            _tool(reader).execute(code="print(1)", stored_file_paths=["attachments/1/a.csv", "attachments/2/b.csv"])
