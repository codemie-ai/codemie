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

"""`CodeMieReleaser`: releases from the credential handle the caller kind built on its one read (S1-23a AC7), with
the Api re-check in memory, the request path the gateway hands it, the PAT and GitLab OAuth reads (AC2, AC4), one re-read after a lost refresh
race (AC8) and no secret in any log (AC9).

Settings are detached in-memory rows; opening any database session fails the test. The encryption service and the
token port are counting fakes. Access (scope, user, `Ability` READ) is the caller kind's, tested with it.
"""

from __future__ import annotations

import logging
import threading
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from codemie.clients import postgres
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service import integration_credentials
from codemie.service.integration_credentials import releaser as releaser_module
from codemie.service.integration_credentials import setting_access as setting_access_module
from codemie.service.integration_credentials import token_source as token_source_module
from codemie.service.integration_credentials.releaser import CodeMieReleaser
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway.callers import Principal
from codemie.service.integration_gateway.seams import CredentialHandle
from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie_integrations.api import IntegrationApi
from codemie_integrations.apis import GitHubApi, GitLabApi, JiraApi
from codemie_integrations.config import GitlabConfig, JiraConfig
from codemie_integrations.registry import api_for
from codemie_integrations.values import ConsentRequired, CredentialFacts, CredentialPlan
from codemie_tools.base.models import CredentialTypes
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.service.oauth.tms_stub import install_tms_stub

pytestmark = pytest.mark.asyncio

PRINCIPAL = Principal("u1", "p1")
# Built at runtime, so no literal secret lands in the repository.
PAT = "pat-" + uuid.uuid4().hex
OAUTH_TOKEN = "oauth-" + uuid.uuid4().hex
ENCRYPTED = "enc:" + PAT
GIT_USER = "oauth2"  # the GitLab git username when the setting stores no token name
# The Api a handle carries when the test's row is absent or does not resolve: the caller kind's read of another row.
STAND_IN = api_for(GitlabConfig(url="https://gitlab.example.com", token="stand-in"))


class Counts:
    def __init__(self) -> None:
        self.decrypts = 0
        self.port_calls = 0


class FakeEncryption:
    def __init__(self, counts: Counts, error: Exception | None = None) -> None:
        self.counts, self.error = counts, error

    def decrypt(self, data: str) -> str:
        self.counts.decrypts += 1
        if self.error is not None:
            raise self.error
        return data.removeprefix("enc:")


class FakePort:
    """`ToolOAuthTokenPort` stand-in: answers in order; an exception in the list is raised."""

    def __init__(self, counts: Counts) -> None:
        self.counts = counts
        self.answers: list[Any] = []
        self.calls: list[tuple[str, str]] = []

    def get_oauth2_token_or_none(self, *, user_id: str, integration_id: str):
        self.counts.port_calls += 1
        self.calls.append((user_id, integration_id))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        return answer


def _no_session(*_args, **_kwargs):
    raise AssertionError("the releaser opened a database session")


