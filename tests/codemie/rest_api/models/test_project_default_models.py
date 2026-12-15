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

import pytest
from pydantic import ValidationError

from codemie.rest_api.models.project import BulkSetDefaultRequest, BulkSetDefaultResponse


def test_request_rejects_empty_list():
    with pytest.raises(ValidationError):
        BulkSetDefaultRequest(user_ids=[])


def test_request_rejects_101_ids():
    with pytest.raises(ValidationError):
        BulkSetDefaultRequest(user_ids=[str(i) for i in range(101)])


@pytest.mark.parametrize("count", [1, 100])
def test_request_accepts_1_and_100_ids(count):
    request = BulkSetDefaultRequest(user_ids=[str(i) for i in range(count)])
    assert len(request.user_ids) == count


def test_response_shape():
    assert BulkSetDefaultResponse(project="p", updated=2).model_dump() == {"project": "p", "updated": 2}
