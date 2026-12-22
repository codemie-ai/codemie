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

from enum import StrEnum
from typing import Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ENUM

from codemie_acs.vocabulary import (
    EvidenceGapRule,
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    RolePermissionSource,
    SyncErrorSource,
    Verb,
)

_SUBJECT_ID_FK: Final = "acs_subject.id"
_PROJECT_KEY_FK: Final = "acs_project.project_key"
_PERMISSION_CODE_FK: Final = "acs_permission.code"
_RANDOM_UUID_TEXT: Final = "gen_random_uuid()::text"

ACS_METADATA = MetaData()


def _enum(enum_class: type[StrEnum], name: str) -> ENUM:
    return ENUM(enum_class, name=name, create_type=False)


ACS_GRADE: Final = _enum(Grade, "acs_grade")
ACS_VERB: Final = _enum(Verb, "acs_verb")
ACS_OBJECT_TYPE: Final = _enum(ObjectType, "acs_object_type")
ACS_PRINCIPAL_KIND: Final = _enum(PrincipalKind, "acs_principal_kind")
ACS_PERMISSION_CLASS: Final = _enum(PermissionClass, "acs_permission_class")
ACS_OPERATION_VERB: Final = _enum(OperationVerb, "acs_operation_verb")
ACS_ROLE_PERMISSION_SOURCE: Final = _enum(RolePermissionSource, "acs_role_permission_source")
ACS_OVERRIDE_EFFECT: Final = _enum(OverrideEffect, "acs_override_effect")
ACS_SYNC_ERROR_SOURCE: Final = _enum(SyncErrorSource, "acs_sync_error_source")
ACS_EVIDENCE_GAP_RULE: Final = _enum(EvidenceGapRule, "acs_evidence_gap_rule")


acs_mode = Table(
    "acs_mode",
    ACS_METADATA,
    Column("mode", Text, nullable=False),
    Column("mode_started_at", DateTime(timezone=True), nullable=False),
    Column("epoch", BigInteger, nullable=False),
    Column("first_activating_epoch", BigInteger),
    Column("sync_started_at", DateTime(timezone=True)),
    Column("cutover_completed_at", DateTime(timezone=True)),
    Column("revert_period_ends_at", DateTime(timezone=True)),
    Column("native_first", Boolean, nullable=False, server_default=false()),
    CheckConstraint("mode IN ('legacy', 'shadow', 'activating', 'enforce')", name="acs_mode_mode_valid"),
    CheckConstraint("epoch >= 1", name="acs_mode_epoch_at_least_one"),
    Index("acs_mode_single_row", text("(true)"), unique=True),
)

acs_subject = Table(
    "acs_subject",
    ACS_METADATA,
    Column("id", Text, primary_key=True),
    Column("active", Boolean, nullable=False, server_default=true()),
    Column("external", Boolean, nullable=False, server_default=false()),
    CheckConstraint("btrim(id) <> ''", name="acs_subject_id_not_blank"),
)

acs_project = Table(
    "acs_project",
    ACS_METADATA,
    Column("project_key", BigInteger, Identity(always=True), primary_key=True),
    Column("ended_at", DateTime(timezone=True)),
)

acs_member = Table(
    "acs_member",
    ACS_METADATA,
    Column("subject_id", Text, ForeignKey(_SUBJECT_ID_FK, name="acs_member_subject_fkey"), primary_key=True),
    Column(
        "project_key",
        BigInteger,
        ForeignKey(_PROJECT_KEY_FK, name="acs_member_project_fkey"),
        primary_key=True,
    ),
    Index("acs_member_project_ix", "project_key", "subject_id"),
)

acs_grade_verb = Table(
    "acs_grade_verb",
    ACS_METADATA,
    Column("grade", ACS_GRADE, primary_key=True),
    Column("verb", ACS_VERB, primary_key=True),
)

