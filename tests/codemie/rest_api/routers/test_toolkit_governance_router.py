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

from fastapi.testclient import TestClient

from codemie.rest_api.main import app
from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
from codemie.rest_api.security.authentication import authenticate, admin_access_only

client = TestClient(app)


def test_put_requires_admin_or_maintainer():
    app.dependency_overrides[authenticate] = lambda: object()

    async def _deny():
        from fastapi import status
        from codemie.core.exceptions import ExtendedHTTPException

        raise ExtendedHTTPException(code=status.HTTP_403_FORBIDDEN, message="Access denied")

    app.dependency_overrides[admin_access_only] = _deny
    try:
        resp = client.put("/v1/toolkit-management/policy", json={"approved_toolkits": []})
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_put_then_get_round_trips():
    app.dependency_overrides[authenticate] = lambda: type("U", (), {"id": "admin-1"})()
    app.dependency_overrides[admin_access_only] = lambda: None
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["read_file"])])
    try:
        with patch("codemie.rest_api.routers.toolkit_governance.save_policy", return_value=policy) as mock_save:
            resp = client.put("/v1/toolkit-management/policy", json=policy.model_dump())
            assert resp.status_code == 200
            assert resp.json()["approved_toolkits"][0]["toolkit"] == "Git"
            mock_save.assert_called_once()
        with patch("codemie.rest_api.routers.toolkit_governance.get_policy", return_value=policy):
            resp = client.get("/v1/toolkit-management/policy")
            assert resp.status_code == 200
            assert resp.json()["approved_toolkits"][0]["toolkit"] == "Git"
    finally:
        app.dependency_overrides.clear()
