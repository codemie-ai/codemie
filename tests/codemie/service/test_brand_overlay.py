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

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from codemie.configs.customer_config import Component, ComponentSetting
from codemie.service import customer_config_service as svc

BRAND_LINKS = {
    "customerSupport": {"name": "Acme Help Desk", "url": "https://help.acme.example/"},
    "userGuide": {"name": "Acme Docs", "url": "https://docs.acme.example/"},
}


def _component(id_: str, name: str, url: str, enabled: bool = True) -> Component:
    return Component(id=id_, settings=ComponentSetting(enabled=enabled, name=name, url=url))


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    monkeypatch.setattr(svc.config, "CUSTOMER_CONFIG_CACHE_TTL_SECONDS", 0)
    svc.override_cache.invalidate()
    svc._brand_links_cache = None
    svc._brand_links_checked_at = 0.0
    yield
    svc.override_cache.invalidate()
    svc._brand_links_cache = None
    svc._brand_links_checked_at = 0.0


async def _resolve(components: list[Component], brand_links: dict) -> list[Component]:
    with (
        patch.object(svc, "_load_brand_links", return_value=brand_links),
        patch.object(svc.override_cache, "get", new=AsyncMock(return_value={})),
        patch("codemie.configs.component_resolution.resolve_all", return_value=components),
    ):
        return await svc.resolve_components()


@pytest.mark.asyncio
async def test_brand_overlay_replaces_name_and_url():
    components = [
        _component("customerSupport", "Customer Support", "https://support.example/"),
        _component("userGuide", "Documentation", "https://docs.example/"),
    ]

    result = {c.id: c for c in await _resolve(components, BRAND_LINKS)}

    assert result["customerSupport"].settings.name == "Acme Help Desk"
    assert result["customerSupport"].settings.url == "https://help.acme.example/"
    assert result["userGuide"].settings.name == "Acme Docs"
    assert result["userGuide"].settings.url == "https://docs.acme.example/"


@pytest.mark.asyncio
async def test_brand_overlay_leaves_enabled_and_other_fields_unchanged():
    components = [_component("customerSupport", "Customer Support", "https://support.example/")]
    components[0].settings.availableForExternal = False

    result = await _resolve(components, BRAND_LINKS)

    assert result[0].settings.enabled is True
    assert result[0].settings.availableForExternal is False


@pytest.mark.asyncio
async def test_brand_overlay_does_not_enable_a_disabled_component():
    components = [_component("customerSupport", "Customer Support", "https://support.example/", enabled=False)]

    result = await _resolve(components, BRAND_LINKS)

    assert result == []


@pytest.mark.asyncio
async def test_brand_overlay_ignores_components_without_a_brand_link():
    components = [_component("userSurvey", "Survey", "https://survey.example/")]

    result = await _resolve(components, BRAND_LINKS)

    assert result[0].settings.name == "Survey"
    assert result[0].settings.url == "https://survey.example/"


@pytest.mark.asyncio
async def test_brand_overlay_absent_serves_defaults():
    components = [_component("customerSupport", "Customer Support", "https://support.example/")]

    result = await _resolve(components, {})

    assert result[0].settings.name == "Customer Support"
    assert result[0].settings.url == "https://support.example/"


@pytest.mark.asyncio
async def test_brand_overlay_overlays_only_the_keys_the_link_carries():
    components = [_component("customerSupport", "Customer Support", "https://support.example/")]

    result = await _resolve(components, {"customerSupport": {"name": "Acme Help Desk"}})

    assert result[0].settings.name == "Acme Help Desk"
    assert result[0].settings.url == "https://support.example/"


def test_load_brand_links_reads_links_from_the_configured_path(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    brand_file.write_text("links:\n  userGuide:\n    name: Acme Docs\n    url: https://docs.acme.example/\n")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))

    assert svc._load_brand_links() == {"userGuide": {"name": "Acme Docs", "url": "https://docs.acme.example/"}}


def test_load_brand_links_returns_empty_when_file_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "missing.yaml"))

    assert svc._load_brand_links() == {}


