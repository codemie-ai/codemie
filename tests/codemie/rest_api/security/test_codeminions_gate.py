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

from unittest.mock import patch

import pytest

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled


def test_gate_raises_404_when_flag_is_off():
    with patch.object(CustomerConfig, "is_feature_enabled", return_value=False) as m:
        with pytest.raises(ExtendedHTTPException) as exc:
            require_codeminions_enabled()
    m.assert_called_once_with("codeminions")
    assert exc.value.code == 404


def test_gate_passes_when_flag_is_on():
    with patch.object(CustomerConfig, "is_feature_enabled", return_value=True):
        assert require_codeminions_enabled() is None


def test_snapshot_settings_defaults():
    assert config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S == 300
