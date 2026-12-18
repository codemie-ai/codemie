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

"""Tests of ``Utf8SafePlainTextConverter`` on the shared decode ladder (EPMCDME-16938, T3).

The converter hands its bytes to ``decode_text_bytes`` after the ``stream_info.charset`` step.
Each detector test wraps ``chardet.detect`` in ``codemie_tools.base.file_object``. The real
detector still runs. There is no timing assertion here.
"""

import importlib.util
import io
from pathlib import Path

import chardet
import pytest
from markitdown import StreamInfo

from codemie_tools.file_analysis.workers import utf8_safe_plain_text_converter
from codemie_tools.file_analysis.workers.markdown_workers import convert_file_to_markdown
from codemie_tools.file_analysis.workers.utf8_safe_plain_text_converter import Utf8SafePlainTextConverter

SAMPLES_PATH = Path(__file__).parents[2] / "base" / "encoding_samples.py"


def _load_samples():
    """Load ``encoding_samples.py`` by path (the test tree is run with ``--import-mode=importlib``)."""
    spec = importlib.util.spec_from_file_location("encoding_samples", SAMPLES_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


samples = _load_samples()
ONE_MIB = samples.ONE_MIB


@pytest.fixture
def detect_calls(monkeypatch):
    """Record the length of each ``chardet.detect`` input. The real detector still runs."""
    lengths: list[int] = []
    real_detect = chardet.detect

    def recording_detect(data, *args, **kwargs):
        lengths.append(len(data))
        return real_detect(data, *args, **kwargs)

    monkeypatch.setattr("codemie_tools.base.file_object.chardet.detect", recording_detect)
    return lengths


def _convert(data: bytes, charset: str | None = None) -> str:
    converter = Utf8SafePlainTextConverter()
    return converter.convert(io.BytesIO(data), StreamInfo(charset=charset)).markdown


def test_converter_module_has_no_charset_normalizer_call():
    assert not hasattr(utf8_safe_plain_text_converter, "from_bytes")


def test_utf8_bom_file_converts_to_text_without_bom_through_convert_file_to_markdown():
    text, data = samples.utf8_bom_russian()

    result = convert_file_to_markdown(data, "bom.md")

    assert not result.startswith("﻿")
    assert "Съешь же ещё этих мягких французских булок" in result


def test_unknown_charset_hint_falls_through_to_the_decode_ladder():
    text, data = samples.utf8_russian()
    assert _convert(data, charset="no-such-codec") == text


def test_utf8_bom_with_utf8_charset_hint_has_no_bom():
    text, data = samples.utf8_bom_russian()

    assert _convert(data, charset="utf-8") == text


def test_utf8_bom_without_charset_has_no_bom():
    text, data = samples.utf8_bom_russian()

    assert _convert(data) == text


def test_windows_1251_file_of_24_mb_equals_original(detect_calls):
    text, data = samples.windows_1251_russian_large()

    assert _convert(data) == text
    assert detect_calls
    assert max(detect_calls) <= ONE_MIB


def test_windows_1251_file_of_24_mb_with_ascii_charset_hint_equals_original(detect_calls):
    text, data = samples.windows_1251_russian_large()

    assert _convert(data, charset="ascii") == text
    assert max(detect_calls) <= ONE_MIB


def test_ascii_over_1mib_then_windows_1251_equals_original(detect_calls):
    text, data = samples.ascii_over_1mib_then_windows_1251()

    assert _convert(data) == text
    assert max(detect_calls) <= ONE_MIB


@pytest.mark.parametrize(
    "build_sample",
    [
        pytest.param(samples.utf16_le_ascii, id="utf-16-le-ascii-range"),
        pytest.param(samples.utf16_be_ascii, id="utf-16-be-ascii-range"),
        pytest.param(samples.utf16_le_latin1_range, id="utf-16-le-latin1-range"),
        pytest.param(samples.utf16_be_latin1_range, id="utf-16-be-latin1-range"),
    ],
)
def test_bom_less_utf16_equals_original(build_sample, detect_calls):
    text, data = build_sample()

    assert _convert(data) == text
    assert detect_calls == []


@pytest.mark.parametrize(
    "build_sample",
    [
        pytest.param(samples.utf8_russian, id="utf-8"),
        pytest.param(samples.utf8_bom_russian, id="utf-8-bom"),
        pytest.param(samples.utf16_le_bom_russian, id="utf-16-le-bom"),
        pytest.param(samples.utf8_russian_with_one_nul_over_1mib, id="utf-8-one-nul-over-1mib"),
    ],
)
def test_detector_is_not_called_for_valid_utf8_or_bom_marked_input(build_sample, detect_calls):
    text, data = build_sample()

    assert _convert(data) == text
    assert detect_calls == []


def test_undecodable_bytes_give_replacement_text_not_an_error():
    result = _convert(b"\x80\x81\x82\x83 text", charset="ascii")

    assert isinstance(result, str)
    assert "text" in result
