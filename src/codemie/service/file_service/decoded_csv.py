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

from __future__ import annotations

from codemie_tools.base.file_object import FileObject
from codemie_tools.file_analysis.csv.tools import is_csv_file

from codemie.service.file_service.shared_file_text import SharedFileText


def get_decoded_csv(file_objects: list[FileObject], shared: SharedFileText | None = None) -> dict[str, str]:
    """Return {filename: decoded_text} for CSV files. With a shared holder, each file is decoded once.

    A file is a CSV when CSVTool would accept it (`is_csv_file`).
    """
    result: dict[str, str] = {}
    for fo in file_objects:
        if not is_csv_file(fo):
            continue

        def decode(fo: FileObject = fo) -> str:
            return FileObject.to_string_content(fo.content)

        result[fo.name] = shared.get_or_compute((fo.owner, fo.name), decode) if shared else decode()
    return result
