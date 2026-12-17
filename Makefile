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

install:
	poetry install

install-enterprise:
	poetry install -E enterprise --sync

install-oss:
	poetry install --sync

# Regenerates the Substrate gRPC stubs from the vendored proto (Substrate v1.0.0). Run after changing ateapi.proto
# or the grpcio-tools pin; tests/codemie/service/codeminions/sandbox/substrate/test_stub_regeneration.py fails when the stubs are stale.
substrate-stubs:
	poetry run python -m grpc_tools.protoc -I src \
	    --python_out=src --pyi_out=src --grpc_python_out=src \
	    src/codemie/service/codeminions/sandbox/substrate/ateapi/v1/ateapi.proto

# Vendors the CodeMinions runtime contract from a runtime checkout (CONTRACT_SRC = its contract/ folder) and rewrites PIN.
# tests/codemie/clients/codeminions_contract/test_contract_pin.py fails when the vendored files drift from PIN.
codeminions-contract:
	poetry run python scripts/codeminions_contract_sync.py $(CONTRACT_SRC) src/codemie/clients/codeminions_contract

install-hooks:
	poetry run pre-commit install --hook-type pre-commit --hook-type commit-msg --hook-type pre-push

build:
	poetry build

test:
	poetry run pytest tests/

# Runs the PostgreSQL-only tests (migrations, repository SQL), which skip themselves without HOSTED_TEST_DATABASE_URL.
# Fails instead of skipping when it is unset. PG_TESTS narrows the run (default: all of tests/); -n 0 avoids the
# parallel table-creation race on a fresh database.
PG_TESTS ?= tests/
test-pg:
	@test -n "$$HOSTED_TEST_DATABASE_URL" || { echo "test-pg: set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database"; exit 1; }
	poetry run pytest -n 0 $(PG_TESTS)

COMPOSE ?= $(shell docker compose version >/dev/null 2>&1 && echo "docker compose" || echo docker-compose)
ACS_COMPOSE = $(COMPOSE) --profile test
ACS_PG ?= auto

test-acs:
	@url="$$ACS_TEST_PG_URL"; \
	if [ -z "$$url" ] && [ "$(ACS_PG)" != "container" ]; then \
	  url="$$(poetry run python tests/codemie_acs/dev_server.py)"; \
	fi; \
	if [ -z "$$url" ]; then \
	  if [ "$(COMPOSE)" = "docker-compose" ]; then \
	    compose_version="$$(docker-compose version --short 2>/dev/null | sed 's/^v//')"; \
	    if [ -z "$$compose_version" ] || [ "$$(printf '%s\n2.1.0\n' "$$compose_version" | sort -V | head -n1)" != "2.1.0" ]; then \
	      echo "make test-acs needs the docker compose plugin or docker-compose 2.1+ (found: $${compose_version:-none}); install one or set ACS_TEST_PG_URL" >&2; \
	      exit 1; \
	    fi; \
	  fi; \
	  $(ACS_COMPOSE) up -d --wait postgres-test >/dev/null || exit 1; \
	  url="postgresql://postgres:postgres@$$($(ACS_COMPOSE) port postgres-test 5432)/postgres"; \
	fi; \
	ACS_TEST_PG_URL="$$url" poetry run pytest -c pytest-acs.ini --cov --cov-report=xml:coverage-acs.xml

test-acs-db-stop:
	@$(ACS_COMPOSE) stop postgres-test

# Fails when the Alembic migration history has more than one head (also against what origin/main brings in).
check-alembic:
	python scripts/check_alembic_heads.py --merge-with origin/main

# Fails when poetry.lock does not match pyproject.toml (Poetry's own `poetry check --lock`); fix with `poetry lock`.
check-deps:
	python scripts/check_poetry_lock.py

# Fails on new strict ruff issues (C901,B,SIM,PL,RET,ARG,PTH,UP,S) in the Python files changed since the merge base
# with origin/main; tests are skipped and issues the files already had are not counted.
ruff-changed:
	poetry run python scripts/check_ruff_changed.py --base origin/main

# Fails when an import breaks a boundary declared in .importlinter (the codemie_integrations core, CodeMinion / assistant).
lint-imports:
	poetry run lint-imports --config .importlinter

ruff: lint-imports
	poetry run ruff format
	poetry run ruff check --fix
	poetry run ruff check

ruff-format:
	poetry run ruff format

ruff-fix:
	poetry run ruff check --fix

license:
	poetry run python scripts/license_headers/check_license_headers.py --fix $(FILE)
	poetry run python scripts/license_headers/check_license_headers.py --check $(FILE)

license-check:
	poetry run python scripts/license_headers/check_license_headers.py --check --quiet $(FILE)

license-fix:
	poetry run python scripts/license_headers/check_license_headers.py --fix $(FILE)

gitleaks:
	docker run --rm -v "./:/workspace" ghcr.io/gitleaks/gitleaks:v8.30.1 \
	    dir --no-banner --verbose --redact --config=/workspace/.gitleaks.toml /workspace

verify: ruff license gitleaks test

coverage:
	poetry run pytest tests/ -W ignore::DeprecationWarning --cov --cov-report=html

import-katas:
	@echo "Importing AI Katas from GitHub..."
	poetry run import-katas

sonar-local:
	@node scripts/sonar/run-local-sonar.js

run:
	poetry run uvicorn codemie.rest_api.main:app --host=0.0.0.0 --port=8080 --reload --reload-dir src

# Local two-pod stack with workflow recovery (project codemie-mp). Guide: docker/multipod/README.md
multipod-up:
	@if [ -z "$$GITBUD_TOKEN" ]; then \
	    echo "GITBUD_TOKEN is not set (try: export GITBUD_TOKEN=\$$(glab config get token --host gitbud.epam.com))" >&2; \
	    exit 1; \
	fi
	@[ -f .env ] || { echo ".env is missing (see docker/multipod/README.md)" >&2; exit 1; }
	docker build --build-arg INSTALL_ENTERPRISE=false -t codemie-mp-base:local .
	docker compose -f docker-compose.multipod.yml -p codemie-mp up -d --build

multipod-down:
	docker compose -f docker-compose.multipod.yml -p codemie-mp down

# Local stand (Lima + kind): make codeminion-stand ARGS=up | doctor | status | down. See scripts/local-stand/README.md
codeminion-stand:
	@scripts/local-stand/codeminion-stand $(ARGS)

test-harness:
	uvx codemie-test-harness --sanity-api
