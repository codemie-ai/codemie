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

"""Datasources actors."""

import time
from uuid import uuid4

from codemie.configs import logger
from codemie.datasource.datasource_concurrency_manager import datasource_concurrency_manager
from codemie.core.constants import CodeIndexType
from codemie.core.models import GitRepo, SVNRepo
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.security.user import User
from codemie.datasource.azure_devops_wiki.azure_devops_wiki_datasource_processor import (
    AzureDevOpsWikiDatasourceProcessor,
)
from codemie.datasource.xwiki.xwiki_datasource_processor import XWikiDatasourceProcessor
from codemie.datasource.azure_devops_work_item.azure_devops_work_item_datasource_processor import (
    AzureDevOpsWorkItemDatasourceProcessor,
)
from codemie.datasource.code.code_datasource_processor import CodeDatasourceProcessor
from codemie.datasource.git_faq.git_faq_datasource_processor import GitFaqConfig, GitFaqDatasourceProcessor
from codemie.datasource.svn.svn_datasource_processor import SVNDatasourceProcessor
from codemie.datasource.confluence_datasource_processor import (
    ConfluenceDatasourceProcessor,
    IndexKnowledgeBaseConfluenceConfig,
)
from codemie.datasource.google_doc.google_doc_datasource_processor import GoogleDocDatasourceProcessor
from codemie.datasource.jira.jira_datasource_processor import JiraDatasourceProcessor
from codemie.datasource.sharepoint.sharepoint_datasource_processor import (
    SharePointDatasourceProcessor,
    SharePointProcessorConfig,
)
from codemie.rest_api.models.settings import SharePointCredentials
from codemie.datasource.xray.xray_datasource_processor import XrayDatasourceProcessor
from codemie.service.provider.provider_api_client import ProviderAPIClient
from codemie.service.settings.settings import SettingsService
from codemie.triggers.bindings.utils import resolve_trigger_user
from codemie.triggers.job_lock import reindex_outcome, with_datasource_job_lock
from codemie.triggers.trigger_models import (
    AzureDevOpsWikiReindexTask,
    AzureDevOpsWorkItemReindexTask,
    XWikiReindexTask,
    CodeReindexTask,
    ConfluenceReindexTask,
    GoogleReindexTask,
    GitFaqReindexTask,
    JiraReindexTask,
    SVNReindexTask,
    XrayReindexTask,
    SharePointReindexTask,
    ProviderReindexTask,
)
from codemie.service.provider.datasource.provider_datasource_reindex_service import ProviderDatasourceReindexService

REINDEX_START_MSG = "Starting reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s)."
REINDEX_FAILED_MSG = (
    "Failed to start reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s). Error: %s"
)
REINDEX_SUCCESS_MSG = (
    "Successfully initiated reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s)."
)


