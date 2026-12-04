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

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
from codemie.rest_api.models.toolkit_governance_policy import (
    ToolkitGovernancePolicy,
    ToolkitGovernancePolicyRecord,
    ToolkitPolicyEntry,
)
from codemie.service.toolkit_governance_service import (
    _audit,
    _build_tool_owners,
    _persist,
    enforce_toolkit_policy,
    filter_toolkits_by_policy,
    is_tool_approved_by_policy,
    resolve_toolkit_policy,
    save_policy,
)
from codemie_tools.base.models import Tool, ToolKit


@pytest.fixture(autouse=True)
def _empty_tool_owners():
    """Default every test to an empty ownership catalog so enforcement never builds the real one.

    Tests covering tool-to-toolkit ownership patch `_build_tool_owners` themselves.
    """
    with patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value={}) as mock_owners:
        yield mock_owners


@pytest.fixture(autouse=True)
def _empty_external_toolkits():
    """Default every test to no server-confirmed external toolkits so enforcement/filtering
    never calls the real ToolsInfoService catalog.

    Tests covering the external-toolkit exemption patch `_external_toolkit_names` themselves.
    """
    with patch(
        "codemie.service.toolkit_governance_service._external_toolkit_names", return_value=set()
    ) as mock_external:
        yield mock_external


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


def _toolkit_info(name, tool_names, is_external=False):
    """Mimics one ToolKit dict as returned by ToolsInfoService.get_tools_info()."""
    return {"toolkit": name, "tools": [{"name": n} for n in tool_names], "is_external": is_external}


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_unknown_toolkit_rejects_whole_write(mock_tools_info_service, mock_audit, mock_persist):
    mock_tools_info_service.get_tools_info.return_value = [_toolkit_info("Git", ["git_read_file"])]
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="NoSuchToolkit")])
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_unknown_tool_within_known_toolkit_rejects_whole_write(mock_tools_info_service, mock_audit, mock_persist):
    mock_tools_info_service.get_tools_info.return_value = [_toolkit_info("Git", ["git_read_file"])]
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["not_a_real_tool"])])
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_same_named_tool_scoped_to_its_own_toolkit(mock_tools_info_service, mock_audit, mock_persist):
    mock_tools_info_service.get_tools_info.return_value = [
        _toolkit_info("Git", ["read_file"]),
        _toolkit_info("DataManagement", ["read_file"]),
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


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_external_toolkit_rejects_whole_write(mock_tools_info_service, mock_audit, mock_persist):
    """Provider toolkits (is_external=True) stay platform-wide and ungoverned (story
    non-goal) - an admin must not be able to list one as 'approved' either, since there is
    nothing in scope to approve. _validate excludes them from the known catalog, so they
    are rejected the same way as any other unknown toolkit name."""
    mock_tools_info_service.get_tools_info.return_value = [
        _toolkit_info("Git", ["git_read_file"]),
        _toolkit_info("SomeProvider", ["provider_tool"], is_external=True),
    ]
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="SomeProvider")])
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_plugin_toolkit_rejects_whole_write(mock_tools_info_service, mock_audit, mock_persist):
    """The Plugin toolkit stays platform-wide and ungoverned (story non-goal), same
    reasoning as the external-toolkit case above."""
    mock_tools_info_service.get_tools_info.return_value = [
        _toolkit_info("Git", ["git_read_file"]),
        _toolkit_info("Plugin", ["Plugin"]),
    ]
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Plugin")])
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()


@patch("codemie.service.toolkit_governance_service._persist")
@patch("codemie.service.toolkit_governance_service._audit")
@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_duplicate_toolkit_entries_rejects_whole_write(mock_tools_info_service, mock_audit, mock_persist):
    """The same toolkit listed twice is ambiguous: nothing says which entry wins."""
    mock_tools_info_service.get_tools_info.return_value = [_toolkit_info("Git", ["read_file", "write_file"])]
    policy = ToolkitGovernancePolicy(
        approved_toolkits=[
            ToolkitPolicyEntry(toolkit="Git", tools=["read_file"]),
            ToolkitPolicyEntry(toolkit="Git", tools=["write_file"]),
        ]
    )
    with pytest.raises(ExtendedHTTPException) as exc:
        save_policy(policy, actor=MagicMock(id="admin-1"))
    assert exc.value.code == 400
    mock_persist.assert_not_called()
    mock_audit.assert_not_called()


