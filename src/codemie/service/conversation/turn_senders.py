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

"""Registry of the turn senders of ``POST /v1/conversations/{id}/messages`` and ``POST /v1/conversations/{id}/stop``:
``assistant type -> TurnSender``, plus the default sender (the assistant chat) for every other type.

The conversation side owns the registry and never imports a sender; the product that owns an assistant type fills it
at start-up (the CodeMinion bridge registers ``CodeMinion``; app start-up sets the default). A sender delivers the
message, refusing with an ``ExtendedHTTPException`` before any byte is streamed, starts the turn on the server and
returns its frames as NDJSON lines in the assistant streaming format. It continues a turn whose decision group was
completed (``continue_after``, the one continuation path of ``/decisions``, AC19); a sender that has no such method
streams nothing there (a registered sender may predate it). The same holds for the optional ``reset`` (the Clear of a
chat that has more to end than its history), ``effective_model`` (the model the next turn would use), and
``interrupt`` (turn-only cancellation for ``POST /stop`` with ``scope="turn"``, keeping background work alive). It
also stops whatever it runs in a conversation (``stop``): the stop route asks every sender (``all_senders``), so a
stop stops whoever is answering (AR-4).

A message is the whole typed chat request (``TurnMessage.chat``: text, attachments, model and options), handed to the
sender unchanged. A sender that cannot honour a part refuses the message (``refuse_unsupported``) instead of dropping
the part (AR-10). Every request field the client set is a part (``message_parts``), except the fields the send route
sets itself (``ROUTE_FIELDS``), the client's context the server keeps on its own (``CONTEXT_FIELDS``) and a value that
asks for nothing (unset, empty or the field's default). The default sender, the assistant chat, honours the whole
request and refuses no part.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from codemie.core.exceptions import ExtendedHTTPException

if TYPE_CHECKING:
    from starlette.requests import Request

    from codemie.core.models import AssistantChatRequest
    from codemie.rest_api.security.user import User
    from codemie.service.conversation.decisions import DecideOutcome, DecisionContext

UNSUPPORTED_MSG = "The assistant cannot take this part of the message"
FILES_RESTART_MSG = "This session cannot take files: restart the session to attach them. Your text is kept"
# The refusal kind of a session whose runtime takes no files: the companion UI reads it as ``error.refusal`` and locks
# the workspace panel with the restart instruction (AC18).
OLD_RUNTIME_REFUSAL = "old_runtime"
# The part names of the request fields that have one of their own; every other field is a part by its field name.
PART_TEXT = "text"
PART_ATTACHMENTS = "attachments"
PART_MODEL = "model"
PART_FILE = "file"  # a sandbox file part (AC18): honoured only by a sender whose runtime takes files
_PART_NAMES = {"text": PART_TEXT, "content_raw": PART_TEXT, "file_names": PART_ATTACHMENTS, "llm_model": PART_MODEL}
# The fields the send route sets on every message (``routers/conversation/send.py``): never the client's part.
ROUTE_FIELDS = frozenset({"conversation_id", "stream", "stream_format", "background_task"})
# The client's copy of the chat it sends with every message (the history and the position it expects): the server
# keeps both itself, so a sender honours them by its own history. An edit or regenerate of an earlier message is not
# told apart here: the client sends the same fields for it.
CONTEXT_FIELDS = frozenset({"history", "history_index", "a2ui_supported_catalogs"})


@dataclass(frozen=True)
class TurnMessage:
    """One message sent to a conversation: its id, the assistant it addresses, the sender, the whole chat request
    (``chat``) and the error options of the response."""

    conversation_id: str
    assistant: Any
    user: User
    chat: AssistantChatRequest
    request: Request
    include_tool_errors: bool = False
    error_detail_level: Any = None

    @property
    def text(self) -> str:
        return self.chat.text or ""


def message_parts(chat: AssistantChatRequest) -> set[str]:
    """The parts a chat request carries: each field the client set (``model_fields_set``) to a value that asks for
    something, by its part name (``text``, ``attachments`` for ``file_names``, ``model`` for ``llm_model``, else the
    field name). Not parts: the route's fields, the client's context and a value that asks for nothing (``_asks``)."""
    parts: set[str] = set()
    for name in chat.model_fields_set - ROUTE_FIELDS - CONTEXT_FIELDS:
        field = type(chat).model_fields.get(name)
        if field is not None and _asks(getattr(chat, name), field.get_default(call_default_factory=True)):
            parts.add(_PART_NAMES.get(name, name))
    return parts


def _asks(value: Any, default: Any) -> bool:
    """Whether a field set to ``value`` asks for anything: not its default, and not blank (None, False or empty) where
    its default is blank too (``mcp_server_single_usage = false`` asks for nothing; ``save_history = false`` does)."""
    return value != default and not (_blank(value) and _blank(default))


def _blank(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, str | list | dict | tuple) and not value)


def refuse_unsupported(
    message: TurnMessage,
    supported: set[str],
    *,
    carried: frozenset[str] | set[str] = frozenset(),
    old_runtime: bool = False,
) -> None:
    """Refuse (422, ``details.reason = unsupported``) a message carrying a part the sender cannot honour. ``carried``
    names the parts the content carries beyond the chat request's fields (a file part). A refused file part gets the
    restart message; the text is not dropped, the client keeps it. ``old_runtime`` says the sandbox takes no files: the
    refused file parts then carry the typed ``refusal`` the companion UI locks on (AC18)."""
    unsupported = sorted((message_parts(message.chat) | set(carried)) - supported)
    if unsupported:
        files_refused = PART_FILE in unsupported or (old_runtime and PART_ATTACHMENTS in unsupported)
        details: dict[str, Any] = {"reason": "unsupported", "parts": unsupported}
        if old_runtime and files_refused:
            details["refusal"] = OLD_RUNTIME_REFUSAL
        raise ExtendedHTTPException(
            code=422,
            message=FILES_RESTART_MSG if files_refused else UNSUPPORTED_MSG,
            details=details,
        )


class TurnSender(Protocol):
    async def send(self, message: TurnMessage) -> AsyncIterator[str]:
        """Deliver ``message`` and return its turn's NDJSON lines; raise ``ExtendedHTTPException`` to refuse it."""
        ...

    async def continue_after(self, outcome: DecideOutcome, context: DecisionContext) -> AsyncIterator[str] | None:
        """Continue the turn the decision's completed group paused (``outcome.group_complete``), for a first decision
        and a same-action repeat alike, and return its NDJSON lines; the turn is started before it returns. None when
        nothing streams here (the turn runs on without a stream of this response). Raise
        ``TurnRunning`` when a live turn holds the conversation, ``ExtendedHTTPException`` to refuse it."""
        ...

    async def stop(self, conversation_id: str, user: User, request: Request) -> None:
        """Stop what this sender runs in the conversation; nothing running is no error. Raise
        ``ExtendedHTTPException`` to refuse it."""
        ...

    # Optional, read with ``getattr`` like ``continue_after`` (a sender without it has no such step):
    #
    # ``effective_model(assistant, stored_pick, user) -> ModelReport``: the model the next turn of a
    #     chat of this sender's assistant type would use (``ConversationResponse.effective_model``).
    # ``interrupt(conversation_id, user, request) -> None``: cancel only the active foreground turn in the
    #     conversation (leaving any session or background tasks alive); called by ``/stop`` when ``scope="turn"``,
    #     falling back to ``stop`` when omitted.


