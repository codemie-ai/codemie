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

"""Reads a user's model override, remembering the answer for the duration of one request.

A chat resolves the model several times and a model list twice, and each resolution reads the override
through a new synchronous session, including the common case where the user has none. Inside a model-access
scope (see model_access_context) the answer is remembered per (user, project), so a request reads it once.

The entries live in the model-access scope, so every thread that inherits the request's context shares them
(asyncio.to_thread does). A plain thread started inside a request does not inherit them and reads the database
each time, which is correct, only not cached. Outside any scope nothing is remembered.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from codemie.rest_api.models.user_model_override import UserModelOverride
from codemie.service.llm.model_access_context import current_scope, model_access_scope


@contextmanager
def request_override_cache() -> Iterator[None]:
    """Remember overrides read inside the block; an identity-less model-access scope until the middleware sets one."""
    with model_access_scope(None):
        yield


def clear_request_override_cache() -> None:
    """Forget what the current request has read; called when the request itself changes an override."""
    scope = current_scope()
    if scope is not None:
        scope.overrides.clear()


def load_user_override(user_id: str | UUID, project_name: str) -> UserModelOverride | None:
    """The user's override for the project, or None when they have none."""
    key = (str(user_id), project_name)
    scope = current_scope()
    cache = scope.overrides if scope is not None else None
    if cache is not None and key in cache:
        return cache[key]
    override = UserModelOverride.get_by_fields({"user_id": key[0], "project_name": project_name})
    if cache is not None:
        cache[key] = override
    return override
