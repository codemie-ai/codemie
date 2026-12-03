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

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.requests import Request

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.security.hosted_applications import (
    UNVERIFIED_REQUEST,
    guard_mutation,
    require_verified_context,
)

SETTINGS = SimpleNamespace(ui_origins=("https://codemie.example.com",))
MARKER = "X-CodeMie-Client"
HOSTED_ORIGIN = "https://v-" + "a" * 32 + ".content.net"
COVER_TYPES = ("image/png", "image/jpeg", "image/webp")


def request(headers, method="POST"):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/",
            "headers": [(name.lower().encode(), value.encode()) for name, value in headers],
            "state": {},
        }
    )


def shaped(headers: dict[str, str], changes: dict[str, str | None]) -> Request:
    for key, value in changes.items():
        if value is None:
            headers.pop(key, None)
        else:
            headers[key] = value
    return request(list(headers.items()))


def browser(**changes):
    headers = {
        "Cookie": "auth=test",
        "Origin": "https://codemie.example.com",
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Content-Type": "application/json",
    }
    return shaped(headers, changes)


def cli(**changes: str | None) -> Request:
    """CodeMie Code's SSO write: the session cookie and the marker, and no browser-only header."""
    headers = {"Cookie": "codemie_access_token=t", MARKER: "codemie-cli", "Content-Type": "application/json"}
    return shaped(headers, changes)


def outcome(req: Request, **options: str | tuple[str, ...]) -> tuple[str, int] | None:
    try:
        guard_mutation(req, SETTINGS, **options)
    except HostedApplicationError as error:
        return error.code, error.status
    return None


def test_exact_ui_origin_cookie_mutation():
    guard_mutation(browser(), SETTINGS)


@pytest.mark.parametrize(
    "changes",
    [
        {"Origin": HOSTED_ORIGIN},
        {"Origin": "https://codemie.example.com.attacker.net"},
        {"Origin": None},
        {"Sec-Fetch-Site": None},
        {"Sec-Fetch-Mode": "navigate"},
        {"Content-Type": "text/plain"},
        {"Content-Type": "application/json; charset=shift-jis"},
    ],
)
def test_cookie_csrf_guards_fail_closed(changes):
    with pytest.raises(HostedApplicationError) as error:
        guard_mutation(browser(**changes), SETTINGS)
    assert error.value.status in (403, 415)


def test_bearer_only_cli_can_omit_browser_headers():
    guard_mutation(request([("Authorization", "Bearer signed-token"), ("Content-Type", "application/json")]), SETTINGS)


def test_cookie_plus_bearer_still_requires_cookie_csrf_guard():
    with pytest.raises(HostedApplicationError):
        guard_mutation(
            request(
                [
                    ("Cookie", "auth=test"),
                    ("Authorization", "Bearer signed-token"),
                    ("Content-Type", "application/json"),
                ]
            ),
            SETTINGS,
        )


def test_duplicate_origins_are_rejected():
    req = browser()
    req.scope["headers"].append((b"origin", b"https://attacker.net"))
    with pytest.raises(HostedApplicationError):
        guard_mutation(req, SETTINGS)


@pytest.mark.parametrize(
    ("changes", "mime"),
    [
        ({}, "application/json"),
        ({"Cookie": "_oauth2_proxy=abc"}, "application/json"),
        # An ingress may inject a Bearer token next to the cookie; the identity layer resolves it.
        ({"Authorization": "Bearer t"}, "application/json"),
        # Node fetch sends Sec-Fetch-Mode without Sec-Fetch-Site.
        ({"Sec-Fetch-Mode": "cors"}, "application/json"),
        ({"Content-Type": "application/octet-stream"}, "application/octet-stream"),
        ({"Content-Type": "image/png"}, COVER_TYPES),
    ],
)
def test_cli_sso_shape_passes(changes, mime):
    guard_mutation(cli(**changes), SETTINGS, mime=mime)


@pytest.mark.parametrize(
    "changes",
    [
        {MARKER: None},
        {MARKER: "other"},
        {MARKER: ""},
        {MARKER: "codemie_cli"},
        {MARKER: "Codemie-CLI"},
        {MARKER: "codemie-cli "},
        {"Sec-Fetch-Site": "none"},
        {"Origin": ""},
        {"Origin": "null"},
        {"Origin": "https://attacker.net"},
        {"Origin": HOSTED_ORIGIN},
    ],
)
def test_cli_shape_refused(changes):
    assert outcome(cli(**changes)) == ("CSRF_REJECTED", 403)