class Env:
    def __init__(self, monkeypatch) -> None:
        self.counts = Counts()
        self.rows: dict[str, Settings] = {}
        self.encryption = FakeEncryption(self.counts)
        self.port = FakePort(self.counts)
        env = self

        class Factory:
            def get_current_encryption_service(self):
                return env.encryption

        # AC7: the release reads no database, through any session factory or the user loader.
        monkeypatch.setattr(postgres, "get_session", _no_session)
        monkeypatch.setattr(postgres, "get_async_session", _no_session)
        monkeypatch.setattr(releaser_module, "get_session", _no_session, raising=False)
        monkeypatch.setattr(setting_access_module, "load_user_by_id", _no_session)
        monkeypatch.setattr(releaser_module, "EncryptionFactory", Factory)
        monkeypatch.setattr(token_source_module, "ToolOAuthTokenPort", self.port)

    def add(
        self,
        setting_id: str = "s1",
        *,
        token: str | None = ENCRYPTED,
        oauth: bool = False,
        extra: dict[str, Any] | None = None,
        url: str = "https://gitlab.example.com",
        **kw,
    ) -> str:
        values = [CredentialValues(key="url", value=url)]
        if oauth:
            values.append(CredentialValues(key="auth_type", value="oauth"))
        elif token is not None:
            values.append(CredentialValues(key="token", value=token))
        values += [CredentialValues(key=k, value=v) for k, v in (extra or {}).items()]
        fields = {
            "user_id": "u1",
            "project_name": "p1",
            "setting_type": SettingType.USER,
            "credential_type": CredentialTypes.GIT,
            **kw,
        }
        self.rows[setting_id] = Settings(id=setting_id, credential_values=values, **fields)
        return setting_id

    def api(self, setting_id: str) -> IntegrationApi:
        """The no-secret Api the caller kind built from the row on its read (STAND_IN when it does not resolve)."""
        row = self.rows.get(setting_id)
        resolved = IntegrationResolver().resolve_row(setting_id, row) if row is not None else None
        return resolved.api if isinstance(resolved, ResolvedIntegration) else STAND_IN

    def handle(self, setting_id: str, api: IntegrationApi | None = None) -> CredentialHandle:
        return CredentialHandle(setting_id, api or self.api(setting_id), self.rows.get(setting_id))

    async def release(
        self,
        setting_id: str,
        api: IntegrationApi | None = None,
        *,
        path: str | None = None,
        principal: Principal = PRINCIPAL,
        releaser: CodeMieReleaser | None = None,
    ) -> CredentialPlan | ConsentRequired | Deny:
        handle = self.handle(setting_id, api)
        facts = CredentialFacts(method="GET", path=path or _default_path(handle.api))
        return await (releaser or CodeMieReleaser()).release(principal, handle, facts)


def _default_path(api: IntegrationApi) -> str:
    """A request path the Api serves: a Jira REST read, else a git ref discovery (a Basic plan)."""
    base = api.upstream().base_path
    return f"{base}/rest/api/2/issue/X-1" if isinstance(api, JiraApi) else f"{base}/g/r.git/info/refs"


@pytest.fixture
def env(monkeypatch) -> Env:
    return Env(monkeypatch)


@pytest.fixture(autouse=True)
def loop_guard():
    """No blocking DB checkout on the loop from a releaser coroutine."""
    with watch_loop(roots=(str(Path(integration_credentials.__file__).parent) + "/",)) as guard:
        yield guard
    guard.assert_clean()


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> str:
        return "\n".join(f"{r.getMessage()} {r.args!r} {r.exc_info!r}" for r in self.records)


@pytest.fixture
def logs():
    handler = LogCapture()
    logger = releaser_module.logger
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)


def _assert_no_integration(result) -> None:
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.NO_INTEGRATION
    assert result.message == releaser_module._NO_INTEGRATION


def _assert_internal(result) -> None:
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.INTERNAL


REFUSALS = {
    "no_loaded_row": lambda e: "absent",
    "non_git_type": lambda e: e.add(credential_type=CredentialTypes.CONFLUENCE),
    "github_oauth_git_setting": lambda e: e.add(
        url="https://github.com/acme", oauth=True, extra={"provider": "github"}
    ),
}


@pytest.mark.parametrize("case", list(REFUSALS), ids=list(REFUSALS))
async def test_refusal_on_the_handle_reads_no_credential(env: Env, logs: LogCapture, case: str) -> None:
    setting_id = REFUSALS[case](env)
    _assert_no_integration(await env.release(setting_id))
    assert env.counts.decrypts == 0
    assert env.counts.port_calls == 0
    assert setting_id in logs.text()


async def test_material_that_is_not_a_setting_row_is_no_integration(env: Env) -> None:
    handle = CredentialHandle("s1", STAND_IN, SimpleNamespace(credential_values=[]))
    facts = CredentialFacts(method="GET", path="/g/r.git/info/refs")
    _assert_no_integration(await CodeMieReleaser().release(PRINCIPAL, handle, facts))
    assert env.counts.decrypts == 0


async def test_pat_release_decrypts_the_loaded_row_without_a_database(env: Env) -> None:
    setting_id = env.add()
    result = await env.release(setting_id)
    assert result == CredentialPlan.basic(GIT_USER, PAT)


