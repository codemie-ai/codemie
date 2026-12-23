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

import contextlib
import json
import logging
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from concurrent.futures import as_completed, ThreadPoolExecutor
from typing import List, Optional
from collections import defaultdict

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document
from langchain_core.vectorstores import VectorStore
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from codemie.clients.elasticsearch import ElasticSearchClient
from codemie.configs import logger
from codemie.configs.logger import set_logging_info
from codemie.configs.pyroscope_config import pyroscope_profile
from codemie.core.dependecies import get_elasticsearch
from codemie.core.otel_tracing import get_otel_context_for_thread, propagated_span, record_exception_on_span
from codemie.datasource.callback.base_datasource_callback import DatasourceProcessorCallback
from codemie.datasource.callback.datasource_monitoring_callback import DatasourceMonitoringCallback
from codemie.datasource.datasources_config import STORAGE_CONFIG, CODE_CONFIG
from codemie.datasource.exceptions import NoChunksImportedException
from codemie.datasource.loader.base_datasource_loader import BaseDatasourceLoader
from codemie.rest_api.models.guardrail import GuardrailAssignmentItem, GuardrailEntity, GuardrailSource
from codemie.rest_api.models.index import (
    GuardrailBlockedException,
    IndexDeletedException,
    IndexInfo,
    ProgressUpdate,
    StaleRunException,
)
from codemie.rest_api.security.user import User
from codemie.rest_api.utils.default_applications import ensure_application_exists
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.guardrail.guardrail_service import GuardrailService
from codemie.service.request_summary_manager import LLMRun, request_summary_manager
from codemie.service.spend.origin_context import spend_origin
from codemie.service.spend.traffic_class import TrafficOrigin


class DatasourceBatchProcessingResult(BaseModel):
    processed_documents_count: Optional[int] = 0
    processed_document: Optional[str] = None
    processed_chunks_count: Optional[int] = 0

    @classmethod
    def new(cls, processed_documents_count: int, processed_chunks_count: int, processed_document: str):
        return cls(
            processed_documents_count=processed_documents_count,
            processed_chunks_count=processed_chunks_count,
            processed_document=processed_document,
        )


