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

"""Guard for the hook that fills `workflow_mcp_servers` (EPMCDME-16640).

The rows are rebuilt by session listeners on `WorkflowConfig`, so every write must go through an ORM session
flush. If a writer switches to a Core statement (`update(WorkflowConfig)`, raw SQL on `workflows`) or the save
methods stop using the session, rows silently go stale; these checks fail with a pointer to the hook.
"""

import inspect
import re
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.orm import Session

from codemie.core.workflow_models import workflow_config, workflow_mcp_hook
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.base import BaseModelWithSQLSupport

_SRC = Path(workflow_config.__file__).resolve().parents[2]  # .../src/codemie
_SRC_ROOT = _SRC.parent

# Core writes that bypass the session flush, and therefore the hook.
_CORE_WRITE = re.compile(
    r"\b(update|insert|delete)\(\s*WorkflowConfig\b|\bWorkflowConfig\.__table__\b|(UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+workflows\b"
)

# Known Core writers that touch no MCP column (publish state, counters). Each must keep it that way.
_CORE_WRITERS_WITHOUT_MCP_COLUMNS = {"codemie/repository/workflow_config_repository.py"}
_MCP_COLUMN = re.compile(r"(yaml_config|assistants|tools)")


def test_listeners_are_registered_on_every_session():
    assert event.contains(Session, "before_flush", workflow_mcp_hook._plan_workflow_mcp_rows)
    assert event.contains(Session, "after_flush", workflow_mcp_hook._write_workflow_mcp_rows)


def test_save_and_update_write_through_a_session_so_the_flush_reaches_the_hook():
    save_source = inspect.getsource(BaseModelWithSQLSupport.save)
    update_source = inspect.getsource(BaseModelWithSQLSupport.update)

    assert "session.add(self)" in save_source and "session.commit()" in save_source
    assert "session.merge(self)" in update_source and "session.commit()" in update_source
    # WorkflowConfig must not replace them with a path of its own
    assert WorkflowConfig.save is BaseModelWithSQLSupport.save


def test_workflow_config_update_delegates_to_the_base_update():
    assert "super().update(" in inspect.getsource(WorkflowConfig.update)


def test_no_core_write_on_workflows_bypasses_the_hook():
    offenders = []
    for path in _SRC_ROOT.rglob("*.py"):
        if "alembic" in path.parts:
            continue  # revisions write with their own table objects
        if path.relative_to(_SRC_ROOT).as_posix() in _CORE_WRITERS_WITHOUT_MCP_COLUMNS:
            assert not _MCP_COLUMN.search(path.read_text(encoding="utf-8").split("class ", 1)[1]), (
                f"{path.name} writes `workflows` with Core SQL and now names an MCP column: route it through the "
                "ORM or rebuild the rows"
            )
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _CORE_WRITE.search(line):
                offenders.append(f"{path.relative_to(_SRC_ROOT)}:{number}: {line.strip()}")

    assert not offenders, (
        "Writes to `workflows` that skip the ORM flush also skip the workflow_mcp_servers hook "
        f"(workflow_mcp_hook._plan_workflow_mcp_rows): {offenders}"
    )
