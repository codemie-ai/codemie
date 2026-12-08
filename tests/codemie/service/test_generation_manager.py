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

"""``GenerationManager.abort`` by request (a server-side turn stops its own generation) and with requests skipped."""

from __future__ import annotations

from codemie.core.thread import ThreadedGenerator
from codemie.service.generation_manager import GenerationManager

CONVERSATION = "c-gm"


def _register(*request_ids: str) -> list[ThreadedGenerator]:
    generators = [
        ThreadedGenerator(request_uuid=request_id, conversation_id=CONVERSATION) for request_id in request_ids
    ]
    for generator in generators:
        GenerationManager().register(CONVERSATION, generator)
    return generators


def test_abort_by_request_closes_only_that_requests_generator():
    first, later = _register("r-1", "r-2")
    try:
        assert GenerationManager().abort(CONVERSATION, request_id="r-1") is True

        assert (first.is_closed(), later.is_closed()) == (True, False)
        assert GenerationManager().get_generator(CONVERSATION) is later
    finally:
        GenerationManager().abort(CONVERSATION)


def test_abort_skips_the_named_requests():
    turn, other = _register("r-turn", "r-other")
    try:
        GenerationManager().abort(CONVERSATION, skip={"r-turn"})

        assert (turn.is_closed(), other.is_closed()) == (False, True)
    finally:
        GenerationManager().abort(CONVERSATION)


def test_abort_with_no_request_closes_every_generator():
    generators = _register("r-1", "r-2")

    assert GenerationManager().abort(CONVERSATION) is True
    assert all(generator.is_closed() for generator in generators)
    assert GenerationManager().is_active(CONVERSATION) is False


def _calls_on_end(request_id: str) -> list[str]:
    calls: list[str] = []
    GenerationManager().on_end(request_id, lambda: calls.append(request_id))
    return calls


def test_unregister_runs_the_on_end_callback_once():
    (generator,) = _register("r-end")
    calls = _calls_on_end("r-end")

    GenerationManager().unregister(CONVERSATION, generator)
    GenerationManager().unregister(CONVERSATION, generator)

    assert calls == ["r-end"]


def test_unregister_runs_on_end_after_abort_discarded_the_generator():
    (generator,) = _register("r-abort")
    calls = _calls_on_end("r-abort")

    GenerationManager().abort(CONVERSATION)
    assert calls == []
    GenerationManager().unregister(CONVERSATION, generator)

    assert calls == ["r-abort"]


def test_on_end_runs_only_for_the_unregistered_request():
    first, other = _register("r-a", "r-b")
    calls_a = _calls_on_end("r-a")
    calls_b = _calls_on_end("r-b")
    try:
        GenerationManager().unregister(CONVERSATION, first)

        assert (calls_a, calls_b) == (["r-a"], [])
    finally:
        GenerationManager().unregister(CONVERSATION, other)


def test_a_raising_on_end_callback_does_not_stop_the_others():
    (generator,) = _register("r-raise")
    calls: list[str] = []

    def boom():
        raise RuntimeError("boom")

    GenerationManager().on_end("r-raise", boom)
    GenerationManager().on_end("r-raise", lambda: calls.append("after"))

    GenerationManager().unregister(CONVERSATION, generator)

    assert calls == ["after"]


def test_on_end_callback_may_touch_the_manager():
    (generator,) = _register("r-reenter")
    seen: list[bool] = []
    GenerationManager().on_end("r-reenter", lambda: seen.append(GenerationManager().is_active(CONVERSATION)))

    GenerationManager().unregister(CONVERSATION, generator)

    assert seen == [False]


def test_drop_on_end_discards_the_callbacks_and_unknown_ids_are_a_no_op():
    (generator,) = _register("r-drop")
    calls = _calls_on_end("r-drop")

    GenerationManager().drop_on_end("r-drop")
    GenerationManager().drop_on_end("r-unknown")
    GenerationManager().unregister(CONVERSATION, generator)
    GenerationManager().unregister(CONVERSATION, ThreadedGenerator(request_uuid="r-none", conversation_id=CONVERSATION))

    assert calls == []


def test_has_request_tells_whether_that_requests_generator_is_registered():
    _register("r-1")
    try:
        assert GenerationManager().has_request(CONVERSATION, "r-1") is True
        assert GenerationManager().has_request(CONVERSATION, "r-2") is False
        assert GenerationManager().has_request("c-other", "r-1") is False

        GenerationManager().abort(CONVERSATION, request_id="r-1")

        assert GenerationManager().has_request(CONVERSATION, "r-1") is False
    finally:
        GenerationManager().abort(CONVERSATION)


def test_on_register_runs_the_callback_once_for_that_requests_generator_only():
    seen: list[ThreadedGenerator] = []
    GenerationManager().on_register("r-reg", seen.append)
    try:
        other, mine = _register("r-other", "r-reg")
        GenerationManager().register(CONVERSATION, mine)

        assert seen == [mine]
        assert other not in seen
    finally:
        GenerationManager().drop_on_end("r-reg")
        GenerationManager().abort(CONVERSATION)


def test_a_raising_on_register_callback_is_logged_not_raised():
    seen: list[ThreadedGenerator] = []

    def boom(_gen):
        raise RuntimeError("boom")

    GenerationManager().on_register("r-reg", boom)
    GenerationManager().on_register("r-reg", seen.append)
    try:
        (mine,) = _register("r-reg")

        assert seen == [mine]
    finally:
        GenerationManager().abort(CONVERSATION)


def test_drop_on_end_also_drops_a_pending_on_register():
    seen: list[ThreadedGenerator] = []
    GenerationManager().on_register("r-reg", seen.append)
    GenerationManager().drop_on_end("r-reg")
    try:
        _register("r-reg")

        assert seen == []
    finally:
        GenerationManager().abort(CONVERSATION)


def test_by_request_returns_that_requests_generator_or_none():
    first, wanted = _register("r-1", "r-2")
    try:
        assert GenerationManager().by_request(CONVERSATION, "r-2") is wanted
        assert GenerationManager().by_request(CONVERSATION, "r-1") is first
        assert GenerationManager().by_request(CONVERSATION, "r-absent") is None
        assert GenerationManager().by_request("c-absent", "r-1") is None
    finally:
        GenerationManager().abort(CONVERSATION)
