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

"""Characterization tests of ``FileObject.to_string_content`` per encoding (EPMCDME-16938, AC7).

These tests were written on the code BEFORE the bounded decode ladder (T2) and record what it did.
The "Before T2" column is the result before T2. After T2 every case passes.

AC7 record: chardet 5.2.0, whole-buffer ``chardet.detect`` on each fixture, and the result of
``to_string_content`` on the unchanged code. Sample builders live in ``encoding_samples.py``.

| Fixture                                    | chardet 5.2.0 name (confidence) | Before T2    |
|--------------------------------------------|---------------------------------|--------------|
| UTF-8, Russian                             | utf-8 (0.99)                    | pass         |
| UTF-8 BOM, Russian                         | UTF-8-SIG (1.00)                | pass         |
| UTF-16 LE BOM, Russian                     | UTF-16 (1.00)                   | pass         |
| UTF-16 BE BOM, Russian                     | UTF-16 (1.00)                   | pass         |
| Windows-1251, Russian                      | windows-1251 (0.99)             | pass         |
| Latin-1, French                            | ISO-8859-1 (0.72)               | pass         |
| BOM-less UTF-16 LE, ASCII range            | utf-16le (0.85)                 | pass         |
| BOM-less UTF-16 BE, ASCII range            | utf-16be (0.85)                 | pass         |
| BOM-less UTF-16 LE, Latin-1 range          | utf-16le (0.85)                 | pass         |
| BOM-less UTF-16 BE, Latin-1 range          | utf-16be (0.85)                 | pass         |
| BOM-less UTF-16 LE, Cyrillic with spaces   | ascii (1.00)                    | pass (T2)    |
| BOM-less UTF-16 BE, Cyrillic with spaces   | ascii (1.00)                    | pass (T2)    |
| UTF-8 with one NUL, over 1 MiB             | utf-8 (0.99)                    | pass         |
| ASCII over 1 MiB, then Windows-1251        | windows-1251 (0.99)             | pass         |
| Sparse early Cyrillic, over 1 MiB of ASCII,| windows-1251 (0.99)             | pass         |
| then dense Windows-1251                    |                                 |              |

Notes on the table:
- The UTF-16 BOM-less Cyrillic cases failed before T2 because chardet names them "ascii". The
  ASCII decode fails, and the code then fell back to UTF-8 with replacement characters. T2 fixes
  them with the alternating-NUL check, so they are plain passing cases now.
- The over-1-MiB cases passed before T2 because the detector read the whole buffer. They guard the
  bounded 1 MiB window of T2: after T2 the detector sees only a window, and the result must stay
  correct. The AC3 checks (the detector is not called for valid UTF-8 or a BOM) belong to T2.
"""

import importlib.util
from pathlib import Path

import pytest

from codemie_tools.base.file_object import FileObject


def _load_samples():
    """Load ``encoding_samples.py`` by path (the test tree is run with ``--import-mode=importlib``)."""
    path = Path(__file__).with_name("encoding_samples.py")
    spec = importlib.util.spec_from_file_location("encoding_samples", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


samples = _load_samples()

# Encodings that pass today. They must stay green.
PASSING_ENCODINGS = [
    pytest.param(samples.utf8_russian, id="utf-8-russian"),
    pytest.param(samples.utf8_french, id="utf-8-french"),
    pytest.param(samples.utf8_bom_russian, id="utf-8-bom"),
    pytest.param(samples.utf16_le_bom_russian, id="utf-16-le-bom"),
    pytest.param(samples.utf16_be_bom_russian, id="utf-16-be-bom"),
    pytest.param(samples.windows_1251_russian, id="windows-1251"),
    pytest.param(samples.latin_1_french, id="latin-1"),
]

# Cases the code before T2 could get wrong. T2 fixed all of them.
EDGE_CASES = [
    pytest.param(samples.utf16_le_ascii, id="utf-16-le-no-bom-ascii-range"),
    pytest.param(samples.utf16_be_ascii, id="utf-16-be-no-bom-ascii-range"),
    pytest.param(samples.utf16_le_latin1_range, id="utf-16-le-no-bom-latin1-range"),
    pytest.param(samples.utf16_be_latin1_range, id="utf-16-be-no-bom-latin1-range"),
    pytest.param(samples.utf16_le_cyrillic, id="utf-16-le-no-bom-cyrillic-with-spaces"),
    pytest.param(samples.utf16_be_cyrillic, id="utf-16-be-no-bom-cyrillic-with-spaces"),
    pytest.param(samples.utf8_russian_with_one_nul_over_1mib, id="utf-8-one-nul-over-1mib"),
    pytest.param(samples.ascii_over_1mib_then_windows_1251, id="ascii-over-1mib-then-windows-1251"),
    pytest.param(
        samples.sparse_early_accents_then_ascii_then_dense_windows_1251,
        id="sparse-early-accents-then-1mib-ascii-then-dense-windows-1251",
    ),
]


@pytest.mark.parametrize("build_sample", PASSING_ENCODINGS)
def test_to_string_content_decodes_encoding_to_original_text(build_sample):
    text, data = build_sample()

    assert FileObject.to_string_content(data) == text


@pytest.mark.parametrize("build_sample", EDGE_CASES)
def test_to_string_content_decodes_edge_case_to_original_text(build_sample):
    text, data = build_sample()

    assert FileObject.to_string_content(data) == text


def test_to_string_content_returns_str_input_unchanged():
    text = samples.russian_text()

    assert FileObject.to_string_content(text) is text
