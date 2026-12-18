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

"""CSV text decoded once by the service layer reaches the CSV toolkit and tool as a plain mapping (EPMCDME-16938)."""

import pytest

from codemie_tools.base.file_object import FileObject
from codemie_tools.file_analysis.csv.tools import CSVTool
from codemie_tools.file_analysis.models import FileAnalysisConfig
from codemie_tools.file_analysis.toolkit import FileAnalysisToolkit

DECODED = "name,age\nAlice,30\nBob,25"
# Bytes that differ from DECODED: a result built from DECODED proves the mapping was used.
RAW = b"x,y\n1,2"


@pytest.fixture
def csv_file():
    return FileObject(name="people.csv", mime_type="text/csv", owner="user", content=RAW)


@pytest.fixture
def decode_calls(mocker):
    """Spy on the decoder; the real decoder still runs."""
    return mocker.spy(FileObject, "to_string_content")


class TestConfigField:
    def test_decoded_content_defaults_to_empty_mapping(self):
        assert FileAnalysisConfig(input_files=[]).decoded_content == {}

    def test_default_mapping_is_not_shared_between_configs(self):
        first = FileAnalysisConfig(input_files=[])
        second = FileAnalysisConfig(input_files=[])
        first.decoded_content["a.csv"] = "x"

        assert second.decoded_content == {}


class TestToolkitPreProcess:
    def test_uses_decoded_text_without_decoding(self, csv_file, decode_calls):
        toolkit = FileAnalysisToolkit.get_toolkit(files=[csv_file], decoded_content={"people.csv": DECODED})

        dataframes, _ = toolkit._pre_process_csv_files([csv_file])

        assert list(dataframes["people_csv"].columns) == ["name", "age"]
        decode_calls.assert_not_called()

    def test_decodes_file_without_entry_in_mapping(self, csv_file, decode_calls):
        toolkit = FileAnalysisToolkit.get_toolkit(files=[csv_file], decoded_content={"other.csv": DECODED})

        dataframes, _ = toolkit._pre_process_csv_files([csv_file])

        assert list(dataframes["people_csv"].columns) == ["x", "y"]
        assert decode_calls.call_count == 1

    def test_without_mapping_behaves_as_before(self, csv_file, decode_calls):
        toolkit = FileAnalysisToolkit.get_toolkit(files=[csv_file])

        dataframes, _ = toolkit._pre_process_csv_files([csv_file])

        assert list(dataframes["people_csv"].columns) == ["x", "y"]
        assert decode_calls.call_count == 1

    def test_get_toolkit_passes_mapping_to_toolkit(self, csv_file):
        mapping = {"people.csv": DECODED}

        assert FileAnalysisToolkit.get_toolkit(files=[csv_file], decoded_content=mapping).decoded_content == mapping
        assert FileAnalysisToolkit.get_toolkit(files=[csv_file]).decoded_content == {}


class TestToolkitGetTools:
    def test_csv_tool_built_by_toolkit_reads_decoded_text(self, csv_file, decode_calls):
        toolkit = FileAnalysisToolkit.get_toolkit(files=[csv_file], decoded_content={"people.csv": DECODED})

        csv_tool = next(tool for tool in toolkit.get_tools() if isinstance(tool, CSVTool))
        result = csv_tool.execute(method_name="head")

        assert "Alice" in result
        decode_calls.assert_not_called()


class TestCSVToolExecute:
    def test_uses_decoded_text_without_decoding(self, csv_file, decode_calls):
        tool = CSVTool(config=FileAnalysisConfig(input_files=[csv_file], decoded_content={"people.csv": DECODED}))

        result = tool.execute(method_name="head")

        assert "Alice" in result
        decode_calls.assert_not_called()

    def test_decodes_file_without_entry_in_mapping(self, csv_file, decode_calls):
        tool = CSVTool(config=FileAnalysisConfig(input_files=[csv_file]))

        result = tool.execute(method_name="head")

        assert "1" in result and "Alice" not in result
        assert decode_calls.call_count == 1

    def test_process_single_csv_takes_data_over_file_content(self, csv_file, decode_calls):
        _, result = CSVTool._process_single_csv(csv_file, "head", {}, data=DECODED)

        assert "Alice" in result
        decode_calls.assert_not_called()
