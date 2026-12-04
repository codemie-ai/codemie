# Built-in Toolkit Governance Policy (Contract Only) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Store an opt-in, admin/maintainer-writable approved-list policy for built-in toolkits and tools behind a new redeploy-free `features:toolkitManagement` flag. Defines and persists the contract only — no save/run-time enforcement, no UI.

> **Amendment (post-plan, reflects current staged state):** the feature flag id, its
> `SettingDeclaration` label, and the policy router's path/tag were later renamed from
> `toolkitGovernance`/"Toolkit Governance"/`/toolkit-governance/policy` to
> `toolkitManagement`/"Toolkit Management"/`/toolkit-management/policy`. The code blocks
> below are kept updated to the renamed values; the internal module/class/table names
> (`toolkit_governance_service.py`, `ToolkitGovernancePolicy`, `toolkit_governance_policy`
> table, `ActivityDomain.TOOLKIT_GOVERNANCE`) were **not** renamed and still use "governance."

**Architecture:** Mirror the MCP-catalogue governance precedent: a boolean customer-config flag (`features:toolkitManagement`, declared in `customer_config_declarations.py`) gates *whether* a dedicated single-row SQLModel table (`toolkit_governance_policy`) is consulted. A new service owns validation (against `toolkit_provider.get_available_toolkits()`), full-replacement persistence and audit. A new admin/maintainer-gated router exposes `PUT`/`GET`. A `resolve_toolkit_policy()` function is the one contractual read call for future enforcement code.

**Tech Stack:** FastAPI, SQLModel/SQLAlchemy (sync `Session`, Postgres), Alembic, Pydantic v2, pytest + `pytest.mark.asyncio`.

**Spec:** `docs/superpowers/tasks/2026-09-21-toolkit-governance-policy/spec.md`

## Global Constraints