acs_object = Table(
    "acs_object",
    ACS_METADATA,
    Column("type", ACS_OBJECT_TYPE, ForeignKey("acs_type_rule.type", name="acs_object_type_fkey"), primary_key=True),
    Column("id", Text, primary_key=True),
    Column(
        "project_key",
        BigInteger,
        ForeignKey(_PROJECT_KEY_FK, name="acs_object_project_fkey"),
    ),
    Column("owner_id", Text),
    CheckConstraint("(type = 'CONVERSATION') = (project_key IS NULL)", name="acs_object_project_unless_conversation"),
    Index("acs_object_owner_ix", "owner_id", "type"),
    Index("acs_object_project_ix", "project_key", "type"),
)

acs_grant = Table(
    "acs_grant",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("object_type", ACS_OBJECT_TYPE, nullable=False),
    Column("object_id", Text, nullable=False),
    Column("principal_kind", ACS_PRINCIPAL_KIND, nullable=False),
    Column("principal_id", Text),
    Column("grade", ACS_GRADE, nullable=False),
    ForeignKeyConstraint(
        ["object_type", "object_id"], ["acs_object.type", "acs_object.id"], name="acs_grant_object_fkey"
    ),
    CheckConstraint("(principal_kind = 'USER') = (principal_id IS NOT NULL)", name="acs_grant_principal_id_for_user"),
    Index(
        "acs_grant_user_ix",
        "principal_id",
        "object_type",
        "object_id",
        postgresql_where=text("principal_kind = 'USER'"),
    ),
    Index("acs_grant_object_ix", "object_type", "object_id", "principal_kind"),
    Index(
        "acs_grant_everyone_ix",
        "object_type",
        "object_id",
        postgresql_where=text("principal_kind = 'EVERYONE'"),
    ),
)

PERMISSION_CODE_PATTERN: Final[str] = (
    "^[a-z][a-z0-9]*(-[a-z0-9]+)*:[a-z][a-z0-9]*(-[a-z0-9]+)*(:[a-z][a-z0-9]*(-[a-z0-9]+)*)?$"
)

acs_permission = Table(
    "acs_permission",
    ACS_METADATA,
    Column("code", Text, primary_key=True),
    Column("class", ACS_PERMISSION_CLASS, nullable=False),
    Column("parent_code", Text, ForeignKey(_PERMISSION_CODE_FK, name="acs_permission_parent_fkey")),
    Column("display_name", Text, nullable=False),
    Column("bypasses_sharing", Boolean, nullable=False, server_default=false()),
    Column("retired_at", DateTime(timezone=True)),
    Column("successor_code", Text, ForeignKey(_PERMISSION_CODE_FK, name="acs_permission_successor_fkey")),
    Column("type", ACS_OBJECT_TYPE),
    Column("verb", ACS_VERB),
    Column("member_part", Boolean, nullable=False, server_default=false()),
    CheckConstraint(f"code ~ '{PERMISSION_CODE_PATTERN}'", name="acs_permission_code_format"),
    CheckConstraint(
        "parent_code IS NULL OR (split_part(code, ':', 3) <> '' AND code LIKE parent_code || ':%')",
        name="acs_permission_parent_of_field_code",
    ),
)

acs_type_rule = Table(
    "acs_type_rule",
    ACS_METADATA,
    Column("type", ACS_OBJECT_TYPE, primary_key=True),
    Column("use_implies_view", Boolean, nullable=False, server_default=false()),
)

acs_operation_key = UniqueConstraint(
    "name", "type", name="acs_operation_name_type_unique", postgresql_nulls_not_distinct=True
)

acs_operation = Table(
    "acs_operation",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("name", Text, nullable=False),
    Column("type", ACS_OBJECT_TYPE, ForeignKey("acs_type_rule.type", name="acs_operation_type_fkey")),
    Column(
        "permission_code",
        Text,
        ForeignKey(_PERMISSION_CODE_FK, name="acs_operation_permission_fkey"),
        nullable=False,
    ),
    Column("verb", ACS_OPERATION_VERB),
    Column(
        "any_permission_code",
        Text,
        ForeignKey(_PERMISSION_CODE_FK, name="acs_operation_any_permission_code_fkey"),
    ),
    acs_operation_key,
)

acs_system_authority = Table(
    "acs_system_authority",
    ACS_METADATA,
    Column("label", Text, primary_key=True),
    Column(
        "operation_id",
        Text,
        ForeignKey("acs_operation.id", name="acs_system_authority_operation_fkey"),
        primary_key=True,
    ),
)