def test_load_brand_links_returns_empty_when_file_is_malformed(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    brand_file.write_text("links: [unclosed")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))

    assert svc._load_brand_links() == {}


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "javascript:alert(1)",
        "  JavaScript:alert(1)",
        "java\tscript:alert(1)",
        "java&#115;cript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
    ],
)
def test_clean_brand_links_drops_url_with_scripting_scheme(unsafe_url):
    cleaned = svc._clean_brand_links({"customerSupport": {"name": "Acme Help Desk", "url": unsafe_url}})

    assert cleaned == {"customerSupport": {"name": "Acme Help Desk"}}


def test_clean_brand_links_drops_name_with_scripting_scheme():
    cleaned = svc._clean_brand_links({"customerSupport": {"name": "javascript:alert(1)", "url": "https://a.example/"}})

    assert cleaned == {"customerSupport": {"url": "https://a.example/"}}


@pytest.mark.asyncio
async def test_brand_value_wins_over_db_override_for_the_same_field():
    from codemie.configs import component_resolution

    yaml_components = [_component("customerSupport", "Customer Support", "https://support.example/")]
    component_resolution.publish_snapshot({"customerSupport": {"name": "Admin Name", "url": "https://admin.example/"}})
    try:
        with (
            patch.object(svc, "customer_config") as mock_config,
            patch.object(svc.override_cache, "get", new=AsyncMock(return_value={})),
            patch.object(svc, "_load_brand_links", return_value=BRAND_LINKS),
        ):
            mock_config.components = yaml_components
            mock_config.get_runtime_components.return_value = []
            result = await svc.resolve_components()
    finally:
        component_resolution.clear_snapshot()

    assert result[0].settings.url == "https://help.acme.example/"
    assert result[0].settings.name == "Acme Help Desk"


def _warnings(mock_logger) -> str:
    return " ".join(str(call.args[0]) for call in mock_logger.warning.call_args_list)


def _clean(links: dict) -> tuple[dict, str]:
    with patch.object(svc, "logger") as mock_logger:
        cleaned = svc._clean_brand_links(links)
    return cleaned, _warnings(mock_logger)


def test_clean_brand_links_warns_about_unknown_component_id():
    cleaned, warnings = _clean({"noSuchComponent": {"name": "X"}})

    assert cleaned == {}
    assert "noSuchComponent" in warnings


def test_clean_brand_links_warns_about_link_entry_that_is_not_a_dict():
    cleaned, warnings = _clean({"customerSupport": "https://x.example/"})

    assert cleaned == {}
    assert "not an object" in warnings
    assert "customerSupport" in warnings


@pytest.mark.parametrize("field", ["name", "url"])
def test_clean_brand_links_warns_about_non_string_value(field):
    cleaned, warnings = _clean({"customerSupport": {field: 42}})

    assert cleaned == {}
    assert "not text" in warnings
    assert field in warnings


@pytest.mark.parametrize("field", ["name", "url"])
@pytest.mark.parametrize("blank", ["", "   "])
def test_clean_brand_links_drops_blank_value_and_keeps_the_other(field, blank):
    other = "url" if field == "name" else "name"

    cleaned, warnings = _clean({"customerSupport": {field: blank, other: "Acme"}})

    assert cleaned == {"customerSupport": {other: "Acme"}}
    assert "blank" in warnings


@pytest.mark.parametrize(("field", "limit"), [("name", 100), ("url", 2000)])
def test_clean_brand_links_drops_value_over_the_limit(field, limit):
    cleaned, warnings = _clean({"customerSupport": {field: "a" * (limit + 1)}})
    kept, _ = _clean({"customerSupport": {field: "a" * limit}})

    assert cleaned == {}
    assert "too long" in warnings
    assert kept == {"customerSupport": {field: "a" * limit}}


def test_load_brand_links_warns_when_links_is_not_a_dict(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    brand_file.write_text("links:\n  - userGuide\n")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))

    with patch.object(svc, "logger") as mock_logger:
        assert svc._load_brand_links() == {}

    assert "not an object" in _warnings(mock_logger)