class _FakeSession:
    """Mimics the `with Session(engine) as session:` surface `_persist` uses."""

    def __init__(self, existing_record):
        self._existing_record = existing_record
        self.added = []
        self.commit_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def exec(self, _statement):
        return SimpleNamespace(first=lambda: self._existing_record)

    def add(self, record):
        self.added.append(record)

    def commit(self):
        self.commit_calls += 1


@patch("codemie.service.toolkit_governance_service.Session")
@patch.object(ToolkitGovernancePolicyRecord, "get_engine")
def test_persist_assigns_id_before_inserting_first_row(mock_get_engine, mock_session_cls):
    """CR-003 regression: the id column is NOT NULL with no server default, so a new
    record inserted with id=None fails the commit outright. The very first PUT must
    populate id before session.add()."""
    fake_session = _FakeSession(existing_record=None)
    mock_session_cls.return_value = fake_session

    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git")])
    _persist(policy, actor=MagicMock(id="admin-1"))

    assert len(fake_session.added) == 1
    assert fake_session.added[0].id is not None
    assert fake_session.commit_calls == 1


@patch("codemie.service.toolkit_governance_service.Session")
@patch.object(ToolkitGovernancePolicyRecord, "get_engine")
def test_persist_keeps_existing_id_on_update(mock_get_engine, mock_session_cls):
    existing = ToolkitGovernancePolicyRecord(id="existing-id", approved_toolkits=[], updated_by="u0")
    fake_session = _FakeSession(existing_record=existing)
    mock_session_cls.return_value = fake_session

    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git")])
    _persist(policy, actor=MagicMock(id="admin-1"))

    assert fake_session.added == [existing]
    assert existing.id == "existing-id"


@patch("codemie.service.toolkit_governance_service.select")
@patch("codemie.service.toolkit_governance_service.Session")
@patch.object(ToolkitGovernancePolicyRecord, "get_engine")
def test_persist_takes_a_row_lock_via_select_for_update(mock_get_engine, mock_session_cls, mock_select):
    """CR-002 regression: without a row lock, two concurrent PUTs on an existing row can
    both read the same record and race on the update. _persist() must query with
    SELECT ... FOR UPDATE."""
    mock_statement = MagicMock()
    mock_select.return_value = mock_statement
    mock_session = MagicMock()
    mock_session_cls.return_value.__enter__.return_value = mock_session
    mock_session_cls.return_value.__exit__.return_value = False
    mock_session.exec.return_value.first.return_value = None

    _persist(ToolkitGovernancePolicy(approved_toolkits=[]), actor=MagicMock(id="admin-1"))

    mock_statement.with_for_update.assert_called_once_with()
    mock_session.exec.assert_called_once_with(mock_statement.with_for_update.return_value)


def _admin_actor():
    return SimpleNamespace(id="admin-1", email="admin@example.com", name="Admin")


@patch("codemie.service.toolkit_governance_service.logger")
@patch("codemie.service.toolkit_governance_service.activity_event_repository")
@patch("codemie.service.toolkit_governance_service.Session")
@patch.object(ToolkitGovernancePolicyRecord, "get_engine")
def test_audit_failure_is_logged_not_silently_swallowed(
    mock_get_engine, mock_session_cls, mock_repository, mock_logger
):
    """CR-004 regression: a failed audit write must leave an operator-visible trace."""
    mock_session_cls.return_value.__enter__.return_value = MagicMock()
    mock_session_cls.return_value.__exit__.return_value = False
    mock_repository.insert.side_effect = RuntimeError("boom")

    _audit(ToolkitGovernancePolicy(approved_toolkits=[]), actor=_admin_actor())

    mock_logger.error.assert_called_once()
    assert "boom" in mock_logger.error.call_args[0][0]


