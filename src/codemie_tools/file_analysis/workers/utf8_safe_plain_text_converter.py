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

"""UTF-8-safe override for MarkItDown's PlainTextConverter.

MarkItDown detects charset by reading only the first 4 KiB of the stream. When a
UTF-8 file starts with pure ASCII bytes, charset_normalizer may return 'ascii'.
PlainTextConverter then calls decode('ascii') on the full content, which raises
UnicodeDecodeError for any non-ASCII bytes (e.g. Cyrillic at position >4096).

This subclass keeps the charset step. When that step fails, it calls
``decode_text_bytes`` from ``codemie_tools.base.file_object``. That helper holds the one
decode ladder of the project: BOM, BOM-less UTF-16, strict UTF-8, a detector run on a
window of at most 1 MiB, and replacement decoding. A BOM never appears in the result.
"""

from __future__ import annotations

from typing import Any, BinaryIO

from markitdown import DocumentConverterResult, StreamInfo
from markitdown.converters import PlainTextConverter

from codemie_tools.base.file_object import decode_text_bytes

_BOM_CHAR = "\ufeff"


class Utf8SafePlainTextConverter(PlainTextConverter):
    """PlainTextConverter that handles UTF-8 Cyrillic content when charset detection returns 'ascii'."""

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        data = file_stream.read()

        if stream_info.charset:
            try:
                text = data.decode(stream_info.charset)
            except (UnicodeDecodeError, LookupError):
                pass  # Fall through to the shared decode ladder
            else:
                # A "utf-8" charset hint keeps the BOM as U+FEFF. Strip one.
                return DocumentConverterResult(markdown=text.removeprefix(_BOM_CHAR))

        return DocumentConverterResult(markdown=decode_text_bytes(data))