class BaseDatasourceProcessor(ABC):
    SOURCE: str = "source"
    DEFAULT_PROCESSING_BATCH_SIZE: int = 50

    user: Optional[User] = None
    index: IndexInfo | None = None
    is_full_reindex: Optional[bool] = False
    is_resume_indexing: Optional[bool] = False
    is_incremental_reindex: Optional[bool] = False
    request_uuid: Optional[str] = None

    callbacks: Optional[list[DatasourceProcessorCallback]] = None

    def __init__(  # noqa: PLR0913  # existing constructor; the run token adds index and run_token
        self,
        datasource_name: str,
        user: User,
        index: IndexInfo | None = None,
        callbacks: Optional[list[DatasourceProcessorCallback]] = None,
        request_uuid: Optional[str] = None,
        guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None,
        cron_expression: Optional[str] = None,
        run_token: str | None = None,
    ):
        self.loader = None
        self.datasource_name = datasource_name
        self.index = index
        # Token of the run this job belongs to. Bound onto the index once; the index's guarded
        # writers then drop this job's writes after a newer job rotates the persisted token.
        self._run_token = run_token
        self._bound_index: IndexInfo | None = None
        self._bind_run_token()
        self._pre_scheduled = False
        self.user = user
        self.callbacks = callbacks if callbacks else []
        self.client = ElasticSearchClient.get_client()
        self.request_uuid = request_uuid
        self.guardrail_assignments = guardrail_assignments
        self.cron_expression = cron_expression
        self._reset_chunk_numbering()
        if user:
            set_logging_info(uuid=request_uuid, user_id=user.id, username=user.username)
        # Capture the active OTel context from the HTTP handler thread so that process(),
        # which runs in a background thread with no inherited contextvars, can attach it
        # and make the datasource.process span a child of the HTTP request span.
        self._otel_context = get_otel_context_for_thread()

    @property
    @abstractmethod
    def _index_name(self) -> str:
        pass

    def _bind_run_token(self) -> None:
        """Bind the run token to the current index, once per index object. No-op without a token."""
        if self._run_token is None or self.index is None or self.index is self._bound_index:
            return
        self.index.bind_job_token(self._run_token)
        self._bound_index = self.index

    def _stale(self) -> bool:
        """True when a newer job has rotated this index's run token, so this job must stop quietly.

        False when unbound (no token) or when the row is gone: deletion keeps its existing handling.
        """
        if self.index is None:
            return False
        try:
            self.index.ensure_current_run()
        except StaleRunException:
            logger.info(
                f"IndexDatasource. StaleRun. Datasource={self.datasource_name}. "
                f"A newer job owns index {self.index.id}, stopping without writes"
            )
            return True
        except IndexDeletedException:
            return False
        return False

    @property
    def _processing_batch_size(self) -> int:
        # Default processing batch size if not overridden by subclasses
        return self.DEFAULT_PROCESSING_BATCH_SIZE

    def schedule(self, background_tasks, func=None) -> None:
        """Schedule processing with per-instance concurrency control.

        Args:
            background_tasks: FastAPI BackgroundTasks instance.
            func: The method to run (defaults to self.process). Use this to schedule
                  reprocess/resume/incremental_reindex through the same concurrency gate.
        """
        from codemie.datasource.datasource_concurrency_manager import datasource_concurrency_manager

        if self.index is None:
            self._init_index()
            self._pre_scheduled = True
        self._bind_run_token()

        if func is not None:
            # Manual reindex entry point. Set in memory too: later full update() calls
            # on this IndexInfo would otherwise overwrite the stamp with the old value.
            self.index.last_reindex_triggered_at = IndexInfo.stamp_reindex_triggered_at(self.index.id)

        target = func if func is not None else self.process
        background_tasks.add_task(datasource_concurrency_manager.run, target, self.index)

    @pyroscope_profile(
        lambda self, *a, **kw: {
            "operation": "datasource.process",
            "datasource_name": self.index.full_name if self.index else "not_provided",
            "datasource_id": self.index.id if self.index else "not_provided",
            "request_uuid": self.request_uuid,
        }
    )
    def process(self):  # noqa: PLR0915  # existing pipeline method; run-token checks add the extra statements
        """
        Processes the data source by initializing the necessary components, starting the fetching process,
        and handling callbacks for completion and error scenarios.

        This method performs the following steps:
        1. Calls the `_on_process_start` method to perform any required initialization.
        2. Appends a `DatasourceMonitoringCallback` to the `callbacks` list.
        3. Persists the cron schedule, if one was provided, before any work that can fail.
        4. Starts fetching data for the given index.
        5. Initializes the loader by calling the `_init_loader` method.
        6. Processes the data by calling the `_process` method.
        7. Completes the progress by calling the `complete_progress` method on the index.
        8. Calls the `on_complete` method on each callback with the result of the `_process` method.
        9. Calls the `_on_process_end` method to perform any required cleanup.

        If an `IndexDeletedException` occurs, it logs the error, calls the `on_error` method on each callback,
        and stops the process.
        If any other exception occurs, it logs the error, sets the error state on the index,
        calls the `on_error` method on each callback, and re-raises the exception.

        Exceptions:
            IndexDeletedException: Stops the process when the index is deleted.
            Exception: Logs the error and sets the error state on the index, then re-raises the exception.

        Notes:
            - This method should not be overridden.
            - This method is intended to be called via an API.

        Raises:
            Exception: If any error occurs during processing, it is logged, and the error state is set
            on the index before re-raising the exception.
        """
        # The whole run is indexing traffic. The chunk fan-out pool does not copy context variables,
        # but the embedding store is built on this thread before the fan-out and handed to the workers,
        # so the header still reads the origin where the model is constructed.
        # The job runs on a pool thread outside any request: its models resolve for the datasource's user.
        with (
            model_access_scope(getattr(self.user, "id", None)),
            spend_origin(TrafficOrigin.DATASOURCE_INDEXING),
            propagated_span(
                self._otel_context,
                "datasource.process",
                {"codemie.datasource_name": self.datasource_name},
            ),
        ):
            try:
                self._load_stats_persisted = False
                if not self._pre_scheduled:
                    self._init_index()
                    self._bind_run_token()
                self._setup_processing_context()

                # The schedule is user configuration, not a result of indexing. Persist it
                # here, before anything can fail, so a failed run cannot silently discard it
                # while the API has already returned success to the user.
                self._create_or_update_scheduler()

                self.index.start_fetching(is_incremental=self.is_incremental_reindex)
                self.loader = self._init_loader()
                self._on_process_start()
                start_time = time.time()
                datasource_remote_stats = self.loader.fetch_remote_stats()
                expected_docs_count = datasource_remote_stats.get(BaseDatasourceLoader.DOCUMENTS_COUNT_KEY)
                self.index.start_progress(
                    complete_state=expected_docs_count,
                    processing_info=datasource_remote_stats,
                    is_incremental=self.is_incremental_reindex,
                )
                logger.info(
                    f"IndexDatasource. Started. "
                    f"Datasource={self.datasource_name}. "
                    f"ExpectedDocumentsCount={expected_docs_count}. "
                    f"InitialCompleteState={self.index.complete_state}. "
                    f"InitialCurrentState={self.index.current_state}. "
                    f"DatasourceStats={datasource_remote_stats}"
                )
                result = self._process()
                execution_time = time.time() - start_time
                load_stats = self._persist_load_stats()
                self._load_stats_persisted = True
                self._on_process_end()
                logger.info(
                    f"IndexDatasource. Finished. "
                    f"Datasource={self.datasource_name}. "
                    f"ProcessingStats={result}. "
                    f"LoadStats={load_stats}. "
                    f"ExecutionTimeSeconds={execution_time}"
                )
                self._validate_indexing_result()
                self.index.complete_progress(self.index.current_state)

                self._notify_callbacks_on_complete(result)
            except StaleRunException:
                logger.info(
                    f"IndexDatasource. StaleRun. Datasource={self.datasource_name}. "
                    f"A newer job owns this index, stopping without writes"
                )
                return
            except IndexDeletedException as ex:
                record_exception_on_span(ex)
                logger.info(f"Stopping, index was deleted for datasource {self.index.repo_name}")
                self.client.indices.delete(
                    index=self._index_name, ignore=[400, 404]
                )  # Ensure embeddings index is deleted
                with contextlib.suppress(IndexDeletedException):
                    self._on_process_end()  # Clear any sensitive state (e.g. OAuth tokens)
                self._notify_callbacks_on_error(ex)
                return
            except GuardrailBlockedException as ex:
                record_exception_on_span(ex)
                if self._stale():
                    return
                logger.error(
                    f"Stopping, index was blocked by guardrail for datasource {self.index.repo_name}", exc_info=True
                )
                self.client.indices.delete(index=self._index_name, ignore=[400, 404])
                self.index.last_reindex_triggered_at = datetime.now()
                self.index.set_error(str(ex))
                self._on_process_end()
                self._notify_callbacks_on_error(ex)
                return
            except Exception as ex:
                record_exception_on_span(ex)
                if self.index is None:
                    logger.error(
                        f"_init_index() failed before creating DB record for datasource '{self.datasource_name}'.",
                        exc_info=True,
                    )
                    raise
                if self._stale():
                    return
                logger.error(f"Error occurred while indexing repo {self.index.repo_name}", exc_info=True)
                if not self._load_stats_persisted:
                    self._persist_load_stats()
                self.index.last_reindex_triggered_at = datetime.now()
                self.index.set_error(str(ex))
                self._on_process_end()
                self._notify_callbacks_on_error(ex)
                raise

    def _setup_processing_context(self) -> None:
        # Import is here because of circular import error
        from codemie.service.llm_service.utils import set_llm_context

        if self.index.project_name:
            ensure_application_exists(self.index.project_name)

        self.callbacks.append(
            DatasourceMonitoringCallback(
                self.index,
                self.user,
                (self.is_full_reindex or self.is_incremental_reindex),
                self.is_resume_indexing,
                self.request_uuid,
            )
        )
        if self.user:
            set_llm_context(self.index, None, self.user)
            set_logging_info(
                uuid=self.request_uuid,
                user_id=self.user.id,
                # The personal LiteLLM customer is the username on every path (EPMCDME-16625 D9).
                username=getattr(self.user, 'username', None) or getattr(self.user, 'email', None) or self.user.id,
            )

    def _notify_callbacks_on_complete(self, result) -> None:
        for callback in self.callbacks:
            callback.on_complete(result)

    def _notify_callbacks_on_error(self, ex: Exception) -> None:
        for callback in self.callbacks:
            try:
                callback.on_error(ex)
            except IndexDeletedException:
                logger.debug(f"Datasource {self.index.id} deleted, skipping error callback")

    def _update_complete_state_estimate(
        self, index: IndexInfo, initial_complete_state: int, total_raw_docs: int, total_source_docs: int
    ) -> None:
        if total_raw_docs == 0 or initial_complete_state == 0:
            return
        ratio = total_source_docs / total_raw_docs
        new_complete_state = max(index.complete_state, round(initial_complete_state * ratio))
        index.complete_state = new_complete_state

    def _persist_load_stats(self) -> dict | None:
        if self.loader is None:
            return None
        load_stats = self.loader.get_load_stats()
        if load_stats is None:
            return None
        skipped = load_stats.get(BaseDatasourceLoader.SKIPPED_DOCUMENTS_KEY, 0)
        failed = load_stats.get(BaseDatasourceLoader.FAILED_DOCUMENTS_KEY, 0)
        load_stats[BaseDatasourceLoader.TOTAL_DOCUMENTS_KEY] = self.index.current_state + skipped + failed
        load_stats[BaseDatasourceLoader.DOCUMENTS_COUNT_KEY] = self.index.current_state
        existing = self.index.processing_info or {}
        if self.is_incremental_reindex:
            additive_keys = {
                BaseDatasourceLoader.SKIPPED_DOCUMENTS_KEY,
                BaseDatasourceLoader.FAILED_DOCUMENTS_KEY,
                BaseDatasourceLoader.SECTIONS_FAILED_KEY,
            }
            merged = {**existing, **load_stats}
            for k in additive_keys:
                merged[k] = existing.get(k, 0) + load_stats.get(k, 0)
            self.index.processing_info = merged
        else:
            self.index.processing_info = {**existing, **load_stats}
        self.index.update_progress(ProgressUpdate(processing_info=self.index.processing_info))
        return load_stats

    def _create_or_update_scheduler(self, cron_expression: Optional[str] = None, timezone: Optional[str] = None):
        """
        Create, update, or delete scheduler setting for automatic datasource reindexing.

        This method is called before indexing starts (and from a `finally` block in the
        callers that drive processing themselves), so that the schedule survives a failed
        indexing run. If cron_expression is empty, deletes existing schedule.

        Args:
            cron_expression: Optional cron expression. If not provided, uses self.cron_expression.
                           Empty string deletes the schedule.
                           If both are None (not explicitly set), scheduler is not modified.

        Notes:
            - Can be overridden by child classes for custom scheduler behavior
            - Errors are logged but don't fail the datasource creation/update
            - If cron expression is not explicitly provided, existing scheduler is preserved
        """
        # Determine which cron expression to use
        cron_expr = cron_expression if cron_expression is not None else self.cron_expression

        if not self.index or not self.index.id:
            return

        from codemie.service.settings.scheduler_settings_service import (
            SchedulerSettingsService,
            datasource_schedule_type,
        )

        try:
            # If no cron expression was explicitly set, keep the existing schedule (preserves it when
            # reindexing is triggered by cron) but make sure its ownership still matches the datasource
            if cron_expr is None:
                SchedulerSettingsService.sync_datasource_schedule(self.index)
                return

            result = SchedulerSettingsService.handle_schedule(
                user_id=self.user.id,
                project_name=self.index.project_name,
                resource_id=self.index.id,
                resource_name=self.index.repo_name,
                cron_expression=cron_expr,
                timezone=timezone,
                setting_type=datasource_schedule_type(self.index.project_space_visible),
            )
            if result:
                logger.info(f"Scheduler created/updated for datasource {self.index.id}")
            else:
                logger.info(f"Scheduler deleted for datasource {self.index.id}")
        except Exception as e:
            logger.error(f"Failed to update scheduler for datasource {self.index.id}: {e}", exc_info=True)

    def reprocess(self):
        """
        Reprocesses the data source by first performing cleanup operations and then calling the `process` method.

        This method performs the following steps:
        1. Calls the `_cleanup_data` method to perform any necessary data cleanup.
        2. Calls the `process` method to reprocess the data source.

        Notes:
            - This method relies on the `process` method to handle the actual processing logic.
            - Ensure that the `_cleanup_data` method is properly defined to avoid any unexpected behavior.
            - Subclasses should not override this method.

        Exceptions:
            - Any exceptions raised by the `_cleanup_data` or `process` methods will propagate up the call stack.
        """
        self.is_full_reindex = True
        if self._stale():
            return
        self._cleanup_data()
        self.process()

    def resume(self):
        """
        Resumes processing of a partially processed data source.

        This method continues indexing from where it left off by:
        1. Checking if index entries for document chunks already exist.
        2. Skipping previously processed chunks.
        3. Processing only the remaining unindexed chunks.

        Steps:
        1. Sets the indexing mode to "resume".
        2. Calls the `process` method to handle the actual data processing.

        Notes:
        - This method should not be overridden by subclasses.
        - It relies on the `process` method for the core processing logic.

        Raises:
            Any exceptions that may occur during the `process` method execution.
        """
        self.is_resume_indexing = True
        if self._stale():
            return
        self.process()

    def incremental_reindex(self):
        """
        Performs incremental reindexing.

        This method distinguish incremental reindex as a separate flow.
        It sets is_incremental_reindex flag to True.
        This flag is used to call _cleanup_data_for_incremental_reindex,
        where additional logic can be placed, if needed

        Steps:
        1. Sets the indexing mode to "incremental".
        2. Calls the `process` method to handle the actual data processing.

        Notes:
        - This method should not be overridden by subclasses.
        - It relies on the `process` method for the core processing logic.

        Raises:
            Any exceptions that may occur during the `process` method execution.
        """
        self.is_incremental_reindex = True
        if self._stale():
            return
        self.process()

    def _cleanup_data(self):
        """
        Method deletes existing data in index.
        Override this method if you need additional clean-up for datasource.
        """
        try:
            self.client.indices.delete(index=self._index_name)
            logger.info(f"Successfully deleted index with data: {self._index_name}")
        except Exception as e:
            logger.error(f"Failed deleting index with data: {e}")

    def _cleanup_data_for_incremental_reindex(self, docs_to_be_indexed: list[Document]):
        """
        Override this method if removing of the outdated documents from the index is needed.
        Their updated versions, along with the new documents, come as `docs_to_be_indexed` parameter,
        assuming of course that the loader takes into account the the timestamp of the documents.
        """
        pass  # This method can be overridden by subclasses

    @abstractmethod
    def _init_loader(self) -> BaseDatasourceLoader:
        """
        Initializes and returns a loader that will be used in the datasource.

        This method is abstract and should be implemented by subclasses to return an appropriate loader instance
        based on the specific requirements of the datasource.

        The loader initialization typically involves:
        - Obtaining necessary credentials and configuration settings.
        - Creating and returning a loader instance specific to the datasource type.

        Examples of loader initialization in subclasses:
        1. For a Git-based datasource:
            - Credentials are retrieved using a settings service.
            - A `GitBatchLoader` instance is created using the repository and credentials.

        2. For a Confluence-based datasource:
            - A `ConfluenceLoader` instance is created using the URL, token, CQL, and cloud status.

        Returns:
            An instance of a BaseDatasourceLoader appropriate for the datasource.

        Notes:
            - Subclasses must implement this method to provide the specific loader initialization logic.
            - Ensure that all necessary credentials and configuration settings are correctly obtained and used.

        Raises:
            NotImplementedError: If the method is not implemented in a subclass.
        """
        pass

    @abstractmethod
    def _init_index(self):
        """
        Initializes an index to track processing information.

        This is an abstract method that must be implemented by subclasses to initialize an index.
        The index is used to track the progress and status of document processing and is a subclass of
        the `IndexInfo` class.

        Notes:
            - Subclasses must implement this method to provide the specific logic for initializing the index.
            - The initialized index should be an instance of a class that extends `IndexInfo`.

        Exceptions:
            - NotImplementedError: If the method is not implemented in a subclass.
        """
        pass

    def _on_process_start(self):
        """
        Stub method to handle the start of a process.

        This method is intended to be overridden by subclasses to
        provide custom behavior during the start of the process.
        The default implementation does nothing.

        Returns:
            None
        """
        pass  # This method can be overridden by subclasses

    def _on_process_end(self):
        """
        Stub method to handle the end of a process.

        This method is intended to be overridden by subclasses to provide custom behavior during the end of the process.
        The default implementation does nothing.

        Returns:
            None
        """
        pass  # This method can be overridden by subclasses

    def _validate_indexing_result(self):
        """
        Validates that the indexing process produced a usable result.

        This method is called after processing completes but before marking the datasource as completed.
        The default implementation checks that at least one chunk was imported.

        Subclasses can override this method to implement custom validation logic for specific datasource types.

        Raises:
            NoChunksImportedException: If no chunks were imported during indexing.

        Notes:
            - This method can be overridden by subclasses to provide custom validation logic.
            - The default implementation ensures that `current__chunks_state > 0`.
        """
        if self.index.current__chunks_state == 0:
            logger.error(
                f"IndexDatasource. NoChunksImported. "
                f"Datasource={self.datasource_name}. "
                f"ProcessedDocuments={self.index.current_state}. "
                f"ImportedChunks={self.index.current__chunks_state}"
            )
            raise NoChunksImportedException(
                datasource_name=self.datasource_name, processed_documents=self.index.current_state
            )

    def _assign_and_sync_guardrails(self):
        if not self.guardrail_assignments or not self.index or not self.index.id or not self.user:
            return

        GuardrailService.sync_guardrail_assignments_for_entity(
            user=self.user,
            entity_type=GuardrailEntity.KNOWLEDGEBASE,
            entity_id=self.index.id,
            entity_project_name=self.index.project_name,
            guardrail_assignments=self.guardrail_assignments,
        )

    def _reset_chunk_numbering(self) -> None:
        """Begin a fresh per-source chunk sequence for a new indexing run."""
        self._chunk_counters: dict[Optional[str], int] = defaultdict(int)

    def _next_chunk_num(self, identity_key: Optional[str]) -> int:
        """Return the next 1-based chunk number for ``identity_key``.

        The counter spans the whole indexing run rather than a single batch. A file larger
        than the loader batch size is split across several ``_split_documents`` calls, and
        per-batch numbering would restart mid-file, giving two of its chunks the same
        identity and collapsing them at retrieval.
        """
        self._chunk_counters[identity_key] += 1
        return self._chunk_counters[identity_key]

    def _split_documents(self, docs: list[Document]) -> dict[str, list[Document]]:
        """
        Splits a list of documents into smaller chunks and organizes them into a dictionary.

        This method performs the following steps:
        1. Iterates over each document in the provided list.
        2. Uses a text splitter to split the document's content into smaller chunks.
        3. Assigns metadata to each chunk, including a chunk number unique within its source file.
        4. Processes each chunk and adds it to a list associated with the document's key.
        5. Skips a document if it doesn't have any chunks.
        6. Returns a dictionary where the keys are document identifiers and the values are lists of document chunks.

        Parameters:
            docs (list[Document]): The list of documents to be split into chunks.

        Returns:
            dict[str, list[Document]]: A dictionary with document identifiers
            as keys and lists of document chunks as values.

        Notes:
            - Ensure that the `_get_splitter` and `_process_chunk` methods are properly defined.
            - The document key is derived from the "file_path" or "source" metadata of the document.
            - Metadata is copied and adjusted for each chunk to include a unique chunk number if necessary.
            - Subclasses may override this behavior to pre-process list of documents.

        Exceptions:
            - Any exceptions raised during document splitting or chunk processing will propagate up the call stack.
        """
        documents_dict: dict[str, list[Document]] = defaultdict(list)
        for document in docs:
            split_chunks = self._get_splitter(document).split_text(document.page_content)
            document_key = document.metadata.get("file_path", document.metadata.get(self.SOURCE))
            # Numbering is keyed on the source, not on document_key: retrieval identifies a
            # chunk by source plus chunk_num, and a compound file (an email body and its
            # attachments, a zip's members) yields documents that share one source while
            # carrying different file_path values. Counting per document_key would restart
            # those at 1 and make their identities collide.
            identity_key = document.metadata.get(self.SOURCE, document_key)
            chunk_list = []
            for chunk in split_chunks:
                chunk_number = self._next_chunk_num(identity_key)
                chunk_metadata = document.metadata.copy()
                chunk_metadata["chunk_num"] = chunk_number
                processed_chunk = self._process_chunk(chunk, chunk_metadata, document)
                # Subclasses rebuild metadata from their own whitelist, so the chunk number is
                # re-applied here: chunk identity is the base class's contract, not theirs.
                processed_chunk.metadata["chunk_num"] = chunk_number
                chunk_list.append(processed_chunk)
            # Fix: append to existing list if key exists
            documents_dict[document_key].extend(chunk_list)
        for callback in self.callbacks:
            callback.on_split_documents(docs)
        return documents_dict

    def _process(self) -> int:
        total_documents_count = self._load_and_process_documents(
            loader=self.loader, batch_size=self._processing_batch_size, index=self.index
        )
        return total_documents_count

    def _process_chunk(self, chunk: str, chunk_metadata, _document: Document) -> Document:
        return Document(page_content=chunk, metadata=chunk_metadata)

    def _load_and_process_documents(
        self,
        loader: BaseLoader,
        index: IndexInfo,
        batch_size: int,
    ) -> int:
        """
        Loads and processes documents in batches using the provided loader and index information.

        This method performs the following steps:
        1. Retrieves the embeddings model name using the index's embeddings model.
        2. Obtains the store by index name and embeddings model.
        3. Ensures the index is created if it does not already exist.
        4. Iteratively loads documents from the loader in a lazy fashion.
        5. Processes documents in batches of the specified size.
        6. Returns the total number of documents processed.

        Parameters:
            loader (BaseLoader): The loader used to load documents.
            index (IndexInfo): The index information used for processing documents.
            batch_size (int): The number of documents to process in each batch.

        Returns:
            int: The total number of documents processed.

        Notes:
            - This method should not be overridden or called directly by subclasses.
            - Ensure that the loader implements a `lazy_load` method to load documents iteratively.
            - The `_process_batch` method is used to process each batch of documents.

        Exceptions:
            - Any exceptions raised during document loading or processing will propagate up the call stack.
        """
        embeddings_model = llm_service.get_embedding_deployment_name(self.index.embeddings_model)
        store = self._get_store_by_index(self._index_name, embeddings_model)
        store._store._create_index_if_not_exists()
        self._reset_chunk_numbering()
        docs_batch = []
        loaded_docs = 0
        initial_complete_state = index.complete_state
        total_raw_docs = 0
        total_source_docs = 0
        try:
            for doc in loader.lazy_load():
                docs_batch.append(doc)
                if len(docs_batch) >= batch_size:
                    batch_source_count = self._process_batch(docs=docs_batch, index=index, store=store)
                    loaded_docs += batch_source_count
                    total_raw_docs += len(docs_batch)
                    total_source_docs += batch_source_count
                    self._update_complete_state_estimate(
                        index, initial_complete_state, total_raw_docs, total_source_docs
                    )

                    # Check if datasource was deleted during batch processing
                    try:
                        index.update_progress(ProgressUpdate(complete_state=index.complete_state))
                    except IndexDeletedException:
                        logger.info(f"Datasource {index.id} was deleted during batch processing, stopping")
                        raise

                    docs_batch.clear()

            if docs_batch:
                batch_source_count = self._process_batch(docs=docs_batch, index=index, store=store)
                loaded_docs += batch_source_count
                total_raw_docs += len(docs_batch)
                total_source_docs += batch_source_count
                self._update_complete_state_estimate(index, initial_complete_state, total_raw_docs, total_source_docs)

                # Check if datasource was deleted during final batch
                try:
                    index.update_progress(ProgressUpdate(complete_state=index.complete_state))
                except IndexDeletedException:
                    logger.info(f"Datasource {index.id} was deleted during final batch, stopping")
                    raise
        finally:
            if self.request_uuid and hasattr(store.embeddings, 'consume_last_usage'):
                _usage = store.embeddings.consume_last_usage()
                if _usage is not None:
                    request_summary_manager.update_llm_run(
                        request_id=self.request_uuid,
                        llm_run=LLMRun(
                            run_id=str(uuid.uuid4()),
                            input_tokens=_usage.input_tokens,
                            output_tokens=0,
                            money_spent=_usage.cost,
                            llm_model=self.index.embeddings_model,
                        ),
                    )

        return loaded_docs

    def _process_batch(self, docs: list[Document], index: IndexInfo, store) -> int:
        """
        Processes a batch of documents by splitting them into chunks and indexing them using a thread pool.

        This method performs the following steps:
        1. Logs the start of the batch processing along with the number of files.
        2. Calls _cleanup_data_for_incremental_reindex if is_incremental_reindex is set.
        3. Splits the documents into chunks using the `_split_documents` method.
        4. Logs the number of documents and chunks produced after splitting.
        5. Uses a `ThreadPoolExecutor` to process each document's chunks in parallel.
        6. Submits tasks to the executor to process each document source and its chunks.
        7. Waits for all tasks to complete and logs the result for each document source.
        8. Returns the number of documents processed after splitting.

        Parameters:
            docs (list[Document]): The list of documents to be processed.
            index (IndexInfo): The index information used for processing documents.
            store: The store used for indexing documents.

        Returns:
            int: The number of documents processed after splitting.

        Notes:
            - This method should not be overridden or called directly by subclasses.
            - Ensure that the `_split_documents` and `_process_document` methods are properly defined.
            - Uses a thread pool to parallelize the processing of document chunks.

        Exceptions:
            - Any exceptions raised during document processing will propagate up the call stack.
        """
        logger.info(f"IndexDatasource. ProcessBatch. Datasource={self.datasource_name}. FilesCount={len(docs)}")

        index.ensure_current_run()

        if self.is_incremental_reindex:
            self._cleanup_data_for_incremental_reindex(docs)

        split_documents_dict = self._split_documents(docs)
        split_documents_count = len(split_documents_dict.keys())
        total_chunks = sum(len(chunks) for chunks in split_documents_dict.values())
        logger.info(
            f"IndexDatasource. SplitFiles. "
            f"Datasource={self.datasource_name}. "
            f"SourceDocumentsCount={split_documents_count}. "
            f"TotalChunksCount={total_chunks}. "
            f"UniqueSourceKeys={list(split_documents_dict.keys())[:5]}..."
        )

        split_documents_dict = self._apply_guardrails_for_dict(split_documents_dict)

        with ThreadPoolExecutor(max_workers=STORAGE_CONFIG.indexing_threads_count) as executor:
            futures = []
            for document_source, chunks in split_documents_dict.items():
                logger.info(
                    f"IndexDatasource. SubmittingBatch. "
                    f"Datasource={self.datasource_name}. "
                    f"Source={document_source}. "
                    f"ChunksCount={len(chunks)}"
                )
                futures.append(
                    executor.submit(self._process_document, self.datasource_name, document_source, chunks, store)
                )

            for completed_count, future in enumerate(as_completed(futures), start=1):
                try:
                    result = future.result()
                    # Gathering stats to later push it to db
                    index.gather_stats(
                        count=result.processed_documents_count,
                        chunks_count=result.processed_chunks_count,
                        processed_document=result.processed_document,
                    )
                    logger.info(
                        f"IndexDatasource. BatchCompleted. "
                        f"Datasource={self.datasource_name}. "
                        f"Source={result.processed_document}. "
                        f"ProcessedDocumentsCount={result.processed_documents_count}. "
                        f"ProcessedChunksCount={result.processed_chunks_count}. "
                        f"CurrentState={index.current_state}. "
                        f"CompleteState={index.complete_state}. "
                        f"Progress={index.current_state}/{index.complete_state}"
                    )
                except (StaleRunException, IndexDeletedException):
                    raise
                except TimeoutError:
                    logger.error(
                        f"IndexDatasource. TimeoutProcessingDocument. Datasource={self.datasource_name}. Timeout=300s"
                    )
                except Exception as e:
                    logger.error(
                        f"IndexDatasource. ErrorProcessingBatch. Datasource={self.datasource_name}. Error={str(e)}"
                    )
                # Periodically commit stats mid-batch to refresh update_date and prevent
                # the stale indexing watchdog from declaring an active job as stale.
                self._try_heartbeat_commit(index, completed_count)
            self._try_commit_stats(index)
        return split_documents_count

    def _try_commit_stats(self, index: IndexInfo) -> None:
        try:
            index.commit_stats()
        except (IndexDeletedException, StaleRunException):
            raise
        except Exception as e:
            logger.error(f"IndexDatasource. CommitStatsFailed. Datasource={self.datasource_name}. Error={e}")

    def _try_heartbeat_commit(self, index: IndexInfo, completed_count: int) -> None:
        if completed_count % STORAGE_CONFIG.indexing_heartbeat_interval == 0:
            self._try_commit_stats(index)

    def _apply_guardrails_for_dict(self, split_documents_dict: dict[str, list[Document]]):
        index, guardrails = self._validate_index_and_get_guardrails_for_index()
        if not index or not guardrails:
            return split_documents_dict

        total_chunks = sum(len(documents) for documents in split_documents_dict.values())
        logger.info(f"Applying {len(guardrails)} guardrail(s) to {total_chunks} chunks")

        for documents in split_documents_dict.values():
            self._apply_guardrails_to_documents(documents, index, guardrails)

        return split_documents_dict

    def _apply_guardrails_for_documents(self, documents: list[Document]):
        index, guardrails = self._validate_index_and_get_guardrails_for_index()
        if not index or not guardrails:
            return documents

        logger.info(f"Applying {len(guardrails)} guardrail(s) to documents")
        self._apply_guardrails_to_documents(documents, index, guardrails)
        return documents

    def _validate_index_and_get_guardrails_for_index(self):
        """
        Retrieves validated index and effective guardrails for the index.
        """
        if not self.index or not self.index.id:
            logger.error("index and index.id are required for guardrail processing.")
            return None, None

        # Import here to avoid circular imports
        from codemie.service.guardrail.guardrail_service import GuardrailService

        guardrails = GuardrailService.get_effective_guardrails_for_entity(
            GuardrailEntity.KNOWLEDGEBASE,
            self.index.id,
            self.index.project_name,
            GuardrailSource.INPUT,
        )

        return self.index, guardrails

    def _apply_guardrails_to_documents(self, documents: list[Document], index: IndexInfo, guardrails):
        """
        Applies guardrails to a list of documents, modifying their page_content in place.

        Raises GuardrailBlockedException if any content is blocked by guardrails.
        """
        # Import here to avoid circular imports
        from codemie.service.guardrail.guardrail_service import GuardrailService

        for document in documents:
            guardrailed_text, blocked_reasons = GuardrailService.apply_guardrails_for_entity(
                entity_type=GuardrailEntity.KNOWLEDGEBASE,
                entity_id=str(index.id),
                project_name=index.project_name,
                input=document.page_content,
                source=GuardrailSource.INPUT,
                guardrails=guardrails,
            )

            if blocked_reasons:
                error_msg = (
                    f"Input blocked by guardrails. Reasons: {json.dumps(blocked_reasons, indent=2, default=str)}"
                )
                logger.error(
                    f"Guardrail blocked content during indexing. "
                    f"Datasource={self.datasource_name}, "
                    f"IndexID={index.id}, "
                    f"{error_msg}"
                )
                raise GuardrailBlockedException(error_msg)

            document.page_content = str(guardrailed_text)

    # All @retry parameters are bound at class-definition (import) time from STORAGE_CONFIG.
    # Changing STORAGE_CONFIG values at runtime has no effect until the application restarts.
    @retry(
        stop=stop_after_attempt(STORAGE_CONFIG.indexing_max_retries),
        wait=wait_exponential(
            multiplier=STORAGE_CONFIG.indexing_error_retry_wait_multiplier,
            min=STORAGE_CONFIG.indexing_error_retry_wait_min_seconds,
            max=STORAGE_CONFIG.indexing_error_retry_wait_max_seconds,
        ),
        # A stale run or a deleted row is final: retrying would only re-check a state that will not come back.
        retry=retry_if_exception_type(Exception)
        & retry_if_not_exception_type((StaleRunException, IndexDeletedException)),
        reraise=True,
        before_sleep=before_sleep_log(logger, logging.ERROR, exc_info=True),
    )
    def _process_document(
        self, datasource_name: str, source: str, chunks: List[Document], store: VectorStore
    ) -> DatasourceBatchProcessingResult:
        """
        Processes a single document by storing its chunks and updating the index progress.

        This method performs the following steps:
        1. Stores the document chunks in the specified VectorStore.
        2. Returns a success result.

        Parameters:
            datasource_name (str): The name of the datasource.
            source (str): The source identifier of the document.
            chunks (List[Document]): A list of document chunks to be processed.
            store (VectorStore): The store used for storing document chunks.

        Returns:
            DatasourceBatchProcessingResult: A success result indicating the document was processed successfully.

        Notes:
            - This method should not be overridden or called directly by subclasses.
            - The method is decorated with a retry mechanism to handle transient failures.
            - The retry mechanism uses exponential backoff with configurable parameters.
            - Ensure that the `_store_document_chunks` method is properly defined.

        Exceptions:
            - Any exceptions raised during document processing are handled by the retry mechanism.
            - If all retry attempts fail, the exception will be propagated up the call stack.
        """
        if self.is_resume_indexing:
            chunk_sources = [doc.metadata['source'] for doc in chunks]
            completed_chunks = self.index.get_completed_chunks(chunk_sources)
            chunks_to_process = [doc for doc in chunks if doc.metadata['source'] not in completed_chunks]
        else:
            chunks_to_process = chunks

        if len(chunks_to_process) > 0:
            self._store_document_chunks(
                datasource_name=datasource_name,
                source=source,
                chunks=chunks_to_process,
                store=store,
                index=self.index,
                recheck_after_embedding=self._run_token is not None,
            )

        return DatasourceBatchProcessingResult.new(
            processed_documents_count=1,
            processed_chunks_count=len(chunks_to_process),
            processed_document=source,
        )

    @classmethod
    def _store_document_chunks(  # noqa: PLR0913  # existing helper; the run-token re-check adds its arguments
        cls,
        datasource_name: str,
        source: str,
        chunks: List[Document],
        store: VectorStore,
        index: Optional[IndexInfo] = None,
        recheck_after_embedding: bool = False,
    ):
        """
        Stores document chunks in the specified VectorStore in batches.

        This method performs the following steps:
        1. Logs the start of the chunk indexing process, including the datasource, source, and number of chunks.
        2. Defines the batch size for processing chunks.
        3. Iterates through the chunks in sub-batches of the defined batch size and adds them to the store.
        4. Logs the sub-batch processing details.
        5. Logs the completion of the chunk indexing process, including the execution time.

        Parameters:
            datasource_name (str): The name of the datasource.
            source (str): The source identifier of the document.
            chunks (List[Document]): A list of document chunks to be stored.
            store (VectorStore): The store used for storing document chunks.
            index (IndexInfo, optional): When given, its run token is checked before every bulk
                write, so a run rotated mid-batch stops before writing more chunks.
            recheck_after_embedding (bool): For a job bound to a run token: embed each sub-batch
                first, check the token again, then bulk-write the precomputed vectors, so a run
                rotated while embedding never writes into the index a newer job just rebuilt.

        Returns:
            None

        Notes:
            - Ensure that the `add_documents` method of the VectorStore is properly defined.
            - The batch size and bulk parameters are configurable via the `STORAGE_CONFIG`.

        Exceptions:
            - Any exceptions raised during the document chunk storage will propagate up the call stack.
        """
        start_time = time.time()
        logger.debug(
            f"IndexingChunks. Started. Datasource={datasource_name}. Source={source}. ChunksCount={len(chunks)}"
        )

        batch_size = STORAGE_CONFIG.embeddings_max_docs_count  # Define the batch size
        total_batches = (len(chunks) + batch_size - 1) // batch_size  # Calculate total number of batches

        for batch_num, i in enumerate(range(0, len(chunks), batch_size), start=1):
            sub_batch = chunks[i : i + batch_size]
            chunk_range_end = min(i + batch_size, len(chunks))

            logger.debug(
                f"IndexingChunks. SubBatch. Datasource={datasource_name}. Source={source}. "
                f"Batch={batch_num}/{total_batches}. ChunkRange={i}-{chunk_range_end}. "
                f"SubBatchSize={len(sub_batch)}"
            )

            sub_batch_start = time.time()
            if index is not None:
                index.ensure_current_run()
            write_kwargs = {
                "create_index_if_not_exists": False,
                "refresh_indices": False,
                "bulk_kwargs": {
                    "max_chunk_bytes": STORAGE_CONFIG.indexing_bulk_max_chunk_bytes,
                    "max_retries": STORAGE_CONFIG.indexing_max_retries,
                },
            }
            if index is not None and recheck_after_embedding:
                cls._embed_check_and_write(sub_batch, store, index, write_kwargs)
            else:
                store.add_documents(documents=sub_batch, **write_kwargs)
            sub_batch_time = time.time() - sub_batch_start

            logger.debug(
                f"IndexingChunks. SubBatchCompleted. Datasource={datasource_name}. Source={source}. "
                f"Batch={batch_num}/{total_batches}. Time={sub_batch_time:.2f}s"
            )
        execution_time = time.time() - start_time
        logger.debug(
            f"IndexingChunks. Finished. "
            f"Datasource={datasource_name}. "
            f"Source={source}. "
            f"ChunksCount={len(chunks)}. "
            f"TotalBatches={total_batches}. "
            f"ExecutionTimeSeconds={execution_time:.2f}"
        )

    @staticmethod
    def _embed_check_and_write(sub_batch: list[Document], store: VectorStore, index: IndexInfo, write_kwargs) -> None:
        """Embed, re-check the run token, then bulk-write the precomputed vectors.

        Same embedding call and bulk write as `add_documents`, split so the token check sits
        right before the bulk write instead of before the (slow, retried) embedding call.
        """
        texts = [doc.page_content for doc in sub_batch]
        vectors = store.embeddings.embed_documents(texts)
        index.ensure_current_run()
        ids = [doc.id for doc in sub_batch]
        store.add_embeddings(
            text_embeddings=list(zip(texts, vectors, strict=True)),
            metadatas=[doc.metadata for doc in sub_batch],
            ids=ids if any(ids) else None,
            **write_kwargs,
        )

    @staticmethod
    def _get_store_by_index(index_name: str, embeddings_model: str) -> VectorStore:
        return get_elasticsearch(index_name, embeddings_model)

    @classmethod
    def _get_splitter(cls, document: Document = None) -> RecursiveCharacterTextSplitter:
        if document:
            file_type = document.metadata.get("file_type")
            if file_type in CODE_CONFIG.extension_to_language:
                return RecursiveCharacterTextSplitter.from_tiktoken_encoder(
                    encoding_name="o200k_base",
                    separators=RecursiveCharacterTextSplitter.get_separators_for_language(
                        CODE_CONFIG.extension_to_language[file_type]
                    ),
                    chunk_size=CODE_CONFIG.tokens_size_limit,
                    disallowed_special={},
                    chunk_overlap=CODE_CONFIG.chunk_overlap,
                )
        return RecursiveCharacterTextSplitter.from_tiktoken_encoder(
            encoding_name="o200k_base",
            chunk_size=CODE_CONFIG.chunk_size,
            disallowed_special={},
            chunk_overlap=CODE_CONFIG.chunk_overlap,
        )
