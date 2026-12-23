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


class SubjectType(StrEnum):
    USER = "user"
    ANONYMOUS = "anonymous"
    SYSTEM = "system"


class Grade(StrEnum):
    VIEW = "view"
    USE = "use"
    VIEW_USE = "view_use"
    EDIT = "edit"
    MANAGE = "manage"


class Verb(StrEnum):
    VIEW = "view"
    USE = "use"
    EDIT = "edit"
    MANAGE = "manage"


class FieldAccess(StrEnum):
    HIDDEN = "hidden"
    EDITABLE = "editable"
    READ_ONLY = "read_only"


class PrincipalKind(StrEnum):
    USER = "user"
    PROJECT = "project"
    EVERYONE = "everyone"


class ObjectType(StrEnum):
    ASSISTANT = "assistant"
    DATA_SOURCE = "data-source"
    WORKFLOW = "workflow"
    INTEGRATION = "integration"
    SKILL = "skill"
    CONVERSATION = "conversation"
    HOSTED_APPLICATION = "hosted-application"


class PermissionClass(StrEnum):
    OBJECT = "object"
    OWNED_RECORD = "owned_record"
    PROJECT = "project"
    PROJECT_NO_MEMBER_RULE = "project_no_member_rule"
    PLATFORM = "platform"
    ADMIN_SCOPE = "admin_scope"
    CONVERSATION_ADMIN = "conversation_admin"
    ANONYMOUS = "anonymous"


class OperationVerb(StrEnum):
    VIEW = "view"
    USE = "use"
    EDIT = "edit"
    MANAGE = "manage"
    ANY = "any"


class TargetKind(StrEnum):
    OBJECT = "object"
    OWNED = "owned"
    PROJECT = "project"
    NONE = "none"


class RolePermissionSource(StrEnum):
    REGISTRY = "registry"
    TRANSLATED = "translated"


class OverrideEffect(StrEnum):
    GRANT = "grant"
    DENY = "deny"


class SyncErrorSource(StrEnum):
    TRANSLATION = "translation"
    TRIGGER_STATE = "trigger_state"
    REVERSE_WRITE = "reverse_write"


class EvidenceGapRule(StrEnum):
    DECISION_LOG_WRITER = "decision_log_writer"
    GAP_RULE = "gap_rule"
    AGREEMENT_JOB = "agreement_job"
    RESTORE = "restore"


class EventVerdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ERROR = "error"


class ListKind(StrEnum):
    TYPE_LIST = "type_list"
    ADMIN_LIST = "admin_list"
    OWNED_LIST = "owned_list"


class Writer(StrEnum):
    TRANSLATOR = "translator"
    WRITE_SERVICE = "write_service"
    REGISTRY_SYNC = "registry_sync"
