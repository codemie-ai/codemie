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

"""The model of a CodeMinion chat (EPMCDME-19144): the send's ``llm_model``, the strict check before delivery, the
pick written only after the delivery, the start model, ``options.model`` on every message (never on an answer), and
the model the next turn would use."""

# ruff: noqa: F811
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from codemie.core.exceptions import (
    CohortAccessUnavailableException,
    ExtendedHTTPException,
    NoAllowedModelException,
)
from codemie.rest_api.models.conversation import ConversationResponse
from codemie.rest_api.routers.conversation import retrieval
from codemie.service.codeminions.sessions.refusals import Busy, QuestionClosed
from codemie.service.codeminions_chat import model_pick
from codemie.service.assistant_service import AssistantService
from codemie.service.codeminions_chat.model_pick import ModelReport
from codemie.service.conversation import turn_senders
from codemie.service.llm.model_access import DecidingSource
from tests.codemie.service.codeminions_chat.test_turn_sender import (  # noqa: F401
    FakeUserSessions,
    _form_answer,
    _message,
    _sender,
    _view,
    claims,
    enabled,
    models,
    no_files_to_send,
    no_sandbox_workspace,
)
from tests.codemie.service.llm.test_model_availability_service import _cohort_scope, _listed_project

pytestmark = pytest.mark.asyncio

# Taken at import, before the autouse ``models`` fixture stubs them.
_REAL_RESOLVERS = {n: AssistantService.__dict__[n] for n in ("resolve_requested_model", "resolve_default_model")}


async def _send(service: FakeUserSessions, **parts) -> None:
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]
    await sender.send(_message(**parts))


def _options(service: FakeUserSessions) -> dict:
    content = service.calls[-1][-1]
    return content.options


# --- the first send ---------------------------------------------------------------------------------------------------


async def test_a_first_send_starts_the_session_on_the_assistants_default_and_stores_no_pick(models):
    service = FakeUserSessions([])

    await _send(service)

    assert service.start_models == ["assistant-default"]
    assert models.written == []  # the default is never the chat's pick


async def test_a_first_send_with_a_pick_starts_on_it_and_stores_it_after_the_delivery(models):
    service = FakeUserSessions([])

    await _send(service, llm_model="gpt-4o")

    assert service.start_models == ["gpt-4o"]
    assert models.written == ["gpt-4o"]


async def test_the_canonical_id_of_the_resolver_is_what_is_sent_and_stored(models):
    service = FakeUserSessions([])

    await _send(service, llm_model="gpt-4o-alias")

    assert service.start_models == ["gpt-4o"]
    assert models.written == ["gpt-4o"]


# --- the strict check -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("found", [[], [_view()]])
async def test_a_model_the_resolver_would_not_keep_is_refused_before_any_delivery(found, models):
    service = FakeUserSessions(found)

    with pytest.raises(ExtendedHTTPException) as raised:
        await _send(service, llm_model="not-allowed")

    assert raised.value.code == 422
    assert raised.value.details == {"reason": "model_not_allowed", "model": "not-allowed"}
    assert service.calls == []
    assert models.written == []


async def test_a_stored_pick_that_is_no_longer_allowed_refuses_the_send(models):
    models.stored = "gone"
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _send(service)

    assert raised.value.details == {"reason": "model_not_allowed", "model": "gone"}
    assert service.calls == []
    assert models.written == []


async def test_a_refused_send_leaves_the_stored_pick_as_it_was(models):
    models.stored = "stored-pick"
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException):
        await _send(service, llm_model="not-allowed")

    assert models.stored == "stored-pick"
    assert models.written == []


# --- a later send -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "view_model", "requested", "sends", "model", "written"),
    [
        pytest.param(None, None, "gpt-4o", 1, "gpt-4o", ["gpt-4o"], id="the-requested-model"),
        pytest.param("stored-pick", "stored-pick", None, 2, "stored-pick", [], id="the-stored-pick-already-run-on"),
        pytest.param(None, None, None, 1, "assistant-default", [], id="the-assistants-default-never-stored"),
    ],
)
async def test_a_message_carries_the_requested_model(models, stored, view_model, requested, sends, model, written):
    models.stored = stored
    service = FakeUserSessions([_view(model=view_model) if view_model else _view()])

    for _ in range(sends):
        await _send(service, llm_model=requested)

    assert service.calls[0][0] == "message"
    assert [call[-1].options for call in service.calls] == [{"model": model}] * sends
    assert models.written == written


async def test_an_explicit_model_matching_the_initial_stored_pick_is_still_written(models):
    models.stored = "gpt-4o"
    service = FakeUserSessions([_view(model="gpt-4o")])

    await _send(service, llm_model="gpt-4o")

    assert models.written == ["gpt-4o"]