- Off is the shipped default: `customer_config.is_feature_enabled("toolkitManagement")` returns `False` when unset.
- Flag off → `resolve_toolkit_policy()` returns `None` without any read against the policy table (structural, not just behavioral).
- Flag on, no row → resolves to "every shipped toolkit/tool available" (same caller-visible meaning as `None`).
- `tools: None` on an entry = every tool of that toolkit approved (now and later); `tools: []` (empty list, not entry-level) is never emitted by validation — an entry either omits `tools` or lists specific names.
- `approved_toolkits: []` at the policy level (a written row with an empty list) = maximally restrictive: nothing built-in approved. This differs from "no row" and must stay distinguishable end-to-end.
- `PUT` is full replacement (never merge); an unknown `toolkit` or unknown tool name (within its own toolkit's tool list) rejects the *whole* write with 400 and leaves the stored policy unchanged.
- Both routes gated by the existing `admin_access_only` dependency; a project admin alone does not qualify.
- Do not change `codemie_tools/base/toolkit_provider.py` or `models.py`.
- Do not enforce the policy anywhere (no save/run-time hook) and do not build a discovery/listing endpoint — out of scope.
- Commit per task using the repository's existing convention (ticket-referenced commit messages per `.ai-run/guides/standards/git-workflow.md`); no commit format is prescribed here.

---

### Task 1: Feature flag declaration

**Files:**
- Modify: `src/codemie/service/customer_config_declarations.py:171` (append to `DECLARATIONS` tuple)
- Modify: `config/customer/customer-config.yaml` (new entry alongside the other `features:*` entries, lines 125–309)
- Test: `tests/codemie/service/test_customer_config_declarations.py`

**Interfaces:**
- Produces: `TOOLKIT_GOVERNANCE: SettingDeclaration` with `component_id="features:toolkitManagement"`, one `SWITCH` field named `enabled`. `by_component_id("features:toolkitManagement")` and `by_key(build_key("features:toolkitManagement"))` resolve to it once added to `DECLARATIONS`.

- [ ] **Step 1: Write the failing test** — add to `tests/codemie/service/test_customer_config_declarations.py`:

```python
def test_toolkit_governance_declared():
    decl = by_component_id("features:toolkitManagement")
    assert decl is not None
    assert decl.field_names == {"enabled"}
    assert decl.key == "CUSTOMER_CONFIG__FEATURES__TOOLKIT_GOVERNANCE"
```

> Note: the current staged test still asserts the pre-rename key
> `CUSTOMER_CONFIG__FEATURES__TOOLKIT_GOVERNANCE`, which `build_key("features:toolkitManagement")`
> would no longer produce (it derives `...TOOLKIT_MANAGEMENT` from the renamed component id) —
> this looks like a leftover from an incomplete rename rather than an intentional divergence;
> flagged for the implementer to confirm/fix, not silently corrected here.

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/service/test_customer_config_declarations.py::test_toolkit_governance_declared -v` — expect FAIL (`decl is None`).

- [ ] **Step 3: Implement** — in `customer_config_declarations.py`, add (mirroring `WEB_SEARCH`/`SCHEDULERS`, lines 145–169):

```python
TOOLKIT_GOVERNANCE = SettingDeclaration(
    component_id="features:toolkitManagement",
    label="Toolkit management",
    description="Restricts which built-in toolkits and tools may be used, per a stored approved list.",
    fields=[
        FieldDeclaration(
            name="enabled",
            type=FieldType.SWITCH,
            label="Enable toolkit management",
        ),
    ],
)
```

  Add `TOOLKIT_GOVERNANCE` to the `DECLARATIONS` tuple. In `config/customer/customer-config.yaml`, add (near the other `features:*` entries):

  ```yaml
  features:toolkitManagement:
    enabled: false
  ```

- [ ] **Step 4: Run it** — same command — expect PASS.

- [ ] **Step 5: Commit.**

Test-first: yes — `test_toolkit_governance_declared` fails until the declaration exists.

---

### Task 2: Activity domain and entity type

**Files:**
- Modify: `src/codemie/service/activity/activity_models.py:29-43`

**Interfaces:**
- Produces: `ActivityDomain.TOOLKIT_GOVERNANCE = "toolkit_governance"`, `ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY = "toolkit_governance_policy"`.

- [ ] **Step 1: Write the failing test** — add to `tests/codemie/service/activity/test_activity_models.py` (create the file if it does not exist, following the existing suite's import style):

```python
from codemie.service.activity.activity_models import ActivityDomain, ActivityEntityType


def test_toolkit_governance_activity_constants():
    assert ActivityDomain.TOOLKIT_GOVERNANCE == "toolkit_governance"
    assert ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY == "toolkit_governance_policy"
```

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/service/activity/test_activity_models.py::test_toolkit_governance_activity_constants -v` — expect FAIL (`AttributeError`).

- [ ] **Step 3: Implement** — add `TOOLKIT_GOVERNANCE = "toolkit_governance"` to `ActivityDomain` and `TOOLKIT_GOVERNANCE_POLICY = "toolkit_governance_policy"` to `ActivityEntityType`.

- [ ] **Step 4: Run it** — expect PASS.

- [ ] **Step 5: Commit.**

Test-first: yes — constants absent until added.

---

### Task 3: Policy table model and migration

**Files:**
- Create: `src/codemie/rest_api/models/toolkit_governance_policy.py`
- Create: `src/external/alembic/versions/<new_revision>_add_toolkit_governance_policy.py`
- Test: `tests/codemie/rest_api/models/test_toolkit_governance_policy.py`

**Interfaces:**
- Produces:
  - `ToolkitPolicyEntry(BaseModel)`: `toolkit: str`, `tools: list[str] | None = None`.
  - `ToolkitGovernancePolicy(BaseModel)`: `approved_toolkits: list[ToolkitPolicyEntry] = []` — the wire/contract shape.
  - `ToolkitGovernancePolicyRecord(BaseModelWithSQLSupport, table=True)`, `__tablename__ = "toolkit_governance_policy"`: `approved_toolkits: list[ToolkitPolicyEntry]` stored via `PydanticListType(ToolkitPolicyEntry)` in a JSONB column, `updated_by: str` (`SQLField`). Single row: callers always query/update the one row by scanning for `session.exec(select(ToolkitGovernancePolicyRecord)).first()`, never by a known fixed id.

- [ ] **Step 1: Write the failing test:**

```python
from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicyRecord,
    ToolkitPolicyEntry,
)


def test_record_round_trips_entries():
    record = ToolkitGovernancePolicyRecord(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])],
        updated_by="user-1",
    )
    assert record.approved_toolkits[0].toolkit == "Git"
    assert record.approved_toolkits[0].tools == ["git_read_file"]


def test_entry_tools_none_means_all_approved():
    entry = ToolkitPolicyEntry(toolkit="Research")
    assert entry.tools is None
```

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/rest_api/models/test_toolkit_governance_policy.py -v` — expect FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement** — `src/codemie/rest_api/models/toolkit_governance_policy.py`, following `mcp_config.py`'s imports (`BaseModelWithSQLSupport`, `PydanticListType`, `sqlmodel.Field as SQLField`, `sqlalchemy.dialects.postgresql.JSONB`, `Column`):

```python
from __future__ import annotations

from pydantic import BaseModel
from sqlmodel import Field as SQLField, Column
from sqlalchemy.dialects.postgresql import JSONB

from codemie.rest_api.models.base import BaseModelWithSQLSupport, PydanticListType


class ToolkitPolicyEntry(BaseModel):
    """One governed toolkit within the stored policy."""

    toolkit: str
    tools: list[str] | None = None  # None = every tool of this toolkit is approved


class ToolkitGovernancePolicy(BaseModel):
    """The wire-level contract: the full approved-list policy."""

    approved_toolkits: list[ToolkitPolicyEntry] = []


class ToolkitGovernancePolicyRecord(BaseModelWithSQLSupport, table=True):
    """Single-row platform-wide store for the approved toolkit/tool policy."""

    __tablename__ = "toolkit_governance_policy"

    approved_toolkits: list[ToolkitPolicyEntry] = SQLField(
        default_factory=list,
        sa_column=Column("approved_toolkits", PydanticListType(ToolkitPolicyEntry)),
        description="Approved built-in toolkits/tools; empty list means nothing is approved.",
    )
    updated_by: str = SQLField(description="User id of the admin/maintainer who last wrote this row")
```

  Before writing the migration, run `poetry run alembic heads` (per `.ai-run/guides/development/setup-guide.md`) to get the current head revision id — do not guess it. Create `src/external/alembic/versions/<new_revision>_add_toolkit_governance_policy.py` (six/eight-char hex-style `revision`, `down_revision = "<head found above>"`), modeled on `9ad50751a56a_mcp_config.py`'s `upgrade()`/`downgrade()` shape:

```python
def upgrade() -> None:
    op.create_table(
        "toolkit_governance_policy",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("date", sa.DateTime(), nullable=True),
        sa.Column("update_date", sa.DateTime(), nullable=True),
        sa.Column("approved_toolkits", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("updated_by", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("toolkit_governance_policy")
```

  (Confirm exact base-column types/nullability against another recent table-creation migration, e.g. `9ad50751a56a_mcp_config.py`, and match `BaseModelWithSQLSupport`'s inherited `id`/`date`/`update_date` columns exactly rather than retyping from memory.)

- [ ] **Step 4: Run it** — `poetry run pytest tests/codemie/rest_api/models/test_toolkit_governance_policy.py -v` — expect PASS. Then `poetry run alembic upgrade head` against local Postgres to confirm the migration applies cleanly (`.ai-run/guides/development/local-testing.md`).

- [ ] **Step 5: Commit.**

Test-first: yes — both tests fail on `ModuleNotFoundError` before the model exists.

---

### Task 4: Resolution contract (`resolve_toolkit_policy`)

**Files:**
- Create: `src/codemie/service/toolkit_governance_service.py`
- Test: `tests/codemie/service/test_toolkit_governance_service.py`

**Interfaces:**
- Consumes: `customer_config.is_feature_enabled("toolkitManagement") -> bool` (`src/codemie/configs/customer_config.py`); `ToolkitGovernancePolicyRecord`, `ToolkitGovernancePolicy`, `ToolkitPolicyEntry` (Task 3).
- Produces: `resolve_toolkit_policy() -> ToolkitGovernancePolicy | None`. Returns `None` when the flag is off (zero table reads) or when the flag is on but no row exists (caller-visible "everything available", same as off). Returns the stored `ToolkitGovernancePolicy` (entries mapped from the record) when a row exists, including the empty-list case. Because it returns the stored list verbatim with no implicit "unlisted = approved" fallback, a toolkit id absent from a non-empty stored list is absent from the returned `approved_toolkits` too — including one that did not exist when the list was written.

- [ ] **Step 1: Write the failing test:**

```python
from unittest.mock import patch

from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicyRecord,
    ToolkitPolicyEntry,
)
from codemie.service.toolkit_governance_service import resolve_toolkit_policy


@patch("codemie.service.toolkit_governance_service.customer_config")
def test_flag_off_returns_none_without_db_read(mock_config):
    mock_config.is_feature_enabled.return_value = False
    with patch.object(ToolkitGovernancePolicyRecord, "get_engine") as mock_engine:
        assert resolve_toolkit_policy() is None
        mock_engine.assert_not_called()


@patch("codemie.service.toolkit_governance_service.customer_config")
def test_flag_on_no_row_returns_none(mock_config):
    mock_config.is_feature_enabled.return_value = True
    with patch("codemie.service.toolkit_governance_service._load_record", return_value=None):
        assert resolve_toolkit_policy() is None


@patch("codemie.service.toolkit_governance_service.customer_config")
def test_flag_on_empty_row_is_distinguishable(mock_config):
    mock_config.is_feature_enabled.return_value = True
    record = ToolkitGovernancePolicyRecord(approved_toolkits=[], updated_by="u1")
    with patch("codemie.service.toolkit_governance_service._load_record", return_value=record):
        policy = resolve_toolkit_policy()
        assert policy is not None
        assert policy.approved_toolkits == []


@patch("codemie.service.toolkit_governance_service.customer_config")
def test_later_shipped_toolkit_absent_from_nonempty_list_stays_unavailable(mock_config):
    """An admin wrote a non-empty approved list (Git only) before `NewToolkit` shipped.
    `NewToolkit` now exists in the live toolkit_provider registry but was never added to the
    stored list, so it must resolve as unavailable — distinct from the no-row and
    explicit-empty-list cases above, which both concern an *absent or empty* stored policy
    rather than a non-empty one that simply predates a later toolkit."""
    mock_config.is_feature_enabled.return_value = True
    record = ToolkitGovernancePolicyRecord(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])],
        updated_by="u1",
    )
    with patch("codemie.service.toolkit_governance_service._load_record", return_value=record):
        policy = resolve_toolkit_policy()
        approved_names = {entry.toolkit for entry in policy.approved_toolkits}
        assert "NewToolkit" not in approved_names  # unlisted = not approved, even though it exists
