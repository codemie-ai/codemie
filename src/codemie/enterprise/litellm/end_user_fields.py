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

import json

_TOP_LEVEL_END_USER_FIELDS = ("user", "safety_identifier")
_NESTED_END_USER_FIELDS = (("metadata", "user_id"), ("litellm_metadata", "user"))
_FORM_MEDIA_TYPES = frozenset({"application/x-www-form-urlencoded", "multipart/form-data"})
_MISSING = object()


def is_form_media_type(content_type: str | None) -> bool:
    media_type = (content_type or "").partition(";")[0].strip().lower()
    return media_type in _FORM_MEDIA_TYPES


def strip_end_user_fields(body_bytes: bytes) -> bytes:
    body = _load_json(body_bytes)
    if not isinstance(body, dict):
        return body_bytes

    removed = [_pop(body, field) for field in _TOP_LEVEL_END_USER_FIELDS]
    removed += [_pop_nested(body, parent, field) for parent, field in _NESTED_END_USER_FIELDS]
    if not any(removed):
        return body_bytes
    return json.dumps(body).encode()


def _pop_nested(body: dict[str, object], parent_key: str, field: str) -> bool:
    parent = body.get(parent_key)
    if isinstance(parent, dict):
        return _pop(parent, field)
    if not isinstance(parent, str):
        return False

    parsed = _load_json(parent)
    if not isinstance(parsed, dict) or not _pop(parsed, field):
        return False
    body[parent_key] = json.dumps(parsed)
    return True


def _pop(container: dict[str, object], key: str) -> bool:
    return container.pop(key, _MISSING) is not _MISSING


def _load_json(raw: str | bytes) -> object:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None
