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

"""Tests of the bounded decode ladder in ``codemie_tools.base.file_object`` (EPMCDME-16938, T2).

Each test wraps ``chardet.detect`` in the module under test. The real detector still runs.
The wrapper records the size of every detector input. There is no timing assertion here.
"""

import importlib.util
from pathlib import Path

import chardet
import pytest

from codemie_tools.base import file_object
from codemie_tools.base.file_object import FileObject


def _load_samples():
    """Load ``encoding_samples.py`` by path (the test tree is run with ``--import-mode=importlib``)."""
    path = Path(__file__).with_name("encoding_samples.py")
    spec = importlib.util.spec_from_file_location("encoding_samples", path)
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


# --- The detector is not called ---------------------------------------------------------------

NO_DETECTOR_CASES = [
    pytest.param(samples.utf8_russian, id="valid-utf-8"),
    pytest.param(samples.utf8_russian_with_one_nul_over_1mib, id="valid-utf-8-one-nul-over-1mib"),
    pytest.param(samples.utf8_bom_russian, id="utf-8-bom"),
    pytest.param(samples.utf16_le_bom_russian, id="utf-16-le-bom"),
    pytest.param(samples.utf16_be_bom_russian, id="utf-16-be-bom"),
    pytest.param(samples.utf32_le_bom_russian, id="utf-32-le-bom"),
    pytest.param(samples.utf32_be_bom_russian, id="utf-32-be-bom"),
    pytest.param(samples.utf16_le_ascii, id="utf-16-le-no-bom-ascii-range"),
    pytest.param(samples.utf16_be_ascii, id="utf-16-be-no-bom-ascii-range"),
    pytest.param(samples.utf16_le_latin1_range, id="utf-16-le-no-bom-latin1-range"),
    pytest.param(samples.utf16_be_latin1_range, id="utf-16-be-no-bom-latin1-range"),
    pytest.param(samples.utf16_le_cyrillic, id="utf-16-le-no-bom-cyrillic"),
    pytest.param(samples.utf16_be_cyrillic, id="utf-16-be-no-bom-cyrillic"),
]


@pytest.mark.parametrize("build_sample", NO_DETECTOR_CASES)
def test_decode_text_bytes_equals_original_without_calling_detector(build_sample, detect_calls):
    text, data = build_sample()

    assert file_object.decode_text_bytes(data) == text
    assert detect_calls == []


@pytest.mark.parametrize("build_sample", NO_DETECTOR_CASES)
def test_to_string_content_equals_original_without_calling_detector(build_sample, detect_calls):
    text, data = build_sample()

    assert FileObject.to_string_content(data) == text
    assert detect_calls == []


def test_decode_text_bytes_accepts_bytearray(detect_calls):
    text, data = samples.utf16_le_bom_russian()

    assert file_object.decode_text_bytes(bytearray(data)) == text
    assert detect_calls == []


# --- The detector input is bounded ------------------------------------------------------------


def test_large_windows_1251_file_is_detected_once_on_a_bounded_window(detect_calls):
    text, data = samples.windows_1251_russian_large()
    assert len(data) > 20 * ONE_MIB

    assert FileObject.to_string_content(data) == text
    assert len(detect_calls) == 1
    assert detect_calls[0] <= ONE_MIB


def test_ascii_then_windows_1251_converts_correctly_on_a_bounded_window(detect_calls):
    text, data = samples.ascii_over_1mib_then_windows_1251()

    assert FileObject.to_string_content(data) == text
    assert len(detect_calls) == 1
    assert detect_calls[0] <= ONE_MIB


def test_detector_window_starts_at_first_non_ascii_byte(detect_calls):
    text, data = samples.ascii_over_1mib_then_windows_1251()
    first_non_ascii = len(text) - len(samples.russian_text())

    assert file_object.decode_text_bytes(data) == text
    assert detect_calls == [len(data) - first_non_ascii]


def test_sparse_early_accents_then_ascii_then_dense_windows_1251(detect_calls):
    text, data = samples.sparse_early_accents_then_ascii_then_dense_windows_1251()

    assert FileObject.to_string_content(data) == text
    assert all(length <= ONE_MIB for length in detect_calls)


# --- Ladder edges -----------------------------------------------------------------------------


def test_single_stray_nul_does_not_signal_utf_16(detect_calls):
    text = samples.russian_text() + "\x00" + samples.russian_text()
    data = text.encode("windows-1251")

    assert FileObject.to_string_content(data) == text
    assert len(detect_calls) == 1


def test_nul_signal_with_invalid_utf_16_continues_down_the_ladder(detect_calls):
    # Odd-parity NULs look like UTF-16 LE, but a lone high surrogate makes the strict decode fail.
    data = b"a\x00" * 200 + b"\x00\xd8" + b"b\x00" * 200
    assert len(data) % 2 == 0

    result = file_object.decode_text_bytes(data)

    assert isinstance(result, str)
    assert len(detect_calls) == 1


def test_detector_without_encoding_falls_back_to_utf_8_with_replacement(monkeypatch):
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": None, "confidence": 0.0},
    )
    data = b"abc \xff\xfe def"

    assert file_object.decode_text_bytes(data) == "abc �� def"


def test_detector_encoding_that_fails_falls_back_to_utf_8_with_replacement(monkeypatch):
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": "ascii", "confidence": 1.0},
    )
    data = b"abc \xff def"

    assert file_object.decode_text_bytes(data) == "abc � def"


def test_empty_bytes_decode_to_empty_string(detect_calls):
    assert file_object.decode_text_bytes(b"") == ""
    assert detect_calls == []


# --- Review fixes (MR 5121) -------------------------------------------------------------------


