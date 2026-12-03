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

"""Hosted endpoints use the existing authenticator plus a verified credential context."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, NamedTuple

from fastapi import Depends, Request

from codemie.configs import config, logger
from codemie.core.constants import CODEMIE_CLI_CLIENT_VALUE, HEADER_CODEMIE_CLIENT
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.core.hosted_applications.identity import VerifiedIdentityContext
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User

if TYPE_CHECKING:
    from codemie.core.hosted_applications.settings import HostedSettings
    from codemie.service.hosted_applications.runtime import HostedApplicationsRuntime

UNVERIFIED_REQUEST = "The request could not be verified"

# The rule a mutation is judged by, and the fixed reason it was refused for; both are logged, never a header value.
GuardRule = Literal["bearer", "cli", "browser"]
GuardReason = Literal[
    "duplicate",
    "content_type",
    "origin_present",
    "sec_fetch_site_present",
    "marker_missing",
    "marker_mismatch",
    "origin_mismatch",
    "fetch_metadata",
]


class HostedActor(NamedTuple):
    """The platform user who calls a management route, and the hosted sign-in recorded on the request.

    ``identity`` is None when no verified sign-in was recorded; management transactions then refuse writes.
    """

    user: User
    identity: VerifiedIdentityContext | None

    @property
    def principal_id(self) -> str:
        return self.user.id


def hosted_runtime(request: Request) -> HostedApplicationsRuntime:
    """The hosted runtime of this process; 403 FEATURE_DISABLED while application hosting is off."""
    value = getattr(request.app.state, "hosted_applications", None)
    if value is None or not value.settings.enabled:
        raise HostedApplicationError("FEATURE_DISABLED", "Application hosting is unavailable", 403)
    return value


def verified_context(request: Request, user: User) -> VerifiedIdentityContext | None:
    """The verified sign-in of an internal (not external) user, or None when it cannot use the feature."""
    context = getattr(request.state, "hosted_identity", None)
    if (
        not isinstance(context, VerifiedIdentityContext)
        or context.principal_id != user.id
        or user.user_type == config.EXTERNAL_USER_TYPE
        or request.headers.get("x-bind-key") is not None
        or request.headers.get("user-id") is not None
    ):
        return None
    return context


def account_not_supported() -> HostedApplicationError:
    # 403, not 401: signing in again with the same account or method would not help, and the UI must
    # not treat it as an expired session.
    return HostedApplicationError(
        "ACCOUNT_NOT_SUPPORTED", "Applications are available to internal CodeMie accounts only", 403
    )


def require_verified_context(request: Request, user: User) -> VerifiedIdentityContext:
    context = verified_context(request, user)
    if context is None:
        raise account_not_supported()
    return context


async def hosted_identity(request: Request, user: User = Depends(authenticate)) -> VerifiedIdentityContext:
    """Gateway and session routes only: the verified hosted sign-in itself."""
    return require_verified_context(request, user)


async def hosted_actor(request: Request, user: User = Depends(authenticate)) -> HostedActor:
    """Management routes: the platform user, plus the recorded sign-in that the transaction checks for logout."""
    if user.user_type == config.EXTERNAL_USER_TYPE:
        raise account_not_supported()
    return HostedActor(user, verified_context(request, user))


def _refused(rule: GuardRule, reason: GuardReason, *, status: int = 403) -> HostedApplicationError:
    """Log one guard refusal by its rule and fixed reason, never a header value, and return the error to raise."""
    # Hosted errors below 500 are not logged elsewhere, so this line is the only trace of a refused write.
    logger.info(f"Hosted mutation refused: rule={rule} reason={reason}")
    if status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE:
        return HostedApplicationError("UNSUPPORTED_MEDIA_TYPE", "Unsupported request content type", status)
    return HostedApplicationError("CSRF_REJECTED", UNVERIFIED_REQUEST, 403)


def _shape(cookie: str | None, origin: str | None, names: list[str]) -> GuardRule:
    """The rule that judges the request: Bearer without a cookie, CodeMie Code SSO, or a browser."""
    if not cookie and not origin:
        return "bearer"
    if cookie and "origin" not in names:
        return "cli"
    return "browser"


def _cli_reason(request: Request, names: list[str]) -> GuardReason | None:
    """CodeMie Code's SSO write, a shape no browser can send.

    A browser sends ``Origin`` on every write and ``Sec-Fetch-Site`` over HTTPS, and page script can set
    neither, so a present header counts even when empty. The marker needs a CORS preflight.
    """
    if "sec-fetch-site" in names:
        return "sec_fetch_site_present"
    marker = request.headers.get(HEADER_CODEMIE_CLIENT)
    if marker is None:
        return "marker_missing"
    return None if marker == CODEMIE_CLI_CLIENT_VALUE else "marker_mismatch"


def _browser_refusal(
    request: Request, names: list[str], settings: HostedSettings
) -> tuple[GuardRule, GuardReason] | None:
    if request.headers.get("origin") not in settings.ui_origins:
        # The marker next to a foreign Origin: something claims to be CodeMie Code from a web page.
        if HEADER_CODEMIE_CLIENT.lower() in names:
            return "cli", "origin_present"
        return "browser", "origin_mismatch"
    if request.headers.get("sec-fetch-site") not in ("same-origin", "same-site", "cross-site") or (
        request.headers.get("sec-fetch-mode") not in ("cors", "same-origin")
    ):
        return "browser", "fetch_metadata"
    return None


def guard_mutation(
    request: Request, settings: HostedSettings, *, mime: str | tuple[str, ...] = "application/json"
) -> None:
    """``mime`` is the exact media type, or a tuple of exact media types, that the route accepts."""
    critical = {
        "origin",
        "content-type",
        "authorization",
        "cookie",
        "sec-fetch-site",
        "sec-fetch-mode",
        HEADER_CODEMIE_CLIENT.lower(),
    }
    names = [key.decode("ascii").lower() for key, _ in request.scope["headers"]]
    rule = _shape(request.headers.get("cookie"), request.headers.get("origin"), names)
    if any(names.count(name) > 1 for name in critical):
        raise _refused(rule, "duplicate")
    content_type = request.headers.get("content-type", "").lower()
    if mime == "application/json":
        allowed = (mime, mime + "; charset=utf-8")
    else:
        allowed = (mime,) if isinstance(mime, str) else mime
    if content_type not in allowed:
        raise _refused(rule, "content_type", status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
    if rule == "bearer":
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise _refused(rule, "origin_mismatch")
    elif rule == "cli":
        reason = _cli_reason(request, names)
        if reason is not None:
            raise _refused(rule, reason)
    else:
        refusal = _browser_refusal(request, names, settings)
        if refusal is not None:
            raise _refused(*refusal)
