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

from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.configs.logger import copy_logging_context, restore_logging_context
from codemie.core.exceptions import CohortAccessUnavailableException
from codemie.service.llm.model_access_context import (
    COHORT_FEATURE,
    cohort_defaults,
    cohort_list,
    current_user_id,
    model_access_scope,
    set_scope_user,
)
from codemie.service.monitoring.metrics_constants import COHORT_STEP_SKIPPED_TOTAL_METRIC

MODULE = "codemie.service.llm.model_access_context"
READER = f"{MODULE}.cohort_list_for_user"
METRIC = f"{MODULE}.BaseMonitoringService.send_count_metric"
COHORT = frozenset({"gpt-4"})
LIMIT = CohortLimit(COHORT, ("gpt-4",))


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
