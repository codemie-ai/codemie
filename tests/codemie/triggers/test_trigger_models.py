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

from unittest.mock import MagicMock

from codemie.triggers.trigger_models import ProviderReindexTask, ReindexTaskPayload


def test_provider_reindex_task_instantiation():
    user = MagicMock()
    index_info = MagicMock()

    # Use model_construct to bypass pydantic validation for complex nested models
    task = ProviderReindexTask.model_construct(
        project_name="test-project",
        resource_id="job-123",
        resource_name="provider-ds",
        user=user,
        index_info=index_info,
    )

    assert task.project_name == "test-project"
    assert task.resource_id == "job-123"
    assert task.resource_name == "provider-ds"
    assert task.user is user
    assert task.index_info is index_info
    assert isinstance(task, ReindexTaskPayload)
