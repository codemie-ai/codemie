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

"""The standalone stack is CodeMie plus PostgreSQL; CLI Analytics stores into that PostgreSQL."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml
from sqlalchemy.engine import make_url

from codemie.configs.config import Config
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings

STANDALONE_DIR = Path(__file__).resolve().parents[3] / "standalone"
COMPOSE_FILE = STANDALONE_DIR / "docker-compose.standalone.yml"
OPERATOR_FILES = (COMPOSE_FILE, STANDALONE_DIR / ".env.standalone.example", STANDALONE_DIR / "README.md")
REMOVED_ARCHITECTURE = ("clickhouse", "otelcollector", "standalone-analytics", "config/otel", "--profile")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def test_default_stack_is_codemie_and_postgres_without_profiles(compose):
    assert set(compose["services"]) == {"codemie", "postgres"}
    assert not any("profiles" in service for service in compose["services"].values())
    assert set(compose["volumes"]) == {"postgres_data", "codemie_storage", "codemie_repos"}


@pytest.mark.parametrize("path", OPERATOR_FILES, ids=lambda p: p.name)
def test_operator_files_do_not_mention_the_removed_analytics_architecture(path):
    text = path.read_text(encoding="utf-8").lower()

    assert [token for token in REMOVED_ARCHITECTURE if token in text] == []


def test_cli_analytics_uses_the_compose_postgres_through_pg_url(compose):
    env = dict(entry.split("=", 1) for entry in compose["services"]["codemie"]["environment"])
    postgres_env = dict(entry.split("=", 1) for entry in compose["services"]["postgres"]["environment"])

    settings = AnalyticsPgSettings.from_config(Config(PG_URL=env["PG_URL"], CLI_ANALYTICS_PG_URL=""))

    target = make_url(settings.dsn)
    assert (target.host, target.database, target.username) == (
        "postgres",
        postgres_env["POSTGRES_DB"],
        postgres_env["POSTGRES_USER"],
    )
    assert "CLI_ANALYTICS_PG_URL" not in env


STANDALONE_ENV_KEYS = ("STANDALONE", "ELASTIC_URL", "MERMAID_SERVER_URL", "MCP_CONNECT_URL", "REDIS_HOST")


def test_dockerfile_sets_standalone_and_blanks_external_services():
    text = (STANDALONE_DIR / "Dockerfile").read_text(encoding="utf-8")

    assert "STANDALONE=true" in text
    for key in STANDALONE_ENV_KEYS[1:]:
        assert re.search(rf"\b{key}=(\s|$|\\)", text), key


def test_image_defaults_email_verification_off_and_compose_does_not_override_it(compose):
    dockerfile = (STANDALONE_DIR / "Dockerfile").read_text(encoding="utf-8")
    compose_env_keys = {e.split("=", 1)[0] for e in compose["services"]["codemie"]["environment"]}

    assert len(re.findall(r"^ENV EMAIL_VERIFICATION_ENABLED=false$", dockerfile, re.M)) == 1
    assert "EMAIL_VERIFICATION_ENABLED" not in compose_env_keys


def test_compose_and_env_example_do_not_set_standalone_keys(compose):
    keys = {e.split("=", 1)[0] for e in compose["services"]["codemie"]["environment"]}
    example = (STANDALONE_DIR / ".env.standalone.example").read_text(encoding="utf-8")

    assert keys.isdisjoint(STANDALONE_ENV_KEYS)
    assert not [k for k in STANDALONE_ENV_KEYS if re.search(rf"^\s*#?\s*{k}=", example, re.M)]


def test_env_example_warns_placeholders_count_as_configured():
    example = (STANDALONE_DIR / ".env.standalone.example").read_text(encoding="utf-8")

    assert re.search(r"non-empty.*configured.*placeholder", example, re.I | re.S)


# Mirrors the `defaults` dict in standalone/docker/entrypoint.sh. Adding or removing an entrypoint
# default requires updating this dict in the same change.
EXPECTED_CONFIG_JS_DEFAULTS = {
    "VITE_API_URL": "/api",
    "VITE_ENV": "local",
    "VITE_APP_VERSION": "",
    "VITE_BANNER_MESSAGE": "",
    "VITE_BANNER_LINK_LABEL": "",
    "VITE_BANNER_LINK_ROUTE": "",
    "VITE_CAN_SWITCH_DESIGN": "",
    "VITE_SHOW_ALL_PROJECTS": "false",
    "VITE_IS_EXTERNAL_LOGIN": "false",
    "VITE_ENABLE_BUDGET_MANAGEMENT": "false",
    "VITE_MCP_AUTH_ORIGIN": "http://localhost:8080",
}


def _entrypoint_heredoc() -> str:
    text = (STANDALONE_DIR / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    match = re.search(r"python3 - <<'EOF'\n(.*?)\nEOF\n", text, re.S)
    assert match, "config.js heredoc not found"
    body = match.group(1)
    ast.parse(body)
    return body


def _entrypoint_defaults() -> dict:
    body = _entrypoint_heredoc()
    match = re.search(r"^defaults = (\{.*?^\})", body, re.S | re.M)
    assert match, "defaults dict not found"
    return ast.literal_eval(match.group(1))


def test_entrypoint_config_js_drops_removed_ui_flags():
    defaults = _entrypoint_defaults()

    assert "VITE_ENABLE_USER_MANAGEMENT" not in defaults
    assert "VITE_IDP_PROVIDER" not in defaults


def test_entrypoint_config_js_keeps_other_keys_and_fallback_logic():
    assert _entrypoint_defaults() == EXPECTED_CONFIG_JS_DEFAULTS
    assert 'fallback = key[len("VITE_"):]' in _entrypoint_heredoc()


def test_env_example_disables_email_verification_once_uncommented():
    example = (STANDALONE_DIR / ".env.standalone.example").read_text(encoding="utf-8")

    assert len(re.findall(r"^EMAIL_VERIFICATION_ENABLED=false$", example, re.M)) == 1