@patch("codemie.service.toolkit_governance_service.activity_event_repository")
@patch("codemie.service.toolkit_governance_service.Session")
@patch.object(ToolkitGovernancePolicyRecord, "get_engine")
def test_audit_event_carries_actor_identity_and_entity_label(mock_get_engine, mock_session_cls, mock_repository):
    mock_session_cls.return_value.__enter__.return_value = MagicMock()
    mock_session_cls.return_value.__exit__.return_value = False

    _audit(ToolkitGovernancePolicy(approved_toolkits=[]), actor=_admin_actor())

    event = mock_repository.insert.call_args[0][0]
    assert event.actor_id == "admin-1"
    assert event.actor_email == "admin@example.com"
    assert event.actor_display_name == "Admin"
    assert event.entity_label == "Toolkit governance policy"
    assert event.project_name is None


# ============================================================================
# enforce_toolkit_policy tests
# ============================================================================


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_flag_off_returns_none(mock_resolve):
    """When resolve_toolkit_policy returns None, enforce_toolkit_policy no-ops."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails

    mock_resolve.return_value = None
    toolkits = [ToolKitDetails(toolkit="Git", tools=[])]
    user = MagicMock(id="user-1")

    # Should not raise
    enforce_toolkit_policy(toolkits, user)

    mock_resolve.assert_called_once()


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_passes_user_to_resolve(mock_resolve):
    """CR-004 regression: the shared enforcement contract documents
    resolve_toolkit_policy(user); enforce_toolkit_policy must thread its own
    `user` parameter through instead of calling resolve_toolkit_policy() with
    zero arguments (which left `user` dead code)."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails

    mock_resolve.return_value = None
    toolkits = [ToolKitDetails(toolkit="Git", tools=[])]
    user = MagicMock(id="user-1")

    enforce_toolkit_policy(toolkits, user)

    mock_resolve.assert_called_once_with(user)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_empty_approved_list(mock_resolve):
    """When approved_toolkits is empty, enforce_toolkit_policy no-ops."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails

    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[])]
    user = MagicMock(id="user-1")

    # Should not raise
    enforce_toolkit_policy(toolkits, user)

    mock_resolve.assert_called_once()


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_unapproved_toolkit_rejects(mock_resolve):
    """Toolkit not in approved list raises ValidationException."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails
    from codemie.core.exceptions import ValidationException

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = [ToolKitDetails(toolkit="NotApproved", tools=[])]
    user = MagicMock(id="user-1")

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, user)
    assert "NotApproved" in str(exc.value)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_unapproved_toolkit_with_tool_gives_toolkit_level_message(mock_resolve):
    """A tool filed under an entirely unapproved toolkit gets the toolkit-level message:
    the whole toolkit is blocked, so a tool-level message would wrongly suggest that
    removing just this tool resolves it."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails, ToolDetails
    from codemie.core.exceptions import ValidationException

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = [ToolKitDetails(toolkit="NotApproved", tools=[ToolDetails(name="some_tool")])]
    user = MagicMock(id="user-1")

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, user)
    assert str(exc.value) == "Toolkit 'NotApproved' is not approved by platform policy."


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_approved_toolkit_allows_all_tools(mock_resolve):
    """Approved toolkit with tools=None allows any tool name."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails, ToolDetails

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=None)]
    )
    toolkits = [
        ToolKitDetails(
            toolkit="Git",
            tools=[ToolDetails(name="git_any_tool"), ToolDetails(name="git_another_tool")],
        )
    ]
    user = MagicMock(id="user-1")

    # Should not raise
    enforce_toolkit_policy(toolkits, user)

    mock_resolve.assert_called_once()


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_approved_toolkit_with_empty_tools_list_allows_all_tools(mock_resolve):
    """CR-003 regression: an entry's tools=[] must carry the identical 'every tool of this
    toolkit is approved' meaning as tools=None (ToolkitPolicyEntry.tools docstring) - it is
    not a deny-all restriction. Only tools=None and non-empty lists were exercised before."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails, ToolDetails

    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=[])])
    toolkits = [
        ToolKitDetails(
            toolkit="Git",
            tools=[ToolDetails(name="git_any_tool"), ToolDetails(name="git_another_tool")],
        )
    ]
    user = MagicMock(id="user-1")

    # Should not raise: tools=[] means no restriction, same as tools=None.
    enforce_toolkit_policy(toolkits, user)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_unapproved_tool_rejects(mock_resolve):
    """Tool not in approved list for toolkit raises ValidationException."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy
    from codemie.rest_api.models.assistant import ToolKitDetails, ToolDetails
    from codemie.core.exceptions import ValidationException

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    user = MagicMock(id="user-1")

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, user)
    assert "git_clone" in str(exc.value)
    assert "Git" in str(exc.value)


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_skips_external_toolkit(mock_resolve, mock_external):
    """Provider toolkits (server-confirmed external) stay ungoverned per the story's own
    non-goal - enforce_toolkit_policy must never block them, approved list or not."""
    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = [ToolKitDetails(toolkit="SomeProvider", tools=[ToolDetails(name="provider_tool")], is_external=True)]
    user = MagicMock(id="user-1")

    # Should not raise even though "SomeProvider" is absent from the approved list.
    enforce_toolkit_policy(toolkits, user)


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value=set())
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_rejects_client_claimed_external_toolkit(mock_resolve, mock_external):
    """A client cannot self-declare `is_external=True` on an ordinary internal toolkit to
    skip policy: "exemption" must come from the server-derived catalog
    (`_external_toolkit_names`), not from the request entry's own field."""
    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Research", tools=None)]
    )
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="gitlab")], is_external=True)]
    user = MagicMock(id="user-1")

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, user)
    assert "Git" in str(exc.value)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_skips_plugin_toolkit(mock_resolve):
    """The Plugin toolkit stays ungoverned per the story's own non-goal."""
    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = [ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="Plugin")])]
    user = MagicMock(id="user-1")

    # Should not raise even though "Plugin" is absent from the approved list.
    enforce_toolkit_policy(toolkits, user)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_empty_toolkits_list_doesnt_raise(mock_resolve):
    """An empty toolkits list does not raise even under restrictive policy."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    toolkits = []
    user = MagicMock(id="user-1")

    # Should not raise
    enforce_toolkit_policy(toolkits, user)

    mock_resolve.assert_called_once()


# ============================================================================
# enforce_toolkit_policy_for_tools tests
# ============================================================================


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_flag_off(mock_resolve):
    """When resolve_toolkit_policy returns None, no further checks happen."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = None
    tool_names = ["git_read_file"]
    user = MagicMock(id="user-1")

    # Should not raise, and ToolsService should never be called
    enforce_toolkit_policy_for_tools(tool_names, user)

    mock_resolve.assert_called_once()


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_passes_user_to_resolve(mock_resolve):
    """CR-004 regression: same contract as enforce_toolkit_policy - resolve_toolkit_policy
    must be called with the caller's user, not zero arguments."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = None
    tool_names = ["git_read_file"]
    user = MagicMock(id="user-1")

    enforce_toolkit_policy_for_tools(tool_names, user)

    mock_resolve.assert_called_once_with(user)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_empty_approved_list(mock_resolve):
    """When approved_toolkits is empty, no further checks happen."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[])
    tool_names = ["git_read_file"]
    user = MagicMock(id="user-1")

    # Should not raise
    enforce_toolkit_policy_for_tools(tool_names, user)

    mock_resolve.assert_called_once()


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_finds_toolkit_and_checks(mock_resolve):
    """_for_tools variant finds toolkit via ToolsService and validates."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools
    from codemie.core.exceptions import ValidationException

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    tool_names = ["git_clone"]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.return_value = {"toolkit": "Git"}

        with pytest.raises(ValidationException) as exc:
            enforce_toolkit_policy_for_tools(tool_names, user)
        assert "git_clone" in str(exc.value)
        assert "Git" in str(exc.value)

        mock_find.assert_called_once_with(user, "git_clone", strict=True)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_rejects_ambiguous_tool_name(mock_resolve):
    """CR-005 regression: when the same bare tool name exists in more than one available
    toolkit, ToolsService.find_toolkit_for_tool(..., strict=True) cannot say which toolkit
    actually owns it. Governance must fail closed with ValidationException rather than
    silently trusting whichever toolkit the underlying resolver happened to return last -
    that ordering-dependent guess is exactly how an unapproved tool could bypass
    governance via a same-named tool in another, approved toolkit."""
    from codemie.core.exceptions import ValidationException
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools
    from codemie.service.tools.tool_service import AmbiguousToolNameError

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    tool_names = ["read_file"]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.side_effect = AmbiguousToolNameError(
            "Tool 'read_file' matches multiple toolkits: ['DataManagement', 'Git']; cannot resolve unambiguously."
        )

        with pytest.raises(ValidationException) as exc:
            enforce_toolkit_policy_for_tools(tool_names, user)
        assert "read_file" in str(exc.value)

        mock_find.assert_called_once_with(user, "read_file", strict=True)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_skips_on_value_error(mock_resolve):
    """When find_toolkit_for_tool raises ValueError, that tool is skipped."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    tool_names = ["unknown_tool"]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.side_effect = ValueError("Tool not found")

        # Should not raise because ValueError is caught and skipped
        enforce_toolkit_policy_for_tools(tool_names, user)

        mock_find.assert_called_once_with(user, "unknown_tool", strict=True)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_approved_tool_passes(mock_resolve):
    """Tool in approved list does not raise."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    tool_names = ["git_read_file"]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.return_value = {"toolkit": "Git"}

        # Should not raise
        enforce_toolkit_policy_for_tools(tool_names, user)

        mock_find.assert_called_once_with(user, "git_read_file", strict=True)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_approved_toolkit_with_empty_tools_list_passes(mock_resolve):
    """CR-003 regression: an entry's tools=[] must not deny a specifically-requested tool -
    it carries the identical 'every tool approved' meaning as tools=None."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=[])])
    tool_names = ["git_clone"]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.return_value = {"toolkit": "Git"}

        # Should not raise
        enforce_toolkit_policy_for_tools(tool_names, user)


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_skips_external_toolkit(mock_resolve, mock_external):
    """A tool resolving to a provider (server-confirmed external) toolkit stays ungoverned
    per the story's own non-goal."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.return_value = {"toolkit": "SomeProvider", "is_external": True}

        # Should not raise even though "SomeProvider" is absent from the approved list.
        enforce_toolkit_policy_for_tools(["provider_tool"], user)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_skips_plugin_toolkit(mock_resolve):
    """A tool resolving to the Plugin toolkit stays ungoverned per the story's own non-goal."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.return_value = {"toolkit": "Plugin"}

        # Should not raise even though "Plugin" is absent from the approved list.
        enforce_toolkit_policy_for_tools(["_plugin_tool"], user)