@pytest.mark.parametrize(
    "origin",
    ["https://codemie.example.com", HOSTED_ORIGIN, "https://attacker.net", "http://localhost:3000", "null", ""],
)
def test_marker_keeps_origin_outcomes(origin):
    assert outcome(browser(Origin=origin, **{MARKER: "codemie-cli"})) == outcome(browser(Origin=origin))


def test_empty_cookie_with_marker_is_bearer_rule():
    assert outcome(cli(Cookie="")) == ("CSRF_REJECTED", 403)
    guard_mutation(cli(Cookie="", Authorization="Bearer t"), SETTINGS)


def test_empty_origin_bearer_path_unchanged():
    guard_mutation(
        request([("Origin", ""), ("Authorization", "Bearer t"), ("Content-Type", "application/json")]), SETTINGS
    )


def duplicated(req: Request) -> Request:
    req.scope["headers"].append((MARKER.lower().encode(), b"codemie-cli"))
    return req


@pytest.mark.parametrize(
    "req",
    [
        cli,
        lambda: browser(**{MARKER: "codemie-cli"}),
        lambda: request([("Authorization", "Bearer t"), ("Content-Type", "application/json"), (MARKER, "codemie-cli")]),
    ],
    ids=["cli", "browser", "bearer"],
)
def test_duplicate_marker_refused(req):
    assert outcome(duplicated(req())) == ("CSRF_REJECTED", 403)


def test_unverified_request_names_no_browser():
    assert UNVERIFIED_REQUEST == "The request could not be verified"
    with pytest.raises(HostedApplicationError) as error:
        guard_mutation(cli(**{MARKER: None}), SETTINGS)
    assert error.value.message == "The request could not be verified"


SECRET_COOKIE = "codemie_access_token=s3cret-value"
ATTACKER = "https://attacker.net"


@pytest.mark.parametrize(
    ("req", "rule", "reason", "status"),
    [
        (lambda: duplicated(cli(Cookie=SECRET_COOKIE)), "cli", "duplicate", 403),
        (lambda: cli(Cookie=SECRET_COOKIE, **{"Content-Type": "text/plain"}), "cli", "content_type", 415),
        (lambda: cli(Cookie=SECRET_COOKIE, **{"Sec-Fetch-Site": "cross-site"}), "cli", "sec_fetch_site_present", 403),
        (lambda: cli(Cookie=SECRET_COOKIE, **{MARKER: None}), "cli", "marker_missing", 403),
        (lambda: cli(Cookie=SECRET_COOKIE, **{MARKER: "other"}), "cli", "marker_mismatch", 403),
        (lambda: cli(Cookie=SECRET_COOKIE, Origin=ATTACKER), "cli", "origin_present", 403),
        # The Bearer rule judges requests without a cookie, so this case alone sends none.
        (lambda: request([("Content-Type", "application/json")]), "bearer", "origin_mismatch", 403),
        (lambda: browser(Cookie=SECRET_COOKIE, Origin=ATTACKER), "browser", "origin_mismatch", 403),
        (lambda: browser(Cookie=SECRET_COOKIE, **{"Sec-Fetch-Mode": "navigate"}), "browser", "fetch_metadata", 403),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_refusal_logs_rule_and_reason(req, rule, reason, status):
    # The application logger does not propagate to the root logger, so caplog cannot see it.
    with patch("codemie.rest_api.security.hosted_applications.logger") as logger:
        with pytest.raises(HostedApplicationError) as error:
            guard_mutation(req(), SETTINGS)
    assert error.value.status == status
    logger.info.assert_called_once()
    line = logger.info.call_args.args[0]
    assert f"rule={rule}" in line and f"reason={reason}" in line
    assert not any(value in line for value in ("s3cret-value", "other", "attacker.net"))


def test_coalesced_user_alone_cannot_supply_verified_identity():
    with pytest.raises(HostedApplicationError) as error:
        require_verified_context(request([]), SimpleNamespace(id="user", user_type="regular"))
    # 403, never 401: the UI treats a 401 as an expired session and would loop through sign-in.
    assert (error.value.code, error.value.status) == ("ACCOUNT_NOT_SUPPORTED", 403)
