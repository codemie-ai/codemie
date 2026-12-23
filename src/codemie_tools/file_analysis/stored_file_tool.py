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

"""File Analysis for a document stored in the conversation workspace (for example a Jira attachment)."""

import zipfile

from langchain_core.tools import ToolException
from pydantic import BaseModel, Field

from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.generated_files import GeneratedFileSource
from codemie_tools.base.stored_file_types import (
    DEFAULT_MAX_UNCOMPRESSED_BYTES,
    ZipTooLarge,
    check_zip_uncompressed,
    lookup,
)
from codemie_tools.file_analysis.csv.tools import csv_preview
from codemie_tools.file_analysis.docx.models import QueryType as DocxQueryType
from codemie_tools.file_analysis.docx.tools import DocxTool
from codemie_tools.file_analysis.models import FileAnalysisConfig
from codemie_tools.file_analysis.pdf.tools import PDFTool, QueryType as PdfQueryType
from codemie_tools.file_analysis.pptx.tools import PPTXTool, QueryType as PptxQueryType
from codemie_tools.file_analysis.tool_vars import STORED_FILE_ANALYSIS_TOOL
from codemie_tools.file_analysis.xlsx.tools import XlsxTool

CSV_PREVIEW_ROWS = 50


class StoredFileAnalysisInput(BaseModel):
    path: str = Field(description="Workspace path of the stored file, exactly as the retrieval returned it.")
    sheet_names: list[str] | None = Field(
        default=None,
        description="Workbooks only (xlsx, xlsb): names of the sheets to read. Omit to read all visible sheets.",
    )
    filter_values: list[str] | None = Field(
        default=None,
        description=(
            "Workbooks only (xlsx, xlsb): keep only rows that contain ALL of these values in any cell. "
            "Omit to keep every row."
        ),
    )


def _check_uncompressed(content: bytes, max_bytes: int) -> None:
    """Refuse a zip-based document that really decompresses to more than the ceiling."""
    try:
        check_zip_uncompressed(content, max_bytes)
    except zipfile.BadZipFile as e:
        raise ToolException("The file is not a valid Office document.") from e
    except ZipTooLarge as e:
        raise ToolException("The file is too large (uncompressed content over the allowed limit).") from e


class StoredFileAnalysisTool(CodeMieTool):
    """Reads a stored document through the existing per-format File Analysis tools."""

    name: str = STORED_FILE_ANALYSIS_TOOL.name
    label: str = STORED_FILE_ANALYSIS_TOOL.label
    description: str = STORED_FILE_ANALYSIS_TOOL.description
    args_schema: type[BaseModel] = StoredFileAnalysisInput
    tokens_size_limit: int = 100_000
    generated_files: GeneratedFileSource | None = None
    # Injected by the host at tool assembly; the tools package never reads host settings.
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES

    def is_safe(self, args: dict) -> bool:
        del args  # read-only tool: safe for any arguments
        return True

    def execute(
        self,
        path: str,
        sheet_names: list[str] | None = None,
        filter_values: list[str] | None = None,
    ) -> str:
        if self.generated_files is None:
            raise ToolException("No conversation is available, so stored files cannot be read.")
        name, content = self.generated_files.read_stored(path)
        stored_type = lookup(name)
        if stored_type is None:
            raise ToolException(f"File type of '{name}' is not supported. Supported: pptx, docx, xlsx, xlsb, pdf, csv.")
        if stored_type.zip_based:
            _check_uncompressed(content, self.max_uncompressed_bytes)

        file_object = FileObject(name=name, mime_type=stored_type.mime, owner="", path=path, content=content)
        extension = name.rsplit(".", 1)[1].lower()
        return self._analyze(extension, file_object, sheet_names, filter_values)

    @staticmethod
    def _analyze(
        extension: str,
        file_object: FileObject,
        sheet_names: list[str] | None,
        filter_values: list[str] | None,
    ) -> str:
        analysis_config = FileAnalysisConfig(input_files=[file_object])
        if extension in ("xlsx", "xlsb"):
            return XlsxTool(config=analysis_config).execute(sheet_names=sheet_names, filter_values=filter_values)
        if extension == "pdf":
            return PDFTool(config=analysis_config).execute(pages=[], query=PdfQueryType.TEXT)
        if extension == "pptx":
            return PPTXTool(config=analysis_config).execute(slides=[], query=PptxQueryType.TEXT)
        if extension == "docx":
            return DocxTool(config=analysis_config).execute(query=DocxQueryType.TEXT)
        return csv_preview(file_object.string_content(), CSV_PREVIEW_ROWS)
