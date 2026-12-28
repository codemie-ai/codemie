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

"""Tests for get_indexed_repo and get_repo_from_fields in dependecies.py."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from codemie.core.constants import CodeIndexType
from codemie.configs.logger import logging_user_id
from codemie.core.dependecies import (
    enforce_allowed_model,
    get_indexed_repo,
    get_llm_by_credentials,
    get_repo_from_fields,
)
from codemie.core.exceptions import ModelNotWhitelistedException, NoAllowedModelException
from codemie.core.models import CodeFields
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm.model_availability_service import PolicyMode, ProjectModelPolicy
from codemie.service.llm.model_check import ModelCheck, model_check_kwargs


@pytest.fixture
def git_fields():
    return CodeFields(app_name="my-app", repo_name="my-repo", index_type=CodeIndexType.CODE, repo_type="git")


@pytest.fixture
def svn_fields():
    return CodeFields(app_name="my-app", repo_name="my-repo", index_type=CodeIndexType.CODE, repo_type="svn")


@pytest.fixture
def git_repo():
    repo = MagicMock()
    repo.name = "my-repo"
    repo.index_type = CodeIndexType.CODE
    repo.get_identifier.return_value = "my-app-my-repo-code"
    return repo


@pytest.fixture
def svn_repo():
    repo = MagicMock()
    repo.name = "my-repo"
    repo.index_type = CodeIndexType.CODE
    repo.get_identifier.return_value = "my-app-my-repo-svn-code"
    return repo


# --- get_indexed_repo ---


class TestGetIndexedRepo:
    def test_git_repo_type_returns_git_repo(self, git_fields, git_repo):
        with (
            patch("codemie.core.dependecies.GitRepo.find_by_id", return_value=git_repo),
            patch("codemie.core.dependecies.SVNRepo.find_by_id") as svn_find,
        ):
            result = get_indexed_repo(git_fields)

        assert result is git_repo
        svn_find.assert_not_called()

    def test_svn_repo_type_returns_svn_repo(self, svn_fields, svn_repo):
        with (
            patch("codemie.core.dependecies.SVNRepo.find_by_id", return_value=svn_repo),
            patch("codemie.core.dependecies.GitRepo.find_by_id") as git_find,
        ):
            result = get_indexed_repo(svn_fields)

        assert result is svn_repo
        git_find.assert_not_called()

    def test_git_repo_type_raises_when_not_found(self, git_fields):
        with (
            patch("codemie.core.dependecies.GitRepo.find_by_id", return_value=None),
            pytest.raises(KeyError, match="my-repo"),
        ):
            get_indexed_repo(git_fields)

    def test_svn_repo_type_raises_when_not_found(self, svn_fields):
        with (
            patch("codemie.core.dependecies.SVNRepo.find_by_id", return_value=None),
            pytest.raises(KeyError, match="my-repo"),
        ):
            get_indexed_repo(svn_fields)

    def test_git_identifier_used_for_git_lookup(self, git_fields, git_repo):
        with (
            patch("codemie.core.dependecies.GitRepo.identifier_from_fields", return_value="git-id") as git_id,
            patch("codemie.core.dependecies.GitRepo.find_by_id", return_value=git_repo),
        ):
            get_indexed_repo(git_fields)

        git_id.assert_called_once_with(app_id="my-app", name="my-repo", index_type=CodeIndexType.CODE)

    def test_svn_identifier_used_for_svn_lookup(self, svn_fields, svn_repo):
        with (
            patch("codemie.core.dependecies.SVNRepo.identifier_from_fields", return_value="svn-id") as svn_id,
            patch("codemie.core.dependecies.SVNRepo.find_by_id", return_value=svn_repo),
        ):
            get_indexed_repo(svn_fields)

        svn_id.assert_called_once_with(app_id="my-app", name="my-repo", index_type=CodeIndexType.CODE)

    def test_default_repo_type_is_git(self):
        fields = CodeFields(app_name="a", repo_name="r", index_type=CodeIndexType.CODE)
        assert fields.repo_type == "git"


# --- get_repo_from_fields ---


class TestGetRepoFromFields:
    def _make_application(self, name="my-app"):
        app = MagicMock()
        app.name = name
        return app

    def test_git_repo_type_returns_matching_git_repo(self, git_fields, git_repo):
        with (
            patch("codemie.core.dependecies.Application.get_by_id", return_value=self._make_application()),
            patch("codemie.core.dependecies.GitRepo.get_by_app_id", return_value=[git_repo]),
            patch("codemie.core.dependecies.SVNRepo.get_by_app_id") as svn_get,
        ):
            result = get_repo_from_fields(git_fields)

        assert result is git_repo
        svn_get.assert_not_called()

    def test_svn_repo_type_returns_matching_svn_repo(self, svn_fields, svn_repo):
        with (
            patch("codemie.core.dependecies.Application.get_by_id", return_value=self._make_application()),
            patch("codemie.core.dependecies.SVNRepo.get_by_app_id", return_value=[svn_repo]),
            patch("codemie.core.dependecies.GitRepo.get_by_app_id") as git_get,
        ):
            result = get_repo_from_fields(svn_fields)

        assert result is svn_repo
        git_get.assert_not_called()

    def test_git_repo_filtered_by_index_type(self, git_fields, git_repo):
        git_repo.index_type = CodeIndexType.SUMMARY  # mismatch

        with (
            patch("codemie.core.dependecies.Application.get_by_id", return_value=self._make_application()),
            patch("codemie.core.dependecies.GitRepo.get_by_app_id", return_value=[git_repo]),
        ):
            result = get_repo_from_fields(git_fields)

        assert result is None

    def test_svn_repo_filtered_by_index_type(self, svn_fields, svn_repo):
        svn_repo.index_type = CodeIndexType.SUMMARY  # mismatch

        with (
            patch("codemie.core.dependecies.Application.get_by_id", return_value=self._make_application()),
            patch("codemie.core.dependecies.SVNRepo.get_by_app_id", return_value=[svn_repo]),
        ):
            result = get_repo_from_fields(svn_fields)

        assert result is None

    def test_svn_repo_filtered_by_name(self, svn_fields):
        other_svn = MagicMock()
        other_svn.name = "other-repo"
        other_svn.index_type = CodeIndexType.CODE

        with (
            patch("codemie.core.dependecies.Application.get_by_id", return_value=self._make_application()),
            patch("codemie.core.dependecies.SVNRepo.get_by_app_id", return_value=[other_svn]),
        ):
            result = get_repo_from_fields(svn_fields)

        assert result is None


# --- enforce_allowed_model (CR-005) ---


class TestEnforceAllowedModel:
    def _project(self):
        project = MagicMock()
        project.id = "my-project"
        return project

    def _policy(self, mode, allowed=None, default=None):
        policy = ProjectModelPolicy(
            mode=mode, allowed_models=allowed or [], default_model=default, project_name="my-project"
        )
        return patch(
            "codemie.service.llm.model_availability_service.ProjectModelPolicy.for_project", return_value=policy
        )

    def _whitelist(self, allowed, default):
        return self._policy(PolicyMode.WHITELIST, allowed, default)

    def test_no_project_returns_requested_model_unchanged(self):
        assert enforce_allowed_model("gpt-4", None) == "gpt-4"

    def test_unrestricted_policy_returns_requested_model_unchanged(self):
        with self._policy(PolicyMode.UNRESTRICTED):
            assert enforce_allowed_model("gpt-4", self._project()) == "gpt-4"

    def test_requested_model_in_whitelist_passes_through(self):
        with self._whitelist(["gpt-4", "claude"], "gpt-4"):
            assert enforce_allowed_model("claude", self._project()) == "claude"

    def test_disallowed_model_falls_back_to_default(self):
        with self._whitelist(["gpt-4", "claude"], "gpt-4"):
            assert enforce_allowed_model("disallowed-model", self._project()) == "gpt-4"

    def test_default_missing_from_whitelist_falls_back_to_first_allowed(self):
        with self._whitelist(["claude", "gpt-4"], "stale-default"):
            assert enforce_allowed_model("disallowed-model", self._project()) == "claude"

    def test_deny_all_whitelist_raises_instead_of_bypassing(self):
        """Regression for CR-005: an empty allowed_models list must not bypass the check."""
        with self._policy(PolicyMode.DENY_ALL, default="gpt-4"):
            with pytest.raises(ModelNotWhitelistedException):
                enforce_allowed_model("gpt-4", self._project())

    def test_deny_all_whitelist_raises_even_with_blank_requested_model(self):
        with self._policy(PolicyMode.DENY_ALL, default="gpt-4"):
            with pytest.raises(ModelNotWhitelistedException):
                enforce_allowed_model("", self._project())

    def test_unconfigured_project_does_not_raise(self):
        with self._policy(PolicyMode.UNRESTRICTED, default=""):
            assert enforce_allowed_model("gpt-4", self._project()) == "gpt-4"

    def test_unconfigured_project_with_blank_requested_model_falls_back_to_project_default(self):
        with self._policy(PolicyMode.UNRESTRICTED, default="gpt-4"):
            assert enforce_allowed_model("", self._project()) == "gpt-4"

    def test_flag_off_returns_requested_model_through_real_policy(self):
        project = self._project()
        project.allowed_models = []
        with patch(
            "codemie.service.llm.model_availability_service.customer_config",
            is_feature_enabled=MagicMock(return_value=False),
        ):
            assert enforce_allowed_model("gpt-4", project) == "gpt-4"

    _OVERRIDE_LOAD = "codemie.service.llm.model_access.load_user_override"
    _CFG = "codemie.service.llm.model_access.customer_config"
    _AVAILABILITY = "codemie.service.llm.model_availability_service"

    def _override(self, allowed, default=None):
        row = MagicMock()
        row.allowed_models = allowed
        row.default_model = default
        return row

    def _with_user(self, override):
        """Enter a scope for u1 whose personal override lookup returns `override`."""
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch(self._CFG, is_feature_enabled=MagicMock(return_value=True)))
        stack.enter_context(patch(self._OVERRIDE_LOAD, return_value=override))
        stack.enter_context(patch(f"{self._AVAILABILITY}.load_user_override", return_value=override))
        stack.enter_context(
            patch(f"{self._AVAILABILITY}.customer_config", is_feature_enabled=MagicMock(return_value=True))
        )
        stack.enter_context(patch("codemie.service.llm.model_access.cohort_list", return_value=None))
        stack.enter_context(patch("codemie.service.llm.model_availability_service.is_known_model", return_value=True))
        stack.enter_context(model_access_scope("u1"))
        return stack

    def test_user_override_model_wins_over_the_project_whitelist(self):
        """A model the override grants outside the whitelist is kept, not replaced by the project default."""
        with self._whitelist(["gpt-4"], "gpt-4"), self._with_user(self._override(["o3-mini"], "o3-mini")):
            assert enforce_allowed_model("o3-mini", self._project()) == "o3-mini"

    def test_override_fallback_is_returned_instead_of_the_project_default(self):
        with self._whitelist(["gpt-4"], "gpt-4"), self._with_user(self._override(["claude"], "claude")):
            assert enforce_allowed_model("o3-mini", self._project()) == "claude"

    def test_project_policy_applies_when_the_user_has_no_override(self):
        with self._whitelist(["gpt-4"], "gpt-4"), self._with_user(None):
            assert enforce_allowed_model("o3-mini", self._project()) == "gpt-4"

    def test_project_deny_all_still_rejects_when_the_user_has_no_override(self):
        with self._policy(PolicyMode.DENY_ALL, default="gpt-4"), self._with_user(None):
            with pytest.raises(ModelNotWhitelistedException):
                enforce_allowed_model("gpt-4", self._project())

    def test_override_is_not_looked_up_without_a_user(self):
        with self._whitelist(["gpt-4"], "gpt-4"), patch(self._OVERRIDE_LOAD) as load:
            with model_access_scope(None):
                assert enforce_allowed_model("o3-mini", self._project()) == "gpt-4"
            assert enforce_allowed_model("o3-mini", self._project()) == "gpt-4"

        load.assert_not_called()

    def test_override_is_not_looked_up_without_a_project(self):
        with patch(self._OVERRIDE_LOAD) as load, model_access_scope("u1"):
            assert enforce_allowed_model("o3-mini", None) == "o3-mini"

        load.assert_not_called()


class TestNativeEmbeddingsRequestTimeout:
    def test_native_azure_embeddings_receive_configured_request_timeout(self):
        from codemie.configs.llm_config import LLMProvider
        from codemie.core.dependecies import get_embeddings_model

        model_details = MagicMock()
        model_details.provider = LLMProvider.AZURE_OPENAI
        model_details.api_version = None

        with (
            patch("codemie.core.dependecies.llm_service.get_model_details", return_value=model_details),
            patch("codemie.enterprise.litellm.get_litellm_embedding_model", return_value=None),
            patch("codemie.core.dependecies.AzureOpenAIEmbeddings") as azure_embeddings,
            patch("codemie.core.dependecies.config") as mock_config,
        ):
            mock_config.DATASOURCE_REQUEST_TIMEOUT_SECONDS = 321

            get_embeddings_model("text-embedding-ada-002")

        azure_embeddings.assert_called_once()
        kwargs = azure_embeddings.call_args.kwargs
        assert kwargs["request_timeout"] == 321
        assert kwargs["max_retries"] == 10


# --- cohort backstop in enforce_allowed_model / get_llm_by_credentials (EPMCDME-19241) ---

_MA = "codemie.service.llm.model_access"


def _cohort_catalog():
    from codemie.configs.llm_config import LLMModel, ModelStatus

    return [
        LLMModel(base_name=n, deployment_name=f"{n}-dep", enabled=True, status=ModelStatus.ENABLED)
        for n in ("haiku", "sonnet", "gpt")
    ]


@pytest.fixture
def cohort_env():
    from unittest.mock import PropertyMock

    from codemie.service.llm_service.llm_service import LLMService, llm_service

    with (
        patch(f"{_MA}.customer_config") as cfg,
        patch("codemie.service.llm.model_availability_service.customer_config") as mas_cfg,
        patch(f"{_MA}.cohort_list", return_value=frozenset({"haiku"})) as cohort,
        patch(f"{_MA}.has_project_access", return_value=True),
        patch(f"{_MA}.load_user_override", return_value=None),
        patch(f"{_MA}.BaseMonitoringService.send_count_metric"),
        patch.object(llm_service, "get_all_llm_model_info", return_value=_cohort_catalog()),
        patch.object(llm_service, "get_llm_routers", return_value=[]),
        patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="gpt"),
    ):
        cfg.is_feature_enabled.return_value = True
        mas_cfg.is_feature_enabled.return_value = True
        yield cohort


class TestCohortBackstop:
    def test_limited_user_without_project_gets_a_disallowed_model_swapped(self, cohort_env):
        with model_access_scope("user-1"):
            assert enforce_allowed_model("sonnet", None) == "haiku"

    def test_limited_user_keeps_an_allowed_model(self, cohort_env):
        with model_access_scope("user-1"):
            assert enforce_allowed_model("haiku", None) == "haiku"

    def test_nothing_allowed_raises_naming_the_cohort(self, cohort_env):
        cohort_env.return_value = frozenset({"retired"})
        with model_access_scope("user-1"), pytest.raises(NoAllowedModelException) as caught:
            enforce_allowed_model("sonnet", None)

        assert caught.value.source == "cohort"

    def test_no_identity_is_unchanged(self, cohort_env):
        cohort_env.return_value = None
        with model_access_scope(None):
            assert enforce_allowed_model("sonnet", None) == "sonnet"

    def test_identity_comes_from_the_model_access_scope_not_the_logging_user(self, cohort_env):
        token = logging_user_id.set("someone-else")
        try:
            with model_access_scope("user-1"), patch("codemie.core.dependecies.ModelAccess.for_user") as for_user:
                for_user.return_value.choose.return_value = "haiku"
                enforce_allowed_model("sonnet", None)
        finally:
            logging_user_id.reset(token)
        assert for_user.call_args_list[0] == call("user-1", None)
        for_user.return_value.choose.assert_called_once_with(["sonnet"], context="enforce_allowed_model", require=None)

    def test_replacement_meets_the_callers_condition(self, cohort_env):
        cohort_env.return_value = frozenset({"haiku", "gpt"})
        with model_access_scope("user-1"):
            assert enforce_allowed_model("sonnet", None, require=lambda name: name == "haiku") == "haiku"

    def test_get_llm_by_credentials_raises_for_a_limited_user_with_nothing_allowed(self, cohort_env):
        cohort_env.return_value = frozenset({"retired"})
        with model_access_scope("user-1"), pytest.raises(NoAllowedModelException) as caught:
            get_llm_by_credentials("sonnet")

        assert caught.value.source == "cohort"


def _catalog_with_auto_router():
    from codemie.configs.llm_config import LiteLLMRouterConfig, LLMModel, ModelStatus, RouterTier, RouterTiers

    haiku, sonnet = RouterTier(model="haiku"), RouterTier(model="sonnet")
    tiers = RouterTiers(simple=haiku, medium=haiku, complex=sonnet, reasoning=sonnet)
    router = LLMModel(
        base_name="auto",
        deployment_name="auto-dep",
        enabled=True,
        status=ModelStatus.ENABLED,
        litellm_router=LiteLLMRouterConfig(tiers=tiers),
    )
    return [*_cohort_catalog(), router]


@pytest.fixture
def project_list(cohort_env):
    """Project "proj" for a user whose cohort has only haiku; the test sets the project's model list."""
    from codemie.service.llm_service.llm_service import llm_service

    project = SimpleNamespace(id="proj", name="proj", allowed_models=None, default_model=None)

    def set_list(allowed, default):
        project.allowed_models, project.default_model = allowed, default

    with (
        patch("codemie.service.llm.model_availability_service.Application.get_by_id", return_value=project),
        patch.object(llm_service, "get_all_llm_model_info", return_value=_catalog_with_auto_router()),
    ):
        yield set_list