async def test_pat_release_uses_the_stored_token_name_as_git_username(env: Env) -> None:
    setting_id = env.add(extra={"name": "deploy-bot"})
    assert await env.release(setting_id) == CredentialPlan.basic("deploy-bot", PAT)


async def test_github_pat_release_uses_the_stored_token_name_as_basic_username(env: Env) -> None:
    setting_id = env.add(url="https://github.com/acme", extra={"provider": "github", "name": "deploy-bot"})
    assert await env.release(setting_id) == CredentialPlan.basic("deploy-bot", PAT)


async def test_github_pat_release_without_a_token_name_uses_oauth2(env: Env) -> None:
    setting_id = env.add(url="https://github.com/acme", extra={"provider": "github"})
    assert await env.release(setting_id) == CredentialPlan.basic(GIT_USER, PAT)
    assert await env.release(setting_id, path="/repos/acme/x") == CredentialPlan.bearer(PAT)  # the API origin's path


async def test_project_pat_is_released(env: Env) -> None:
    setting_id = env.add(user_id="u2", setting_type=SettingType.PROJECT)
    assert await env.release(setting_id) == CredentialPlan.basic(GIT_USER, PAT)


async def test_release_does_not_change_the_loaded_row(env: Env) -> None:
    setting_id = env.add()
    await env.release(setting_id)
    assert env.rows[setting_id].credential("token") == ENCRYPTED


@pytest.mark.parametrize("token", [None, ""])
async def test_empty_pat_is_no_integration(env: Env, token: str | None) -> None:
    _assert_no_integration(await env.release(env.add(token=token)))


async def test_pat_decrypting_to_empty_is_no_integration(env: Env) -> None:
    _assert_no_integration(await env.release(env.add(token="enc:")))


async def test_decrypt_error_is_internal_and_logged_by_type(env: Env, logs: LogCapture) -> None:
    env.encryption.error = ValueError(PAT)
    _assert_internal(await env.release(env.add()))
    assert "ValueError" in logs.text()
    assert PAT not in logs.text()


async def test_two_identical_releases_decrypt_twice(env: Env) -> None:
    setting_id = env.add()
    releaser = CodeMieReleaser()
    await env.release(setting_id, releaser=releaser)
    await env.release(setting_id, releaser=releaser)
    assert env.counts.decrypts == 2


async def test_logs_hold_no_secret(env: Env, logs: LogCapture) -> None:
    releaser = CodeMieReleaser()
    await env.release(env.add("ok"), releaser=releaser)
    await env.release(env.add("empty", token=""), releaser=releaser)
    await env.release(env.add("other", credential_type=CredentialTypes.CONFLUENCE), releaser=releaser)
    env.encryption.error = RuntimeError(PAT)
    await env.release("ok", releaser=releaser)
    text = logs.text()
    assert logs.records
    for secret in (PAT, ENCRYPTED, "Basic ", "Bearer "):
        assert secret not in text


async def test_handle_repr_never_shows_the_loaded_row(env: Env) -> None:
    setting_id = env.add()
    text = repr(env.handle(setting_id))
    assert ENCRYPTED not in text and "Settings" not in text
    assert setting_id in text and "GitLabApi" in text


# --- GitLab OAuth (Task 4) ---


@pytest.fixture
def tms(monkeypatch) -> ModuleType:
    """The enterprise vault stub as `codemie_enterprise.mcp_auth`, so `TokenRefreshError` resolves to the stub's."""
    if "codemie_enterprise" not in sys.modules:
        monkeypatch.setitem(sys.modules, "codemie_enterprise", ModuleType("codemie_enterprise"))
    return install_tms_stub(monkeypatch)


def _token(value: str = OAUTH_TOKEN) -> SimpleNamespace:
    return SimpleNamespace(access_token=value)


def _lost(tms: ModuleType) -> Exception:
    return tms.TokenRefreshError("concurrent_refresh_lost")


async def test_oauth_release_returns_id_and_token_for_the_principal(env: Env, tms: ModuleType) -> None:
    setting_id = env.add(oauth=True)
    env.port.answers = [_token()]
    assert await env.release(setting_id) == CredentialPlan.basic(GIT_USER, OAUTH_TOKEN)
    assert env.port.calls == [("u1", setting_id)]
    assert env.counts.decrypts == 0


