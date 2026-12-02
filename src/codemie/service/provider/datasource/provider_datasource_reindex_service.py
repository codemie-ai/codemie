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

from dataclasses import dataclass
from typing import Dict

from codemie.rest_api.security.user import User
from codemie.rest_api.models.provider import Provider
from codemie.rest_api.models.index import IndexInfo

from codemie.service.provider.datasource.provider_datasource_schema_service import ProviderDatasourceSchemaService
from codemie.service.provider.datasource.provider_datasource_adapter import ProviderDatasourceAdapter
from codemie.service.provider.util import decrypt_datasource_provider_fields

from .provider_datasource_base_service import ProviderDatasourceBaseService
from .provider_datasource_update_service import ProviderDatasourceUpdateService
from codemie.configs.pyroscope_config import pyroscope_profile


@dataclass
class ProviderReindexResult:
    dispatched: bool
    status: str
    error: str | None = None


class ProviderDatasourceReindexService(ProviderDatasourceBaseService):
    """Handles updating and reindexing of provider datasource record"""

    STARTED_MESSAGE_TEMPLATE = "Reindexing of {} has started in the background"

    def __init__(
        self,
        datasource: IndexInfo,
        user: User,
        values: Dict | None = None,
        allow_scheduler_fallback: bool = False,
    ):
        self.datasource = datasource
        self.values = values
        self.provider = Provider.get_by_id(datasource.provider_fields.provider_id)
        self.toolkit_id = datasource.provider_fields.toolkit_id
        self.schema = ProviderDatasourceSchemaService(self.provider).schema_for(
            self.toolkit_id, include_autofilled=True
        )
        self.user = user
        # Only the unattended scheduled/webhook-triggered callers (no live request to carry
        # a user/client token) should pass True here — see ProviderAPIClient for why this
        # must stay opt-in rather than a blanket fallback.
        self.allow_scheduler_fallback = allow_scheduler_fallback

    @pyroscope_profile(
        lambda self, *a, **kw: {
            "operation": "datasource_reindex",
            "provider": self.provider.name,
            "toolkit_id": self.toolkit_id,
            "project": self.datasource.project_name,
        }
    )
    def run(self) -> ProviderReindexResult:
        self._clear_error(self.datasource)

        if self.values:
            update_result = ProviderDatasourceUpdateService(
                datasource=self.datasource, values=self.values, provider=self.provider, user=self.user
            ).run()

            if not update_result:
                return ProviderReindexResult(dispatched=False, status="Error", error="Update failed")

        # Stamp after the saves above (they bump update_date); keep it in memory so a
        # later full update() on this IndexInfo does not overwrite it.
        self.datasource.last_reindex_triggered_at = IndexInfo.stamp_reindex_triggered_at(self.datasource.id)

        try:
            response = ProviderDatasourceAdapter(
                user=self.user,
                project_id=self.datasource.project_name,
                provider_config=self.provider,
                toolkit_config=self._find_toolkit(self.toolkit_id),
                datasource=self.datasource,
                allow_scheduler_fallback=self.allow_scheduler_fallback,
            ).reindex(
                base_params=decrypt_datasource_provider_fields(
                    params=self.datasource.provider_fields.base_params, schema=self.schema.base_schema
                ),
                update_params=decrypt_datasource_provider_fields(
                    params=self.datasource.provider_fields.create_params, schema=self.schema.create_schema
                ),
            )

            if response.errors:
                self._handle_error(self.datasource, response.errors)
                return ProviderReindexResult(dispatched=False, status="Error", error=str(response.errors))

            # Start progress if the provider runs the reindex asynchronously (Started/InProgress)
            if response.status in ("Started", "InProgress"):
                self.datasource.start_progress(self.datasource.complete_state)
                return ProviderReindexResult(dispatched=True, status=response.status)

            # Synchronous reindex finished: mark complete so the new stamp reads OK, not STALE.
            if response.status == "Completed":
                self.datasource.complete_progress()
                return ProviderReindexResult(dispatched=True, status="Completed")

            # Unexpected status
            self._handle_error(self.datasource, f"Unexpected reindex status: {response.status}")
            return ProviderReindexResult(dispatched=False, status="Unexpected", error=str(response.status))

        except Exception as e:
            self._handle_error(self.datasource, e)
            return ProviderReindexResult(dispatched=False, status="Error", error=str(e))

    @property
    def started_message(self) -> str:
        """Returns a message indicating indexing has started."""
        return self.STARTED_MESSAGE_TEMPLATE.format(self.datasource.repo_name)
