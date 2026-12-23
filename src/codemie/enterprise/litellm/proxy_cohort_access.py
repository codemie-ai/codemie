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

"""Cohort model access on the LLM proxy and gateway (EPMCDME-19241, AC14).

The proxy applies platform -> cohort -> project to the requested model, before any router decision,
and narrows the proxied /v1/models list the same way. The project step uses the project the request is
attributed to (the member's header project, else their default project), with the user's personal override
in it; the personal project has no project step.

Everything here reads the database synchronously, so the async proxy calls it through asyncio.to_thread.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from fastapi import HTTPException

from codemie.configs import logger
from codemie.core.constants import LLM_MODEL, PROJECT
from codemie.core.exceptions import CohortAccessUnavailableException, ModelAvailabilityException
from codemie.service.budget.attribution_resolver import member_projects, member_spelling
from codemie.service.llm.model_access import ModelAccess
from codemie.service.llm.model_access_context import cohort_list, current_user_id, model_access_scope
from codemie.service.llm_service.llm_service import llm_service

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMRouter
    from codemie.rest_api.security.user import User

#: Endpoints whose models the cohort lists never limit: embedding models are out of scope.
_EMBEDDINGS_ROUTE_SUFFIX = "embeddings"


def is_embeddings_endpoint(endpoint: str) -> bool:
    """True for /v1/embeddings and /embeddings: embedding models are not limited by cohorts."""
    return endpoint.split("?", 1)[0].strip("/").lower().endswith(_EMBEDDINGS_ROUTE_SUFFIX)


_URLENCODED = "application/x-www-form-urlencoded"
FORM_MODEL_UNREADABLE = "The model of a form request could not be read"
BODY_UNREADABLE = "The request body could not be read. Send it as an uncompressed JSON object"


#: Models LiteLLM calls when the requested one fails; it reads them from the body or its router_settings_override.
_FALLBACK_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")


def _strip_fallbacks(body: Any) -> bool:
    """Drop the fallback models, which nothing checks, from a JSON body in place. True when it changed."""
    if not isinstance(body, dict):
        return False
    changed = False
    for settings in (body, body.get("router_settings_override")):
        if isinstance(settings, dict):
            for name in _FALLBACK_FIELDS:
                changed = settings.pop(name, None) is not None or changed
    return changed


def form_model(content_type: str, body: bytes) -> str | None:
    """The `model` field of a form body (urlencoded or multipart), or None when it cannot be parsed or does not
    hold exactly one: LiteLLM reads the last of several."""
    try:
        if content_type.partition(";")[0].strip().lower() == _URLENCODED:
            values = parse_qs(body.decode("utf-8"), keep_blank_values=True).get("model", [])
            return (values[0].strip() or None) if len(values) == 1 else None
        message = BytesParser(policy=policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body
        )
        parts = [p for p in message.iter_parts() if p.get_param("name", header="content-disposition") == "model"]
        if len(parts) == 1:
            value = parts[0].get_content()
            value = value.decode("utf-8") if isinstance(value, bytes) else value
            return value.strip() or None
    except (ValueError, LookupError):
        return None
    return None


def proxy_access_project(request_info: dict[str, Any], user: User) -> str | None:
    """The project whose list (or the user's override in it) is the project step of a proxied call.

    The project the request is attributed to: a member's header project, else their default project, also when
    the caller names none (the integration gateway). The personal project (named by the username or email) has no
    project list, so it yields None.
    """
    project = request_info.get(PROJECT) or member_spelling(user.default_project, member_projects(user))
    if not isinstance(project, str) or not project or project in {user.username, user.email}:
        return None
    return project


@contextmanager
def model_access_for(user_id: str | None) -> Iterator[None]:
    """Run under a model-access scope acting for user_id: the open one when it already acts for them (the web
    path), else a fresh one (the gateway routes, whose callers are not authenticated by the request middleware)."""
    if user_id is not None and current_user_id() == user_id:
        yield
        return
    with model_access_scope(user_id):
        yield


def model_access_refusal(exc: ModelAvailabilityException) -> HTTPException:
    """The proxy refuses with 403 and the exception's message and details (which name the allowed models), or
    with 503 when the cohort lists could not be read, so the client may retry."""
    status = (
        HTTPStatus.SERVICE_UNAVAILABLE if isinstance(exc, CohortAccessUnavailableException) else HTTPStatus.FORBIDDEN
    )
    return HTTPException(status_code=status, detail=f"{exc.message}. {exc.details}")


def _allowed_model(access: ModelAccess, requested: str, rewritable: bool, can_route: bool) -> str:
    """The model to forward: a rewritable model is switched to an allowed one, any other is checked as is."""
    if not rewritable:
        access.check(requested)
        return requested
    return access.choose(
        [requested],
        context="llm_proxy",
        require=lambda name: name == requested or can_route or not access.is_router(name),
    )


def enforce_cohort_model(  # noqa: PLR0913  # the request parts the proxy already holds, passed through to_thread
    user: User,
    request_info: dict[str, Any],
    body_bytes: bytes,
    request_body: Any,
    project: str | None = None,
    *,
    path_model: str | None = None,
    can_route: bool = False,
    form_content_type: str | None = None,
    body_unreadable: bool = False,
) -> tuple[bytes, Any]:
    """Apply platform -> cohort -> project to the requested model (request_info[LLM_MODEL]), before any routing.

    A model taken from the JSON body is switched to an allowed one. A model the proxy cannot rewrite is checked
    and refused when disallowed: one named in the URL path (the downstream URL keeps it, whatever the JSON body
    says), one in a form body (form_content_type; a form whose model cannot be read is refused for a limited
    caller), or one from the CLI model header. A body the proxy cannot read (body_unreadable: compressed, or not a
    JSON object) is refused for a limited caller, since its model and fallbacks cannot be checked. A router is
    authorized as a whole (its own name and every model it can call, its classifier included, by the cohort; its own
    name by the project), as /v1/models lists it, so neither the tier it routes to nor its classifier call needs a
    check.
    can_route tells whether this endpoint resolves a router to a tier: without it a switch never lands on a
    router name, which the proxy cannot forward. Fallback models in the body are dropped, since LiteLLM would
    call them unchecked.
    Refusals are 403s naming the allowed models, and for a router its disallowed ones; unreadable cohort lists are
    a 503. Without a cohort limit nothing changes.
    """
    if form_content_type is not None:
        requested = path_model or form_model(form_content_type, body_bytes)
    else:
        requested = path_model or request_info.get(LLM_MODEL)
    if not requested and form_content_type is None and not body_unreadable:
        return body_bytes, request_body
    rewritable = (
        not path_model
        and form_content_type is None
        and isinstance(request_body, dict)
        and request_body.get("model") == requested
    )
    with model_access_for(user.id):
        try:
            if cohort_list("llm_proxy") is None:
                return body_bytes, request_body
            if body_unreadable:
                raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail=BODY_UNREADABLE)
            if not requested:
                raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail=FORM_MODEL_UNREADABLE)
            chosen = _allowed_model(ModelAccess.for_user(user.id, project), requested, rewritable, can_route)
        except ModelAvailabilityException as exc:
            raise model_access_refusal(exc) from None
    changed = _strip_fallbacks(request_body)
    if chosen != requested:
        request_body["model"] = chosen
        request_info[LLM_MODEL] = chosen
        changed = True
        logger.info(f"LLM proxy switched a disallowed model: requested={requested!r} chosen={chosen!r}")
    if not changed:
        return body_bytes, request_body
    return json.dumps(request_body).encode("utf-8"), request_body


def narrow_models_to_cohort(
    data: list[Any], routers: list[LLMRouter], user_id: str | None, project: str | None = None
) -> tuple[list[Any], list[LLMRouter]]:
    """For a cohort-limited caller keep only the models and routers a request in project would be allowed.

    Embedding models stay listed: cohorts do not limit them."""
    with model_access_for(user_id):
        try:
            if cohort_list("llm_proxy_models") is None:
                return data, routers
        except CohortAccessUnavailableException as exc:
            raise model_access_refusal(exc) from None
        access = ModelAccess.for_user(user_id, project)
        embeddings = {
            name for m in llm_service.get_all_embedding_model_info() for name in (m.base_name, m.deployment_name)
        }
        kept = [e for e in data if not isinstance(e, dict) or e.get("id") in embeddings or access.allows(e.get("id"))]
        kept_routers = [r for r in routers if access.allows(r.base_name)]
        return kept, kept_routers