async def test_a_default_the_policy_refuses_is_422_model_not_allowed(models, monkeypatch):
    from codemie.service.assistant_service import AssistantService  # noqa: PLC0415
    from codemie.service.llm.model_availability_service import NoDefaultModelException  # noqa: PLC0415

    def refuse(cls, assistant, user=None):
        raise NoDefaultModelException("none")

    monkeypatch.setattr(AssistantService, "resolve_default_model", classmethod(refuse))
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _send(service)

    assert raised.value.code == 422
    assert raised.value.details["reason"] == "model_not_allowed"
    assert service.calls == []


@pytest.mark.parametrize(
    ("view", "fail", "kinds"),
    [
        pytest.param(_view(state="stopped", status="stopped"), None, ["continue"], id="stopped-session-is-continued"),
        pytest.param(
            _view(open_question_id="q-1"),
            {"answer": QuestionClosed("closed")},
            ["answer", "message"],
            id="message-after-a-closed-question",
        ),
    ],
)
async def test_a_stopped_session_is_continued_with_the_option(view, fail, kinds, models):
    service = FakeUserSessions([view], fail=fail)

    await _send(service, llm_model="gpt-4o")

    assert [call[0] for call in service.calls] == kinds
    assert _options(service) == {"model": "gpt-4o"}


_SLEPT = _view(state="suspended", status="suspended", asleep_question_id="q-1")
_ANSWERABLE = [
    (_view(open_question_id="q-1"), "answer"),
    (_view(state="suspended", status="suspended", asleep_question_id="q-1"), "answer_after_sleep"),
]


@pytest.mark.parametrize(("view", "call"), _ANSWERABLE)
async def test_an_answer_carries_no_option_runs_no_pick_and_saves_none(view, call, models):
    service = FakeUserSessions([view])

    await _send(service, llm_model="gpt-4o")

    assert service.calls[0][0] == call
    assert all(getattr(arg, "options", {}) == {} for arg in service.calls[0])  # an answer carries no option
    assert models.written == []  # no pick ran, so none is saved


@pytest.mark.parametrize(("view", "call"), _ANSWERABLE)
async def test_an_answer_succeeds_while_the_stored_pick_is_revoked(view, call, models):
    models.stored = "gone"  # no longer allowed: a message would be 422 model_not_allowed (AR-18)
    service = FakeUserSessions([view])

    await _send(service)

    assert service.calls[0][0] == call
    assert models.written == []


async def test_a_question_closed_between_the_read_and_the_answer_is_sent_as_a_message_on_the_pick(models):
    models.stored = "gone"
    service = FakeUserSessions([_view(open_question_id="q-1")], fail={"answer": QuestionClosed("closed")})

    with pytest.raises(
        ExtendedHTTPException
    ) as raised:  # the fallback is a message: it runs the pick, as a message does
        await _send(service)

    assert raised.value.details == {"reason": "model_not_allowed", "model": "gone"}


async def test_a_question_closed_fallback_saves_the_explicit_model(models):
    service = FakeUserSessions([_view(open_question_id="q-1")], fail={"answer": QuestionClosed("closed")})

    await _send(service, llm_model="gpt-4o")

    assert service.calls[-1][0] == "message"
    assert _options(service) == {"model": "gpt-4o"}
    assert models.written == ["gpt-4o"]


async def test_a_reply_to_a_slept_question_that_falls_back_to_a_message_carries_and_saves_the_model(models):
    service = FakeUserSessions([_SLEPT])
    service.fall_back = True

    await _send(service, llm_model="gpt-4o")

    assert service.calls[0][0] == "answer_after_sleep"
    assert _options(service) == {"model": "gpt-4o"}
    assert models.written == ["gpt-4o"]


async def test_a_reply_to_a_slept_question_that_falls_back_is_refused_when_the_model_is_revoked(models):
    models.stored = "gone"
    service = FakeUserSessions([_SLEPT])
    service.fall_back = True

    with pytest.raises(ExtendedHTTPException) as raised:
        await _send(service)

    assert raised.value.details == {"reason": "model_not_allowed", "model": "gone"}
    assert models.written == []


async def test_a_form_answer_after_sleep_that_falls_back_to_a_message_is_refused_on_a_revoked_model(models):
    models.stored = "gone"
    service = FakeUserSessions([_SLEPT])
    service.fall_back = True
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]

    with pytest.raises(ExtendedHTTPException) as raised:
        await sender.send(_form_answer("q-1"))

    assert raised.value.details == {"reason": "model_not_allowed", "model": "gone"}


async def test_a_form_submit_on_a_suspended_session_without_a_saved_question_checks_and_carries_the_model(models):
    models.stored = "gone"
    suspended = _view(state="suspended", status="suspended")
    service = FakeUserSessions([suspended])
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]

    with pytest.raises(ExtendedHTTPException) as raised:
        await sender.send(_form_answer("q-1"))

    assert raised.value.details == {"reason": "model_not_allowed", "model": "gone"}

    models.stored = "gpt-4o"
    service = FakeUserSessions([suspended])
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]
    await sender.send(_form_answer("q-1"))
    assert service.calls[0][0] == "message"
    assert service.calls[0][2].options == {"model": "gpt-4o"}