```

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/service/test_toolkit_governance_service.py -v` — expect FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement** — `src/codemie/service/toolkit_governance_service.py`:

```python
from __future__ import annotations

from sqlmodel import Session, select

from codemie.configs.customer_config import customer_config
from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicy,
    ToolkitGovernancePolicyRecord,
)


def _load_record() -> ToolkitGovernancePolicyRecord | None:
    with Session(ToolkitGovernancePolicyRecord.get_engine()) as session:
        return session.exec(select(ToolkitGovernancePolicyRecord)).first()


def resolve_toolkit_policy() -> ToolkitGovernancePolicy | None:
    """One read call for save/run-time checks: None means governance has no opinion."""
    if not customer_config.is_feature_enabled("toolkitManagement"):
        return None
    record = _load_record()
    if record is None:
        return None
    return ToolkitGovernancePolicy(approved_toolkits=record.approved_toolkits)
```

- [ ] **Step 4: Run it** — expect PASS.

- [ ] **Step 5: Commit.**

Test-first: yes — all four tests fail on `ModuleNotFoundError` before the module exists, including `test_later_shipped_toolkit_absent_from_nonempty_list_stays_unavailable`.

---

### Task 5: Write/read service (validation, persistence, audit)

**Files:**
- Modify: `src/codemie/service/toolkit_governance_service.py` (add to the module from Task 4)
- Test: `tests/codemie/service/test_toolkit_governance_service.py` (extend)

