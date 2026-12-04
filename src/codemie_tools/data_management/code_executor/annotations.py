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

"""
Helpers for validating Kubernetes pod annotations supplied to the Code Executor.
"""

import json
import re

_ANNOTATION_NAME_RE = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?")
_ANNOTATION_PREFIX_RE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
_MAX_PREFIX_LENGTH = 253
_MAX_NAME_LENGTH = 63


def parse_json_or_native(value: object, field_name: str) -> object | None:
    """Normalise a config value that may arrive as a JSON string or a native container.

    None, a blank string and an empty dict give None. A non-blank string is parsed as JSON;
    a JSON null is rejected because it is not a container. Any other value, including an empty
    list, tuple or set, is returned unchanged so the caller can reject it as the wrong type.
    """
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip() == "":
            return None
        try:
            value = json.loads(value)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid {field_name} JSON: {e}") from e
        if value is None:
            raise ValueError(f"Invalid {field_name} type: JSON null. Must be a JSON object")
    if isinstance(value, dict) and not value:
        return None
    return value


_INVALID_KEY_PREFIX = "Invalid pod_annotations key"


def validate_annotation_key(key: object) -> None:
    """Validate a Kubernetes annotation key: optional DNS-subdomain prefix, '/', then a name."""
    if not isinstance(key, str) or not key:
        raise ValueError(f"{_INVALID_KEY_PREFIX} {key!r}: must be a non-empty string")
    prefix, sep, name = key.rpartition("/")
    if sep and (
        "/" in prefix or not prefix or len(prefix) > _MAX_PREFIX_LENGTH or not _ANNOTATION_PREFIX_RE.fullmatch(prefix)
    ):
        raise ValueError(f"{_INVALID_KEY_PREFIX} {key!r}: prefix must be a DNS subdomain of at most 253 characters")
    if len(name) > _MAX_NAME_LENGTH or not _ANNOTATION_NAME_RE.fullmatch(name):
        raise ValueError(
            f"{_INVALID_KEY_PREFIX} {key!r}: name must be at most 63 characters, "
            "alphanumeric at both ends, with '-', '_' or '.' inside"
        )
