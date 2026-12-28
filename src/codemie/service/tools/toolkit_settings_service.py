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

from collections.abc import Callable
from functools import lru_cache
from typing import Any, List

from codemie_tools.base.artifact_publishing import PublishContext
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.models import ToolKit, ToolSet
from codemie_tools.data_management.file_system.toolkit import FileSystemToolkit
from codemie_tools.data_management.workspace.generate_image_tool_v2 import GenerateWorkspaceImageToolV2
from codemie_tools.data_management.workspace.toolkit import AgentWorkspaceToolkit
from codemie_tools.git.repo_scope import AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE, RepoWrapperPool
from codemie_tools.git.toolkit import GitToolkit
from langchain_core.tools import BaseTool

from codemie.agents.agent_runtime_utils import set_declared_fields
from codemie.agents.tools.code.code_toolkit import CodeToolkit
from codemie.configs import config, logger
from codemie.configs.llm_config import is_unavailable
from codemie.core.dependecies import get_indexed_repo, get_llm_by_credentials
from codemie.core.exceptions import ModelAvailabilityException
from codemie.core.models import CodeFields, CodeRepoType, GitRepo, ToolConfig
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.rest_api.models.assistant import Assistant, ContextType
from codemie.rest_api.models.index import CodeIndexInfo
from codemie.rest_api.security.user import User
from codemie.service.llm.model_access import ModelAccess
from codemie.service.llm.model_access_context import current_user_id
from codemie.service.llm.model_availability_service import cohort_model_access
from codemie.service.llm.model_check import ModelCheck
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.artifact_publisher import ArtifactPublisherService


class GitIntegrationUnusable(ValueError):
    """The pinned Git integration cannot back Git tools without a Code data source."""


class AzureDevOpsIntegrationUnsupported(GitIntegrationUnusable):
    """The pinned integration is Azure DevOps, which still needs a Code data source."""


GitConfigsResolver = Callable[[str | None], dict[str, Any]]


@lru_cache(maxsize=256)
def git_provider_for_url(integration_url: str) -> CodeRepoType:
    """Provider of a Git integration URL, probing a self-hosted server only on the first resolution.

    Cached per URL so the probe stays off the request hot path. A probe that cannot tell the provider
    raises instead of returning, so that result is not cached and the next request probes again.
    """
    provider = CodeRepoType.from_link(integration_url)
    if provider == CodeRepoType.UNKNOWN:
        provider = CodeRepoType.from_link_probing(integration_url)
    if provider == CodeRepoType.UNKNOWN:
        raise GitIntegrationUnusable(
            f"The Git integration selected on the Git toolkit ({integration_url}) is not a GitHub, GitLab or "
            "Bitbucket integration."
        )
    return provider


