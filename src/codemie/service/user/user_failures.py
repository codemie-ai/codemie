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

"""Classify user ids that cannot be used (missing or deactivated) for per-user failure reports."""

from __future__ import annotations

from enum import StrEnum

from sqlmodel import Session

from codemie.repository.user_repository import user_repository


class UserFailureReason(StrEnum):
    NOT_FOUND = "not_found"
    DEACTIVATED = "deactivated"


def classify_unavailable_users(session: Session, user_ids: list[str]) -> tuple[list[dict], list[str]]:
    """Return (failures, deactivated_message_labels) for ids that are not usable.

    Every input id gets one failure entry, sorted by user_id. A deactivated user's label is its
    name, else its email, else None; a missing user has no label. The message labels are the
    sorted "email, else id" values used in the 409 message.
    """
    inactive = user_repository.get_inactive_users(session, user_ids)
    failures: list[dict] = []
    for user_id in sorted(user_ids):
        if user_id in inactive:
            name, email = inactive[user_id]
            failures.append(
                {"user_id": user_id, "reason": UserFailureReason.DEACTIVATED, "label": name or email or None}
            )
        else:
            failures.append({"user_id": user_id, "reason": UserFailureReason.NOT_FOUND, "label": None})
    message_labels = sorted(email or user_id for user_id, (_name, email) in inactive.items())
    return failures, message_labels
