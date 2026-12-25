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

"""Create-time validation of configuration.repositories / configuration.setup (slice 4h, AC4, AC7)."""

from __future__ import annotations

import logging

import pytest
from sqlmodel import SQLModel

from codemie.configs.logger import logger
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.errors import InvalidStartSetup
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.start_setup import validate_start_setup
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="admin-1", username="admin")
GOOD = {"name": "app", "url": "https://h.invalid/org/app.git"}


def _repo(**changes):
    entry = {**GOOD, **changes}
    return {"repositories": [entry]}


ACCEPTED = [
    pytest.param(None, id="no-configuration"),
    pytest.param({}, id="neither-key"),
    pytest.param({"repositories": None, "setup": None}, id="both-null"),
    pytest.param({"repositories": []}, id="empty-repositories"),
    pytest.param({"setup": ""}, id="empty-setup"),
    pytest.param({"setup": "make install"}, id="setup-string"),
    pytest.param(_repo(), id="no-branch"),
    pytest.param(_repo(branch="main"), id="branch"),
    pytest.param({"repositories": [GOOD, {"name": "b", "url": "http://h/b"}]}, id="two-repositories"),
    pytest.param(_repo(name="-repo"), id="name-leading-dash"),
]

# (configuration, expected message)
REFUSED = [
    pytest.param({"repositories": "x"}, "repositories: must be a list", id="repositories-not-list"),
    pytest.param({"repositories": ["x"]}, "repository 0: must be an object", id="entry-not-object"),
    pytest.param(_repo(extra="1"), "repository 0: unknown field is not allowed", id="unknown-key"),
    pytest.param({"repositories": [{"url": GOOD["url"]}]}, "repository 0: name is not allowed", id="name-missing"),
    pytest.param({"repositories": [{"name": "a"}]}, "repository 0: url is not allowed", id="url-missing"),
    pytest.param(_repo(name=""), "repository 0: name is not allowed", id="name-empty"),
    pytest.param(_repo(name=5), "repository 0: name is not allowed", id="name-not-str"),
    pytest.param(_repo(name="."), "repository 0: name is not allowed", id="name-dot"),
    pytest.param(_repo(name=".."), "repository 0: name is not allowed", id="name-dotdot"),
    pytest.param(_repo(name="a/b"), "repository 0: name is not allowed", id="name-slash"),
    pytest.param(_repo(name="a\\b"), "repository 0: name is not allowed", id="name-backslash"),
    pytest.param(_repo(name="a\x00b"), "repository 0: name is not allowed", id="name-nul"),
    pytest.param(_repo(url=""), "repository 0: url is not allowed", id="url-empty"),
    pytest.param(_repo(url=3), "repository 0: url is not allowed", id="url-not-str"),
    pytest.param(_repo(url="-oProxyCommand=x"), "repository 0: url is not allowed", id="url-leading-dash"),
    pytest.param(_repo(url="https://h/r\x00"), "repository 0: url is not allowed", id="url-nul"),
    pytest.param(_repo(url="https://user@h/r"), "repository 0: url is not allowed", id="url-userinfo"),
    pytest.param(_repo(url="https://u:s3cr3t-tok@h/r"), "repository 0: url is not allowed", id="url-userinfo-secret"),
    # ssh is refused by design: repository auth comes from the session's git integration, not from the URL.
    pytest.param(
        _repo(url="git@host:org/repo"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-scp-form-intended",
    ),
    pytest.param(
        _repo(url="u:tok@host:path"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-scp-form-token",
    ),
    pytest.param(
        _repo(url="host:o/r"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-scp-form-without-user",
    ),
    pytest.param(
        _repo(url="ssh://h/r"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-ssh-scheme",
    ),
    pytest.param(
        _repo(url="ssh://h:22/r"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-ssh-scheme-port",
    ),
    pytest.param(
        _repo(url="ssh://git@h/r"),
        "repository 0: ssh is not supported; use the https address of the repository",
        id="url-ssh-scheme-user",
    ),
    pytest.param(_repo(url="https:\\\\u:tok@h/r"), "repository 0: url is not allowed", id="url-backslash-userinfo"),
    pytest.param(
        _repo(url="https://h/r?next=https://u:" + "t@x/"),
        "repository 0: url is not allowed",
        id="url-nested-query-userinfo",
    ),
    pytest.param(_repo(branch=None), "repository 0: branch is not allowed", id="branch-null"),
    pytest.param(_repo(branch=""), "repository 0: branch is not allowed", id="branch-empty"),
    pytest.param(_repo(branch=1), "repository 0: branch is not allowed", id="branch-not-str"),
    pytest.param(_repo(branch="-x"), "repository 0: branch is not allowed", id="branch-leading-dash"),
    pytest.param(_repo(branch="a\x00"), "repository 0: branch is not allowed", id="branch-nul"),
    pytest.param(
        {"repositories": [GOOD, {**GOOD, "url": "-x"}]}, "repository 1: url is not allowed", id="second-entry"
    ),
    pytest.param({"setup": 5}, "setup: must be a string", id="setup-not-str"),
    pytest.param({"setup": ["make"]}, "setup: must be a string", id="setup-list"),
]


@pytest.mark.parametrize("configuration", ACCEPTED)
def test_accepted_inputs_pass(configuration):
    validate_start_setup(configuration)


@pytest.mark.parametrize(("configuration", "message"), REFUSED)
def test_refused_inputs_name_index_and_field_only(configuration, message):
    with pytest.raises(InvalidStartSetup) as refused:
        validate_start_setup(configuration)
    assert str(refused.value) == message


@pytest.fixture
def codemie_log(caplog):
    """caplog wired to the project logger, which does not propagate to root; a probe line proves it captures."""
    caplog.handler.setLevel(logging.DEBUG)
    logger.addHandler(caplog.handler)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.debug("codemie-log-probe")
    assert "codemie-log-probe" in caplog.text
    yield caplog
    logger.setLevel(level)
    logger.removeHandler(caplog.handler)


def test_the_message_never_carries_the_value(codemie_log):
    with pytest.raises(InvalidStartSetup) as refused:
        validate_start_setup(_repo(url="https://u:s3cr3t-tok@h/r"))
    assert "s3cr3t-tok" not in str(refused.value)
    assert "s3cr3t-tok" not in codemie_log.text


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.mark.asyncio
@pytest.mark.parametrize(("configuration", "message"), REFUSED)
async def test_start_refuses_before_any_row_binding_or_create(
    service, repo, fake_port, fake_host, configuration, message
):
    with pytest.raises(InvalidStartSetup):
        await service.start(USER, StartRequest("task", configuration))

    assert repo.list() == []
    assert fake_port.calls == []
    assert fake_host.calls == []


@pytest.mark.asyncio
async def test_start_accepts_a_valid_setup(service, repo):
    view = await service.start(USER, StartRequest("task", {**_repo(branch="main"), "setup": "make"}))
    assert [row.id for row in repo.list()] == [view.id]
