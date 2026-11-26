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

from codemie.datasource.datasources_config import SharePointConfig


def test_sharepoint_config_loads_without_fetch_timeout_key():
    cfg = SharePointConfig(
        loader_batch_size=20,
        loader_timeout=300,
        chunk_size=2000,
        chunk_overlap=200,
        max_file_size_mb=50,
        max_retries=3,
        graph_api_version="v1.0",
        graph_base_url="https://graph.microsoft.com",
    )
    assert cfg.fetch_timeout_seconds == 1800
