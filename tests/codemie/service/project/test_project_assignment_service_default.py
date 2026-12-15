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

import asyncio
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import Application
import importlib
from codemie.service.project.project_assignment_service import ProjectAssignmentService

module = importlib.import_module("codemie.service.project.project_assignment_service")

PROJECT = "demo"
GATE = "codemie.service.budget.feature_gate.is_budget_management_enabled"


def _project(project_type: str = Application.ProjectType.SHARED) -> MagicMock:
    project = MagicMock()
    project.name = PROJECT
    project.project_type = project_type
    return project


def _actor() -> MagicMock:
    actor = MagicMock()
    actor.id = "actor-1"
    return actor


class _Env:
    """Patches every collaborator of the gate; each attribute is a seam the tests drive."""

    def __init__(self, enabled=True, assignments=None, read_error=None):
        self.session_exited = False
        self.read = AsyncMock(return_value=[MagicMock()] if assignments is None else assignments)
        if read_error:
            self.read.side_effect = read_error
        self.write = MagicMock(return_value=2)
        self.enabled = enabled

    @asynccontextmanager
    async def async_session(self):
        try:
            yield MagicMock()
        finally:
            self.session_exited = True

    def __enter__(self):
        self.patches = [
            patch(GATE, return_value=self.enabled),
            patch.object(module.project_budget_assignment_repository, "get_active_for_project", self.read),
            patch.object(module, "get_async_session", self.async_session),
            patch.object(ProjectAssignmentService, "_write_default_project", self.write),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


async def _call(user_ids, project=None):
    return await ProjectAssignmentService().bulk_set_default_project(project or _project(), user_ids, _actor())


@pytest.mark.asyncio
async def test_budget_management_off_403():
    with _Env(enabled=False) as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1"])
    assert e.value.code == 403
    env.write.assert_not_called()


@pytest.mark.asyncio
async def test_personal_project_400():
    with _Env() as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1"], _project(Application.ProjectType.PERSONAL))
    assert e.value.code == 400
    env.read.assert_not_called()


@pytest.mark.asyncio
async def test_empty_assignment_list_400():
    with _Env(assignments=[]) as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1"])
    assert e.value.code == 400
    env.write.assert_not_called()


@pytest.mark.asyncio
async def test_budget_read_raises_rejects_and_no_write():
    with _Env(read_error=RuntimeError("db down")) as env, pytest.raises(RuntimeError):
        await _call(["u1"])
    env.write.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_ids_400():
    with _Env() as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1", "u1"])
    assert e.value.code == 400
    env.write.assert_not_called()


@pytest.mark.asyncio
async def test_malformed_id_400():
    with _Env() as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1", "  "])
    assert e.value.code == 400
    env.write.assert_not_called()


@pytest.mark.asyncio
async def test_gate_order():
    # budget off wins over personal; neither reads the assignments
    with _Env(enabled=False) as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1"], _project(Application.ProjectType.PERSONAL))
    assert e.value.code == 403
    env.read.assert_not_called()
    # personal wins over a failing read
    with _Env(read_error=RuntimeError("boom")) as env, pytest.raises(ExtendedHTTPException) as e:
        await _call(["u1"], _project(Application.ProjectType.PERSONAL))
    assert e.value.code == 400
    env.read.assert_not_called()


@pytest.mark.asyncio
async def test_async_session_closed_before_to_thread():
    seen = {}
    with _Env() as env:

        async def fake_to_thread(fn, *args, **kwargs):
            seen["closed"] = env.session_exited
            return fn(*args, **kwargs)

        with patch.object(asyncio, "to_thread", fake_to_thread):
            result = await _call(["b", "a"])
    assert seen["closed"] is True
    assert result == 2
    env.write.assert_called_once()
    assert env.write.call_args.args[:2] == (PROJECT, ["a", "b"])


# --- target validation (runs inside the write thread, before any write) ---


def _validate(user_ids, memberships, require_active=None):
    def default_require(session, user_id, repo=None):
        return MagicMock()

    with (
        patch.object(module, "require_active_user", require_active or default_require),
        patch.object(
            module.user_project_repository,
            "get_by_users_and_project",
            return_value={u: MagicMock() for u in memberships},
        ),
    ):
        ProjectAssignmentService._validate_default_targets(MagicMock(), PROJECT, user_ids)


def test_unknown_and_non_member_same_404_no_ids():
    def unknown(session, user_id, repo=None):
        raise ExtendedHTTPException(code=404, message="User not found", details=f"No user found with ID '{user_id}'")

    with pytest.raises(ExtendedHTTPException) as unknown_exc:
        _validate(["ghost"], ["u1"], require_active=unknown)
    with pytest.raises(ExtendedHTTPException) as non_member_exc:
        _validate(["u1", "u2"], ["u1"])
    a, b = unknown_exc.value, non_member_exc.value
    assert a.code == b.code == 404
    assert a.message == b.message
    assert a.details == b.details
    assert "ghost" not in str(a.details) and "u2" not in str(b.details)


def test_deactivated_user_409():
    def deactivated(session, user_id, repo=None):
        raise ExtendedHTTPException(code=409, message="User deactivated")

    with pytest.raises(ExtendedHTTPException) as e:
        _validate(["off"], ["off"], require_active=deactivated)
    assert e.value.code == 409


def test_validation_failure_never_calls_write():
    with patch.object(module.user_project_repository, "set_default") as set_default:
        with pytest.raises(ExtendedHTTPException):
            _validate(["u1"], [])
    set_default.assert_not_called()


# --- transactional write ---


class _Write:
    """Drives _write_default_project with a mocked session, repository and side-effect seams."""

    def __init__(self, set_default_side_effect=None, commit_error=None):
        self.session = MagicMock()
        if commit_error:
            self.session.commit.side_effect = commit_error
        self.events: list[str] = []
        self.session.commit.side_effect = commit_error or (lambda: self.events.append("commit"))
        self.set_default = MagicMock(side_effect=set_default_side_effect or (lambda s, u, p: MagicMock()))
        self.invalidate = MagicMock(side_effect=lambda uid: self.events.append(f"invalidate:{uid}"))
        self.logger = MagicMock()
        self.logger.info.side_effect = lambda msg: self.events.append("log")

    def run(self, user_ids, actor=None):
        @contextmanager
        def get_session():
            yield self.session

        with (
            patch("codemie.clients.postgres.get_session", get_session),
            patch.object(ProjectAssignmentService, "_validate_default_targets"),
            patch.object(module.user_project_repository, "set_default", self.set_default),
            patch("codemie.service.user.authentication_service.invalidate_user_from_cache", self.invalidate),
            patch.object(module, "logger", self.logger),
        ):
            return ProjectAssignmentService()._write_default_project(PROJECT, user_ids, actor or _actor())


def _integrity_error(constraint: str) -> IntegrityError:
    return IntegrityError("stmt", {}, Exception(f"duplicate key violates unique constraint {constraint}"))


def test_set_default_called_in_ascending_id_order():
    w = _Write()
    w.run(["a", "b", "c"])
    assert [c.args[1] for c in w.set_default.call_args_list] == ["a", "b", "c"]
    assert all(c.args[2] == PROJECT for c in w.set_default.call_args_list)


def test_single_commit_after_all_users():
    w = _Write()
    w.run(["a", "b"])
    w.session.commit.assert_called_once()
    assert w.set_default.call_count == 2


def test_none_result_rolls_back_all_and_raises_404():
    w = _Write(set_default_side_effect=[MagicMock(), None])
    with pytest.raises(ExtendedHTTPException) as e:
        w.run(["a", "b"])
    assert e.value.code == 404
    w.session.commit.assert_not_called()
    w.session.rollback.assert_called()
    w.invalidate.assert_not_called()
    w.logger.info.assert_not_called()


def test_one_default_index_integrity_error_409_rollback_no_side_effects():
    w = _Write(commit_error=_integrity_error("uix_user_projects_one_default"))
    with pytest.raises(ExtendedHTTPException) as e:
        w.run(["a", "b"])
    assert e.value.code == 409
    w.session.rollback.assert_called()
    w.invalidate.assert_not_called()
    w.logger.info.assert_not_called()


def test_other_integrity_error_reraised():
    w = _Write(commit_error=_integrity_error("some_other_constraint"))
    with pytest.raises(IntegrityError):
        w.run(["a"])
    w.session.rollback.assert_called()
    w.invalidate.assert_not_called()


@pytest.mark.parametrize("error", [StaleDataError("stale"), ObjectDeletedError.__new__(ObjectDeletedError)])
def test_stale_data_error_404(error):
    w = _Write(set_default_side_effect=error)
    with pytest.raises(ExtendedHTTPException) as e:
        w.run(["a"])
    assert e.value.code == 404
    w.session.rollback.assert_called()
    w.invalidate.assert_not_called()


def test_cache_invalidated_and_logged_per_user_only_after_commit():
    w = _Write()
    w.run(["a", "b"], _actor())
    assert w.events == ["commit", "invalidate:a", "log", "invalidate:b", "log"]
    line = w.logger.info.call_args_list[0].args[0]
    assert line.startswith("default_project_set: ")
    assert "actor_user_id=actor-1" in line and "target_user_id=a" in line
    assert f"project_name={PROJECT!r}" in line and line.endswith("domain=user_management")


def test_already_default_member_counted_and_logged():
    # set_default is idempotent: an already-default row still returns the row
    w = _Write(set_default_side_effect=lambda s, u, p: MagicMock(is_default=True))
    assert w.run(["a"]) == 1
    w.invalidate.assert_called_once_with("a")
    w.logger.info.assert_called_once()


def test_returns_updated_count():
    assert _Write().run(["a", "b", "c"]) == 3


# --- real validation inside the write path ---


def _run_write_with_real_validation(user_ids, memberships, require_active=None):
    w = _Write()

    @contextmanager
    def get_session():
        yield w.session

    def default_require(session, user_id, repo=None):
        return MagicMock()

    with (
        patch("codemie.clients.postgres.get_session", get_session),
        patch.object(module, "require_active_user", require_active or default_require),
        patch.object(
            module.user_project_repository,
            "get_by_users_and_project",
            return_value={u: MagicMock() for u in memberships},
        ),
        patch.object(module.user_project_repository, "set_default", w.set_default),
        patch("codemie.service.user.authentication_service.invalidate_user_from_cache", w.invalidate),
    ):
        ProjectAssignmentService()._write_default_project(PROJECT, user_ids, _actor())
    return w


def test_write_path_non_member_404_and_no_set_default():
    with patch.object(module.user_project_repository, "set_default") as set_default:
        with pytest.raises(ExtendedHTTPException) as e:
            _run_write_with_real_validation(["u1", "u2"], ["u1"])
    assert e.value.code == 404
    set_default.assert_not_called()


def test_write_path_deactivated_user_409_and_no_set_default():
    def deactivated(session, user_id, repo=None):
        raise ExtendedHTTPException(code=409, message="User deactivated")

    with patch.object(module.user_project_repository, "set_default") as set_default:
        with pytest.raises(ExtendedHTTPException) as e:
            _run_write_with_real_validation(["off"], ["off"], require_active=deactivated)
    assert e.value.code == 409
    set_default.assert_not_called()


def test_write_path_unknown_user_404_and_no_set_default():
    def unknown(session, user_id, repo=None):
        raise ExtendedHTTPException(code=404, message="User not found")

    with patch.object(module.user_project_repository, "set_default") as set_default:
        with pytest.raises(ExtendedHTTPException) as e:
            _run_write_with_real_validation(["ghost"], [], require_active=unknown)
    assert e.value.code == 404
    assert e.value.message == "One or more users not found in this project"
    set_default.assert_not_called()


def test_write_path_valid_targets_write_after_validation():
    w = _run_write_with_real_validation(["a", "b"], ["a", "b"])
    assert w.set_default.call_count == 2