async def test_oauth_project_setting_uses_the_principal_token(env: Env, tms: ModuleType) -> None:
    setting_id = env.add(oauth=True, user_id="u2", setting_type=SettingType.PROJECT)
    env.port.answers = [_token()]
    assert await env.release(setting_id) == CredentialPlan.basic(GIT_USER, OAUTH_TOKEN)
    assert env.port.calls == [("u1", setting_id)]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param("refresh_timeout", id="refresh_timeout"),
        pytest.param("tms_unavailable", id="tms_unavailable"),
        pytest.param("tms_off", id="tms_off_runtime_error"),
    ],
)
async def test_other_errors_are_internal_without_retry(env: Env, tms: ModuleType, logs: LogCapture, error: str) -> None:
    exception = {
        "refresh_timeout": tms.TokenRefreshError("refresh_timeout"),
        "tms_unavailable": tms.TMSUnavailable(OAUTH_TOKEN),
        # `_require_tms` with TMS off (prod) or a mock not allowed (non-prod).
        "tms_off": RuntimeError("Tool OAuth requires enterprise TMS."),
    }[error]
    setting_id = env.add(oauth=True)
    env.port.answers = [exception, _token()]
    _assert_internal(await env.release(setting_id))
    assert env.counts.port_calls == 1
    assert type(exception).__name__ in logs.text()


async def test_consent_required_from_the_token_source_is_returned(env: Env, tms: ModuleType) -> None:
    """The re-read rule itself is `PortTokenSource`'s (test_token_source.py); the gateway maps `ConsentRequired`."""
    setting_id = env.add(oauth=True)
    env.port.answers = [_lost(tms), None]
    assert isinstance(await env.release(setting_id), ConsentRequired)
    assert env.counts.port_calls == 2


async def test_token_source_error_after_the_reread_is_internal(env: Env, tms: ModuleType) -> None:
    setting_id = env.add(oauth=True)
    env.port.answers = [_lost(tms), _lost(tms)]
    _assert_internal(await env.release(setting_id))


async def test_mock_tms_without_a_token_is_consent_required(env: Env, tms: ModuleType) -> None:
    """`MCP_AUTH_TMS_ALLOW_MOCK`: the lazily built mock vault holds no token, so both reads are empty."""
    setting_id = env.add(oauth=True)
    env.port.answers = [None, None]
    assert isinstance(await env.release(setting_id), ConsentRequired)


async def test_two_identical_oauth_releases_read_the_token_twice(env: Env, tms: ModuleType) -> None:
    setting_id = env.add(oauth=True)
    env.port.answers = [_token(), _token()]
    releaser = CodeMieReleaser()
    await env.release(setting_id, releaser=releaser)
    await env.release(setting_id, releaser=releaser)
    assert env.counts.port_calls == 2


async def test_oauth_logs_hold_no_token(env: Env, tms: ModuleType, logs: LogCapture) -> None:
    setting_id = env.add(oauth=True)
    env.port.answers = [
        _lost(tms),
        _token(),
        None,
        None,
        tms.TokenRefreshError(OAUTH_TOKEN),
        RuntimeError(OAUTH_TOKEN),
    ]
    releaser = CodeMieReleaser()
    for _ in range(4):
        await env.release(setting_id, releaser=releaser)
    assert logs.records
    for secret in (OAUTH_TOKEN, "Basic ", "Bearer "):
        assert secret not in logs.text()


# --- Dedicated executor (CR-003) ---


