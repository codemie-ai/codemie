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

"""`PortTokenSource`: the `TokenSource` over `ToolOAuthTokenPort`. One re-read after a lost refresh race or an empty
read, never more (AC8); missing consent is `ConsentRequired`; every other token-store error raises. The port is a
counting fake."""

from __future__ import annotations

import sys
import uuid
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from codemie.service.integration_credentials import token_source as token_source_module
from codemie.service.integration_credentials.token_source import PortTokenSource
from codemie_integrations.token_source import TokenSource
from codemie_integrations.values import ConsentRequired
from tests.codemie.service.oauth import tms_stub
from tests.codemie.service.oauth.tms_stub import install_tms_stub

# Built at runtime, so no literal secret lands in the repository.
OAUTH_TOKEN = "oauth-" + uuid.uuid4().hex


class FakePort:
    """`ToolOAuthTokenPort` stand-in: answers in order; an exception in the list is raised."""

    def __init__(self) -> None:
        self.answers: list[Any] = []
        self.calls: list[tuple[str, str]] = []

    def get_oauth2_token_or_none(self, *, user_id: str, integration_id: str):
        self.calls.append((user_id, integration_id))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def port(monkeypatch) -> FakePort:
    fake = FakePort()
    monkeypatch.setattr(token_source_module, "ToolOAuthTokenPort", fake)
    return fake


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


def _read() -> str | ConsentRequired:
    return PortTokenSource().access_token(provider="gitlab", integration_id="s1", user_id="u1")


def test_it_is_a_token_source() -> None:
    assert isinstance(PortTokenSource(), TokenSource)


def test_token_is_read_for_the_user_and_setting(port: FakePort, tms: ModuleType) -> None:
    port.answers = [_token()]
    assert _read() == OAUTH_TOKEN
    assert port.calls == [("u1", "s1")]


def test_lost_race_then_token_rereads_once(port: FakePort, tms: ModuleType) -> None:
    port.answers = [_lost(tms), _token()]
    assert _read() == OAUTH_TOKEN
    assert len(port.calls) == 2


def test_lost_race_reason_is_read_from_the_enterprise_module(
    port: FakePort, tms: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason is the vault's own constant, not a restated string: a renamed reason still triggers the re-read."""
    monkeypatch.setattr(
        tms, "TMSFailureReason", SimpleNamespace(CONCURRENT_REFRESH_LOST=SimpleNamespace(value="lost_v2"))
    )
    port.answers = [tms.TokenRefreshError("lost_v2"), _token()]
    assert _read() == OAUTH_TOKEN
    assert len(port.calls) == 2


def test_lost_race_matches_the_installed_enterprise_package() -> None:
    """Contract with the real vault: runs only when codemie-enterprise is installed (not the test stub)."""
    real = sys.modules.get("codemie_enterprise.mcp_auth") or pytest.importorskip("codemie_enterprise.mcp_auth")
    if getattr(real, "__file__", None) is None:
        pytest.skip("codemie-enterprise is not installed; the stub is in place")
    reason = real.TMSFailureReason.CONCURRENT_REFRESH_LOST.value
    assert reason == tms_stub.TMSFailureReason.CONCURRENT_REFRESH_LOST.value
    assert token_source_module.lost_refresh_race(real.TokenRefreshError(reason))
    assert not token_source_module.lost_refresh_race(
        real.TokenRefreshError(real.TMSFailureReason.REFRESH_TIMEOUT.value)
    )


def test_empty_read_then_token_rereads_once(port: FakePort, tms: ModuleType) -> None:
    port.answers = [None, _token()]
    assert _read() == OAUTH_TOKEN
    assert len(port.calls) == 2


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param([None, None], id="no_stored_connection"),
        pytest.param(["lost", None], id="lost_then_empty"),
        pytest.param([_token(""), _token("")], id="empty_access_token"),
    ],
)
def test_no_usable_token_is_consent_required_after_one_reread(port: FakePort, tms: ModuleType, answers: list) -> None:
    port.answers = [_lost(tms) if a == "lost" else a for a in answers]
    result = _read()
    assert isinstance(result, ConsentRequired)
    assert (result.provider, result.integration_id) == ("gitlab", "s1")
    assert len(port.calls) == 2


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param(["lost", "lost"], id="lost_twice"),
        pytest.param([None, "error"], id="empty_then_error"),
        pytest.param(["lost", "error"], id="lost_then_error"),
    ],
)
def test_second_read_error_raises(port: FakePort, tms: ModuleType, answers: list) -> None:
    mapping = {"lost": lambda: _lost(tms), "error": lambda: tms.TMSUnavailable("down")}
    port.answers = [mapping[a]() if isinstance(a, str) else a for a in answers] + [_token()]
    with pytest.raises(Exception) as raised:
        _read()
    assert isinstance(raised.value, (tms.TokenRefreshError, tms.TMSUnavailable))
    assert len(port.calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        pytest.param("refresh_timeout", id="refresh_timeout"),
        pytest.param("tms_unavailable", id="tms_unavailable"),
        pytest.param("tms_off", id="tms_off_runtime_error"),
    ],
)
def test_other_errors_raise_without_retry(port: FakePort, tms: ModuleType, error: str) -> None:
    exception = {
        "refresh_timeout": tms.TokenRefreshError("refresh_timeout"),
        "tms_unavailable": tms.TMSUnavailable("down"),
        # `_require_tms` with TMS off (prod) or a mock not allowed (non-prod).
        "tms_off": RuntimeError("Tool OAuth requires enterprise TMS."),
    }[error]
    port.answers = [exception, _token()]
    with pytest.raises(type(exception)):
        _read()
    assert len(port.calls) == 1


def test_lost_race_without_the_enterprise_package_raises_without_retry(
    port: FakePort, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No vault package: nothing can be a lost race, so the error is final."""
    monkeypatch.setitem(sys.modules, "codemie_enterprise.mcp_auth", None)
    port.answers = [RuntimeError("concurrent_refresh_lost"), _token()]
    with pytest.raises(RuntimeError):
        _read()
    assert len(port.calls) == 1
