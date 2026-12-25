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

"""The parts of a chat request a sender may refuse (AR-10), and the default sender honouring the whole request."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.routers.assistant import execution
from codemie.service.conversation import assistant_turns, turn_senders
from codemie.service.conversation.turn_senders import PART_TEXT, TurnMessage, message_parts, refuse_unsupported


def _sent(**fields) -> AssistantChatRequest:
    """A chat request as the send route builds it: the client's fields plus the route's own."""
    return AssistantChatRequest.model_validate(
        {**fields, "conversation_id": "c-1", "stream": True, "stream_format": "ndjson", "background_task": False}
    )


def _message(chat: AssistantChatRequest) -> TurnMessage:
    return TurnMessage(
        conversation_id="c-1",
        assistant=SimpleNamespace(id="a-1"),
        user=SimpleNamespace(id="u-1"),
        chat=chat,
        request=SimpleNamespace(),
    )


@pytest.mark.parametrize(
    ("fields", "parts"),
    [
        ({"text": "hi"}, {"text"}),
        ({"text": "hi", "contentRaw": "<p>hi</p>"}, {"text"}),
        ({"text": "hi", "file_names": ["a.pdf"]}, {"text", "attachments"}),
        ({"text": "hi", "llmModel": "gpt-4o"}, {"text", "model"}),
        ({"text": "hi", "saveHistory": False}, {"text", "save_history"}),
        ({"text": "hi", "topK": 3, "version": 2}, {"text", "top_k", "version"}),
        ({"text": "hi", "a2uiAction": {"action": {"name": "ok"}}}, {"text", "a2ui_action"}),
    ],
)
def test_every_field_the_client_set_to_ask_for_something_is_a_part(fields, parts):
    assert message_parts(_sent(**fields)) == parts


def test_route_fields_context_and_do_nothing_values_are_no_part():
    chat = _sent(
        text="hi",
        file_names=[],
        llmModel=None,
        history=[{"role": "User", "message": "earlier"}],
        historyIndex=4,
        a2uiSupportedCatalogs=["catalog"],
        mcpServerSingleUsage=False,
        topK=10,
        systemPrompt="",
        toolsConfig=[],
        saveHistory=True,
    )

    assert message_parts(chat) == {PART_TEXT}


def test_refuse_unsupported_lists_the_parts_sorted():
    with pytest.raises(ExtendedHTTPException) as raised:
        refuse_unsupported(_message(_sent(text="hi", version=2, file_names=["a"])), {PART_TEXT})

    assert (raised.value.code, raised.value.details) == (
        422,
        {"reason": "unsupported", "parts": ["attachments", "version"]},
    )


@pytest.mark.asyncio
async def test_the_default_sender_hands_the_whole_request_to_the_assistant_chat(monkeypatch):
    """The assistant chat honours every part: the request reaches it unchanged, nothing refused."""
    chat = _sent(text="hi", file_names=["a.pdf"], llmModel="gpt-4o", saveHistory=False, historyIndex=0, version=2)
    seen = []

    async def ask(request, assistant_id, background, chat_request, user, **options):
        seen.append(chat_request)
        return "answer"

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", ask)

    start = assistant_turns._chat_start(_message(chat), SimpleNamespace(), None)

    assert await start() == "answer"
    assert seen == [chat]


def test_the_turn_sender_continues_a_completed_decision_group():
    """AC19: ``continue_after`` is the one continuation path, and the default sender implements it."""
    from codemie.service.conversation.turn_senders import TurnSender

    assert callable(getattr(TurnSender, "continue_after", None))
    assert callable(getattr(assistant_turns.AssistantTurnSender, "continue_after", None))


def test_decides_during_own_turn_is_off_by_default_and_on_for_a_flagged_source(monkeypatch):
    monkeypatch.setattr(turn_senders, "_SENDERS", {})
    monkeypatch.setattr(turn_senders, "_DECIDES_DURING_OWN_TURN", set())
    turn_senders.register("plain", object())
    turn_senders.register("flagged", object(), decides_during_own_turn=True)

    assert turn_senders.decides_during_own_turn("plain") is False
    assert turn_senders.decides_during_own_turn("flagged") is True
    assert turn_senders.decides_during_own_turn("unknown") is False


def test_a_file_part_the_sender_cannot_take_is_refused_with_a_restart_message_and_keeps_the_text():
    import pytest

    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.service.conversation import turn_senders as ts

    message = _message(_sent(text="keep this text"))

    with pytest.raises(ExtendedHTTPException) as refused:
        ts.refuse_unsupported(message, {ts.PART_TEXT}, carried={ts.PART_FILE})

    assert refused.value.code == 422
    assert refused.value.details == {"reason": "unsupported", "parts": ["file"]}
    assert "restart" in refused.value.message
    assert message.text == "keep this text"


def test_a_file_part_the_sender_takes_is_not_refused():
    from codemie.service.conversation import turn_senders as ts

    ts.refuse_unsupported(_message(_sent(text="hi")), {ts.PART_TEXT, ts.PART_FILE}, carried={ts.PART_FILE})


def test_a_text_only_message_is_not_refused_for_files():
    from codemie.service.conversation import turn_senders as ts

    ts.refuse_unsupported(_message(_sent(text="hi")), {ts.PART_TEXT})


def test_stream_format_set_by_send_route_is_not_a_message_part_and_is_accepted_by_text_only_sender():
    """Regression: ``routers/conversation/send.py`` sets ``stream_format="ndjson"`` on every chat request; it is a
    route field, not a client part, so a text-only / CodeMinion sender accepts the message."""
    chat = AssistantChatRequest.model_validate(
        {
            "text": "hi",
            "conversation_id": "c-1",
            "stream": True,
            "stream_format": "ndjson",
            "background_task": False,
        }
    )

    assert message_parts(chat) == {PART_TEXT}
    refuse_unsupported(_message(chat), {PART_TEXT})


def test_reset_and_effective_model_are_optional_sender_methods_not_registries():
    """AR-14: a sender that has them answers the Clear and the effective model; ``continue_after`` is read the same
    way. No registry of either is left."""
    for name in ("_RESETTERS", "_EFFECTIVE_MODELS", "register_reset", "register_effective_model", "resetters_for"):
        assert not hasattr(turn_senders, name)


def test_a_sender_is_found_by_its_assistant_type_or_value_with_the_default_for_any_other(monkeypatch):
    plain, default = object(), object()
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": plain})
    monkeypatch.setattr(turn_senders, "_DEFAULT", [default])

    assert turn_senders.sender_of_type("CodeMinion") is plain
    assert turn_senders.sender_of_type(SimpleNamespace(value="CodeMinion")) is plain
    assert turn_senders.sender_of_type("Standard") is default