class ModelReport(NamedTuple):
    """The model the next turn of a chat would use."""

    model: str | None


_SENDERS: dict[str, TurnSender] = {}
_LIVE_FEEDS: set[str] = set()
_DEFAULT: list[TurnSender] = []
_DECIDES_DURING_OWN_TURN: set[str] = set()


def register(assistant_type: str, sender: TurnSender, *, decides_during_own_turn: bool = False) -> None:
    """Register (or replace) the sender of ``assistant_type``. ``decides_during_own_turn``: the source of that name
    takes the decisions of its own running turn (``/decisions`` does not refuse them with 409 ``turn_running``)."""
    _SENDERS[assistant_type] = sender
    if decides_during_own_turn:
        _DECIDES_DURING_OWN_TURN.add(assistant_type)
    else:
        _DECIDES_DURING_OWN_TURN.discard(assistant_type)


def register_live_feed(assistant_type: str) -> None:
    """Mark chats of ``assistant_type`` as having a live feed (``GET /conversations/{id}?include_live``)."""
    _LIVE_FEEDS.add(assistant_type)


def has_live_feed(assistant_type: Any) -> bool:
    """Whether chats of ``assistant_type`` (a type or its value) have a live feed."""
    return getattr(assistant_type, "value", assistant_type) in _LIVE_FEEDS


def allow_decisions_during_own_turn(source: str) -> None:
    """Let the source of that name take the decisions of its own running turn, by source name alone (the name a
    ``DecisionSource`` carries), whichever assistant type its sender is registered under."""
    _DECIDES_DURING_OWN_TURN.add(source)


def decides_during_own_turn(source: str | None) -> bool:
    """Whether the source takes the decisions of its own running turn (registered with the flag)."""
    return source in _DECIDES_DURING_OWN_TURN


def set_default(sender: TurnSender) -> None:
    """Set (or replace) the sender of every type with no sender of its own: the assistant chat."""
    _DEFAULT[:] = [sender]


def sender_of_type(assistant_type: Any) -> TurnSender | None:
    """The sender registered for ``assistant_type`` (a type or its value), else the default; None when there is
    neither."""
    value = getattr(assistant_type, "value", assistant_type)
    found = _SENDERS.get(value) if isinstance(value, str) else None
    return found or (_DEFAULT[0] if _DEFAULT else None)


def sender_for(assistant: Any) -> TurnSender | None:
    """The sender registered for the assistant's type, else the default; None when there is neither."""
    return sender_of_type(getattr(assistant, "type", None))


def all_senders() -> list[TurnSender]:
    """Every sender once: the default first, then the registered ones."""
    found: list[TurnSender] = list(_DEFAULT)
    for sender in _SENDERS.values():
        if all(sender is not seen for seen in found):
            found.append(sender)
    return found
