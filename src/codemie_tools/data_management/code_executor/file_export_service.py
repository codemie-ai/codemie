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

"""
File export service for sandbox execution.

This module provides services for exporting files from sandbox environments
back to the file repository with proper MIME type detection.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from codemie_tools.base.artifact_publishing import ArtifactPublisher, PublishContext
from codemie_tools.base.artifact_storage import publish_artifact

logger = logging.getLogger(__name__)


class FileExportService:
    """
    Service for exporting files from sandbox environments.

    Handles file downloads from sandbox and publishing through the artifact publisher.
    """

    def __init__(
        self,
        user_id: str = "",
        publisher: ArtifactPublisher | None = None,
        publish_context: PublishContext | None = None,
    ):
        """
        Initialize file export service.

        Args:
            user_id: User ID for file ownership of collected files
            publisher: `ArtifactPublisher` that stores exported files
            publish_context: `PublishContext` the exported files are published under
        """
        self.user_id = user_id
        self.publisher = publisher
        self.publish_context = publish_context

    def store_exported_bytes(self, filename: str, content: bytes) -> Optional[str]:
        """Publish already-pulled bytes and return the result line for the model.

        Shared kernel for any execution backend that delivers file bytes itself
        (e.g. sandbox-jobs exec-tar).
        A refused file returns its reason, so it reaches the user instead of vanishing into the log.
        """
        return self._publish_line(filename, content=content)

    def _publish_line(self, filename: str, **payload: Any) -> str | None:
        result = publish_artifact(self.publisher, self.publish_context, filename, **payload)
        if not result.ok:
            logger.error(f"Failed to store exported file {filename}: {result.reason}")
            return f" File '{result.name}' was not stored: {result.reason}"
        return f" File '{result.name}', URL `{result.link}`"
