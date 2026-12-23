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

import csv
import logging
import warnings
from io import StringIO
from typing import Type, Optional, Dict, Any, Tuple, Union, List

import clevercsv
import pandas as pd
from pydantic import BaseModel, Field

from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.base.constants import SOURCE_DOCUMENT_KEY, SOURCE_FIELD_KEY, FILE_CONTENT_FIELD_KEY
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.file_tool_mixin import FileToolMixin
from codemie_tools.file_analysis.models import FileAnalysisConfig
from codemie_tools.file_analysis.tool_vars import CSV_TOOL

logger = logging.getLogger(__name__)

CSV_MIME_TYPES = ['text/csv']
CSV_EXTENSIONS = ['.csv']


def is_csv_file(file_object: FileObject) -> bool:
    """True for the files CSVTool accepts: a CSV mime type, or a CSV extension when the mime type differs."""
    return file_object.mime_type in CSV_MIME_TYPES or file_object.name.lower().endswith(tuple(CSV_EXTENSIONS))


# Pandas DataFrame/Series methods the LLM is allowed to invoke.
# Excludes eval, query, pipe, apply, applymap, map, transform, agg and any
# file-writing methods — all of which execute arbitrary Python or write to disk.
SAFE_PANDAS_METHODS = frozenset(
    {
        "head",
        "tail",
        "sample",
        "describe",
        "info",
        "sum",
        "mean",
        "median",
        "std",
        "var",
        "min",
        "max",
        "count",
        "nunique",
        "value_counts",
        "quantile",
        "mode",
        "skew",
        "kurt",
        "kurtosis",
        "corr",
        "cov",
        "sort_values",
        "sort_index",
        "nlargest",
        "nsmallest",
        "rank",
        "dropna",
        "fillna",
        "isnull",
        "notnull",
        "isna",
        "notna",
        "duplicated",
        "drop_duplicates",
        "drop",
        "filter",
        "rename",
        "reset_index",
        "abs",
        "round",
        "clip",
        "diff",
        "pct_change",
        "cumsum",
        "cumprod",
        "cummax",
        "cummin",
        "idxmin",
        "idxmax",
        "any",
        "all",
        "unique",
        "to_string",
        "to_markdown",
        "to_dict",
    }
)


def get_csv_delimiter(data: str, length_to_sniff: int) -> str:
    """Get the delimiter of the CSV file."""
    dialect = clevercsv.Sniffer().sniff(data[:length_to_sniff])
    return dialect.delimiter


def _rows_with_values_past_header(data: str, delimiter: str, width: int) -> int:
    reader = csv.reader(StringIO(data), delimiter=delimiter)
    next(reader, None)
    return sum(1 for row in reader if any(row[width:]))


def csv_preview(data: str, rows: int) -> str:
    """The first ``rows`` rows with every column and every cell value in full; the note states the row counts."""
    delimiter = get_csv_delimiter(data, 128)
    # Without index_col=False, a row one field wider than the header makes pandas use the first column as the index.
    # pandas cuts fields past the header silently, so the values it drops are counted below.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pd.errors.ParserWarning)
        df = pd.read_csv(StringIO(data), sep=delimiter, engine="python", index_col=False)
    shown = df.head(rows)
    note = (
        f"Showing the first {len(shown)} of {len(df)} rows, with all {len(df.columns)} columns "
        "and cell values in full."
    )
    cut = _rows_with_values_past_header(data, delimiter, len(df.columns))
    if cut:
        note += f" {cut} row(s) had values beyond the {len(df.columns)} columns; those values are not shown."
    return f"{note}\n{shown.to_csv(index=False)}"


class Input(BaseModel):
    method_name: str = Field(
        description=(
            "Pandas DataFrame or Series method to call. Allowed methods: " + ", ".join(sorted(SAFE_PANDAS_METHODS))
        )
    )
    method_args: dict = Field(description="Pandas dataframe arguments to be passed to the method", default={})
    column: Optional[str] = Field(description="Column to be used for the operation", default=None)


class CSVTool(CodeMieTool, FileToolMixin):
    """Tool for working with data from CSV files."""

    args_schema: Type[BaseModel] = Input
    name: str = CSV_TOOL.name
    label: str = CSV_TOOL.label
    description: str = CSV_TOOL.description
    config: FileAnalysisConfig

    def is_safe(self, args: dict) -> bool:
        return True

    def __init__(self, config: FileAnalysisConfig) -> None:
        """
        Initialize the CSVTool with configuration containing CSV files.

        Args:
            config: FileAnalysisConfig with input_files
        """
        super().__init__(config=config)

    def _get_supported_mime_types(self) -> Optional[List[str]]:
        """
        Get list of supported mime types for CSV processing.

        Returns:
            List of CSV mime types
        """
        return CSV_MIME_TYPES

    def _get_supported_extensions(self) -> Optional[List[str]]:
        """
        Get list of supported file extensions for CSV processing.

        Returns:
            List of CSV file extensions
        """
        return CSV_EXTENSIONS

    @staticmethod
    def _process_single_csv(
        file_object: FileObject,
        method_name: str,
        method_args: Dict[str, Any],
        column: Optional[str] = None,
        data: str | None = None,
    ) -> Tuple[str, Union[str, pd.DataFrame]]:
        """Process a single CSV file and return its processed content"""
        if method_name not in SAFE_PANDAS_METHODS:
            return file_object.name, (
                f"Error processing {file_object.name}: "
                f"Method '{method_name}' is not allowed. "
                f"Allowed methods: {', '.join(sorted(SAFE_PANDAS_METHODS))}"
            )

        try:
            if data is None:
                data = file_object.string_content()
            df = pd.read_csv(StringIO(data), sep=get_csv_delimiter(data, 128), on_bad_lines='skip')
            logger.debug(
                f"Processing CSV file '{file_object.name}'. "
                f"MethodName: {method_name}, "
                f"MethodArgs:{method_args}. "
                f"Column: {column}. "
                f"DataFrame: {df}"
            )
            if column:
                if column not in df.columns:
                    return file_object.name, f"Error: Column '{column}' not found in file {file_object.name}"
                col = df[column]
                result = getattr(col, method_name)
            else:
                result = getattr(df, method_name)

            result = result(**method_args) if len(method_args) else result()

            result = str(result)
            logger.debug(f"Processing CSV '{file_object.name}' completed. Result: {result}")
            return file_object.name, result
        except Exception as e:
            return file_object.name, f"Error processing {file_object.name}: {str(e)}"

    def execute(self, method_name: str, method_args=None, column: Optional[str] = None):
        if method_args is None:
            method_args = {}

        # Get supported CSV files from config (automatically filters by mime type)
        files = self._get_supported_files()

        if not files:
            raise ValueError(f"{self.name} requires at least one file to process.")

        # Process multiple files with formatted output for each
        result = []
        for file_object in files:
            _, file_content = self._process_single_csv(
                file_object,
                method_name,
                method_args,
                column,
                data=self.config.decoded_content.get(file_object.name),
            )
            result.append(f"\n{SOURCE_DOCUMENT_KEY}\n")
            result.append(f"{SOURCE_FIELD_KEY} {file_object.name}\n")
            result.append(f"{FILE_CONTENT_FIELD_KEY} \n{file_content}\n")

        return "\n\n".join(result)