def _built_model(requested, **kwargs):
    """The base name of the model get_llm_by_credentials asks the provider for."""
    with patch("codemie.enterprise.litellm.get_litellm_chat_model") as build:
        get_llm_by_credentials(requested, **kwargs)
    return build.call_args.kwargs["llm_model_details"].base_name


class TestModelCheck:
    @pytest.mark.parametrize(
        ("project", "is_global", "expected"),
        [("proj", False, "proj"), ("proj", None, "proj"), ("proj", True, None), ("", False, None), (None, False, None)],
    )
    def test_for_asset_names_the_project_unless_the_asset_is_global(self, project, is_global, expected):
        assert ModelCheck.for_asset(project, is_global) == ModelCheck(project=expected)

    def test_kwargs_are_empty_without_a_check(self):
        assert model_check_kwargs(None) == {}
        assert model_check_kwargs(ModelCheck("proj")) == {"model_check": ModelCheck("proj")}

    def test_a_model_on_the_project_list_is_kept_outside_the_cohort(self, project_list):
        project_list(["sonnet-dep"], "sonnet-dep")
        with model_access_scope("user-1"):
            assert _built_model("sonnet", model_check=ModelCheck("proj")) == "sonnet"

    def test_a_model_off_the_project_list_is_swapped_inside_the_list(self, project_list):
        project_list(["sonnet-dep"], "sonnet-dep")
        with model_access_scope("user-1"):
            assert _built_model("haiku", model_check=ModelCheck("proj")) == "sonnet"

    def test_a_call_without_a_check_is_held_to_the_cohort_in_the_same_scope(self, project_list):
        project_list(["sonnet-dep"], "sonnet-dep")
        with model_access_scope("user-1"):
            checked = _built_model("sonnet", model_check=ModelCheck("proj"))
            unchecked = _built_model("sonnet")

        assert (checked, unchecked) == ("sonnet", "haiku")

    def test_the_project_argument_does_not_replace_the_cohort(self, project_list):
        project_list(["sonnet-dep"], "sonnet-dep")
        project = SimpleNamespace(id="proj", name="proj", allowed_models=["sonnet-dep"], default_model="sonnet-dep")
        with model_access_scope("user-1"):
            assert enforce_allowed_model("sonnet", project) == "haiku"

    def test_a_listed_model_is_kept_in_a_fresh_scope_on_another_thread(self, project_list):
        project_list(["sonnet-dep"], "sonnet-dep")

        def build():
            with model_access_scope("user-1"):
                return enforce_allowed_model("sonnet", model_check=ModelCheck("proj"))

        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(build).result() == "sonnet"

    @pytest.mark.parametrize(("router", "expected"), [("auto", "sonnet-dep"), (None, "auto")])
    def test_a_tier_runs_only_as_part_of_its_listed_router(self, project_list, router, expected):
        project_list(["auto-dep"], "auto-dep")
        with model_access_scope("user-1"):
            assert enforce_allowed_model("sonnet-dep", model_check=ModelCheck("proj", router=router)) == expected

    def test_a_tier_that_fails_the_callers_condition_is_replaced(self, project_list):
        project_list(["auto-dep", "gpt-dep"], "auto-dep")
        check = ModelCheck("proj", router="auto")
        with model_access_scope("user-1"):
            assert enforce_allowed_model("sonnet", require=lambda name: name == "gpt", model_check=check) == "gpt"

    def test_an_unlimited_user_is_not_held_to_the_project_list(self, cohort_env, project_list):
        cohort_env.return_value = None
        project_list(["haiku-dep"], "haiku-dep")
        with model_access_scope("user-1"):
            assert _built_model("sonnet", model_check=ModelCheck("proj")) == "sonnet"
