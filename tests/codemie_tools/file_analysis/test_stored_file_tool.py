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

import io
import zipfile
from pathlib import Path

import openpyxl
import pytest
from docx import Document
from langchain_core.tools import ToolException
from pptx import Presentation

from codemie_tools.file_analysis.csv.tools import csv_preview
from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

SAMPLES = Path(__file__).parent / "samples"
XLSB_SAMPLE = Path(__file__).parents[2] / "codemie" / "datasource" / "loader" / "fixtures" / "xlsb" / "sample.xlsb"


class FakeSource:
    """Stands in for the conversation-bound reader: path -> bytes."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.reads: list[str] = []

    def list_generated(self):
        return []

    def read_generated(self, info):
        raise AssertionError("not used")

    def read_stored(self, path: str):
        self.reads.append(path)
        if path not in self.files:
            raise ToolException(f"File '{path}' was not found.")
        return path.rsplit("/", 1)[-1], self.files[path]


def _xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Region", "Amount"])
    ws.append(["North", 1234])
    ws2 = wb.create_sheet("Notes")
    ws2.append(["Owner"])
    ws2.append(["Alice"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _docx() -> bytes:
    doc = Document()
    doc.add_paragraph("Quarterly report paragraph")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _pptx() -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "Roadmap slide title"
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def _tool(files: dict[str, bytes]) -> tuple[StoredFileAnalysisTool, FakeSource]:
    source = FakeSource(files)
    return StoredFileAnalysisTool(generated_files=source), source


def test_tool_name_and_schema():
    tool, _ = _tool({})
    assert tool.name == "stored_file_analysis"
    assert set(tool.args_schema.model_fields) == {"path", "sheet_names", "filter_values"}


def test_xlsx_sheet_names_limits_output_to_the_chosen_sheet():
    tool, _ = _tool({"attachments/14/budget.xlsx": _xlsx()})
    out = tool.invoke({"path": "attachments/14/budget.xlsx", "sheet_names": ["Notes"]})
    assert "Alice" in out
    assert "North" not in out


def test_xlsx_filter_values_keeps_only_matching_rows():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Region", "Amount"])
    ws.append(["North", 1])
    ws.append(["South", 2])
    out_bytes = io.BytesIO()
    wb.save(out_bytes)
    tool, _ = _tool({"attachments/15/regions.xlsx": out_bytes.getvalue()})

    out = tool.invoke({"path": "attachments/15/regions.xlsx", "filter_values": ["South"]})

    assert "South" in out
    assert "North" not in out


def test_csv_values_past_the_header_are_counted_in_the_preview_note():
    data = b"a,b,c\n1,2,3\n4,5\n6,7,8,9,10\n11,12,13\n"
    tool, _ = _tool({"attachments/16/bad.csv": data})

    out = tool.invoke({"path": "attachments/16/bad.csv"})

    assert "first 4 of 4 rows" in out
    assert "1 row(s) had values beyond the 3 columns" in out
    assert "6,7,8" in out
    assert "11" in out


def test_xlsx_lists_sheets_columns_and_values():
    tool, _ = _tool({"attachments/1/budget.xlsx": _xlsx()})
    out = tool.invoke({"path": "attachments/1/budget.xlsx"})
    for expected in ("Budget", "Notes", "Region", "Amount", "North", "1234", "Alice"):
        assert expected in out


def test_docx_returns_text():
    tool, _ = _tool({"attachments/2/report.docx": _docx()})
    assert "Quarterly report paragraph" in tool.invoke({"path": "attachments/2/report.docx"})


def test_pptx_returns_text():
    tool, _ = _tool({"attachments/3/deck.pptx": _pptx()})
    assert "Roadmap slide title" in tool.invoke({"path": "attachments/3/deck.pptx"})


def test_pdf_returns_text():
    tool, _ = _tool({"attachments/4/sample.pdf": (SAMPLES / "sample.pdf").read_bytes()})
    out = tool.invoke({"path": "attachments/4/sample.pdf"})
    assert isinstance(out, str) and out.strip()


def test_csv_returns_rows():
    tool, _ = _tool({"attachments/5/data.csv": b"city,pop\nOslo,700000\nBergen,285000\n"})
    out = tool.invoke({"path": "attachments/5/data.csv"})
    assert "city" in out and "Oslo" in out and "Bergen" in out


def test_wide_csv_keeps_every_column_and_full_cell_value():
    headers = [f"Field{i}" for i in range(12)]
    long_cell = "L" * 90
    values = [long_cell] + [f"v{i}" for i in range(1, 12)]
    tool, _ = _tool({"attachments/12/wide.csv": (",".join(headers) + "\n" + ",".join(values) + "\n").encode()})

    out = tool.invoke({"path": "attachments/12/wide.csv"})

    for header in headers:
        assert header in out
    assert long_cell in out
    assert "..." not in out


def test_csv_preview_states_its_row_cap_and_total():
    rows = "\n".join(f"item{i},{i}" for i in range(60))
    tool, _ = _tool({"attachments/13/long.csv": f"name,value\n{rows}\n".encode()})

    out = tool.invoke({"path": "attachments/13/long.csv"})

    assert "first 50 of 60 rows" in out
    assert "item49," in out
    assert "item50," not in out


def test_csv_preview_keeps_columns_when_every_row_ends_with_a_comma():
    data = "Issue key,Summary,Status,Assignee\nA-1,Task number 1,Open,User1,\nA-2,Task 2,Done,User2,\n"

    out = csv_preview(data, 50).replace("\r\n", "\n")

    assert "Issue key,Summary,Status,Assignee\nA-1,Task number 1,Open,User1\nA-2,Task 2,Done,User2\n" in out
    assert "malformed" not in out
    assert "beyond" not in out


def test_csv_preview_keeps_columns_when_only_the_first_row_has_an_extra_field():
    data = "Issue key,Summary,Status,Assignee\nA-1,Task number 1,Open,User1,\nA-2,Task 2,Done,User2\n"

    out = csv_preview(data, 50).replace("\r\n", "\n")

    assert "A-1,Task number 1,Open,User1\nA-2,Task 2,Done,User2\n" in out
    assert "beyond" not in out


def test_csv_preview_reports_values_cut_from_rows_wider_than_the_header():
    data = "Issue key,Summary,Status,Assignee\nA-1,Task 1,Open,User1\nA-2,Task 2,Done,User2,extra,more\n"

    out = csv_preview(data, 50).replace("\r\n", "\n")

    assert "A-2,Task 2,Done,User2\n" in out
    assert "1 row(s) had values beyond the 4 columns" in out


@pytest.mark.skipif(not XLSB_SAMPLE.exists(), reason="real xlsb fixture missing")
def test_xlsb_returns_workbook_text():
    tool, _ = _tool({"attachments/6/sample.xlsb": XLSB_SAMPLE.read_bytes()})
    out = tool.invoke({"path": "attachments/6/sample.xlsb"})
    assert "Data" in out


def test_extension_is_case_insensitive():
    tool, _ = _tool({"attachments/7/DATA.CSV": b"a,b\n1,2\n"})
    assert "a" in tool.invoke({"path": "attachments/7/DATA.CSV"})


def test_unsupported_extension_is_refused():
    tool, _ = _tool({"attachments/8/old.xls": _xlsx()})
    assert "not supported" in tool.invoke({"path": "attachments/8/old.xls"})


def test_reader_refusal_propagates():
    tool, _ = _tool({})
    assert "was not found" in tool.invoke({"path": "attachments/9/missing.csv"})


def test_over_uncompressed_ceiling_is_refused_before_parsing(mocker):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/big.xml", b"0" * 200_000)
    parse = mocker.patch("codemie_tools.file_analysis.stored_file_tool.XlsxTool.execute")
    tool, _ = _tool({"attachments/10/bomb.xlsx": payload.getvalue()})
    tool.max_uncompressed_bytes = 1000
    assert "too large" in tool.invoke({"path": "attachments/10/bomb.xlsx"})
    parse.assert_not_called()


def test_output_is_bounded_by_tool_token_limit():
    rows = "\n".join(f"row{i},{'x' * 50}" for i in range(5000))
    tool, _ = _tool({"attachments/11/big.csv": f"name,val\n{rows}\n".encode()})
    tool.tokens_size_limit = 200
    out = tool.invoke({"path": "attachments/11/big.csv"})
    assert len(out) < 5000


def test_tool_metadata_describes_paths_and_types():
    from codemie_tools.file_analysis.tool_vars import STORED_FILE_ANALYSIS_TOOL

    assert "attachments/<id>/<uuid>/<name>" in STORED_FILE_ANALYSIS_TOOL.description
    assert "exactly as the retrieval returned it" in STORED_FILE_ANALYSIS_TOOL.description
    assert "pptx, docx, xlsx, xlsb, pdf, csv" in STORED_FILE_ANALYSIS_TOOL.description


def test_tool_metadata_does_not_claim_query_selects_workbook_content():
    from codemie_tools.file_analysis.tool_vars import STORED_FILE_ANALYSIS_TOOL

    assert "query" not in STORED_FILE_ANALYSIS_TOOL.description


@pytest.mark.parametrize(
    "module",
    [
        "codemie_tools.file_analysis.stored_file_tool",
        "codemie_tools.base.stored_file_types",
        "codemie_tools.base.generated_files",
    ],
)
def test_stored_file_tooling_has_no_host_package_imports(module):
    """The tools package takes its policy as supplied fields; it never imports the host `codemie` package."""
    import ast
    import importlib

    tree = ast.parse(Path(importlib.import_module(module).__file__).read_text(encoding="utf-8"))
    imported = [
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    ]
    assert not [m for m in imported if m and (m == "codemie" or m.startswith("codemie."))]


def test_uncompressed_limit_is_the_injected_value():
    content = _xlsx()
    tool = StoredFileAnalysisTool(
        generated_files=FakeSource({"attachments/1/a.xlsx": content}), max_uncompressed_bytes=10
    )

    with pytest.raises(ToolException, match="too large"):
        tool.execute(path="attachments/1/a.xlsx")
