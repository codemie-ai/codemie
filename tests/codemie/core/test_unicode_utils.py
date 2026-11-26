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

from codemie.core.unicode_utils import replace_lone_surrogates, sanitize_surrogates

BOOK = chr(0x1F4DA)
REPL = chr(0xFFFD)
LONE = chr(0xD83D)
PAIR = chr(0xD83D) + chr(0xDCDA)


def test_lone_surrogate_replaced():
    result = replace_lone_surrogates("a" + LONE + "b")
    result.encode("utf-8")
    assert result == "a" + REPL + "b"


def test_valid_pair_repaired():
    result = replace_lone_surrogates(PAIR)
    result.encode("utf-8")
    assert result == BOOK


def test_valid_emoji_unchanged():
    result = replace_lone_surrogates(BOOK)
    result.encode("utf-8")
    assert result == BOOK


def test_sanitize_recurses_values():
    result = sanitize_surrogates({"k": [LONE, 1, None], "t": (PAIR,)})
    result["k"][0].encode("utf-8")
    result["t"][0].encode("utf-8")
    assert result == {"k": [REPL, 1, None], "t": (BOOK,)}
    assert isinstance(result["t"], tuple)


def test_dict_keys_untouched():
    result = sanitize_surrogates({LONE: LONE})
    assert list(result.keys()) == [LONE]
    assert result[LONE] == REPL
