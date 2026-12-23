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

"""Cohort key: the identity of a cohort, and the one resolver from a cohort id to its kind and key.

A custom cohort's id is its stored uuid and its key is that id. A predefined cohort has no row: its id is
"p." followed by the URL-safe base64 of "<attribute>\0<value>", and its key is (attribute, value). Stored
custom ids are uuids and never start with "p.", so the two kinds cannot collide.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.repository.user_enrichment_repository import COHORT_ATTRIBUTES
from codemie.rest_api.models.cohort import KIND_CUSTOM, KIND_PREDEFINED, Cohort

PREDEFINED_PREFIX = "p."
_SEPARATOR = "\0"


@dataclass(frozen=True)
class ResolvedCohort:
    """kind is KIND_CUSTOM or KIND_PREDEFINED; (key_a, key_b) is the assignment key.

    Custom: key_a is the cohort id, key_b is None and cohort is the stored row.
    Predefined: key_a is the attribute, key_b the value and cohort is None.
    """

    kind: str
    key_a: str
    key_b: str | None
    cohort: Cohort | None = None


def predefined_id(attribute: str, value: str) -> str:
    """Deterministic id of the predefined cohort (attribute, value). Raises ValueError on an unusable key."""
    if attribute not in COHORT_ATTRIBUTES:
        raise ValueError(f"Unsupported cohort attribute: {attribute}")
    if not value or not value.strip():
        raise ValueError("A predefined cohort needs a non-empty value")
    raw = f"{attribute}{_SEPARATOR}{value}".encode()
    return PREDEFINED_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_predefined_id(cohort_id: str) -> tuple[str, str]:
    """Inverse of predefined_id. Raises NotFoundException for anything that is not a valid predefined id."""
    try:
        if not cohort_id.startswith(PREDEFINED_PREFIX):
            raise ValueError("missing prefix")
        payload = cohort_id[len(PREDEFINED_PREFIX) :]
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
        attribute, separator, value = raw.partition(_SEPARATOR)
        if not separator:
            raise ValueError("missing separator")
        if predefined_id(attribute, value) != cohort_id:
            raise ValueError("not canonical")
    except ValueError as exc:  # binascii.Error and UnicodeDecodeError are ValueErrors
        raise NotFoundException(f"Cohort '{cohort_id}' not found") from exc
    return attribute, value


async def resolve(session: AsyncSession, cohort_id: str) -> ResolvedCohort:
    """Map a cohort id to its kind and key. Serves members, models and delete.

    Raises NotFoundException for a malformed id, an unknown custom id or an unsupported predefined key.
    A predefined id is not checked against live data: it stays addressable when no user holds the value
    (an orphaned assignment can still be cleared).
    """
    if cohort_id.startswith(PREDEFINED_PREFIX):
        attribute, value = decode_predefined_id(cohort_id)
        return ResolvedCohort(KIND_PREDEFINED, attribute, value)
    cohort = await cohort_repository.get(session, cohort_id) if cohort_id else None
    if cohort is None:
        raise NotFoundException(f"Cohort '{cohort_id}' not found")
    return ResolvedCohort(KIND_CUSTOM, cohort.id, None, cohort)