class ToolkitSettingService:
    @staticmethod
    def _resolve_image_generation_model(
        assistant: Assistant | None = None, request: object | None = None
    ) -> str | None:
        """Use the first configured image model that is not administratively disabled.

        For a cohort-limited user it must also be allowed, else the first allowed image model is used; None when
        the cohort allows no image model or could not be read."""
        candidates = [
            model
            for model in (
                getattr(request, "image_generation_model", None),
                getattr(assistant, "image_generation_model", None),
                config.IMAGE_GENERATION_MODEL,
            )
            if isinstance(model, str) and model.strip()
        ]
        if not candidates:
            return None

        access = cohort_model_access(current_user_id(), None, context="image_generation")
        if access is not None:
            return ToolkitSettingService._choose_allowed_image_model(access, candidates)

        # Read persisted statuses through the shared cache, matching either catalog name.
        # Legacy direct deployments absent from the catalog retain their existing behavior.
        disabled_names = {
            name.strip()
            for model in llm_service.get_all_llm_model_info()
            if is_unavailable(model.status)
            for name in (model.base_name, model.deployment_name)
        }
        return next((model for model in candidates if model.strip() not in disabled_names), None)

    @staticmethod
    def _choose_allowed_image_model(access: ModelAccess, candidates: list[str]) -> str | None:
        image_models = {
            name
            for model in llm_service.get_all_llm_model_info()
            if model.supports_image_generation and not is_unavailable(model.status)
            for name in (model.base_name, model.deployment_name)
        }
        try:
            return access.choose(
                [model.strip() for model in candidates],
                context="image_generation",
                require=image_models.__contains__,
            )
        except ModelAvailabilityException as e:
            logger.warning(f"No image generation model is allowed for the user: {e.message}")
            return None

    @staticmethod
    def _build_image_generator(
        assistant: Assistant | None = None,
        request: object | None = None,
        request_uuid: str | None = None,
    ):
        from codemie_tools.data_management.file_system.image_generator import (
            ChatModelImageGenerator,
            LiteLLMImageConfig,
            LiteLLMImageGenerator,
        )

        image_generation_model = ToolkitSettingService._resolve_image_generation_model(assistant, request)

        if config.LLM_PROXY_ENABLED and config.LITE_LLM_URL and image_generation_model:
            return LiteLLMImageGenerator(
                LiteLLMImageConfig(
                    api_base=config.LITE_LLM_URL,
                    api_key=config.LITE_LLM_APP_KEY,
                    api_version=config.OPENAI_API_VERSION,
                    model_id=image_generation_model,
                    timeout=float(config.LLM_PROXY_TIMEOUT),
                )
            )

        if config.AZURE_OPENAI_URL and config.AZURE_OPENAI_API_KEY and image_generation_model:
            return LiteLLMImageGenerator(
                LiteLLMImageConfig(
                    api_base=config.AZURE_OPENAI_URL,
                    api_key=config.AZURE_OPENAI_API_KEY,
                    api_version=config.OPENAI_API_VERSION,
                    model_id=image_generation_model,
                )
            )

        if image_generation_model:
            return ChatModelImageGenerator(
                model=get_llm_by_credentials(llm_model=image_generation_model, request_id=request_uuid),
                model_id=image_generation_model,
            )

        return None

    @staticmethod
    def _build_workspace_image_generator(assistant: Assistant | None = None, request: object | None = None):
        from codemie_tools.data_management.file_system.image_generator import (
            LiteLLMImageConfig,
            LiteLLMImageGenerator,
        )

        image_generation_model = ToolkitSettingService._resolve_image_generation_model(assistant, request)

        if config.LLM_PROXY_ENABLED and config.LITE_LLM_URL and image_generation_model:
            return LiteLLMImageGenerator(
                LiteLLMImageConfig(
                    api_base=config.LITE_LLM_URL,
                    api_key=config.LITE_LLM_APP_KEY,
                    api_version=config.OPENAI_API_VERSION,
                    model_id=image_generation_model,
                    timeout=float(config.LLM_PROXY_TIMEOUT),
                )
            )

        if config.AZURE_OPENAI_URL and config.AZURE_OPENAI_API_KEY and image_generation_model:
            return LiteLLMImageGenerator(
                LiteLLMImageConfig(
                    api_base=config.AZURE_OPENAI_URL,
                    api_key=config.AZURE_OPENAI_API_KEY,
                    api_version=config.OPENAI_API_VERSION,
                    model_id=image_generation_model,
                )
            )

        return None

    @classmethod
    def get_git_tools_with_creds(
        cls,
        code_fields: CodeFields,
        project_name: str,
        user_id: str,
        llm_model: Any,
        request_uuid: str,
        assistant_id: str | None = None,
        is_react: bool = True,
        tools_config: List[ToolConfig] | None = None,
        model_check: ModelCheck | None = None,
    ):
        from codemie.service.settings.settings import SettingsService

        indexed_repo: GitRepo = get_indexed_repo(code_fields)
        creds = SettingsService.get_git_creds(
            project_name=project_name,
            user_id=user_id,
            repo_link=indexed_repo.link,
            assistant_id=assistant_id,
            tool_config=cls._find_tool_config_by_name(tools_config, ToolSet.GIT.name),
        )

        azure_devops_organization_url = None
        azure_devops_project = None
        if indexed_repo.get_type() == CodeRepoType.AZURE_DEVOPS_REPOS:
            azure_devops_creds = SettingsService.get_azure_devops_creds(
                project_name=project_name,
                user_id=user_id,
                assistant_id=assistant_id,
                creds=creds,
                indexed_repo=indexed_repo,
                tool_config=cls._find_tool_config_by_name(tools_config, "AzureDevOps"),
            )
            azure_devops_organization_url = f"{azure_devops_creds.base_url}/{azure_devops_creds.organization}"
            azure_devops_project = azure_devops_creds.project

        chat_model = get_llm_by_credentials(llm_model=llm_model, request_id=request_uuid, model_check=model_check)
        configs = {
            "repo_type": indexed_repo.get_type(),
            "base_branch": indexed_repo.branch,
            "repo_link": indexed_repo.link,
            "organization_url": azure_devops_organization_url,
            "project": azure_devops_project,
        }

        # Add authentication fields from credentials (using GIT_FIELDS mapping)
        for field in SettingsService.GIT_FIELDS.values():
            value = getattr(creds, field, None)
            if value is not None:
                configs[field] = value

        toolkit = GitToolkit.get_toolkit(configs=configs, llm_model=chat_model)
        tools = toolkit.get_tools()

        for tool in tools:
            tool.name = CodeToolkit._tool_name(tool, code_fields)
            tool.description = CodeToolkit._tool_description(tool, code_fields, is_react)

        return tools

    @classmethod
    def get_git_tools_for_integration(
        cls,
        user_id: str,
        project_name: str,
        setting_id: str,
        llm_model: Any,
        request_uuid: str,
        assistant_id: str | None = None,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        """Git tools without a Code data source: the pinned integration supplies provider and credentials,
        and every tool call names its repository (see codemie_tools.git.repo_scope).

        An Azure DevOps integration raises AzureDevOpsIntegrationUnsupported so the caller can report it on use.
        Any other broken integration (deleted, undecryptable, unreachable self-hosted server) drops the Git
        tools with a warning rather than failing the whole request.
        """
        try:
            return cls._build_git_tools_for_integration(
                user_id, project_name, setting_id, llm_model, request_uuid, assistant_id, model_check
            )
        except AzureDevOpsIntegrationUnsupported:
            raise  # the caller keeps the tools visible and reports this on use
        except Exception as e:
            logger.warning(f"Git tools for Git integration {setting_id} could not be built; skipping them: {e}")
            return []

    @staticmethod
    def _resolve_git_integration(
        user_id: str, project_name: str, setting_id: str, assistant_id: str | None
    ) -> tuple[dict[str, Any], str, CodeRepoType, GitConfigsResolver]:
        """Integration configs, URL and provider of the pinned Git integration, plus its per-repository
        credential resolver. Raises GitIntegrationUnusable when it cannot back per-call Git tools."""
        from codemie.rest_api.models.settings import CredentialTypes
        from codemie.service.oauth.folded_credentials import OAUTH_PROVIDER_GITLAB
        from codemie.service.settings.base_settings import SearchFields
        from codemie.service.settings.settings import SettingsService

        def git_creds(repo_link: str | None) -> Any:
            return SettingsService.get_git_creds(
                user_id=user_id,
                project_name=project_name,
                repo_link=repo_link,
                setting_id=setting_id,
                assistant_id=assistant_id,
            )

        def configs_of(creds: Any) -> dict[str, Any]:
            return {
                field: value
                for field in SettingsService.GIT_FIELDS.values()
                if (value := getattr(creds, field, None)) is not None
            }

        def git_configs(repo_link: str | None) -> dict[str, Any]:
            return configs_of(git_creds(repo_link))

        discovered = git_creds(None)
        integration = configs_of(discovered)
        integration_url = (integration.get("url") or "").strip()
        if not integration_url:
            # A GitLab OAuth integration carries its server URL as instance_url and resolves its token only
            # per repository (git_configs(link)), so read the URL from the selected setting itself.
            setting = SettingsService.retrieve_setting(
                {
                    SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT,
                    SearchFields.PROJECT_NAME: project_name,
                    SearchFields.USER_ID: user_id,
                },
                assistant_id,
                setting_id,
            )
            if setting and SettingsService._oauth_provider(setting) == OAUTH_PROVIDER_GITLAB:
                integration_url = (setting.credential("instance_url") or "").strip()
                if integration_url:
                    # No token here: each call resolves its own per repository (see GitCredentials.defer_credentials).
                    integration = {"url": integration_url}
        if not integration_url:
            raise GitIntegrationUnusable("The Git integration selected on the Git toolkit has no server URL.")

        saved_provider = getattr(discovered, "provider", None)
        provider = CodeRepoType(saved_provider.value) if saved_provider else git_provider_for_url(integration_url)
        if provider == CodeRepoType.AZURE_DEVOPS_REPOS:
            raise AzureDevOpsIntegrationUnsupported(AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE)
        if provider not in (CodeRepoType.GITHUB, CodeRepoType.GITLAB, CodeRepoType.BITBUCKET):
            raise GitIntegrationUnusable(
                f"The Git integration selected on the Git toolkit ({integration_url}) is not a GitHub, GitLab or "
                "Bitbucket integration."
            )
        return integration, integration_url, provider, git_configs

    @classmethod
    def _build_git_tools_for_integration(  # noqa: PLR0913 - one value per tool-factory input
        cls,
        user_id: str,
        project_name: str,
        setting_id: str,
        llm_model: Any,
        request_uuid: str,
        assistant_id: str | None,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        integration, integration_url, provider, git_configs = cls._resolve_git_integration(
            user_id, project_name, setting_id, assistant_id
        )
        repo_pool = RepoWrapperPool(provider.value, integration_url, git_configs)
        configs = {**integration, "repo_link": integration_url}
        chat_model = get_llm_by_credentials(llm_model=llm_model, request_id=request_uuid, model_check=model_check)
        tools = GitToolkit.get_per_call_toolkit(configs=configs, repo_pool=repo_pool, llm_model=chat_model).get_tools()
        # The GitLab update tools keep only the model's name and check it again when they run.
        for tool in tools:
            set_declared_fields(tool, model_check=model_check)
        return tools

    @classmethod
    def get_file_system_toolkit(  # noqa: PLR0913 - request-scoped dependencies of the toolkit
        cls,
        assistant: Assistant,
        project_name: str,
        user: User,
        llm_model: Any,
        request_uuid: str,
        tools_config: List[ToolConfig] | None = None,
        input_files: List[FileObject] | None = None,
        conversation_id: str | None = None,
        model_check: ModelCheck | None = None,
    ):
        from codemie.service.settings.settings import SettingsService

        configs = {
            "user_id": user.id,
        }
        image_generator = cls._build_image_generator(assistant, request_uuid=request_uuid)
        if assistant.context:
            for context in assistant.context:
                if context.context_type == ContextType.CODE:
                    code_index = ToolkitSettingService._find_code_index(assistant.project, context.name)
                    code_fields = CodeFields(
                        app_name=assistant.project,
                        repo_name=context.name,
                        index_type=code_index.index_type,
                        repo_type=code_index.repo_type,
                    )
                    configs["code_fields"] = code_fields.model_dump()

        file_config = SettingsService.get_file_system_config(
            project_name=project_name, user_id=user.id, assistant_id=assistant.id
        )
        if file_config:
            configs["root_directory"] = file_config.root_directory
            configs["activate_command"] = file_config.activate_command
        chat_model = get_llm_by_credentials(
            llm_model=llm_model, request_id=request_uuid, fallback_to_default=True, model_check=model_check
        )
        file_repository = FileRepositoryFactory.get_current_repository()
        return FileSystemToolkit.get_toolkit(
            configs=configs,
            file_repository=file_repository,
            chat_model=chat_model,
            image_generator=image_generator,
            input_files=input_files,
            artifact_publisher=ArtifactPublisherService(file_repository),
            publish_context=PublishContext.for_turn(user.id, conversation_id, request_uuid),
        ).get_tools()

    @classmethod
    def get_agent_workspace_toolkit(  # noqa: PLR0913 - mirrors the sibling toolkit factories
        cls,
        assistant: Assistant,
        project_name: str,
        user: User,
        llm_model: Any,
        request_uuid: str,
        request=None,
    ):
        if not request or not getattr(request, "conversation_id", None):
            return []

        return AgentWorkspaceToolkit.get_toolkit(
            conversation_id=request.conversation_id,
            user=user,
            assistant=assistant,
            request=request,
            request_uuid=request_uuid,
            llm_model=llm_model,
            image_generator=cls._build_workspace_image_generator(assistant, request),
        ).get_tools()

    @classmethod
    def get_workspace_image_generation_tool(
        cls,
        assistant: Assistant,
        user: User,
        request,
    ):
        if not request or not getattr(request, "conversation_id", None):
            return None

        image_generator = cls._build_workspace_image_generator(assistant, request)
        if not image_generator:
            return None

        return GenerateWorkspaceImageToolV2(
            conversation_id=request.conversation_id,
            user=user,
            image_generator=image_generator,
        )

    @staticmethod
    def _has_assistant_toolkit_tool_by_name(assistant_toolkits: List[ToolKit], tool_name: str):
        for toolkit in assistant_toolkits:
            for tool in toolkit.tools:
                if tool.name == tool_name:
                    return True
        return False

    @classmethod
    def _find_tool_config_by_name(cls, tools_config: List[ToolConfig], name: str) -> ToolConfig | None:
        """
        Find a specific tool configuration by name from a list of tool configurations.

        Args:
            tools_config: List of tool configurations
            name: Name of the tool to find

        Returns:
            The found tool configuration or None if not found
        """

        if tools_config:
            return next((tc for tc in tools_config if tc.name == name), None)
        return None

    @classmethod
    def _find_code_index(cls, project_name: str, repo_name: str):
        index_search_result = CodeIndexInfo.filter_by_project_and_repo(project_name=project_name, repo_name=repo_name)

        if len(index_search_result) < 1:
            logger.error(f"Code index not found for project {project_name} and repo {repo_name}")
            return None

        return index_search_result[0]