@pytest.mark.parametrize("env_value", [None, ""])
def test_brand_path_resolver_is_shared_and_ignores_an_empty_variable(monkeypatch, env_value):
    from codemie.service.email_brand import loader

    if env_value is None:
        monkeypatch.delenv("BRAND_CONFIG_PATH", raising=False)
    else:
        monkeypatch.setenv("BRAND_CONFIG_PATH", env_value)

    assert svc.brand_config_path is loader.brand_config_path
    assert loader.brand_config_path() == Path(loader.DEFAULT_CONFIG_PATH)


def _write_links(path, name: str) -> None:
    path.write_text(f"links:\n  userGuide:\n    name: {name}\n    url: https://docs.acme.example/\n")


def test_load_brand_links_cache_hit_does_not_reparse(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    _write_links(brand_file, "Acme Docs")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))

    with patch.object(svc.yaml, "safe_load", wraps=svc.yaml.safe_load) as parse:
        first = svc._load_brand_links()
        second = svc._load_brand_links()

    assert first == second == {"userGuide": {"name": "Acme Docs", "url": "https://docs.acme.example/"}}
    assert parse.call_count == 1


def test_load_brand_links_reparses_when_file_changes(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    _write_links(brand_file, "Acme Docs")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    assert svc._load_brand_links()["userGuide"]["name"] == "Acme Docs"

    _write_links(brand_file, "Other Docs")  # different size and mtime

    assert svc._load_brand_links()["userGuide"]["name"] == "Other Docs"


def test_load_brand_links_reparses_when_only_mtime_changes(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    _write_links(brand_file, "Acme Docs")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    with patch.object(svc.yaml, "safe_load", wraps=svc.yaml.safe_load) as parse:
        svc._load_brand_links()
        stat = brand_file.stat()
        os.utime(brand_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        svc._load_brand_links()
    assert parse.call_count == 2


def test_load_brand_links_reparses_when_env_path_changes(tmp_path, monkeypatch):
    first_file = tmp_path / "a.yaml"
    second_file = tmp_path / "b.yaml"
    _write_links(first_file, "First")
    _write_links(second_file, "Second")

    monkeypatch.setenv("BRAND_CONFIG_PATH", str(first_file))
    assert svc._load_brand_links()["userGuide"]["name"] == "First"
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(second_file))
    assert svc._load_brand_links()["userGuide"]["name"] == "Second"


def test_load_brand_links_missing_file_after_cached_read_returns_empty(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    _write_links(brand_file, "Acme Docs")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    assert svc._load_brand_links()
    brand_file.unlink()

    assert svc._load_brand_links() == {}


def test_load_brand_links_invalid_file_is_parsed_and_logged_once_per_version(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    brand_file.write_text("links: [unclosed")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    with (
        patch.object(svc.yaml, "safe_load", wraps=svc.yaml.safe_load) as parse,
        patch.object(svc, "logger") as mock_logger,
    ):
        assert svc._load_brand_links() == {}
        assert svc._load_brand_links() == {}
    assert parse.call_count == 1
    assert mock_logger.warning.call_count == 1


def test_load_brand_links_picks_up_a_fixed_file_after_a_broken_one(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    brand_file.write_text("links: [unclosed")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    assert svc._load_brand_links() == {}

    _write_links(brand_file, "Acme Docs")

    assert svc._load_brand_links()["userGuide"]["name"] == "Acme Docs"


def test_load_brand_links_does_not_touch_the_filesystem_within_the_ttl(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.yaml"
    _write_links(brand_file, "Acme Docs")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(brand_file))
    monkeypatch.setattr(svc.config, "CUSTOMER_CONFIG_CACHE_TTL_SECONDS", 60)
    svc._load_brand_links()

    with patch.object(Path, "stat", side_effect=AssertionError("stat called within the TTL")):
        assert svc._load_brand_links()["userGuide"]["name"] == "Acme Docs"


def test_load_brand_links_absent_file_is_cached_and_not_a_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with patch.object(svc, "logger") as mock_logger:
        assert svc._load_brand_links() == {}

    mock_logger.warning.assert_not_called()
    assert svc._brand_links_cache is not None
