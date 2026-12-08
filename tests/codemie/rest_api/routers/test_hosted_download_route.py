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

"""Original-download routes: headers, refusals before headers, truncation after them."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.routers import hosted_applications as routes
from codemie.core.content_disposition import safe_disposition
from codemie.service.hosted_applications.downloads import OriginalDownload

APP = "6f1c1a52-3a43-4d55-9d43-0d6f1d7b3a10"
VERSION = "7a1c1a52-3a43-4d55-9d43-0d6f1d7b3a11"
NAMED = f"/v1/hosted-applications/{APP}/versions/{VERSION}/original"
LIVE = f"/v1/hosted-applications/{APP}/original"


def application(catalog, enabled=True):
    from codemie.hosted_apps_gateway.management import hosted_error_response

    app = FastAPI()
    app.include_router(routes.router)
    app.add_exception_handler(HostedApplicationError, hosted_error_response)
    app.dependency_overrides[routes.hosted_actor] = lambda: SimpleNamespace(principal_id="user-1")
    app.state.hosted_applications = SimpleNamespace(settings=SimpleNamespace(enabled=enabled), catalog=catalog)
    return app


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test")


class Catalog:
    def __init__(self, body=b"<html>hi</html>", kind="html", filename='my "app".html', error=None, windows=None):
        self.body, self.kind, self.filename, self.error = body, kind, filename, error
        self.windows = windows
        self.calls = []

    async def open_original(self, identity, app_id, version_id):
        self.calls.append((str(app_id), version_id and str(version_id)))
        if self.error:
            raise self.error

        async def stream():
            for part in self.windows or [self.body]:
                if isinstance(part, Exception):
                    raise part
                yield part

        return OriginalDownload(stream(), len(self.body), self.kind, self.filename)


@pytest.mark.asyncio
@pytest.mark.parametrize("path, expected", [(NAMED, (APP, VERSION)), (LIVE, (APP, None))])
async def test_download_headers(path, expected):
    catalog = Catalog()
    async with client(application(catalog)) as http:
        response = await http.get(path)
    assert response.status_code == 200 and response.content == catalog.body
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-disposition"] == safe_disposition(catalog.filename)
    assert response.headers["content-length"] == str(len(catalog.body))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox; frame-ancestors 'none'"
    assert catalog.calls == [expected]


@pytest.mark.asyncio
async def test_zip_content_type_comes_from_the_artifact_kind():
    async with client(application(Catalog(kind="zip", filename="x.html"))) as http:
        response = await http.get(NAMED)
    assert response.headers["content-type"] == "application/zip"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, status",
    [
        (HostedApplicationError("NOT_FOUND", "Application not found", 404), 404),
        (HostedApplicationError("NO_LIVE_VERSION", "No live version", 404), 404),
        (HostedApplicationError("VERSION_NOT_DOWNLOADABLE", "Not downloadable", 404), 404),
        (HostedApplicationError("STORAGE_UNAVAILABLE", "Another volume", 503, retry_after=None), 503),
        (HostedApplicationError("ORIGINAL_MISSING", "Missing", 503, retry_after=None), 503),
        (HostedApplicationError("CONTENT_UNAVAILABLE", "The original is unavailable", 503), 503),
        (HostedApplicationError("DOWNLOADS_BUSY", "Too many downloads", 503), 503),
    ],
)
async def test_refusal_has_json_error_and_no_file_headers(error, status):
    async with client(application(Catalog(error=error))) as http:
        response = await http.get(NAMED)
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    assert "content-disposition" not in response.headers
    assert response.json()["error"]["details"]["code"] == error.code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, retry",
    [
        (HostedApplicationError("STORAGE_UNAVAILABLE", "Another volume", 503, retry_after=None), None),
        (HostedApplicationError("ORIGINAL_MISSING", "Missing", 503, retry_after=None), None),
        (HostedApplicationError("CONTENT_UNAVAILABLE", "Resized", 503, retry_after=None), None),
        (HostedApplicationError("CONTENT_UNAVAILABLE", "Storage hiccup", 503), "5"),
        (HostedApplicationError("DOWNLOADS_BUSY", "Too many downloads", 503), "5"),
        (HostedApplicationError("NO_LIVE_VERSION", "No live version", 404), None),
    ],
)
async def test_retry_after_only_when_a_retry_can_succeed(error, retry):
    async with client(application(Catalog(error=error))) as http:
        response = await http.get(NAMED)
    assert response.headers.get("retry-after") == retry


@pytest.mark.asyncio
async def test_busy_refusal_is_a_warning_without_a_traceback(monkeypatch):
    from unittest.mock import MagicMock

    from codemie.hosted_apps_gateway import management

    log = MagicMock()
    monkeypatch.setattr(management, "logger", log)
    busy = HostedApplicationError("DOWNLOADS_BUSY", "Too many downloads", 503)
    async with client(application(Catalog(error=busy))) as http:
        await http.get(NAMED)
    log.error.assert_not_called()
    log.warning.assert_called_once()
    assert "DOWNLOADS_BUSY" in log.warning.call_args.args[0] and not log.warning.call_args.kwargs


@pytest.mark.asyncio
async def test_other_server_refusals_stay_errors_with_a_traceback(monkeypatch):
    from unittest.mock import MagicMock

    from codemie.hosted_apps_gateway import management

    log = MagicMock()
    monkeypatch.setattr(management, "logger", log)
    original = HostedApplicationError("ORIGINAL_MISSING", "Missing", 503, retry_after=None)
    async with client(application(Catalog(error=original))) as http:
        await http.get(NAMED)
    log.error.assert_called_once()
    assert log.error.call_args.kwargs["exc_info"] is original


def test_download_routes_declare_their_contract():
    spec = application(Catalog()).openapi()
    for path in (NAMED.replace(VERSION, "{version_id}").replace(APP, "{app_id}"), LIVE.replace(APP, "{app_id}")):
        responses = spec["paths"][path]["get"]["responses"]
        assert set(responses["200"]["content"]) == {"text/html", "application/zip"}
        assert "Content-Disposition" in responses["200"]["headers"]
        assert {"404", "503"} <= set(responses)


@pytest.mark.asyncio
async def test_feature_off_is_403_feature_disabled():
    async with client(application(Catalog(), enabled=False)) as http:
        response = await http.get(LIVE)
    assert response.status_code == 403 and response.json()["error"]["details"]["code"] == "FEATURE_DISABLED"


@pytest.mark.asyncio
async def test_midstream_failure_truncates():
    body = b"a" * 20
    catalog = Catalog(body=body, windows=[body[:10], OSError("storage went away")])
    app = application(catalog)
    received = b""
    try:
        async with client(app) as http, http.stream("GET", NAMED) as response:
            assert response.headers["content-length"] == "20"
            async for part in response.aiter_raw():
                received += part
    except Exception:  # noqa: BLE001 - a transport error is an accepted way for the client to see the abort
        pass
    assert len(received) < 20


@pytest.mark.asyncio
async def test_original_routes_do_not_shadow_versions_routes(monkeypatch):
    seen = []

    class Versions:
        async def get_version(self, identity, app_id, version_id):
            seen.append(str(version_id))
            return {"id": str(version_id)}

    async with client(application(Versions())) as http:
        response = await http.get(f"/v1/hosted-applications/{APP}/versions/{VERSION}")
    assert response.status_code == 200 and seen == [VERSION]