@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_falls_back_to_hedgeable_registry_on_value_error(
    mock_resolve, mock_tools_info_service
):
    """CR-004 regression: find_toolkit_for_tool's catalog unconditionally excludes every
    is_hedging_only toolkit, so a real hedge-only tool always raises plain ValueError there.
    Previously that ValueError was a deterministic skip - governance never actually ran for
    hedge-only tools. It must instead fall back to the hedge-only-inclusive registry and
    still enforce policy against the resolved toolkit."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="OtherToolkit", tools=None)]
    )
    mock_tools_info_service.get_hedgeable_tools_info.return_value = [
        ToolKit(toolkit="HedgeOnly", tools=[Tool(name="hedge_tool")])
    ]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.side_effect = ValueError("Tool not found")

        with pytest.raises(ValidationException) as exc:
            enforce_toolkit_policy_for_tools(["hedge_tool"], user)
        assert "HedgeOnly" in str(exc.value)


@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_approved_hedge_only_tool_passes(mock_resolve, mock_tools_info_service):
    """CR-004 regression: the hedge-only fallback must also let an approved hedge-only
    tool through, not just block unapproved ones."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="HedgeOnly", tools=["hedge_tool"])]
    )
    mock_tools_info_service.get_hedgeable_tools_info.return_value = [
        ToolKit(toolkit="HedgeOnly", tools=[Tool(name="hedge_tool")])
    ]
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.side_effect = ValueError("Tool not found")

        # Should not raise
        enforce_toolkit_policy_for_tools(["hedge_tool"], user)


