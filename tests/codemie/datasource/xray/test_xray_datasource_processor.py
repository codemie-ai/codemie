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

from unittest.mock import MagicMock

from codemie.datasource.xray.xray_datasource_processor import XrayDatasourceProcessor
from codemie.rest_api.security.user import User
from codemie_tools.qa.xray.models import XrayConfig


def test_cleanup_data_deletes_index():
    processor = XrayDatasourceProcessor(
        datasource_name="test_xray_ds",
        user=User(id="1", username="testuser"),
        project_name="test_project",
        credentials=XrayConfig(base_url="https://xray.example.com", client_id="id", client_secret="secret"),
        jql="project = TEST",
    )
    processor.client = MagicMock()

    processor._cleanup_data()

    processor.client.indices.delete.assert_called_once_with(index=processor._index_name)
    processor.client.delete_by_query.assert_not_called()
