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

"""The application engine sets its pool overflow from config, so a budget can read the same value (AR-23)."""

from __future__ import annotations

import importlib.util
from unittest.mock import MagicMock, patch

from codemie.clients import postgres


def _fresh_postgres_module():
    """A fresh copy of the module: the session conftest replaces `PostgresClient.get_engine` with a mock."""
    spec = importlib.util.spec_from_file_location("_postgres_copy", postgres.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_app_engine_takes_its_overflow_from_config():
    copy = _fresh_postgres_module()
    factory = MagicMock(side_effect=lambda **kwargs: MagicMock(name="engine"))
    with (
        patch.object(copy, "create_engine", factory),
        patch.object(copy, "_register_audit_listeners"),
        patch.object(copy.atexit, "register"),
        patch.object(copy.config, "PG_IAM_AUTH_PROVIDER", ""),
        patch.object(copy.config, "PG_MAX_OVERFLOW", 7),
    ):
        copy.PostgresClient.get_engine()

    assert factory.call_args.kwargs["max_overflow"] == 7