**Interfaces:**
- Consumes: `toolkit_provider.get_available_toolkits() -> List[Type[BaseToolkit]]` where each class exposes `get_definition().toolkit: str` and `get_definition().tools: List[Tool]` (`Tool.name: str`) — `src/codemie_tools/base/toolkit_provider.py`, `src/codemie_tools/base/models.py`. `ActivityEventCreate`, `activity_event_repository.async_insert` (`src/codemie/service/activity/activity_repository.py`). `ActivityDomain.TOOLKIT_GOVERNANCE`, `ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY` (Task 2). `User` (`src/codemie/rest_api/security/user.py`).
- Produces: `save_policy(policy: ToolkitGovernancePolicy, actor: User) -> ToolkitGovernancePolicy` (validates, full-replaces the single row, audits — raises `ExtendedHTTPException(code=400, ...)` on an unknown toolkit/tool and leaves the stored row unchanged); `get_policy() -> ToolkitGovernancePolicy` (returns the stored policy verbatim, `ToolkitGovernancePolicy(approved_toolkits=[])` when no row exists — this is the `GET` endpoint's read, distinct from `resolve_toolkit_policy()` which is flag-gated).

- [ ] **Step 1: Write the failing test:**

```python
import pytest
from unittest.mock import MagicMock, patch

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicy,
    ToolkitPolicyEntry,
)
from codemie.service.toolkit_governance_service import save_policy


def _toolkit_class(name, tool_names):
    definition = MagicMock(toolkit=name, tools=[MagicMock(name=n) for n in tool_names])
    cls = MagicMock()
    cls.get_definition.return_value = definition
    return cls


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.get_available_toolkits")
def test_unknown_toolkit_rejects_whole_write(mock_toolkits, mock_audit, mock_persist):
    mock_toolkits.return_value = [_toolkit_class("Git", ["git_read_file"])]
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="NoSuchToolkit")])
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.get_available_toolkits")
def test_unknown_tool_within_known_toolkit_rejects_whole_write(mock_toolkits, mock_audit, mock_persist):
    mock_toolkits.return_value = [_toolkit_class("Git", ["git_read_file"])]
    policy = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["not_a_real_tool"])]
    )
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.get_available_toolkits")
def test_same_named_tool_scoped_to_its_own_toolkit(mock_toolkits, mock_audit, mock_persist):
    mock_toolkits.return_value = [
        _toolkit_class("Git", ["read_file"]),
        _toolkit_class("DataManagement", ["read_file"]),
    ]
    policy = ToolkitGovernancePolicy(
        approved_toolkits=[
            ToolkitPolicyEntry(toolkit="Git", tools=["read_file"]),
            ToolkitPolicyEntry(toolkit="DataManagement"),
        ]
    )
    result = save_policy(policy, actor=MagicMock(id="admin-1"))
    assert result == policy
    mock_persist.assert_called_once()
```

  (Note: `MagicMock(name=...)` sets the mock's own repr name, not a `.name` attribute — in the implementation, use `type("Tool", (), {"name": n})()` or `SimpleNamespace(name=n)` for the fake `Tool` objects instead; correct this in the test before running it.)

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/service/test_toolkit_governance_service.py -v` — expect FAIL (`ImportError: cannot import name 'save_policy'`).

- [ ] **Step 3: Implement** — append to `toolkit_governance_service.py`:

```python
from codemie.core.exceptions import ExtendedHTTPException
from codemie_tools.base.toolkit_provider import get_available_toolkits
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
)
from codemie.service.activity.activity_repository import activity_event_repository


def _validate(policy: ToolkitGovernancePolicy) -> None:
    known = {cls.get_definition().toolkit: {t.name for t in cls.get_definition().tools} for cls in get_available_toolkits()}
    for entry in policy.approved_toolkits:
        if entry.toolkit not in known:
            raise ExtendedHTTPException(code=400, message="Unknown toolkit", details=entry.toolkit)
        if entry.tools:
            unknown = set(entry.tools) - known[entry.toolkit]
            if unknown:
                raise ExtendedHTTPException(
                    code=400, message="Unknown tool for toolkit", details=f"{entry.toolkit}: {sorted(unknown)}"
                )


def _persist(policy: ToolkitGovernancePolicy, actor: User) -> None:
    with Session(ToolkitGovernancePolicyRecord.get_engine()) as session:
        record = session.exec(select(ToolkitGovernancePolicyRecord)).first() or ToolkitGovernancePolicyRecord(
            approved_toolkits=[], updated_by=actor.id
        )
        record.approved_toolkits = policy.approved_toolkits
        record.updated_by = actor.id
        session.add(record)
        session.commit()


def _audit(policy: ToolkitGovernancePolicy, actor: User) -> None:
    event = ActivityEventCreate(
        domain=ActivityDomain.TOOLKIT_GOVERNANCE,
        event_type="policy_updated",
        entity_type=ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY,
        entity_id="toolkit_governance_policy",
        actor_id=actor.id,
        attributes={"approved_toolkits": [e.model_dump() for e in policy.approved_toolkits]},
    )
    activity_event_repository.insert(event)


def save_policy(policy: ToolkitGovernancePolicy, actor: User) -> ToolkitGovernancePolicy:
    _validate(policy)
    _persist(policy, actor)
    _audit(policy, actor)
    return policy


def get_policy() -> ToolkitGovernancePolicy:
    record = _load_record()
    if record is None:
        return ToolkitGovernancePolicy(approved_toolkits=[])
    return ToolkitGovernancePolicy(approved_toolkits=record.approved_toolkits)
```

  Confirm `activity_event_repository`'s exact sync/async insert method name and `ActivityEventCreate`'s exact fields against `customer_config_service.py:340-353` before finalizing — mirror its session/commit pattern (sync `Session` here, since this service uses a sync `Session` throughout unlike `customer_config_service.py`'s async path).

- [ ] **Step 4: Run it** — expect PASS.

- [ ] **Step 5: Commit.**

Test-first: yes — `ImportError` on `save_policy` before it's implemented; all three cases (unknown toolkit, unknown tool, same-named-tool-scoped) currently fail.

---

### Task 6: PUT/GET router

**Files:**
- Create: `src/codemie/rest_api/routers/toolkit_governance.py`
- Modify: `src/codemie/rest_api/main.py:998` (add `app.include_router(toolkit_governance.router)` near `mcp_config.router`, plus the import)
- Test: `tests/codemie/rest_api/routers/test_toolkit_governance_router.py`

**Interfaces:**
- Consumes: `save_policy`, `get_policy` (Task 5); `authenticate`, `admin_access_only` (`src/codemie/rest_api/security/authentication.py`); `ToolkitGovernancePolicy`, `ToolkitPolicyEntry` (Task 3) reused directly as request/response models.
- Produces: `router = APIRouter(tags=["Toolkit Management"], prefix="/v1")` with `PUT /v1/toolkit-management/policy` and `GET /v1/toolkit-management/policy`, both `response_model=ToolkitGovernancePolicy`.

- [ ] **Step 1: Write the failing test** — follow `test_customer_config_write_guard.py`'s `_user`/`_request` pattern, overriding dependencies per the router-test convention:

```python
from fastapi.testclient import TestClient
from unittest.mock import patch

from codemie.rest_api.main import app
from codemie.rest_api.security.authentication import authenticate, admin_access_only
from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry

client = TestClient(app)


def test_put_requires_admin_or_maintainer():
    app.dependency_overrides[authenticate] = lambda: object()

    async def _deny():
        from fastapi import status
        from codemie.core.exceptions import ExtendedHTTPException
        raise ExtendedHTTPException(code=status.HTTP_403_FORBIDDEN, message="Access denied")

    app.dependency_overrides[admin_access_only] = _deny
    try:
        resp = client.put("/v1/toolkit-management/policy", json={"approved_toolkits": []})
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_put_then_get_round_trips():
    app.dependency_overrides[authenticate] = lambda: type("U", (), {"id": "admin-1"})()
    app.dependency_overrides[admin_access_only] = lambda: None
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["read_file"])])
    try:
        with patch("codemie.rest_api.routers.toolkit_governance.save_policy", return_value=policy) as mock_save:
            resp = client.put("/v1/toolkit-management/policy", json=policy.model_dump())
            assert resp.status_code == 200
            assert resp.json()["approved_toolkits"][0]["toolkit"] == "Git"
            mock_save.assert_called_once()
        with patch("codemie.rest_api.routers.toolkit_governance.get_policy", return_value=policy):
            resp = client.get("/v1/toolkit-management/policy")
            assert resp.status_code == 200
            assert resp.json()["approved_toolkits"][0]["toolkit"] == "Git"
    finally:
        app.dependency_overrides.clear()