@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_for_tools_skips_when_not_in_either_catalog(mock_resolve, mock_tools_info_service):
    """A tool absent from both the general catalog and the hedge-only registry is genuinely
    unresolvable and is still skipped, unchanged from before CR-004."""
    from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools

    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])]
    )
    mock_tools_info_service.get_hedgeable_tools_info.return_value = []
    user = MagicMock(id="user-1")

    with patch("codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool") as mock_find:
        mock_find.side_effect = ValueError("Tool not found")

        # Should not raise
        enforce_toolkit_policy_for_tools(["totally_unknown_tool"], user)


# ============================================================================
# is_tool_approved_by_policy tests
# ============================================================================


def test_is_tool_approved_by_policy_returns_true_when_no_violation():
    with patch("codemie.service.toolkit_governance_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        mock_enforce.return_value = None
        assert is_tool_approved_by_policy("my_tool", MagicMock(id="user-1")) is True


def test_is_tool_approved_by_policy_returns_false_on_validation_exception():
    """CR-005 regression: Route 4 (hedging) needs a filter-shaped check that never raises,
    so a blocked hedge tool degrades to 'no hedge tool available' instead of surfacing
    ValidationException."""
    with patch("codemie.service.toolkit_governance_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        mock_enforce.side_effect = ValidationException("not approved")
        assert is_tool_approved_by_policy("my_tool", MagicMock(id="user-1")) is False


def test_is_tool_approved_by_policy_works_without_user():
    with patch("codemie.service.toolkit_governance_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        mock_enforce.return_value = None
        assert is_tool_approved_by_policy("my_tool", None) is True


# ============================================================================
# filter_toolkits_by_policy tests
# ============================================================================


def _policy(entries):
    return ToolkitGovernancePolicy(approved_toolkits=entries)


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_no_policy_is_noop(mock_resolve):
    mock_resolve.return_value = None
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_whole_toolkit_not_approved_is_dropped(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Jira", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == []
    assert result.blocked == [
        {"toolkit": "Git", "tool": None, "reason": "Toolkit 'Git' is not approved by platform policy."}
    ]


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_partially_approved_toolkit_trims_tools(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=["git_clone"])])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone"), ToolDetails(name="git_push")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert [t.name for t in result.approved[0].tools] == ["git_clone"]
    assert result.blocked == [
        {
            "toolkit": "Git",
            "tool": "git_push",
            "reason": "Tool 'git_push' in toolkit 'Git' is not approved by platform policy.",
        }
    ]


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_whole_toolkit_approved_when_tools_is_none(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone"), ToolDetails(name="git_push")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_filter_keeps_external_toolkit_regardless_of_policy(mock_resolve, mock_external):
    """Provider toolkits (server-confirmed external) stay ungoverned per the story's own
    non-goal - filter_toolkits_by_policy must keep them even when absent from the approved
    list."""
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=None)])
    toolkits = [ToolKitDetails(toolkit="SomeProvider", tools=[ToolDetails(name="provider_tool")], is_external=True)]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value=set())
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_filter_drops_client_claimed_external_toolkit(mock_resolve, mock_external):
    """A client cannot self-declare `is_external=True` on an ordinary internal toolkit to
    skip filtering: "exemption" must come from the server-derived catalog
    (`_external_toolkit_names`), not from the request entry's own field."""
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Research", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="gitlab")], is_external=True)]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == []
    assert result.blocked == [
        {"toolkit": "Git", "tool": None, "reason": "Toolkit 'Git' is not approved by platform policy."}
    ]


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_filter_keeps_plugin_toolkit_regardless_of_policy(mock_resolve):
    """The Plugin toolkit stays ungoverned per the story's own non-goal."""
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="Plugin")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_whole_toolkit_approved_when_tools_is_empty_list(mock_resolve):
    """CR-003 regression: an approved entry's tools=[] must carry the identical 'every tool
    of this toolkit is approved' meaning as tools=None, not deny every named tool request.
    Only tools=None and non-empty lists were exercised before."""
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=[])])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone"), ToolDetails(name="git_push")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []


