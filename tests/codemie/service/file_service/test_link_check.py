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

"""EPMCDME-16172: warn-only link check. Tokens are built with the real encoder (FileObject.to_encoded_url)."""

from unittest.mock import patch

import pytest

from codemie.service.file_service import link_check
from codemie.service.file_service.link_check import WARNING_MARKER, append_link_warning
from codemie_tools.base.file_object import FileObject

WARNING_LINE = (
    "Warning (link check): a file link in this answer differs from a file link produced by a tool in this "
    "conversation; it may not open."
)
OWNER = "workspace-7c2d0c4b-4ab7-41c7-850a-154a1b88ef8f"
OTHER_OWNER = "workspace-11111111-2222-3333-4444-555555555555"
NAME = "artifacts/03eec3baa68846c39c0e1536395bf4a6/report.json"
MIME = "application/json"


def _token(name: str = NAME, mime: str = MIME, owner: str = OWNER) -> str:
    return FileObject(name=name, mime_type=mime, owner=owner).to_encoded_url()


def _answer(token: str) -> str:
    return f"Here is the file: [report](sandbox:/v1/files/{token}) enjoy."


TOOL_TOKEN = _token()


def _undecodable_one_char_variant(token: str) -> str:
    """Deterministically pick a single-character edit of `token` that no longer decodes."""
    for index in range(len(token) // 2, len(token)):
        for replacement in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
            candidate = token[:index] + replacement + token[index + 1 :]
            if candidate != token and link_check._decode(candidate) is None:
                return candidate
    raise AssertionError("no undecodable variant found")


def _exists(*present: str):
    """A file_exists stub: a file exists when its name is one of `present`."""
    return lambda name, owner, mime: name in present


def test_marker_and_line_are_pinned() -> None:
    assert WARNING_MARKER == "Warning (link check):"
    assert link_check.WARNING_LINE == WARNING_LINE
    assert "sandbox:" not in WARNING_LINE


def test_changed_owner_same_name_and_type_warns() -> None:
    # Finding 1: a wholly different owner is far from the tool token, but name and type are equal.
    answer = _answer(_token(owner=OTHER_OWNER))

    result = append_link_warning(answer, [TOOL_TOKEN])

    assert result == answer + "\n\n" + WARNING_LINE
    assert result.count(WARNING_MARKER) == 1


def test_one_char_owner_change_warns() -> None:
    answer = _answer(_token(owner=OWNER[:-1] + "0"))
    assert append_link_warning(answer, [TOOL_TOKEN]) == answer + "\n\n" + WARNING_LINE


@pytest.mark.parametrize(
    "new_name",
    [
        "artifacts/03eec3baa68846c39c0e1536395bf4a6/reporq.json",
        "artifacts/03eec3baa68846c39c0e1536395bf4a6/reports.json",
        "artifacts/03eec3baa68846c39c0e1536395bf4a6/reprt.json",
        "artifacts/03eec3baa68846c39c0e1536395bf5a6/report.json",
    ],
    ids=["substitution", "insertion", "deletion", "path-char"],
)
def test_near_name_to_a_missing_file_warns(new_name) -> None:
    answer = _answer(_token(name=new_name))

    result = append_link_warning(answer, [TOOL_TOKEN], file_exists=_exists())

    assert result == answer + "\n\n" + WARNING_LINE


def test_near_name_to_an_existing_file_is_left_alone() -> None:
    # Finding 2: a link to a different file that really exists is not an altered link.
    other = "artifacts/03eec3baa68846c39c0e1536395bf4a6/report2.json"
    answer = _answer(_token(name=other))
    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=_exists(other)) == answer


def test_near_type_to_a_missing_file_warns() -> None:
    answer = _answer(_token(mime="application/jsoX"))
    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=_exists()) == answer + "\n\n" + WARNING_LINE


def test_near_name_without_an_existence_check_is_left_alone() -> None:
    answer = _answer(_token(name=NAME.replace("report", "reporq")))
    assert append_link_warning(answer, [TOOL_TOKEN]) == answer


