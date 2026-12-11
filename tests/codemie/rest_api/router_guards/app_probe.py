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

"""Child process of the router guards: build the real app once and dump what the guards compare.

Run as ``python app_probe.py <output.json>`` in a fresh interpreter, never imported: ``main.py``
registers Prometheus collectors and other process-global state at import, so it cannot be reloaded
in a test process. The environment comes from ``guarded_app.PROFILE_ENV``; this script only fakes the
collaborators ``main.py`` would otherwise reach at import time.

The output file holds ``openapi`` (``app.openapi()`` as JSON), ``routes`` (``{path, methods}`` in
``app.routes`` order) and ``contacts_attempted`` (every socket connect, which must stay empty).
"""

from __future__ import annotations

import json
import socket
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

# Same optional native packages tests/conftest.py stubs when they are not installed.
_OPTIONAL_NATIVE_PACKAGES = ("tree_sitter_languages", "python_calamine", "switchyard", "switchyard.libsy")

contacts_attempted: list[str] = []


def _stub_missing_native_packages() -> None:
    for package in _OPTIONAL_NATIVE_PACKAGES:
        try:
            __import__(package)
        except ImportError:
            sys.modules[package] = MagicMock()


def _refuse_connection(_sock: socket.socket, address: Any) -> None:
    contacts_attempted.append(repr(address))
    raise ConnectionRefusedError(f"app_probe refuses outbound connections: {address!r}")


def _mock_engine() -> MagicMock:
    engine = MagicMock()
    engine.__enter__ = MagicMock(return_value=engine)
    engine.__exit__ = MagicMock(return_value=False)
    return engine


def _import_app() -> Any:
    """Import ``codemie.rest_api.main`` with every outbound collaborator neutralized."""
    with ExitStack() as stack:
        # Developer .env files must not leak into the profile (process environment wins over them anyway).
        stack.enter_context(patch("dotenv.load_dotenv", return_value=False))
        stack.enter_context(patch("pydantic_settings.sources.DotEnvSettingsSource._read_env_files", return_value={}))
        stack.enter_context(patch("socket.socket.connect", _refuse_connection))
        stack.enter_context(patch("socket.socket.connect_ex", _refuse_connection))
        stack.enter_context(patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=_mock_engine()))
        stack.enter_context(patch("codemie.rest_api.utils.state_import.StateImportService.import_indexes"))
        # main.py and proxy_router.py each from-import is_litellm_enabled, so both copies have to be patched
        # before main is imported; otherwise the LLM proxy routes depend on codemie-enterprise being installed.
        stack.enter_context(patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True))
        # Proxy registration uses its own bound import. Enable it independently
        # of whether the optional enterprise package is installed on this host.
        stack.enter_context(patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True))
        import codemie.rest_api.main as main

    return main.app


def _route_table(app: Any) -> list[dict[str, Any]]:
    return [
        {"path": route.path, "methods": sorted(route.methods)}
        for route in app.routes
        if getattr(route, "methods", None)
    ]


def _depends_on(dependant: Any, target: Any) -> bool:
    return any(sub.call is target or _depends_on(sub, target) for sub in dependant.dependencies)


def _idp_sync_guard_report(app: Any) -> dict[str, Any]:
    """Which routes escape the IdP-sync identity rule (EPMCDME-16895, AC4).

    The rule runs inside ``authenticate``, so ``authenticate`` itself is not replaced: the user provider is.
    ``not_refused``: routes that depend on ``authenticate`` outside ``/v1/idp-sync/`` and did not answer 403 to
    the configured account. Routes that call ``authenticate`` inside the handler have no static dependency and
    are covered by the unit tests of ``enforce_idp_sync_scope``.
    """
    import re
    from unittest.mock import MagicMock

    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient

    from codemie.configs import config
    from codemie.rest_api.security import authentication, idp_sync_access
    from codemie.rest_api.security.user import User

    account_id = "idp-sync-probe-account"
    account = User(
        id=account_id,
        username=account_id,
        name=account_id,
        email="probe@example.com",
        user_type="regular",
        project_names=[],
        admin_project_names=[],
        knowledge_bases=[],
    )

    class _Provider:
        async def authenticate_and_load_user(self, *_args: Any, **_kwargs: Any) -> User:
            return account

    not_refused: list[str] = []
    authenticated = 0
    with (
        patch.object(config, "IDP_SYNC_SERVICE_ACCOUNT_USERNAME", account_id),
        patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider", return_value=_Provider()),
        patch.object(authentication.IdpFactory, "create", return_value=MagicMock()),
        patch.object(authentication, "enforce_provisioning_scope"),
        # CodeMinions routes answer 404 before authenticate while features:codeminions is off; the flag has
        # to be on for the probe to reach the identity rule on those routes.
        patch("codemie.service.codeminions.feature.codeminions_enabled", return_value=True),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        for route in app.routes:
            if not isinstance(route, APIRoute) or idp_sync_access._is_idp_sync_path(route.path):
                continue
            if not _depends_on(route.dependant, authentication.authenticate):
                continue
            authenticated += 1
            url = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in sorted(route.methods):
                status = client.request(method, url).status_code
                if status != 403:
                    not_refused.append(f"{method} {route.path} -> {status}")
    return {"not_refused": not_refused, "authenticated_routes": authenticated}


def main(output_path: str) -> None:
    _stub_missing_native_packages()
    from fastapi.encoders import jsonable_encoder

    app = _import_app()
    dump = {
        "openapi": jsonable_encoder(app.openapi()),
        "routes": _route_table(app),
        "idp_sync_guard": _idp_sync_guard_report(app),
        "contacts_attempted": contacts_attempted,
    }
    Path(output_path).write_text(json.dumps(dump), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
