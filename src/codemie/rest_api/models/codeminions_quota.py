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

"""CodeMinions compute-limit tables: usage per project, user and UTC month, the once-per-month quota notices and the
answers to quota questions that wait to be applied to their session."""

from datetime import datetime

from sqlalchemy import DateTime, UniqueConstraint
from sqlalchemy import Column, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from codemie.rest_api.models.codeminions import SESSION_ID_FOREIGN_KEY, utcnow

COMPUTE_USAGE_TABLE = "codeminions_compute_usage"
QUOTA_NOTICES_TABLE = "codeminions_quota_notices"
PENDING_ANSWERS_TABLE = "codeminions_pending_answers"

COMPUTE_USAGE_UNIQUE_NAME = "uq_codeminions_compute_usage_scope"
QUOTA_NOTICE_UNIQUE_NAME = "uq_codeminions_quota_notices_scope"
PENDING_ANSWER_UNIQUE_NAME = "uq_codeminions_pending_answers_question"


class CodeMinionsComputeUsage(SQLModel, table=True):
    """Plain seconds of compute one user used in one project, at one session size, during one UTC month."""

    __tablename__ = COMPUTE_USAGE_TABLE
    __table_args__ = (UniqueConstraint("project", "user_id", "month_start", "size", name=COMPUTE_USAGE_UNIQUE_NAME),)

    id: int | None = Field(default=None, primary_key=True)
    project: str = Field(sa_column=Column("project", Text, nullable=False))
    user_id: str
    month_start: datetime = Field(sa_column=Column("month_start", DateTime(timezone=True), nullable=False))
    size: str = Field(sa_column=Column("size", Text, nullable=False))
    seconds: float = Field(default=0)


class CodeMinionsQuotaNotice(SQLModel, table=True):
    """A quota warning already shown to a user for one scope in one month, so it is shown once."""

    __tablename__ = QUOTA_NOTICES_TABLE
    __table_args__ = (UniqueConstraint("user_id", "scope_kind", "scope_key", "month", name=QUOTA_NOTICE_UNIQUE_NAME),)

    id: int | None = Field(default=None, primary_key=True)
    user_id: str
    scope_kind: str
    scope_key: str
    month: str


class CodeMinionsPendingAnswer(SQLModel, table=True):
    """An answer to a quota question, kept until the session it belongs to takes it."""

    __tablename__ = PENDING_ANSWERS_TABLE
    __table_args__ = (UniqueConstraint("session_id", "question_id", name=PENDING_ANSWER_UNIQUE_NAME),)

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", index=True)
    question_id: str
    question_text: str = Field(sa_column=Column("question_text", Text, nullable=False))
    answer: str | None = Field(default=None, sa_column=Column("answer", Text, nullable=True))
    # Names of the files the answer carries; null when it has none.
    file_names: list[str] | None = Field(default=None, sa_column=Column("file_names", JSONB, nullable=True))
    created_at: datetime = Field(default_factory=utcnow)
    applied_at: datetime | None = Field(default=None)