# ============================================================================
# Tool-to-toolkit ownership: a tool filed under an approved toolkit it does not
# belong to must not inherit that toolkit's approval (the runtime resolves the
# tool class by name alone).
# ============================================================================

_QA_ONLY_POLICY = ToolkitGovernancePolicy(
    approved_toolkits=[ToolkitPolicyEntry(toolkit="Quality Assurance", tools=None)]
)
_OWNERS = {
    "elastic": {"Data Management"},
    "zephyr_scale": {"Quality Assurance"},
    "shared_tool": {"Quality Assurance", "Data Management"},
}
_MISFILED_ELASTIC_REASON = (
    "Tool 'elastic' does not belong to toolkit 'Quality Assurance' and is not approved by platform policy."
)


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_rejects_tool_filed_under_toolkit_that_does_not_own_it(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="elastic")])]

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, MagicMock(id="user-1"))

    assert str(exc.value) == _MISFILED_ELASTIC_REASON


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_allows_tool_owned_by_its_toolkit(mock_resolve, mock_owners):
    toolkits = [
        ToolKitDetails(
            toolkit="Quality Assurance",
            tools=[ToolDetails(name="zephyr_scale"), ToolDetails(name="shared_tool")],
        )
    ]

    # Must not raise: both tools are owned by Quality Assurance (shared_tool by two toolkits).
    enforce_toolkit_policy(toolkits, MagicMock(id="user-1"))


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_checks_tool_absent_from_catalog_against_its_stated_toolkit(mock_resolve, mock_owners):
    """Dynamic tools (MCP, plugin, datasource) are not in the catalog and stay governed by their stated toolkit."""
    toolkits = [ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="dynamic_mcp_tool")])]

    enforce_toolkit_policy(toolkits, MagicMock(id="user-1"))


