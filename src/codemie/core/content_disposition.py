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

"""Content-Disposition header builder shared by file and hosted-application downloads."""

from urllib.parse import quote


def safe_disposition(filename: str, disposition: str = "attachment") -> str:
    """
    Build a Content-Disposition header with both an ASCII `filename` fallback
    (RFC 6266) and a `filename*` UTF-8 parameter (RFC 5987), since Starlette
    encodes headers as latin-1 and any non-ASCII filename would otherwise raise
    UnicodeEncodeError inside Response(). Backslash and forward slash are
    removed as path separators, quotes are escaped as quoted-pairs, and
    semicolons are replaced with underscores in the ASCII fallback only — the
    exact original name is preserved losslessly in filename*.

    `disposition` selects the disposition type ("attachment" by default,
    "inline" for content that must keep rendering in place).
    """
    if not filename:
        return disposition

    cleaned = "".join(ch for ch in filename if ch.isprintable() and ch not in ("/", "\\"))
    if not cleaned:
        return disposition

    if "." in cleaned:
        base, _, ext = cleaned.rpartition(".")
    else:
        base, ext = cleaned, ""

    ascii_base = base.encode("ascii", "ignore").decode("ascii").strip(" ")
    ascii_ext = ext if ext.isascii() else ""

    name_part = ascii_base if any(ch.isalnum() for ch in ascii_base) else "download"
    ascii_fallback = f"{name_part}.{ascii_ext}" if ascii_ext else name_part
    ascii_fallback = ascii_fallback.replace('"', '\\"').replace(";", "_")

    encoded = quote(cleaned, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'
