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


from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI

from codemie.service.email_brand import BrandConfigError, get_email_brand, reset_email_brand_cache


class _StopStartup(Exception):
    """Raised by the patched database init to stop lifespan right after the brand check."""


@pytest.fixture(autouse=True)
def brand_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(tmp_path))
    reset_email_brand_cache()
    yield
    reset_email_brand_cache()


@pytest.mark.asyncio
async def test_invalid_brand_aborts_before_database_init(tmp_path, monkeypatch):
    from codemie.rest_api.main import lifespan

    brand = tmp_path / "brand.yaml"
    brand.write_text("email:\n  palette:\n    primary: red\n", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand))

    with patch("codemie.rest_api.main._initialize_database_and_defaults") as init_db:
        with pytest.raises(BrandConfigError) as exc:
            async with lifespan(FastAPI()):
                pass

    assert "email.palette.primary" in str(exc.value)
    init_db.assert_not_called()


@pytest.mark.asyncio
async def test_valid_or_absent_brand_proceeds_and_is_cached(tmp_path, monkeypatch):
    from codemie.rest_api.main import lifespan

    (tmp_path / "empty.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "empty.yaml"))

    init_db = MagicMock(side_effect=_StopStartup)
    with patch("codemie.rest_api.main._initialize_database_and_defaults", init_db):
        with pytest.raises(_StopStartup):
            async with lifespan(FastAPI()):
                pass

    init_db.assert_called_once()
    first = get_email_brand()
    assert get_email_brand() is first
    assert first.product_name == "Platform"


@pytest.mark.asyncio
async def test_template_error_aborts_startup_naming_message(tmp_path, monkeypatch):
    import jinja2

    import codemie.service.email_brand.renderer as renderer
    from codemie.rest_api.main import lifespan

    (tmp_path / "empty.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "empty.yaml"))
    real_loader = renderer._env.loader
    templates = {n: real_loader.get_source(renderer._env, n)[0] for n in real_loader.list_templates()}
    templates["password_reset.html.j2"] = "{{ d.fieldTheBrandLacks }}"
    monkeypatch.setattr(renderer._env, "loader", jinja2.DictLoader(templates))
    renderer._env.cache.clear()

    try:
        with patch("codemie.rest_api.main._initialize_database_and_defaults") as init_db:
            with pytest.raises(BrandConfigError) as exc:
                async with lifespan(FastAPI()):
                    pass
    finally:
        renderer._env.cache.clear()

    assert "password_reset" in str(exc.value)
    init_db.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_missing_brand_path_aborts_startup(tmp_path, monkeypatch):
    from codemie.rest_api.main import lifespan

    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "absent.yaml"))

    with patch("codemie.rest_api.main._initialize_database_and_defaults") as init_db:
        with pytest.raises(BrandConfigError) as exc:
            async with lifespan(FastAPI()):
                pass

    assert "absent.yaml" in str(exc.value)
    init_db.assert_not_called()
