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


from __future__ import annotations

import pytest

from codemie.rest_api.security.user import User
from codemie_acs.service.context import AcsChannel, Subject, SubjectType, make_anonymous_context, make_context


def _user() -> User:
    return User(id="u1", username="u1", name="U One")


@pytest.mark.parametrize("subject_type", [SubjectType.ANONYMOUS, SubjectType.SYSTEM])
def test_non_user_subject_refuses_a_user(subject_type: SubjectType) -> None:
    with pytest.raises(ValueError):
        Subject(id="x", type=subject_type, user=_user())


def test_user_subject_refuses_a_missing_user() -> None:
    with pytest.raises(ValueError):
        Subject(id="u1", type=SubjectType.USER, user=None)


@pytest.mark.parametrize("subject_type", [SubjectType.ANONYMOUS, SubjectType.SYSTEM])
def test_non_user_subject_without_user_is_accepted(subject_type: SubjectType) -> None:
    subject = Subject(id="x", type=subject_type, user=None)

    assert subject.user is None
    assert subject.type is subject_type


def test_user_context_wraps_the_user_once() -> None:
    user = _user()

    context = make_context(user, "c")

    assert context.caller is context.effective_subject
    assert context.effective_subject is context.credential_subject
    assert context.effective_subject.user is user
    assert context.effective_subject.id == user.id
    assert context.effective_subject.type is SubjectType.USER
    assert context.subject_type is SubjectType.USER


def test_user_context_wraps_a_given_caller_separately() -> None:
    user = _user()
    caller = User(id="u2", username="u2", name="U Two")

    context = make_context(user, "c", caller=caller)

    assert context.caller.user is caller
    assert context.effective_subject.user is user


def test_signed_loopback_context_has_no_credential_subject() -> None:
    context = make_context(_user(), "c", channel=AcsChannel.SIGNED_LOOPBACK)

    assert context.credential_subject is None


def test_anonymous_context_has_no_user_and_no_credential() -> None:
    context = make_anonymous_context("c", stream=False)

    assert context.subject_type is SubjectType.ANONYMOUS
    assert context.effective_subject.id == "anonymous"
    assert context.effective_subject.user is None
    assert context.caller is context.effective_subject
    assert context.credential_subject is None
    assert context.delegation_source is None
    assert context.channel is AcsChannel.ANONYMOUS
    assert context.correlation_id == "c"
    assert context.time is not None


def test_anonymous_stream_context_has_no_time_part() -> None:
    assert make_anonymous_context("c", stream=True).time is None