@with_datasource_job_lock
def reindex_code(payload: CodeReindexTask):
    """
    Initiates the reindexing process for a code datasource.

    Args:
        payload (CodeReindexTask): The task payload containing all necessary information for reindexing a datasource.

    Raises:
        HTTPException: If the specified repository is not found.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    app_repo = GitRepo.get_by_fields({"id": payload.repo_id, "setting_id": payload.index_info.setting_id})
    if not app_repo:
        error_msg = f"Repository '{payload.resource_name}' not found in applicatioe '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = CodeDatasourceProcessor.create_processor(
        git_repo=app_repo,
        user=payload.user,
        index=payload.index_info,
        request_uuid=str(uuid4()),
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_svn(payload: SVNReindexTask):
    """
    Initiates the reindexing process for an SVN datasource.

    Args:
        payload (SVNReindexTask): The task payload containing all necessary information for reindexing an SVN repo.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    svn_repo = SVNRepo.get_by_fields({"id": payload.svn_repo_id, "setting_id": payload.index_info.setting_id})
    if not svn_repo:
        error_msg = f"SVN repository '{payload.resource_name}' not found in project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = SVNDatasourceProcessor.create_processor(
        svn_repo=svn_repo,
        user=payload.user,
        index=payload.index_info,
        request_uuid=str(uuid4()),
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_jira(payload: JiraReindexTask):
    """
    Initiates the reindexing process for a Jira datasource.

    Args:
        payload (JiraReindexTask): The task payload containing all necessary information for reindexing a datasource.

    Raises:
        HTTPException: If Jira credentials are not found for the project.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    jira_creds = SettingsService.get_jira_creds(
        user_id=payload.user.id, project_name=payload.project_name, setting_id=payload.index_info.setting_id
    )
    if not jira_creds:
        error_msg = f"Jira credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = JiraDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=jira_creds,
        jql=payload.jql,
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index_info=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.incremental_reindex, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_confluence(payload: ConfluenceReindexTask):
    """
    Initiates the reindexing process for a Confluence datasource.

    Args:
        payload: The task payload containing all necessary information for reindexing a datasource.

    Raises:
        HTTPException: If Confluence credentials or index information are not found.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    confluence_index_info = (
        payload.index_info.confluence if payload.index_info and payload.index_info.confluence else None
    )
    if not confluence_index_info:
        error_msg = (
            f"Confluence index not found for resource '{payload.resource_name}' in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    confluence_creds = SettingsService.get_confluence_creds(
        user_id=payload.user.id, project_name=payload.project_name, setting_id=payload.index_info.setting_id
    )
    if not confluence_creds:
        error_msg = f"Confluence credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    index_kb_config = IndexKnowledgeBaseConfluenceConfig.from_confluence_index_info(confluence_index_info)

    processor = ConfluenceDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        confluence=confluence_creds,
        index_knowledge_base_config=index_kb_config,
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_google(payload: GoogleReindexTask):
    """
    Initiates the reindexing process for a Google Docs datasource.

    Args:
        payload (GoogleReindexTask): The task payload containing all necessary information for reindexing a Google Docs.

    Raises:
        HTTPException: If Google Docs index information or link is missing.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    if not payload.index_info.google_doc_link:
        error_msg = (
            f"Google Doc link is missing for resource '{payload.resource_name}' in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    datasource_processor = GoogleDocDatasourceProcessor(
        datasource_name=payload.index_info.repo_name,
        user=payload.user,
        project_name=payload.index_info.project_name,
        google_doc=payload.index_info.google_doc_link,
        description=payload.index_info.description or "",
        request_uuid=str(uuid4()),
        index_info=payload.index_info,
        embedding_model=payload.index_info.embeddings_model,
        setting_id=payload.index_info.setting_id,
    )

    datasource_concurrency_manager.run(datasource_processor.reprocess, datasource_processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_git_faq(payload: GitFaqReindexTask):
    """
    Initiates the reindexing process for a Git FAQ datasource.

    Args:
        payload (GitFaqReindexTask): The task payload; the FAQ source config lives on payload.index_info.

    Raises:
        HTTPException: If the FAQ source configuration is missing.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    if not payload.index_info.link:
        error_msg = (
            f"Repository link is missing for FAQ resource '{payload.resource_name}' "
            f"in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    datasource_processor = GitFaqDatasourceProcessor(
        datasource_name=payload.index_info.repo_name,
        user=payload.user,
        project_name=payload.index_info.project_name,
        git_config=GitFaqConfig(
            repo_link=payload.index_info.link,
            branch=payload.index_info.branch or "main",
            files_filter=payload.index_info.files_filter,
            setting_id=payload.index_info.setting_id,
        ),
        description=payload.index_info.description or "",
        request_uuid=str(uuid4()),
        index_info=payload.index_info,
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(datasource_processor.reprocess, datasource_processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_azure_devops_wiki(payload: AzureDevOpsWikiReindexTask):
    """
    Initiates the reindexing process for an Azure DevOps Wiki datasource.

    Args:
        payload: The task payload containing all necessary information for reindexing.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    azure_devops_index_info = (
        payload.index_info.azure_devops_wiki if payload.index_info and payload.index_info.azure_devops_wiki else None
    )
    if not azure_devops_index_info:
        error_msg = (
            f"Azure DevOps Wiki index not found for resource '{payload.resource_name}' "
            f"in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    azure_devops_creds = SettingsService.get_azure_devops_creds(
        user_id=payload.user.id,
        project_name=payload.project_name,
    )
    if not azure_devops_creds:
        error_msg = f"Azure DevOps credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = AzureDevOpsWikiDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=azure_devops_creds,
        wiki_query=azure_devops_index_info.wiki_query,
        wiki_name=azure_devops_index_info.wiki_name,
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index_info=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_azure_devops_work_item(payload: AzureDevOpsWorkItemReindexTask):
    """
    Initiates the reindexing process for an Azure DevOps Work Items datasource.

    Args:
        payload: The task payload containing all necessary information for reindexing.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    work_item_index_info = payload.azure_devops_work_item_index_info
    if not work_item_index_info:
        error_msg = (
            f"Azure DevOps Work Items index not found for resource '{payload.resource_name}' "
            f"in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    azure_devops_creds = SettingsService.get_azure_devops_creds(
        user_id=payload.user.id,
        project_name=payload.project_name,
    )
    if not azure_devops_creds:
        error_msg = f"Azure DevOps credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = AzureDevOpsWorkItemDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=azure_devops_creds,
        wiql_query=work_item_index_info.wiql_query,
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index_info=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_xray(payload: XrayReindexTask):
    """Initiates the reindexing process for an Xray datasource."""
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    xray_creds = SettingsService.get_xray_creds(
        user_id=payload.user.id,
        project_name=payload.project_name,
        setting_id=payload.index_info.setting_id,
    )
    if not xray_creds:
        error_msg = f"Xray credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = XrayDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=xray_creds,
        jql=payload.index_info.xray.jql if payload.index_info.xray else "",
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index_info=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.incremental_reindex, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


def _skip_sharepoint_reindex(payload: SharePointReindexTask, reason: str):
    logger.info(f"Skipping scheduled SharePoint reindex: datasource_id={payload.index_info.id} reason={reason}")
    return reindex_outcome("skipped", reason)


@with_datasource_job_lock
def reindex_sharepoint(payload: SharePointReindexTask):
    """Initiates the reindexing process for a SharePoint datasource."""
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    # The payload's row was captured when the schedule was created: read the settings saved since.
    index_info = IndexInfo.find_by_id(payload.index_info.id)
    if index_info is None:
        return _skip_sharepoint_reindex(payload, "Datasource no longer exists")

    sp_index_info = index_info.sharepoint
    if not sp_index_info:
        error_msg = (
            f"SharePoint index info not found for resource '{payload.resource_name}' "
            f"in project '{payload.project_name}'."
        )
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    if sp_index_info.auth_type in ("oauth_codemie", "oauth_custom"):
        return _skip_sharepoint_reindex(payload, "Microsoft sign-in datasources cannot be refreshed on a schedule")

    try:
        sharepoint_creds = SettingsService.get_sharepoint_creds(
            user_id=payload.user.id,
            project_name=payload.project_name,
            setting_id=index_info.setting_id,
        )
    except ValueError:
        error_msg = f"SharePoint credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    # Invalidate any older job before queueing, unless a newer one (a recovery save) took over since the read.
    run_token = IndexInfo.rotate_run_token(index_info.id, unchanged_row=index_info)
    if run_token is None:
        return _skip_sharepoint_reindex(payload, "A newer SharePoint run already took over")

    processor = SharePointDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=sharepoint_creds,
        sp_config=SharePointProcessorConfig(
            site_url=sp_index_info.site_url,
            include_pages=sp_index_info.include_pages if sp_index_info.include_pages is not None else True,
            include_documents=sp_index_info.include_documents if sp_index_info.include_documents is not None else True,
            include_lists=sp_index_info.include_lists if sp_index_info.include_lists is not None else True,
            max_file_size_mb=sp_index_info.max_file_size_mb or 50,
            files_filter=sp_index_info.files_filter or "",
            auth_type=sp_index_info.auth_type,
            oauth_client_id=sp_index_info.oauth_client_id,
            oauth_tenant_id=sp_index_info.oauth_tenant_id,
            description=index_info.description or "",
            project_space_visible=index_info.project_space_visible or False,
        ),
        setting_id=index_info.setting_id,
        embedding_model=index_info.embeddings_model,
        index_info=index_info,
        request_uuid=str(uuid4()),
        run_token=run_token,
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


@with_datasource_job_lock
def reindex_xwiki(payload: XWikiReindexTask):
    """
    Initiates the reindexing process for an xWiki datasource.

    Scheduled refresh is a full delete-and-rebuild via reprocess(), matching Azure DevOps Wiki,
    Confluence, SharePoint and Google Doc. True incremental refresh is a separate ticket.
    """
    IndexInfo.stamp_reindex_triggered_at(payload.index_info.id)

    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    xwiki_index_info = payload.index_info.xwiki if payload.index_info and payload.index_info.xwiki else None
    if not xwiki_index_info:
        error_msg = f"xWiki index not found for resource '{payload.resource_name}' in project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    xwiki_creds = SettingsService.get_xwiki_creds(
        user_id=payload.user.id,
        project_name=payload.project_name,
        setting_id=payload.index_info.setting_id,
    )
    if not xwiki_creds:
        error_msg = f"xWiki credentials not found for project '{payload.project_name}'."
        logger.error(
            REINDEX_FAILED_MSG,
            payload.index_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            error_msg,
        )
        return reindex_outcome("failed", error_msg)

    processor = XWikiDatasourceProcessor(
        datasource_name=payload.resource_name,
        user=payload.user,
        project_name=payload.project_name,
        credentials=xwiki_creds,
        space=xwiki_index_info.space,
        wiki=xwiki_index_info.wiki,
        description=payload.index_info.description or "",
        project_space_visible=payload.index_info.project_space_visible or False,
        index_info=payload.index_info,
        request_uuid=str(uuid4()),
        embedding_model=payload.index_info.embeddings_model,
    )

    datasource_concurrency_manager.run(processor.reprocess, processor.index)

    logger.info(
        REINDEX_SUCCESS_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )


def _claim_provider_datasource(payload: ProviderReindexTask) -> tuple[IndexInfo | None, dict | None]:
    """Load, authenticate-check and atomically claim the provider datasource.

    Returns (fresh_info, None) when the claim succeeded, or (None, outcome) with the
    reindex outcome to return when the run must not proceed.
    """
    fresh_info = IndexInfo.find_by_id(payload.index_info.id)
    if fresh_info is None:
        logger.error("IndexInfo not found for provider reindex: %s", payload.index_info.id)
        return None, reindex_outcome("failed", "IndexInfo not found")

    # Checked before the claim so a run that cannot authenticate leaves the datasource untouched.
    if not ProviderAPIClient.can_authenticate(payload.user):
        logger.error("No credential for scheduled provider reindex of %s, skipping dispatch", fresh_info.id)
        return None, reindex_outcome("failed", "No credential available for the scheduled provider call")

    if not IndexInfo.try_claim_provider_reindex(fresh_info.id):
        # Distinguish between "still in-progress" and "deleted between find and claim"
        if IndexInfo.find_by_id(fresh_info.id) is None:
            logger.error("Provider datasource deleted before claim could succeed: %s", fresh_info.id)
            return None, reindex_outcome("failed", "IndexInfo not found at claim time")
        logger.info("Provider reindex already in progress for %s, skipping", fresh_info.id)
        return None, reindex_outcome("skipped", "Reindex already in progress")

    # Re-read from DB after atomic claim to obtain consistent completed/error state (CR-012)
    fresh_info = IndexInfo.find_by_id(fresh_info.id)
    if fresh_info is None:
        logger.error("IndexInfo disappeared after claim: %s", payload.index_info.id)
        return None, reindex_outcome("failed", "IndexInfo not found after claim")
    return fresh_info, None


@with_datasource_job_lock
def reindex_provider(payload: ProviderReindexTask) -> dict:
    """Initiates the reindexing process for a provider datasource.

    Uses an atomic DB claim (try_claim_provider_reindex) to prevent duplicate
    reindex dispatches when multiple scheduler nodes are running simultaneously.
    The service layer handles stamping last_reindex_triggered_at internally.
    """
    logger.info(
        REINDEX_START_MSG,
        payload.index_info.index_type,
        payload.resource_id,
        payload.project_name,
        payload.resource_name,
    )

    fresh_info, early_outcome = _claim_provider_datasource(payload)
    if early_outcome is not None:
        return early_outcome

    try:
        # allow_scheduler_fallback=True: this runs on a cron trigger with no live request,
        # so the shared provider API client may need the scheduler token to
        # authenticate (see ProviderAPIClient). Interactive provider calls keep this off.
        result = ProviderDatasourceReindexService(
            datasource=fresh_info, user=payload.user, allow_scheduler_fallback=True
        ).run()
        logger.info("Provider reindex dispatched for %s, status: %s", fresh_info.id, result.status)

        if result.dispatched:
            return reindex_outcome("completed", None)
        logger.error(
            REINDEX_FAILED_MSG,
            fresh_info.index_type,
            payload.resource_id,
            payload.project_name,
            payload.resource_name,
            result.error,
        )
        return reindex_outcome("failed", result.error)
    except Exception as e:
        logger.error(
            "Provider reindex failed after claim for %s: %s",
            fresh_info.id,
            e,
            exc_info=True,
        )
        fresh_info.error = True
        fresh_info.save()
        return reindex_outcome("failed", str(e))


UNSUPPORTED_RESUME_TYPES = {
    "knowledge_base_file",
    "provider",
    "platform_marketplace_assistant",
    "knowledge_base_git_faq",
}


def _resume_azure_devops(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Azure DevOps Wiki and Work Item datasources."""
    azure_devops_creds = SettingsService.get_azure_devops_creds(
        user_id=user.id,
        project_name=index_info.project_name,
    )
    if not azure_devops_creds:
        logger.error(
            f"resume_stale_datasource: Azure DevOps credentials not found for "
            f"project='{index_info.project_name}', index_id={index_info.id}"
        )
        return

    if index_info.index_type == "knowledge_base_azure_devops_wiki":
        azure_devops_index_info = index_info.azure_devops_wiki
        if not azure_devops_index_info:
            logger.error(f"resume_stale_datasource: Azure DevOps Wiki index info missing for index_id={index_info.id}")
            return
        processor = AzureDevOpsWikiDatasourceProcessor(
            datasource_name=index_info.repo_name,
            user=user,
            project_name=index_info.project_name,
            credentials=azure_devops_creds,
            wiki_query=azure_devops_index_info.wiki_query,
            wiki_name=azure_devops_index_info.wiki_name,
            description=index_info.description or "",
            project_space_visible=index_info.project_space_visible or False,
            index_info=index_info,
            request_uuid=request_uuid,
            embedding_model=index_info.embeddings_model,
        )
    else:
        work_item_index_info = index_info.azure_devops_work_item
        if not work_item_index_info:
            logger.error(
                f"resume_stale_datasource: Azure DevOps Work Item index info missing for index_id={index_info.id}"
            )
            return
        processor = AzureDevOpsWorkItemDatasourceProcessor(
            datasource_name=index_info.repo_name,
            user=user,
            project_name=index_info.project_name,
            credentials=azure_devops_creds,
            wiql_query=work_item_index_info.wiql_query,
            description=index_info.description or "",
            project_space_visible=index_info.project_space_visible or False,
            index_info=index_info,
            request_uuid=request_uuid,
            embedding_model=index_info.embeddings_model,
        )
    processor.resume()


def _resume_xwiki(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for xWiki datasources."""
    xwiki_index_info = index_info.xwiki
    if not xwiki_index_info:
        logger.error(f"resume_stale_datasource: xWiki index info missing for index_id={index_info.id}")
        return

    xwiki_creds = SettingsService.get_xwiki_creds(
        user_id=user.id,
        project_name=index_info.project_name,
        setting_id=index_info.setting_id,
    )
    if not xwiki_creds:
        logger.error(
            f"resume_stale_datasource: xWiki credentials not found for "
            f"project='{index_info.project_name}', index_id={index_info.id}"
        )
        return

    XWikiDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        credentials=xwiki_creds,
        space=xwiki_index_info.space,
        wiki=xwiki_index_info.wiki,
        description=index_info.description or "",
        project_space_visible=index_info.project_space_visible or False,
        index_info=index_info,
        request_uuid=request_uuid,
        embedding_model=index_info.embeddings_model,
        setting_id=index_info.setting_id,
    ).resume()


def _resume_xray(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Xray datasources."""
    xray_creds = SettingsService.get_xray_creds(
        user_id=user.id,
        project_name=index_info.project_name,
        setting_id=index_info.setting_id,
    )
    if not xray_creds:
        logger.error(
            f"resume_stale_datasource: Xray credentials not found for "
            f"project='{index_info.project_name}', index_id={index_info.id}"
        )
        return
    XrayDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        credentials=xray_creds,
        jql=index_info.xray.jql if index_info.xray else "",
        description=index_info.description or "",
        project_space_visible=index_info.project_space_visible or False,
        index_info=index_info,
        request_uuid=request_uuid,
        embedding_model=index_info.embeddings_model,
    ).resume()


def _get_sharepoint_oauth_creds(sp_index_info, index_info: IndexInfo) -> SharePointCredentials | None:
    """Resolve OAuth credentials for a SharePoint index; return None if token is missing/expired."""
    if not sp_index_info.access_token or sp_index_info.expires_at <= int(time.time()):
        logger.warning(
            f"resume_stale_datasource: SharePoint index_id={index_info.id} uses "
            f"auth_type='{sp_index_info.auth_type}' but stored token is missing or expired, skipping"
        )
        return None
    from codemie.datasource.sharepoint.sharepoint_datasource_processor import _decrypt_oauth_token

    return SharePointCredentials(
        auth_type="oauth",
        access_token=_decrypt_oauth_token(sp_index_info.access_token),
        expires_at=sp_index_info.expires_at,
    )


def _resume_sharepoint(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for SharePoint datasources."""
    sp_index_info = index_info.sharepoint
    if not sp_index_info:
        logger.error(f"resume_stale_datasource: SharePoint index info missing for index_id={index_info.id}")
        return

    if sp_index_info.auth_type in ("oauth_codemie", "oauth_custom"):
        sharepoint_creds = _get_sharepoint_oauth_creds(sp_index_info, index_info)
        if sharepoint_creds is None:
            return
    else:
        try:
            sharepoint_creds = SettingsService.get_sharepoint_creds(
                user_id=user.id,
                project_name=index_info.project_name,
                setting_id=index_info.setting_id,
            )
        except ValueError:
            logger.error(
                f"resume_stale_datasource: SharePoint credentials not found for "
                f"project='{index_info.project_name}', index_id={index_info.id}"
            )
            return
    run_token = IndexInfo.rotate_run_token(index_info.id)
    SharePointDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        credentials=sharepoint_creds,
        sp_config=SharePointProcessorConfig(
            site_url=sp_index_info.site_url,
            include_pages=sp_index_info.include_pages if sp_index_info.include_pages is not None else True,
            include_documents=sp_index_info.include_documents if sp_index_info.include_documents is not None else True,
            include_lists=sp_index_info.include_lists if sp_index_info.include_lists is not None else True,
            max_file_size_mb=sp_index_info.max_file_size_mb or 50,
            files_filter=sp_index_info.files_filter or "",
            auth_type=sp_index_info.auth_type,
            oauth_client_id=sp_index_info.oauth_client_id,
            oauth_tenant_id=sp_index_info.oauth_tenant_id,
            description=index_info.description or "",
            project_space_visible=index_info.project_space_visible or False,
        ),
        setting_id=index_info.setting_id,
        embedding_model=index_info.embeddings_model,
        index_info=index_info,
        request_uuid=request_uuid,
        run_token=run_token,
    ).resume()


def _resume_code(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Git code datasources."""
    repo_id = GitRepo.identifier_from_fields(
        app_id=index_info.project_name,
        name=index_info.repo_name,
        index_type=CodeIndexType(index_info.index_type),
    )
    app_repo = GitRepo.get_by_fields({"id": repo_id, "setting_id": index_info.setting_id})
    if not app_repo:
        logger.error(
            f"resume_stale_datasource: GitRepo not found for "
            f"project='{index_info.project_name}', repo='{index_info.repo_name}'"
        )
        return
    CodeDatasourceProcessor.create_processor(
        git_repo=app_repo,
        user=user,
        index=index_info,
        request_uuid=request_uuid,
    ).resume()


def _resume_svn(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for SVN code datasources."""
    svn_repo = SVNRepo.get_by_fields({"app_id": index_info.project_name, "name": index_info.repo_name})
    if not svn_repo:
        logger.error(
            f"resume_stale_datasource: SVNRepo not found for "
            f"project='{index_info.project_name}', repo='{index_info.repo_name}'"
        )
        return
    SVNDatasourceProcessor.create_processor(
        svn_repo=svn_repo,
        user=user,
        index=index_info,
        request_uuid=request_uuid,
    ).resume()


def _resume_jira(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Jira datasources."""
    jira_creds = SettingsService.get_jira_creds(
        user_id=user.id,
        project_name=index_info.project_name,
        setting_id=index_info.setting_id,
    )
    if not jira_creds:
        logger.error(
            f"resume_stale_datasource: Jira credentials not found for "
            f"project='{index_info.project_name}', index_id={index_info.id}"
        )
        return
    JiraDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        credentials=jira_creds,
        jql=index_info.jira.jql if index_info.jira else "",
        description=index_info.description or "",
        project_space_visible=index_info.project_space_visible or False,
        index_info=index_info,
        request_uuid=request_uuid,
        embedding_model=index_info.embeddings_model,
    ).resume()


def _resume_confluence(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Confluence datasources."""
    confluence_index_info = index_info.confluence
    if not confluence_index_info:
        logger.error(f"resume_stale_datasource: Confluence index info missing for index_id={index_info.id}")
        return
    confluence_creds = SettingsService.get_confluence_creds(
        user_id=user.id,
        project_name=index_info.project_name,
        setting_id=index_info.setting_id,
    )
    if not confluence_creds:
        logger.error(
            f"resume_stale_datasource: Confluence credentials not found for "
            f"project='{index_info.project_name}', index_id={index_info.id}"
        )
        return
    ConfluenceDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        confluence=confluence_creds,
        index_knowledge_base_config=IndexKnowledgeBaseConfluenceConfig.from_confluence_index_info(
            confluence_index_info
        ),
        description=index_info.description or "",
        project_space_visible=index_info.project_space_visible or False,
        index=index_info,
        request_uuid=request_uuid,
        embedding_model=index_info.embeddings_model,
    ).resume()


def _resume_google_doc(index_info: IndexInfo, user: User, request_uuid: str) -> None:
    """Handle resume for Google Doc datasources."""
    if not index_info.google_doc_link:
        logger.error(f"resume_stale_datasource: Google Doc link missing for index_id={index_info.id}")
        return
    GoogleDocDatasourceProcessor(
        datasource_name=index_info.repo_name,
        user=user,
        project_name=index_info.project_name,
        google_doc=index_info.google_doc_link,
        description=index_info.description or "",
        request_uuid=request_uuid,
        index_info=index_info,
        embedding_model=index_info.embeddings_model,
        setting_id=index_info.setting_id,
    ).resume()


_RESUME_DISPATCH: dict = {
    "code": _resume_code,
    "summary": _resume_code,
    "chunk-summary": _resume_code,
    "svn": _resume_svn,
    "knowledge_base_jira": _resume_jira,
    "knowledge_base_confluence": _resume_confluence,
    "llm_routing_google": _resume_google_doc,
    "knowledge_base_azure_devops_wiki": _resume_azure_devops,
    "knowledge_base_azure_devops_work_item": _resume_azure_devops,
    "knowledge_base_xwiki": _resume_xwiki,
    "knowledge_base_xray": _resume_xray,
    "knowledge_base_sharepoint": _resume_sharepoint,
}


@with_datasource_job_lock
def resume_stale_datasource(index_info: IndexInfo) -> None:
    """Resume a stuck in-progress datasource index job detected by the watchdog."""

    # Guard: Don't resume if datasource was deleted
    try:
        fresh_check = IndexInfo.find_by_id(index_info.id)
        if not fresh_check:
            logger.info(f"Datasource {index_info.id} no longer exists (deleted), skipping resume")
            return
    except Exception as e:
        logger.warning(f"Could not verify datasource {index_info.id} existence, skipping resume: {e}")
        return

    IndexInfo.stamp_reindex_triggered_at(index_info.id)

    index_type = index_info.index_type

    if index_type in UNSUPPORTED_RESUME_TYPES:
        logger.warning(
            f"Skipping stale resume for unsupported index type '{index_type}' "
            f"(index_id={index_info.id}, repo='{index_info.repo_name}')"
        )
        # Terminal state: without this the watchdog re-claims and re-skips the row
        # forever (update_date was already bumped by try_claim_for_resume).
        index_info.set_error(
            f"Indexing was interrupted and resume is not supported for '{index_type}'. "
            "Trigger a full reindex to recover."
        )
        return

    if not index_info.created_by or not index_info.created_by.id:
        logger.error(f"resume_stale_datasource: created_by missing for index_id={index_info.id}, skipping")
        return

    from codemie.triggers.bindings.utils import is_trigger_owner_active

    if not is_trigger_owner_active(index_info.created_by.id):
        logger.warning(
            f"Skipping stale resume: owner user_id={index_info.created_by.id} is not active "
            f"(index_id={index_info.id})"
        )
        # Terminal state, as for unsupported types, so the watchdog does not re-claim the row every tick.
        # Bind the row's current token first: an unbound guarded write to a tokened row is dropped as stale.
        index_info.bind_job_token(fresh_check.run_token)
        index_info.set_error("Indexing was interrupted and was not resumed because its owner is not active.")
        return

    handler = _RESUME_DISPATCH.get(index_type)
    if handler:
        handler(index_info, resolve_trigger_user(index_info.created_by.id), str(uuid4()))
    else:
        logger.warning(
            f"resume_stale_datasource: unrecognised index type '{index_type}', skipping (index_id={index_info.id})"
        )
