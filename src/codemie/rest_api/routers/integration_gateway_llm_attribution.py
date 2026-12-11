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

"""Attribution and header policy of the integration-gateway LLM routes.

A gateway caller is attributed from its session and user only: no inbound header is an input, and no inbound
credential or LiteLLM control header goes downstream. The user proxy routes do not use any of this.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from codemie.core.constants import (
    BRANCH,
    CHROME_EXTENSION,
    CLIENT_TYPE,
    CODEMIE_CLI,
    INTEGRATION,
    LLM_MODEL,
    PROJECT,
    REPOSITORY,
    REQUEST_ID,
    SESSION_ID,
    USER_AGENT,
)
from codemie.enterprise.litellm.proxy_router import CLI_REQUESTED_PROJECT, UNKNOWN
from codemie.rest_api.security.authentication import BEARER_AUTHORIZATION_HEADER
from codemie.service.budget.attribution_resolver import member_projects, member_spelling

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

#: Credential headers a gateway caller may send. Gateway routes strip them all: the caller's token
#: authenticated it to CodeMie, and the key downstream is the one attribution picked, never a client's.
GATEWAY_STRIP_HEADERS = frozenset(
    {
        BEARER_AUTHORIZATION_HEADER.lower(),
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "x-litellm-api-key",
        "ocp-apim-subscription-key",
        "cookie",
        # Proxy headers describe the sandbox's hop to the gateway, not ours to LiteLLM. Forwarded on, an
        # `X-Forwarded-Proto: http` makes LiteLLM's ingress answer 308 to its external https address.
        "forwarded",
        "x-real-ip",
    }
)

#: Header-name prefixes a gateway caller may not set downstream: LiteLLM reads keys, tags, budgets and
#: routing from its `x-litellm-*` headers, so none of them is the caller's to choose. `x-forwarded-*` are the
#: sandbox's proxy headers (see GATEWAY_STRIP_HEADERS).
GATEWAY_STRIP_PREFIXES = ("x-litellm-", "x-forwarded-")

#: Top-level body keys a gateway caller may not send downstream. Denylist, not verified against the deployed
#: LiteLLM version: its banned request params and clientside credentials (`api_base`, `base_url`, `api_key`,
#: `api_version`, `organization`, `custom_llm_provider`, `extra_headers`), `user_config` (per-request router),
#: `mock_response` (canned reply), `litellm_params` (caller-named), `user` (end-user id when
#: `x-litellm-customer-id` is absent), `tags`/`metadata`/`litellm_metadata` (routing tags, the body twin of
#: `x-litellm-tags`; `litellm_metadata` on /v1/messages and /v1/responses), per-request provider credentials
#: (`aws_*`, `vertex_*`, `azure_ad_token`, `api_type`), routing (`fallbacks`, `context_window_fallbacks`,
#: `num_retries`) and `extra_body` (provider passthrough).
GATEWAY_STRIP_BODY_FIELDS = frozenset(
    {
        "api_base",
        "base_url",
        "api_key",
        "api_version",
        "organization",
        "custom_llm_provider",
        "extra_headers",
        "user_config",
        "mock_response",
        "litellm_params",
        "user",
        "tags",
        "metadata",
        "litellm_metadata",
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "aws_region_name",
        "vertex_project",
        "vertex_location",
        "vertex_credentials",
        "azure_ad_token",
        "api_type",
        "fallbacks",
        "context_window_fallbacks",
        "num_retries",
        "extra_body",
    }
)

#: The client category a gateway caller reports, so its spend is CLI traffic (AC9) without trusting a header.
GATEWAY_CLIENT_TYPE = "codemie-cli"


def gateway_request_info(user: User, project: str | None, request_id: str | None = None) -> dict[str, Any]:
    """Request info for a gateway caller, built from its session and user only - no header is read.

    The session's project counts only while the user is still a member of it (the CLI header rule,
    `member_spelling`); otherwise no project is named and attribution walks default -> personal, while
    credentials fall back personal key -> app key. The session id is generated; the request id is the caller's
    `request_id` when it has one (calls that share it are one unit of spend), else generated per call. The client is
    CLI traffic.
    """
    spelling = member_spelling(project, member_projects(user))
    return {
        CLIENT_TYPE: GATEWAY_CLIENT_TYPE,
        SESSION_ID: str(uuid.uuid4()),
        REQUEST_ID: request_id or str(uuid.uuid4()),
        LLM_MODEL: UNKNOWN,
        USER_AGENT: UNKNOWN,
        CODEMIE_CLI: "",
        CHROME_EXTENSION: "",
        BRANCH: "",
        REPOSITORY: "",
        PROJECT: spelling,
        CLI_REQUESTED_PROJECT: spelling,
        INTEGRATION: None,
    }
