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

"""The startup line of the egress policy kinds (AC7)."""

from __future__ import annotations

from unittest.mock import MagicMock

from codemie.configs import config
from codemie.service.codeminions import wiring


def test_startup_logs_error_for_http_without_allow(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(wiring, "logger", log)
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "http://gateway.example.invalid")
    monkeypatch.setattr(config, "CODEMINIONS_ALLOW_HTTP_EGRESS", False)

    wiring._log_egress_policy_kinds()

    log.error.assert_called_once()
    message = log.error.call_args.args[0]
    assert "http" in message
    assert "CODEMINIONS_GATEWAY_BASE_URL" in message
    assert "gateway.example.invalid" not in message