async def test_a_form_answer_is_not_refused_for_a_pick_and_runs_none(models):
    service = FakeUserSessions([_view(open_question_id="q-1")])
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]

    await sender.send(_form_answer("q-1", llm_model="gpt-4o"))

    assert service.calls[0][0] == "answer"
    assert models.written == []  # no pick ran


async def test_a_failed_delivery_does_not_store_the_pick(models):
    service = FakeUserSessions([_view()], fail={"message": Busy("busy")})

    with pytest.raises(ExtendedHTTPException):
        await _send(service, llm_model="gpt-4o")

    assert models.written == []


# --- the model the next turn would use --------------------------------------------------------------------------------


def _effective(stored):
    return model_pick.effective_model(SimpleNamespace(llm_model_type="own"), stored, SimpleNamespace(id="u"))


def test_the_effective_model_is_the_pick_else_the_default(models):
    assert _effective("gpt-4o") == ModelReport("gpt-4o")
    assert _effective(None) == ModelReport("assistant-default")


def test_the_conversation_response_carries_the_effective_model_read_only(monkeypatch, models):
    monkeypatch.setitem(turn_senders._SENDERS, "CodeMinion", _sender(FakeUserSessions([])))
    monkeypatch.setattr(
        retrieval.Assistant, "get_by_ids", classmethod(lambda cls, ids, user=None: [SimpleNamespace(type="CodeMinion")])
    )
    conversation = SimpleNamespace(
        id="c-1",
        llm_model="gpt-4o",
        assistant_data=[SimpleNamespace(assistant_type="CodeMinion", assistant_id="a-minion")],
    )

    shown = retrieval._effective_model(conversation, SimpleNamespace(id="u"))
    plain = retrieval._effective_model(
        SimpleNamespace(
            id="c-2", llm_model=None, assistant_data=[SimpleNamespace(assistant_type="Standard", assistant_id="a")]
        ),
        SimpleNamespace(id="u"),
    )

    assert (shown, plain) == (ModelReport("gpt-4o"), None)
    assert "effective_model" in ConversationResponse.model_fields
    assert "model_switchable" not in ConversationResponse.model_fields


# --- a cohort-limited user ------------------------------------------------------------------------------------------


@pytest.fixture
def real_resolver(models, monkeypatch):
    for name, method in _REAL_RESOLVERS.items():
        monkeypatch.setattr(AssistantService, name, method)
    return models


def _limited_send(service: FakeUserSessions, **parts):
    sender = _sender(service)
    sender.frames = lambda message, start: "stream"  # type: ignore[method-assign]
    assistant = SimpleNamespace(id="a-minion", project="proj", is_global=False, llm_model_type="sonnet")
    message = replace(_message(**parts), assistant=assistant, user=SimpleNamespace(id="user-1"))
    return sender.send(message)


@pytest.mark.parametrize("override", [None, ["gone"]])
async def test_a_limited_users_listed_pick_is_delivered_as_it_is(override, real_resolver):
    service = FakeUserSessions([_view()])

    with _cohort_scope({"haiku"}, override=override), _listed_project(["sonnet"]):
        await _limited_send(service, llm_model="sonnet")

    assert _options(service) == {"model": "sonnet"}


async def test_a_limited_users_unlisted_pick_is_refused_and_never_substituted(real_resolver):
    service = FakeUserSessions([_view()])

    with _cohort_scope({"haiku"}), _listed_project(["sonnet"]), pytest.raises(ExtendedHTTPException) as raised:
        await _limited_send(service, llm_model="haiku")

    assert raised.value.details == {"reason": "model_not_allowed", "model": "haiku"}
    assert service.calls == []


@pytest.mark.parametrize("source", list(DecidingSource))
async def test_a_default_with_no_allowed_model_is_422_model_not_allowed(source, models, monkeypatch):
    def refuse(cls, assistant, user=None):
        raise NoAllowedModelException(source, project_name="proj")

    monkeypatch.setattr(AssistantService, "resolve_default_model", classmethod(refuse))
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _send(service)

    assert raised.value.code == 422
    assert raised.value.details["reason"] == "model_not_allowed"
    assert service.calls == []


async def test_a_failed_cohort_read_stays_503(real_resolver):
    service = FakeUserSessions([_view()])

    with (
        _cohort_scope({"haiku"}, read_error=RuntimeError("down")),
        _listed_project(None),
        pytest.raises(CohortAccessUnavailableException) as raised,
    ):
        await _limited_send(service)

    assert raised.value.code == 503
    assert service.calls == []