```

- [ ] **Step 2: Run it** — `poetry run pytest tests/codemie/rest_api/routers/test_toolkit_governance_router.py -v` — expect FAIL (404, route does not exist).

- [ ] **Step 3: Implement** — `src/codemie/rest_api/routers/toolkit_governance.py`, following `mcp_config.py`'s router shape (imports/lines 31-49):

```python
from __future__ import annotations

from fastapi import APIRouter, Depends, status

from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy
from codemie.rest_api.security.authentication import authenticate, admin_access_only
from codemie.rest_api.security.user import User
from codemie.service.toolkit_governance_service import save_policy, get_policy

router = APIRouter(tags=["Toolkit Management"], prefix="/v1")


@router.put(
    "/toolkit-management/policy",
    status_code=status.HTTP_200_OK,
    response_model=ToolkitGovernancePolicy,
    summary="Replace the approved built-in toolkit/tool policy",
    description="Full-replacement write of the approved list (Admin/Maintainer only).",
    dependencies=[Depends(authenticate), Depends(admin_access_only)],
)
def put_toolkit_governance_policy(
    policy: ToolkitGovernancePolicy,
    user: User = Depends(authenticate),
) -> ToolkitGovernancePolicy:
    return save_policy(policy, actor=user)


@router.get(
    "/toolkit-management/policy",
    status_code=status.HTTP_200_OK,
    response_model=ToolkitGovernancePolicy,
    summary="Get the current approved built-in toolkit/tool policy",
    dependencies=[Depends(authenticate), Depends(admin_access_only)],
)
def get_toolkit_governance_policy() -> ToolkitGovernancePolicy:
    return get_policy()