def test_one_unmappable_byte_keeps_the_rest_of_the_detected_text(monkeypatch):
    text = samples.russian_text()
    data = text.encode("windows-1251") + b"\x98" + text.encode("windows-1251")
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": "windows-1251", "confidence": 0.9},
    )

    result = file_object.decode_text_bytes(data)

    assert result == text + "�" + text


def test_replacement_is_logged_with_encoding_confidence_and_size(monkeypatch, mocker):
    warning = mocker.patch.object(file_object.logger, "warning")
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": "windows-1251", "confidence": 0.75},
    )
    data = b"\xcf\xf0\xe8\xe2\xe5\xf2 \x98 \xec\xe8\xf0"

    file_object.decode_text_bytes(data)

    warning.assert_called_once()
    assert warning.call_args.args[1:] == ("windows-1251", 0.75, len(data))


def test_utf_8_replacement_fallback_is_logged(monkeypatch, mocker):
    warning = mocker.patch.object(file_object.logger, "warning")
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": None, "confidence": 0.0},
    )

    file_object.decode_text_bytes(b"abc \xff def")

    warning.assert_called_once()
    assert "UTF-8 with replacement" in warning.call_args.args[0]


def test_clean_decode_logs_nothing(detect_calls, mocker):
    warning = mocker.patch.object(file_object.logger, "warning")
    _, data = samples.windows_1251_russian()

    file_object.decode_text_bytes(data)

    warning.assert_not_called()


def test_iso_2022_jp_is_decoded_not_left_as_escape_sequences():
    text, data = samples.iso_2022_jp_japanese()
    data.decode("ascii")  # every byte is ASCII, so strict UTF-8 alone would accept it

    assert FileObject.to_string_content(data) == text


def test_plain_utf8_with_a_stray_escape_marker_is_not_sent_to_iso_2022():
    data = "colour: \x1b$ red, café".encode("utf-8")

    assert file_object.decode_text_bytes(data) == "colour: \x1b$ red, café"


@pytest.mark.parametrize(
    ("build_sample", "wrong"),
    [
        (samples.lone_e9_then_ascii_then_windows_1251, "é"),
        (samples.lone_e9_then_ascii_then_latin_1, "й"),
    ],
)
def test_sparse_opening_then_over_1mib_ascii_decodes_to_the_original_for_both_codecs(build_sample, wrong, detect_calls):
    text, data = build_sample()

    result = file_object.decode_text_bytes(data)

    assert result == text
    assert wrong not in result
    assert all(length <= ONE_MIB for length in detect_calls)


def test_detector_sample_is_spread_over_the_file_and_bounded():
    _, data = samples.lone_e9_then_ascii_then_windows_1251()
    sample = file_object._detection_sample(data, 0)

    assert len(sample) <= ONE_MIB
    assert sample.endswith(data[-100:])


# --- Budget, sampling edges, logging (MR 5121 verification) -----------------------------------


def test_utf_8_fallback_log_carries_encoding_confidence_and_size(monkeypatch, mocker):
    warning = mocker.patch.object(file_object.logger, "warning")
    monkeypatch.setattr(
        "codemie_tools.base.file_object.chardet.detect",
        lambda data, *args, **kwargs: {"encoding": "nope-codec", "confidence": 0.42},
    )
    data = b"abc \xff def"

    file_object.decode_text_bytes(data)

    assert warning.call_args.args[1:] == ("nope-codec", 0.42, len(data))


def test_iso_2022_path_alone_stays_within_the_detector_budget(detect_calls):
    text, data = samples.iso_2022_jp_japanese()

    assert file_object.decode_text_bytes(data) == text
    assert sum(detect_calls) <= ONE_MIB


def test_ascii_with_escape_marker_is_not_detected_twice(detect_calls):
    data = b"plain ascii \x1b$ not iso\n" * 50

    assert file_object.decode_text_bytes(data) == data.decode("ascii")
    assert sum(detect_calls) <= ONE_MIB


def test_non_ascii_file_with_escape_marker_uses_one_detector_call(detect_calls):
    text = samples.russian_text() + " \x1b$ " + samples.russian_text()
    data = text.encode("windows-1251")

    assert file_object.decode_text_bytes(data) == text
    assert len(detect_calls) == 1
    assert sum(detect_calls) <= ONE_MIB


@pytest.mark.parametrize("size", [ONE_MIB - 1, ONE_MIB, ONE_MIB + 1, 3 * ONE_MIB + 12345])
def test_detection_sample_never_exceeds_the_window(size):
    data = b"\xe9" + b"a" * (size - 2) + b"\xe9"

    for start in (0, 1, size // 2):
        assert len(file_object._detection_sample(data, start)) <= ONE_MIB


def test_detection_sample_of_dense_non_ascii_is_exactly_the_window():
    data = b"\xe9" * (10 * ONE_MIB)

    assert len(file_object._detection_sample(data, 0)) == ONE_MIB


def test_detection_sample_handles_bytearray_and_text_only_at_the_very_end():
    data = bytearray(b"a" * (4 * ONE_MIB) + b"\xe9\xe9\xe9")

    sample = file_object._detection_sample(data, 4 * ONE_MIB)

    assert sample == b"\xe9\xe9\xe9"
    assert file_object._detection_sample(data, 0).endswith(b"\xe9\xe9\xe9")


def test_detection_sample_of_all_ascii_tail_stops_without_error():
    data = b"\xe9" + b"a" * (4 * ONE_MIB)

    sample = file_object._detection_sample(data, 0)

    assert sample.startswith(b"\xe9") and len(sample) <= ONE_MIB


def test_valid_utf_8_never_reaches_the_detector(detect_calls):
    data = ("héllo wörld " * 100000).encode("utf-8")

    assert file_object.decode_text_bytes(data) == "héllo wörld " * 100000
    assert detect_calls == []
