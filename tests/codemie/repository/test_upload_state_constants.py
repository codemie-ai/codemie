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

"""The backend's copies of the uploader's constants must equal the uploader's own."""

import importlib

import pytest

from codemie.repository import spend_logs_repository as repository
from codemie.service.user import user_remap_service


def test_the_backend_constants_equal_the_uploaders():
    # Skipped only where the enterprise extra is not installed. Where it is, a moved or renamed
    # uploader module fails here instead of skipping, so the pin cannot go quiet unnoticed.
    pytest.importorskip("codemie_enterprise")
    runner = importlib.import_module("codemie_enterprise.spend_uploader.runner")
    sink = importlib.import_module("codemie_enterprise.spend_uploader.sink")
    uploader_config = importlib.import_module("codemie_enterprise.spend_uploader.config")

    assert repository.FEED_STREAM == runner.FEED_STREAM
    assert repository.UPLOAD_STATE_TABLE == sink.POSITION_TABLE
    assert user_remap_service._SPEND_UPLOAD_LOCK_KEY == sink.LOCK_KEY
    assert uploader_config.DEFAULT_END_MARGIN.total_seconds() == repository.UPLOADER_END_MARGIN_S