@patch("codemie.service.toolkit_governance_service._build_tool_owners")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_enforce_toolkit_policy_skips_catalog_when_no_policy_or_no_tools(mock_resolve, mock_owners):
    user = MagicMock(id="user-1")

    mock_resolve.return_value = None
    enforce_toolkit_policy([ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="elastic")])], user)
    mock_resolve.return_value = _QA_ONLY_POLICY
    enforce_toolkit_policy([ToolKitDetails(toolkit="Quality Assurance", tools=[])], user)

    mock_owners.assert_not_called()


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_drops_misfiled_tool_and_keeps_owned_tools(mock_resolve, mock_owners):
    toolkits = [
        ToolKitDetails(
            toolkit="Quality Assurance",
            tools=[ToolDetails(name="zephyr_scale"), ToolDetails(name="elastic"), ToolDetails(name="dynamic_mcp_tool")],
        )
    ]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert [t.name for t in result.approved[0].tools] == ["zephyr_scale", "dynamic_mcp_tool"]
    assert result.blocked == [{"toolkit": "Quality Assurance", "tool": "elastic", "reason": _MISFILED_ELASTIC_REASON}]


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_drops_toolkit_whose_only_tool_is_misfiled(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="elastic")])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved == []
    assert result.blocked == [{"toolkit": "Quality Assurance", "tool": "elastic", "reason": _MISFILED_ELASTIC_REASON}]


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_filter_misfiled_check_applies_under_tool_restricted_entry(mock_resolve, mock_owners):
    """Listing a foreign tool name in an entry's own allow-list must not make it approved either."""
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Quality Assurance", tools=["elastic"])])
    toolkits = [ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="elastic")])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved == []
    assert result.blocked == [{"toolkit": "Quality Assurance", "tool": "elastic", "reason": _MISFILED_ELASTIC_REASON}]


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_keeps_original_entry_when_every_tool_is_owned(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Quality Assurance", tools=[ToolDetails(name="zephyr_scale")])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved[0] is toolkits[0]
    assert result.blocked == []


# ============================================================================
# Exempt toolkits (Plugin, server-confirmed provider toolkits) are exempt from the approved
# list for their own tools only: a built-in tool filed under them must still be rejected.
# ============================================================================

_EXEMPT_OWNERS = {**_OWNERS, "provider_tool": {"SomeProvider"}}


def _misfiled_reason_for(toolkit: str, tool: str = "elastic") -> str:
    return f"Tool '{tool}' does not belong to toolkit '{toolkit}' and is not approved by platform policy."


@pytest.mark.parametrize("exempt_toolkit", ["Plugin", "SomeProvider"])
@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_EXEMPT_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_rejects_builtin_tool_filed_under_exempt_toolkit(
    mock_resolve, mock_owners, mock_external, exempt_toolkit
):
    toolkits = [ToolKitDetails(toolkit=exempt_toolkit, tools=[ToolDetails(name="elastic")])]

    with pytest.raises(ValidationException) as exc:
        enforce_toolkit_policy(toolkits, MagicMock(id="user-1"))

    assert str(exc.value) == _misfiled_reason_for(exempt_toolkit)


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_EXEMPT_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_allows_exempt_toolkit_own_tools(mock_resolve, mock_owners, mock_external):
    """A plugin tool (absent from the catalog) and a provider's own tool stay ungoverned."""
    toolkits = [
        ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="my_plugin_tool")]),
        ToolKitDetails(toolkit="SomeProvider", tools=[ToolDetails(name="provider_tool")]),
    ]

    enforce_toolkit_policy(toolkits, MagicMock(id="user-1"))


