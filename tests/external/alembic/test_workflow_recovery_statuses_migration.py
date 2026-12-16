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

import importlib.util
import os
from unittest import mock

ALEMBIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "external", "alembic"))
MIGRATION_PATH = os.path.join(ALEMBIC_DIR, "versions", "f0a1b2c3d4e5_add_workflow_recovery_statuses.py")


def _load_migration():
    spec = importlib.util.spec_from_file_location("test_workflow_recovery_statuses_migration_module", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _executed_sql(function_name):
    migration = _load_migration()
    with mock.patch.object(migration, "op") as op_mock:
        getattr(migration, function_name)()
    return [call.args[0] for call in op_mock.execute.call_args_list]


def test_upgrade_adds_both_recovery_labels():
    assert _executed_sql("upgrade") == [
        "ALTER TYPE workflowexecutionstatusenum ADD VALUE IF NOT EXISTS 'RECOVERING'",
        "ALTER TYPE workflowexecutionstatusenum ADD VALUE IF NOT EXISTS 'NEEDS_TRIAGE'",
    ]


def test_downgrade_rewrites_recovery_statuses_to_failed_in_both_tables():
    assert _executed_sql("downgrade") == [
        "UPDATE workflow_executions SET overall_status = 'FAILED' "
        "WHERE overall_status IN ('RECOVERING', 'NEEDS_TRIAGE')",
        "UPDATE workflow_execution_states SET status = 'FAILED' WHERE status IN ('RECOVERING', 'NEEDS_TRIAGE')",
    ]