acs_role = Table(
    "acs_role",
    ACS_METADATA,
    Column("code", Text, primary_key=True),
    Column("display_name", Text, nullable=False),
    Column("assign_permission_code", Text, ForeignKey(_PERMISSION_CODE_FK, name="acs_role_assign_permission_fkey")),
    Column("confined", Boolean, nullable=False, server_default=false()),
)

acs_role_permission = Table(
    "acs_role_permission",
    ACS_METADATA,
    Column("role_code", Text, ForeignKey("acs_role.code", name="acs_role_permission_role_fkey"), primary_key=True),
    Column(
        "permission_code",
        Text,
        ForeignKey(_PERMISSION_CODE_FK, name="acs_role_permission_permission_fkey"),
        primary_key=True,
    ),
    Column("source", ACS_ROLE_PERMISSION_SOURCE, primary_key=True),
)

acs_project_name = Table(
    "acs_project_name",
    ACS_METADATA,
    Column(
        "project_key",
        BigInteger,
        ForeignKey(_PROJECT_KEY_FK, name="acs_project_name_project_fkey"),
        primary_key=True,
    ),
    Column("name", Text, nullable=False),
)

acs_assignment = Table(
    "acs_assignment",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("subject_id", Text, ForeignKey(_SUBJECT_ID_FK, name="acs_assignment_subject_fkey"), nullable=False),
    Column("role_code", Text, ForeignKey("acs_role.code", name="acs_assignment_role_fkey"), nullable=False),
    Column("project_key", BigInteger, ForeignKey(_PROJECT_KEY_FK, name="acs_assignment_project_fkey")),
    Column("grantor_id", Text, nullable=False),
    Column("granted_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "subject_id",
        "role_code",
        "project_key",
        name="acs_assignment_subject_role_project_unique",
        postgresql_nulls_not_distinct=True,
    ),
)

acs_override_reason = Table(
    "acs_override_reason",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("reason", Text, nullable=False),
    CheckConstraint("btrim(reason) <> ''", name="acs_override_reason_not_blank"),
)

acs_override = Table(
    "acs_override",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("subject_id", Text, ForeignKey(_SUBJECT_ID_FK, name="acs_override_subject_fkey"), nullable=False),
    Column(
        "permission_code",
        Text,
        ForeignKey(_PERMISSION_CODE_FK, name="acs_override_permission_fkey"),
        nullable=False,
    ),
    Column("effect", ACS_OVERRIDE_EFFECT, nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("reason_id", Text, ForeignKey("acs_override_reason.id", name="acs_override_reason_fkey"), nullable=False),
    Column("grantor_id", Text, nullable=False),
    Column("granted_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("reason_id", name="acs_override_reason_unique"),
    Index("acs_override_subject_ix", "subject_id", "permission_code"),
)

acs_sync_error = Table(
    "acs_sync_error",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("source", ACS_SYNC_ERROR_SOURCE, nullable=False),
    Column("row_table", Text, nullable=False),
    Column("row_key", Text, nullable=False),
    Column("subject_id", Text),
    Column("error_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
)

acs_evidence_gap = Table(
    "acs_evidence_gap",
    ACS_METADATA,
    Column("id", Text, primary_key=True, server_default=text(_RANDOM_UUID_TEXT)),
    Column("rule", ACS_EVIDENCE_GAP_RULE, nullable=False),
    Column("subject_id", Text),
    Column("row_table", Text),
    Column("row_key", Text),
    Column("window_starts_at", DateTime(timezone=True), nullable=False),
    Column("window_ends_at", DateTime(timezone=True)),
    Column("alarm_at", DateTime(timezone=True), nullable=False),
)

acs_registry_revision = Table(
    "acs_registry_revision",
    ACS_METADATA,
    Column("revision", BigInteger, primary_key=True, autoincrement=False),
    Column("synced_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("revision >= 1", name="acs_registry_revision_at_least_one"),
    Index("acs_registry_revision_single_row", text("(true)"), unique=True),
)