@patch("codemie.service.toolkit_governance_service._build_tool_owners")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_enforce_toolkit_policy_skips_catalog_for_exempt_toolkit_without_tools(mock_resolve, mock_owners):
    enforce_toolkit_policy([ToolKitDetails(toolkit="Plugin", tools=[])], MagicMock(id="user-1"))

    mock_owners.assert_not_called()


@patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value={"SomeProvider"})
@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_EXEMPT_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_drops_builtin_tool_filed_under_exempt_toolkit_and_keeps_its_own_tools(
    mock_resolve, mock_owners, mock_external
):
    toolkits = [
        ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="my_plugin_tool"), ToolDetails(name="elastic")]),
        ToolKitDetails(toolkit="SomeProvider", tools=[ToolDetails(name="provider_tool"), ToolDetails(name="elastic")]),
    ]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert [(t.toolkit, [tool.name for tool in t.tools]) for t in result.approved] == [
        ("Plugin", ["my_plugin_tool"]),
        ("SomeProvider", ["provider_tool"]),
    ]
    assert result.blocked == [
        {"toolkit": "Plugin", "tool": "elastic", "reason": _misfiled_reason_for("Plugin")},
        {"toolkit": "SomeProvider", "tool": "elastic", "reason": _misfiled_reason_for("SomeProvider")},
    ]


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_EXEMPT_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_drops_exempt_toolkit_whose_only_tool_is_builtin(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="elastic")])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved == []
    assert result.blocked == [{"toolkit": "Plugin", "tool": "elastic", "reason": _misfiled_reason_for("Plugin")}]


@patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value=_EXEMPT_OWNERS)
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_keeps_original_exempt_entry_when_every_tool_is_its_own(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="my_plugin_tool")])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved[0] is toolkits[0]
    assert result.blocked == []


@patch("codemie.service.toolkit_governance_service._build_tool_owners")
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=_QA_ONLY_POLICY)
def test_filter_skips_catalog_for_exempt_toolkit_without_tools(mock_resolve, mock_owners):
    toolkits = [ToolKitDetails(toolkit="Plugin", tools=[])]

    result = filter_toolkits_by_policy(toolkits, user=object())

    assert result.approved == toolkits
    mock_owners.assert_not_called()


@patch("codemie.service.toolkit_governance_service.ToolsInfoService")
def test_build_tool_owners_merges_catalog_and_hedge_only_registry(mock_tools_info_service):
    mock_tools_info_service.get_tools_info.return_value = [
        {"toolkit": "Data Management", "tools": [{"name": "elastic"}, {"name": "shared_tool"}]},
        {"toolkit": "Quality Assurance", "tools": [{"name": "shared_tool"}]},
        {"toolkit": "Empty", "tools": None},
    ]
    mock_tools_info_service.get_hedgeable_tools_info.return_value = [
        ToolKit(toolkit="Hedging", tools=[Tool(name="hedge_tool")])
    ]
    user = MagicMock(id="user-1")

    owners = _build_tool_owners(user)

    assert owners == {
        "elastic": {"Data Management"},
        "shared_tool": {"Data Management", "Quality Assurance"},
        "hedge_tool": {"Hedging"},
    }
    mock_tools_info_service.get_tools_info.assert_called_once_with(user=user)
    mock_tools_info_service.get_hedgeable_tools_info.assert_called_once_with(user=user)