async def test_blocking_release_work_runs_on_the_releasers_own_bounded_pool(
    env: Env, tms: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[str] = []
    read, decrypt = env.port.get_oauth2_token_or_none, env.encryption.decrypt

    def recording_read(**kwargs):
        threads.append(threading.current_thread().name)
        return read(**kwargs)

    def recording_decrypt(data: str) -> str:
        threads.append(threading.current_thread().name)
        return decrypt(data)

    monkeypatch.setattr(env.port, "get_oauth2_token_or_none", recording_read)
    monkeypatch.setattr(env.encryption, "decrypt", recording_decrypt)
    oauth_id, pat_id = env.add("oauth", oauth=True), env.add("pat")
    env.port.answers = [_token()]
    releaser = CodeMieReleaser(max_workers=2)
    assert await env.release(oauth_id, releaser=releaser) == CredentialPlan.basic(GIT_USER, OAUTH_TOKEN)
    assert await env.release(pat_id, releaser=releaser) == CredentialPlan.basic(GIT_USER, PAT)
    assert len(threads) == 2
    assert all(name.startswith(releaser_module.RELEASE_THREAD_PREFIX) for name in threads), threads
    assert releaser.max_workers == 2


JIRA_PAT = "jira-" + uuid.uuid4().hex
JIRA_USER = "me-" + uuid.uuid4().hex[:6] + "@acme.example"


def _add_jira(env: Env, setting_id: str = "j1", *, cloud: bool = False, username: str | None = None, **kw) -> str:
    values = [
        CredentialValues(key="url", value="https://jira.example.com"),
        CredentialValues(key="token", value="enc:" + JIRA_PAT),
    ]
    if cloud:
        values.append(CredentialValues(key="is_cloud", value=True))  # the key SettingsService.IS_CLOUD stores
    if username is not None:
        values.append(CredentialValues(key="username", value=username))
    for key, value in kw.items():
        values.append(CredentialValues(key=key, value=value))
    env.rows[setting_id] = Settings(
        id=setting_id,
        credential_values=values,
        user_id="u1",
        project_name="p1",
        setting_type=SettingType.USER,
        credential_type=CredentialTypes.JIRA,
    )
    return setting_id


async def test_jira_server_pat_is_released_without_username(env: Env) -> None:
    setting_id = _add_jira(env, username="ignored@acme.example")
    assert await env.release(setting_id) == CredentialPlan.bearer(JIRA_PAT)


async def test_jira_cloud_releases_token_and_username(env: Env) -> None:
    setting_id = _add_jira(env, cloud=True, username=JIRA_USER)
    assert await env.release(setting_id) == CredentialPlan.basic(JIRA_USER, JIRA_PAT)


async def test_jira_oauth_setting_is_no_integration(env: Env) -> None:
    setting_id = _add_jira(env, cloud=True, username=JIRA_USER, auth_type="oauth")
    _assert_no_integration(await env.release(setting_id))
    assert env.counts.decrypts == 0
    assert env.counts.port_calls == 0


async def test_cloud_setting_without_a_username_is_refused_by_credential(env: Env) -> None:
    """AC8: the core's `credential()` owns this refusal, so it comes after the decrypt (the secret goes nowhere)."""
    setting_id = _add_jira(env, cloud=True)
    _assert_no_integration(await env.release(setting_id))


@pytest.mark.parametrize(
    "told",
    [
        pytest.param(lambda: STAND_IN, id="api_class"),
        pytest.param(lambda: api_for(JiraConfig(url="https://jira.other.example", token="x")), id="upstream"),
    ],
)
async def test_api_changed_since_the_callers_read_is_refused_in_memory(env: Env, told) -> None:
    setting_id = _add_jira(env, username=JIRA_USER)
    _assert_no_integration(await env.release(setting_id, told()))
    assert env.counts.decrypts == 0


@pytest.mark.parametrize("cloud", [False, True])
async def test_jira_logs_hold_no_token_or_username(env: Env, logs: LogCapture, cloud: bool) -> None:
    releaser = CodeMieReleaser()
    setting_id = _add_jira(env, cloud=cloud, username=JIRA_USER)
    await env.release(setting_id, releaser=releaser)
    await env.release(setting_id, STAND_IN, releaser=releaser)
    env.encryption.error = RuntimeError(JIRA_PAT + JIRA_USER)
    await env.release(setting_id, releaser=releaser)
    assert logs.records
    for value in (JIRA_PAT, JIRA_USER, "enc:" + JIRA_PAT):
        assert value not in logs.text()


# --- credential step through the core (Task 11) ---


class SpyTokens:
    """A `TokenSource` that records every call; it must not be reached on a refusal."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:
        self.calls.append({"provider": provider, "integration_id": integration_id, "user_id": user_id})
        return OAUTH_TOKEN


async def test_github_app_setting_is_refused_by_credential_without_a_token_read(env: Env) -> None:
    setting_id = env.add(
        url="https://github.com/acme",
        token=None,
        extra={"provider": "github", "auth_type": "github_app", "app_id": 1, "private_key": "enc:key"},
    )
    tokens = SpyTokens()
    _assert_no_integration(await env.release(setting_id, releaser=CodeMieReleaser(token_source=tokens)))
    assert tokens.calls == []


async def test_kinds_other_than_authorization_refuse_before_any_decrypt(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GitLabApi, "credential_kinds", lambda self: frozenset({"Private-Token"}))
    _assert_no_integration(await env.release(env.add()))
    assert env.counts.decrypts == 0


async def test_jira_3lo_is_refused_at_release_without_a_token_source_call(env: Env) -> None:
    setting_id = _add_jira(env, cloud=True, username=JIRA_USER, auth_type="oauth")
    tokens = SpyTokens()
    _assert_no_integration(await env.release(setting_id, releaser=CodeMieReleaser(token_source=tokens)))
    assert tokens.calls == []
    assert env.counts.decrypts == 0


class _SwappingResolver(IntegrationResolver):
    """Its decrypted step answers with another Api: a class or an upstream that changed between the two builds."""

    def __init__(self, api) -> None:
        self.api = api

    def resolve_row_decrypted(self, setting_id, row, decrypt, acting_user_id=""):
        super().resolve_row_decrypted(setting_id, row, decrypt, acting_user_id)
        return ResolvedIntegration(setting_id, self.api)


@pytest.mark.parametrize(
    "swapped",
    [
        pytest.param(lambda: GitHubApi.__new__(GitHubApi), id="api_class"),
        pytest.param(lambda: api_for(GitlabConfig(url="https://other.example.com", token=PAT)), id="upstream"),
    ],
)
async def test_api_that_changed_after_decrypt_is_refused(env: Env, swapped) -> None:
    setting_id = env.add()
    releaser = CodeMieReleaser(resolver=_SwappingResolver(swapped()))
    _assert_no_integration(await env.release(setting_id, releaser=releaser))
    assert env.counts.decrypts == 1


async def test_released_credential_comes_from_credential_on_the_decrypted_api(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str | None, str | None, str]] = []
    original = GitLabApi.credential

    def recording(self, facts, tokens):
        seen.append((self._config.token, facts.path, threading.current_thread().name))
        return original(self, facts, tokens)

    monkeypatch.setattr(GitLabApi, "credential", recording)
    setting_id = env.add(url="https://gitlab.example.com/gl", extra={"name": "deploy-bot"})

    assert await env.release(setting_id, path="/gl/api/v4/projects") == CredentialPlan.bearer(PAT)
    assert len(seen) == 1
    token, path, thread = seen[0]
    assert token == PAT  # the decrypted instance, never the no-secret one
    assert path == "/gl/api/v4/projects"  # the request path the gateway handed over, never a probed one
    assert thread.startswith(releaser_module.RELEASE_THREAD_PREFIX)


async def test_release_plans_for_the_request_path_it_is_given(env: Env) -> None:
    setting_id = env.add(url="https://gitlab.example.com/gl", extra={"name": "deploy-bot"})
    assert await env.release(setting_id, path="/gl/g/r.git/git-upload-pack") == CredentialPlan.basic("deploy-bot", PAT)
    assert await env.release(setting_id, path="/gl/api/v4/projects/1") == CredentialPlan.bearer(PAT)
    _assert_no_integration(await env.release(setting_id, path="/gl/users/sign_in"))
    assert not hasattr(releaser_module, "_PROBE_TAILS")


async def test_consent_required_from_credential_is_returned(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    consent = ConsentRequired("gitlab", "s1")
    monkeypatch.setattr(GitLabApi, "credential", lambda self, facts, tokens: consent)
    assert await env.release(env.add()) == consent


async def test_plan_with_a_kind_other_than_authorization_is_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = CredentialPlan(headers=(("Authorization", "Bearer x"),), query=(("private_token", "x"),))
    monkeypatch.setattr(GitLabApi, "credential", lambda self, facts, tokens: plan)
    _assert_no_integration(await env.release(env.add()))
