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

"""The model-access scope: who a call acts for, and the cohort list read at most once per request or job."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs import config
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.configs.logger import copy_logging_context, restore_logging_context
from codemie.core.exceptions import CohortAccessUnavailableException
from codemie.rest_api.security.user import User
from codemie.service.llm.model_access_context import (
    COHORT_FEATURE,
    cohort_defaults,
    cohort_list,
    current_scope,
    current_user_id,
    has_project_access,
    model_access_scope,
    set_scope_user,
)
from codemie.service.monitoring.metrics_constants import COHORT_STEP_SKIPPED_TOTAL_METRIC
from codemie.service.user.user_by_id_loader import UserLookup

MODULE = "codemie.service.llm.model_access_context"
READER = f"{MODULE}.cohort_list_for_user"
METRIC = f"{MODULE}.BaseMonitoringService.send_count_metric"
COHORT = frozenset({"gpt-4"})
LIMIT = CohortLimit(COHORT, ("gpt-4",))
LOADER = "codemie.service.user.user_by_id_loader.load_user_by_id"


def _user(user_id: str = "u1", **fields) -> User:
    return User(id=user_id, **{"project_names": [], "admin_project_names": [], **fields})


@pytest.fixture
def flag_on():
    with patch(f"{MODULE}.customer_config", is_feature_enabled=MagicMock(return_value=True)) as cfg:
        yield cfg


class TestCurrentUserId:
    @pytest.mark.parametrize("user_id", [None, "", "-"])
    def test_no_identity_values_are_none(self, user_id):
        with model_access_scope(user_id):
            assert current_user_id() is None

    def test_a_real_user_is_returned(self):
        with model_access_scope("u1"):
            assert current_user_id() == "u1"

    def test_outside_a_scope_there_is_no_user(self):
        assert current_user_id() is None

    def test_the_scope_ends_with_the_block(self):
        with model_access_scope("u1"):
            pass
        assert current_user_id() is None

    def test_authentication_can_set_the_user_on_an_open_scope(self):
        with model_access_scope(None):
            set_scope_user("u1")
            assert current_user_id() == "u1"

    def test_setting_the_user_outside_a_scope_does_nothing(self):
        set_scope_user("u1")
        assert current_user_id() is None


class TestCohortList:
    def test_repeated_calls_in_a_scope_read_once(self, flag_on):
        with patch(READER, return_value=LIMIT) as reader, model_access_scope("u1"):
            assert cohort_list("a") == COHORT
            assert cohort_list("b") == COHORT

        reader.assert_called_once_with("u1")

    def test_the_limit_splits_into_plain_models_and_defaults(self, flag_on):
        with patch(READER, return_value=CohortLimit(COHORT, ("gpt-4", "o1"))) as reader, model_access_scope("u1"):
            assert type(cohort_list("a")) is frozenset
            assert cohort_list("a") == COHORT
            assert cohort_defaults("b") == ("gpt-4", "o1")

        reader.assert_called_once()

    def test_no_limit_means_no_defaults(self, flag_on):
        with patch(READER, return_value=None), model_access_scope("u1"):
            assert cohort_defaults("a") == ()

    def test_no_cohort_is_remembered_too(self, flag_on):
        with patch(READER, return_value=None) as reader, model_access_scope("u1"):
            assert cohort_list("a") is None
            assert cohort_list("a") is None

        reader.assert_called_once()

    def test_flag_off_reads_nothing(self):
        with (
            patch(f"{MODULE}.customer_config", is_feature_enabled=MagicMock(return_value=False)) as cfg,
            patch(READER) as reader,
            model_access_scope("u1"),
        ):
            assert cohort_list("a") is None

        reader.assert_not_called()
        cfg.is_feature_enabled.assert_called_with(COHORT_FEATURE)

    @pytest.mark.parametrize("user_id", [None, "", "-"])
    def test_no_identity_skips_logs_the_call_site_and_counts(self, flag_on, user_id):
        with (
            patch(READER) as reader,
            patch(METRIC) as metric,
            patch(f"{MODULE}.logger") as log,
            model_access_scope(user_id),
        ):
            assert cohort_list("workflow_node") is None

        reader.assert_not_called()
        log.warning.assert_called_once()
        assert "workflow_node" in log.warning.call_args.args[0]
        metric.assert_called_once()
        kwargs = metric.call_args.kwargs
        assert kwargs["name"] == COHORT_STEP_SKIPPED_TOTAL_METRIC
        assert kwargs["attributes"]["reason"] == "no_identity"
        assert kwargs["attributes"]["call_site"] == "workflow_node"

    def test_outside_any_scope_is_no_identity(self, flag_on):
        with patch(READER) as reader, patch(METRIC) as metric:
            assert cohort_list("x") is None

        reader.assert_not_called()
        metric.assert_called_once()

    def test_a_failed_read_refuses_with_a_retryable_error_logs_counts_and_is_not_remembered(self, flag_on):
        with (
            patch(READER, side_effect=[RuntimeError("db down"), LIMIT]) as reader,
            patch(METRIC) as metric,
            patch(f"{MODULE}.logger") as log,
            model_access_scope("u1"),
        ):
            with pytest.raises(CohortAccessUnavailableException) as caught:
                cohort_list("chat")
            assert caught.value.code == 503
            log.error.assert_called_once()
            assert "chat" in log.error.call_args.args[0]
            kwargs = metric.call_args.kwargs
            assert kwargs["name"] == COHORT_STEP_SKIPPED_TOTAL_METRIC
            assert kwargs["attributes"]["reason"] == "read_failed"
            assert kwargs["attributes"]["call_site"] == "chat"

            assert cohort_list("chat") == COHORT

        assert reader.call_count == 2

    def test_two_scopes_in_sequence_read_twice(self, flag_on):
        """No cache across requests: a deleted cohort applies from the next request (AC7)."""
        with patch(READER, side_effect=[LIMIT, None]) as reader:
            with model_access_scope("u1"):
                assert cohort_list("a") == COHORT
            with model_access_scope("u1"):
                assert cohort_list("a") is None

        assert reader.call_count == 2

    def test_changing_the_user_reads_again(self, flag_on):
        with patch(READER, side_effect=[LIMIT, None]) as reader, model_access_scope("u1"):
            cohort_list("a")
            set_scope_user("u2")
            assert cohort_list("a") is None

        assert [c.args[0] for c in reader.call_args_list] == ["u1", "u2"]

    def test_a_restored_snapshot_in_a_thread_shares_the_entry(self, flag_on):
        seen = {}
        with patch(READER, return_value=LIMIT) as reader, model_access_scope("u1"):
            cohort_list("parent")
            snapshot = copy_logging_context()

            def worker():
                restore_logging_context(snapshot)
                seen["user"] = current_user_id()
                seen["cohort"] = cohort_list("worker")

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()

        reader.assert_called_once()
        assert seen == {"user": "u1", "cohort": COHORT}


class TestScopeUser:
    def test_a_scope_opened_with_a_user_keeps_the_user_and_its_id(self):
        user = _user()
        with model_access_scope(user):
            assert current_user_id() == "u1"
            assert current_scope().user is user

    def test_a_scope_opened_with_an_id_has_no_user_yet(self):
        with model_access_scope("u1"):
            assert current_scope().user is None

    def test_setting_another_user_replaces_the_user_and_the_cohort(self, flag_on):
        second = _user("u2")
        with patch(READER, side_effect=[LIMIT, None]), model_access_scope(_user("u1")):
            assert cohort_list("a") == COHORT
            set_scope_user(second)

            assert current_scope().user is second
            assert current_user_id() == "u2"
            assert cohort_list("a") is None

    def test_setting_another_id_forgets_the_previous_user(self):
        with model_access_scope(_user("u1")):
            set_scope_user("u2")
            assert current_scope().user is None

    def test_setting_the_same_user_keeps_the_cohort(self, flag_on):
        user = _user("u1")
        with patch(READER, return_value=LIMIT) as reader, model_access_scope("u1"):
            cohort_list("a")
            set_scope_user(user)
            cohort_list("a")

            assert current_scope().user is user

        reader.assert_called_once()


class TestHasProjectAccess:
    @pytest.fixture(autouse=True)
    def deployed_environment(self):
        """A local run makes every user a platform admin."""
        with (
            patch.object(config, "ENV", "dev"),
            patch("codemie.clients.postgres.get_session", return_value=MagicMock()),
        ):
            yield

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            pytest.param({"project_names": ["team-a"]}, True, id="member"),
            pytest.param({"admin_project_names": ["team-a"]}, True, id="project_admin"),
            pytest.param({"is_admin": True}, True, id="platform_admin"),
            pytest.param({"project_names": ["team-b"]}, False, id="non_member"),
        ],
    )
    def test_the_users_own_access_decides_without_loading_them(self, fields, expected):
        with patch(LOADER) as load, model_access_scope(_user(**fields)):
            assert has_project_access(None, "team-a") is expected
            assert has_project_access("u1", "team-a") is expected

        load.assert_not_called()

    def test_a_scope_opened_with_an_id_loads_the_user_once(self):
        lookup = UserLookup(_user(project_names=["team-a"]), has_row=True)
        with patch(LOADER, return_value=lookup) as load, model_access_scope("u1"):
            assert has_project_access("u1", "team-a") is True
            assert has_project_access(None, "team-b") is False

        load.assert_called_once()

    def test_a_missing_or_inactive_user_has_no_access_and_is_looked_up_once(self):
        with patch(LOADER, return_value=UserLookup(None, has_row=True)) as load, model_access_scope("u1"):
            assert has_project_access(None, "team-a") is False
            assert has_project_access(None, "team-a") is False

        load.assert_called_once()

    def test_a_failed_read_propagates_and_is_not_remembered(self):
        lookup = UserLookup(_user(project_names=["team-a"]), has_row=True)
        with patch(LOADER, side_effect=[RuntimeError("db down"), lookup]), model_access_scope("u1"):
            with pytest.raises(RuntimeError, match="db down"):
                has_project_access(None, "team-a")
            assert has_project_access(None, "team-a") is True

    def test_another_user_than_the_scopes_is_loaded_by_id(self):
        lookup = UserLookup(_user("u2", project_names=["team-a"]), has_row=True)
        with patch(LOADER, return_value=lookup) as load, model_access_scope(_user("u1")):
            assert has_project_access("u2", "team-a") is True
            assert has_project_access(None, "team-a") is False

        assert load.call_args.args[1] == "u2"

    def test_outside_a_scope_a_given_id_is_loaded(self):
        lookup = UserLookup(_user(project_names=["team-a"]), has_row=True)
        with patch(LOADER, return_value=lookup):
            assert has_project_access("u1", "team-a") is True

    @pytest.mark.parametrize("user_id", [None, "", "-"])
    def test_no_identity_has_no_access(self, user_id):
        with patch(LOADER) as load, model_access_scope(user_id):
            assert has_project_access(user_id, "team-a") is False

        load.assert_not_called()


class TestUnavailableMessage:
    def test_names_the_cohort_lists_by_default(self):
        exc = CohortAccessUnavailableException()

        assert exc.details == "The cohort model lists could not be read. Please try again shortly."

    def test_names_what_could_not_be_read(self):
        exc = CohortAccessUnavailableException("project access")

        assert exc.code == 503
        assert exc.details == "The project access could not be read. Please try again shortly."