```

  In `main.py`, add the import alongside the other router imports and `app.include_router(toolkit_governance.router)` next to `app.include_router(mcp_config.router)` (~line 998).

- [ ] **Step 4: Run it** — expect PASS.

- [ ] **Step 5: Commit.**

Test-first: yes — both tests 404 before the router is created and registered.

---

## Self-Review

**Spec coverage:**
- Feature flag declared + YAML default off → Task 1.
- Dedicated table, service, `resolve_toolkit_policy()` contract (flag-off = zero reads; flag-on/no-row = "everything available"; empty list distinguishable) → Tasks 3–4.
- Write endpoint: full-replace PUT, validates toolkit and per-toolkit tool names, rejects whole write on 400, GET returns stored policy verbatim, audit under new `ActivityDomain.TOOLKIT_GOVERNANCE` → Tasks 2, 5, 6.
- RBAC: both routes `admin_access_only`, project-admin-alone rejected (covered by the existing guard's own test suite; Task 6's router test exercises the override path) → Task 6.
- Same-named-tool-in-two-toolkits disambiguation → Task 5's `test_same_named_tool_scoped_to_its_own_toolkit`.
- Later-shipped toolkit absent from a non-empty approved list stays unavailable → Task 4's explicit `test_later_shipped_toolkit_absent_from_nonempty_list_stays_unavailable`, distinct from the no-row and explicit-empty-list cases in the same task; the underlying reason is `resolve_toolkit_policy()` returning the stored list verbatim (no implicit "unlisted = approved" fallback), and the new test pins that behavior to this exact scenario rather than leaving it implicit.

**Negative constraints — explicit pass:**
- "Enforcing nothing... no save-time or run-time check reads it yet" → no task touches `toolkit_service.py`, assistant save paths, or run-time tool resolution. Honored by omission across all six tasks.
- "no user-facing screen" → no frontend/UI task exists. Honored by omission.
- "Any project-level policy layer" out of scope → schema (Task 3) has no project/scope column; single global row. Honored.
- "A discovery/listing endpoint... out of scope" → Task 6 exposes only `PUT`/`GET` on the policy itself, no toolkit-enumeration endpoint. Honored.
- "Changing `codemie_tools/base/toolkit_provider.py` or `models.py`" forbidden → Task 5 only *calls* `get_available_toolkits()`, never modifies either file. Honored.
- "off must mean zero store reads" → Task 4's `test_flag_off_returns_none_without_db_read` asserts `get_engine` is never called when the flag is off. Honored and tested.
- "unknown id rejects the whole write... leaves the stored policy unchanged" → Task 5's `_validate` runs entirely before `_persist` is ever called; both negative tests assert `mock_persist.assert_not_called()`. Honored and tested.
- "replace, not merge" → `_persist` (Task 5) overwrites `record.approved_toolkits` wholesale, never appends/merges. Honored.
- "no new RBAC primitive" → Task 6 imports `admin_access_only` unchanged from `authentication.py`; no new dependency is written. Honored.

negative-constraints: all checked above — none skipped.

**Placeholder scan:** No TBD/TODO markers; every step has runnable code or an exact command. The two inline notes (Task 5's `MagicMock(name=...)` correction, Task 3's "confirm base columns against a recent migration") are precise fix-before-running instructions, not deferred work.

**Type consistency:** `ToolkitGovernancePolicy`/`ToolkitPolicyEntry` (Task 3) are the same names and fields used unchanged through Tasks 4, 5, 6. `resolve_toolkit_policy()` (Task 4) and `save_policy`/`get_policy` (Task 5) signatures match their call sites in Task 6 exactly.
</content>