def test_existence_probe_only_for_the_tool_links_owner() -> None:
    calls = []

    def exists(name, owner, mime):
        calls.append(owner)
        return False

    answer = _answer(_token(name=NAME.replace("report", "reporq"), owner=OTHER_OWNER))

    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=exists) == answer
    assert calls == []


def test_failing_existence_check_leaves_answer_unchanged() -> None:
    def exists(name, owner, mime):
        raise RuntimeError("storage down")

    answer = _answer(_token(name=NAME.replace("report", "reporq")))
    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=exists) == answer


def test_undecodable_near_match_warns_without_a_probe() -> None:
    token = _undecodable_one_char_variant(TOOL_TOKEN)
    answer = _answer(token)

    def exists(name, owner, mime):
        raise AssertionError("must not probe storage for an undecodable token")

    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=exists) == answer + "\n\n" + WARNING_LINE


def test_two_altered_links_still_one_line() -> None:
    answer = _answer(_token(owner=OTHER_OWNER)) + " " + _answer(_undecodable_one_char_variant(TOOL_TOKEN))

    result = append_link_warning(answer, [TOOL_TOKEN])

    assert result == answer + "\n\n" + WARNING_LINE


def test_identical_link_unchanged() -> None:
    answer = _answer(TOOL_TOKEN)
    assert append_link_warning(answer, [TOOL_TOKEN]) == answer


def test_unrelated_link_unchanged() -> None:
    answer = _answer(_token(name="other/a.txt", mime="text/plain", owner="someone-else"))
    assert append_link_warning(answer, [TOOL_TOKEN], file_exists=_exists()) == answer


def test_user_supplied_link_unchanged() -> None:
    token = _token(owner=OTHER_OWNER)
    answer = _answer(token)
    assert append_link_warning(answer, [TOOL_TOKEN], [token]) == answer


def test_data_uri_unchanged() -> None:
    answer = "![x](data:image/png;base64,iVBORw0KGgo=)"
    assert append_link_warning(answer, [TOOL_TOKEN]) == answer


def test_no_tool_link_unchanged() -> None:
    answer = _answer(_token(owner=OTHER_OWNER))
    assert append_link_warning(answer, []) == answer


def test_answer_without_links_unchanged() -> None:
    assert append_link_warning("plain text", [TOOL_TOKEN]) == "plain text"


@pytest.mark.parametrize("answer", [None, 42, ["a"], {"k": "v"}, b"bytes"])
def test_non_str_answer_returned_as_is(answer) -> None:
    assert append_link_warning(answer, [TOOL_TOKEN]) is answer


def test_raising_decode_returns_answer_unchanged() -> None:
    answer = _answer(_token(owner=OTHER_OWNER))
    with patch.object(link_check, "_decode", side_effect=RuntimeError("boom")):
        assert append_link_warning(answer, [TOOL_TOKEN]) == answer


def test_bounded_distance() -> None:
    assert link_check._bounded_distance("abc", "abc", 2) == 0
    assert link_check._bounded_distance("abc", "abd", 2) == 1
    assert link_check._bounded_distance("abc", "xyz", 2) == 3
    assert link_check._bounded_distance("abcdef", "ab", 2) == 3


def test_overlong_token_skipped() -> None:
    long_tool = "a" * 2049
    answer = _answer("a" * 2048 + "b")
    assert append_link_warning(answer, [long_tool]) == answer


def test_answer_links_capped_at_50() -> None:
    unrelated = _token(name="other/a.txt", mime="text/plain", owner="someone-else")
    altered = _token(owner=OTHER_OWNER)
    answer = " ".join(_answer(unrelated) for _ in range(50)) + " " + _answer(altered)
    assert append_link_warning(answer, [TOOL_TOKEN]) == answer


@pytest.mark.parametrize(
    ("read_side_effect", "expected"),
    [
        (None, True),
        (FileNotFoundError("missing"), False),
        (RuntimeError("storage down"), True),
    ],
    ids=["found", "missing", "inconclusive"],
)
def test_storage_file_exists(read_side_effect, expected) -> None:
    with patch("codemie.repository.repository_factory.FileRepositoryFactory") as factory:
        factory.return_value.get_current_repository.return_value.read_file.side_effect = read_side_effect

        assert link_check.storage_file_exists("a.json", OWNER, MIME) is expected
