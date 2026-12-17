# CodeMie 🤖

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Website](https://img.shields.io/badge/website-codemie.ai-informational)](https://codemie.ai)
[![Docs](https://img.shields.io/badge/docs-docs.codemie.ai-informational)](https://docs.codemie.ai)

**Platform for AI-Native Delivery, Modernization, and Business.**

CodeMie is an open platform that lets teams build, orchestrate, and scale AI agents across the entire software lifecycle — from planning and coding to testing, deployment, and operations. It unites intelligent assistants, multi-agent workflows, deep integrations, and project knowledge in one system.

**What you can do with CodeMie:**

- 🚀 **AI-Native SDLC & Delivery** — Automate every phase of the software lifecycle: discovery, architecture, development, testing, and deployment with purpose-built AI agents.
- 🔄 **AI Migration & Modernization** — Migrate and modernize legacy systems and mainframes using AI-powered analysis, code exploration (AICE), and automated transformation workflows.
- 💼 **AI for Business & Operations** — Deploy AI agents across non-engineering functions such as finance, HR, sales, and support.

Key capabilities: multi-agent orchestration, rich data indexing (Git, Jira, Confluence, docs), deep integrations (MCP, AWS, Azure, GCP, Kubernetes), and a no-code Assistants Constructor.

**This repository — `codemie` — is the core backend component of the CodeMie platform.** It contains the FastAPI application, LangChain/LangGraph-based AI agents and orchestration, REST API, tool integrations, knowledge-base indexing (Git, Jira, Confluence), and all service-layer logic that powers the platform.

🌐 **Website:** [codemie.ai](https://codemie.ai)
📖 **Documentation:** [docs.codemie.ai](https://docs.codemie.ai)
🖥️ **CLI tool:** [codemie-code](https://github.com/codemie-ai/codemie-code)

## Quick Start

1. **Setup credentials** (see [Prerequisites & Setup](#prerequisites--setup))
2. **Configure local environment**: `cp -n .env.example .env`, then edit `.env` with your credentials
3. **Run with Docker**:
   ```bash
   docker compose up --build codemie postgres elasticsearch
   ```
4. **Access**: http://localhost:8080/docs

## Prerequisites & Setup

### Requirements

- `docker` (or compatible engine)
- `docker compose` (modern syntax)
- Python 3.12 (recommended), pip, [Poetry](https://python-poetry.org/)
- [Node.js](https://nodejs.org/) (via NVM), npm
- [Git](https://git-scm.com/)
- [Google Cloud SDK](https://cloud.google.com/sdk/docs/install) (gcloud CLI) - for authentication with GCP Artifact Registry
- [make](https://www.gnu.org/software/make/) (install via brew/choco if missing)

### Local Environment Variables

Copy the template and fill in your values — never commit `.env` to git:

```bash
cp -n .env.example .env   # no-op if .env already exists
```

Then open `.env` and set at minimum:

```env
# Azure OpenAI (required unless you switch to AWS or GCP model config)
AZURE_OPENAI_API_KEY="<your_api_key>"
AZURE_OPENAI_URL="https://your-azure-openai-endpoint.example.com"
```

Use `.env.local` for personal overrides that should never be shared with the team.
It is gitignored and loaded after `.env`, so its values take precedence.

For local startup, CodeMie needs:

- One configured model provider. For open source local setup, Azure is the simplest example:
  - `MODELS_ENV=azure`
  - `OPENAI_API_TYPE=azure`
  - `AZURE_OPENAI_API_KEY`
  - `AZURE_OPENAI_URL`

If you prefer another provider, use the matching model config under `config/llms/` such as `llm-aws-config.yaml` or `llm-gcp-config.yaml` and set `MODELS_ENV` accordingly.

For the full environment variable reference and descriptions, see the public docs:
https://docs.codemie.ai/admin/configuration/codemie/api-configuration

### Customer Configuration

Deployment-specific defaults for tool integrations (Jira, Confluence, Git, etc.) are configured in `config/customer/customer-config.yaml` under the `tool_defaults` section. This lets operators pre-fill URLs, set auth types, and configure other per-tool fields without code changes or rebuilds (a restart is required for changes to take effect).

Each tool entry ships commented-out examples. Uncomment and set the relevant keys for your deployment:

```yaml
tool_defaults:
  jira:
    url_placeholder: "URL, e.g. https://jira.example.com/"
    # url: "https://jira.example.com/"   # pre-fill URL for all users
    # cloud: false                        # true = Atlassian Cloud instance
```

All supported tools and their configurable fields are documented inline in the file.

## Running the Application

### Docker 🐳

#### Core stack:
```bash
docker compose up --build codemie postgres elasticsearch
```

#### Launch variants (`COMPOSE_PROFILES`)
`docker compose up` starts the base services only: postgres, elasticsearch, mermaid-server and k3s (a local Kubernetes for the code executor sandbox). Pick what else to start with `COMPOSE_PROFILES` in `.env` (see `.env.example`):

| Goal | `COMPOSE_PROFILES` |
|---|---|
| Base services only (run codemie locally) | not set |
| Base + codemie | `app` |
| Base + codemie + LiteLLM | `app,litellm` |
| Base + codemie + observability (jaeger, kibana, prometheus, grafana, pyroscope) | `app,observability` |
| Base + codemie + Headroom context-compression sidecar | `app,headroom` |
| Everything | `full` |

When codemie runs on the host, set `CODE_EXECUTOR_KUBECONFIG_PATH=./.kube-local/kubeconfig.yaml` so the code executor reaches k3s. With the `app` profile this is wired automatically. LiteLLM is only started by its profile; enable `LLM_PROXY_ENABLED` / `LLM_PROXY_MODE` in `.env` for codemie to use it. The Headroom sidecar is also started only by its profile (`headroom` or `full`): set `HEADROOM_PROXY_TOKEN` in `.env` (the sidecar exits without it), plus `HEADROOM_MODE=sidecar` and the `features:headroom` flag for codemie to use it.

**Full local stand** (UI, backend, sandbox and an agent turn on a Mac, via Lima and kind): see [scripts/local-stand/README.md](scripts/local-stand/README.md). It is separate from the docker-compose setup above.

**API Docs**: http://localhost:8080/docs

CLI analytics (OTel) data is stored in the same PostgreSQL and ingested by the API itself, so the core stack above is all it needs; no extra services or `.env` keys are required.

### Running Locally 🐍

#### Setup
1. Install poetry according to the [official guide](https://python-poetry.org/)
2. Install dependencies: `poetry install`
3. Start required services locally, for example: `docker compose up postgres elasticsearch`
4. Apply database migrations from `src/external/alembic`:
   ```bash
   cd src/external/alembic
   poetry run alembic upgrade head
   ```

#### Starting up
1. Navigate to src directory: `cd src/`
2. Run server: `poetry run uvicorn codemie.rest_api.main:app --host=0.0.0.0 --port=8080 --reload`
3. Up and running! 🔥 Check out `http://localhost:8080/docs`

Database migrations are managed with Alembic. For migration workflows, autogeneration, and conflict handling, see the [Alembic README](src/external/alembic/README.MD).

## Installation 🏢

### Local Development

```bash
# Install base dependencies
poetry install --sync
```

### Docker Build

```bash
docker build -t codemie:latest .
```

### Makefile Commands

- **Install deps**: `make install`
- **Install OSS**: `make install-oss` - Install base dependencies only (--sync)
- **Build**: `make build`
- **Run unit tests**: `make test`
- **Lint/format (ruff)**: `make ruff`
- **Substrate gRPC stubs**: `make substrate-stubs` - Regenerates `src/codemie/service/codeminions/sandbox/substrate/ateapi/v1/` from the vendored `ateapi.proto`; generated files are exempt from ruff, license headers, Sonar and coverage and are never edited by hand
- **License headers**: `make license` - Fix and verify Apache 2.0 license headers
- **Check license headers**: `make license-check` - Check for missing headers (CI mode)
- **Fix license headers**: `make license-fix` - Add missing license headers
- **Check the Poetry lock**: `make check-deps` - Fails when `poetry.lock` does not match `pyproject.toml` (`poetry check --lock`); fix with `poetry lock`. Also runs first in the KRCI review pipeline (task `changed-checks`) when `pyproject.toml` or `poetry.lock` changes
- **Strict ruff on changed files**: `make ruff-changed` - New issues of the strict rule set (C901, B, SIM, PL, RET, ARG, PTH, UP, S) in the Python files changed since the merge base with `origin/main`, tests skipped. Also runs first in the KRCI review pipeline (task `changed-checks`)
- **Scan for secrets**: `make gitleaks` - Run gitleaks in Docker to scan for hardcoded secrets
- **Run ALL checks + tests** (strictly needed before commit): `make verify` - Runs ruff, license-check, gitleaks, and tests
- **Run local SonarQube scan**: `make sonar-local` - Generates `coverage.xml`, runs the official `sonar-scanner` using the shared `.sonarlint/connectedMode.json` binding, and prints branch Sonar details automatically if the scan fails
- **Import AI Katas**: `make import-katas` - Clone and import AI katas from GitHub repository
- **Run sanity tests**: `make test-harness` - Runs sanity checks via `uvx codemie-test-harness --sanity`

### Git Hooks

Three hooks enforce quality gates at different points in the workflow:

| Hook | Trigger | What runs |
|---|---|---|
| `pre-commit` | `git commit` (fast) | `ruff format/check` on staged files + Apache 2.0 license header check |
| `commit-msg` | after writing commit message | Enforces `EPMCDME-<n>:` subject prefix |
| `pre-push` | `git push` | Always: Alembic migration heads check (`make check-alembic`). Opt-in: full `pytest` (excluding `tests/enterprise/`) + `make sonar-local` |

Install (one-time, after `poetry install`):
```bash
make install-hooks
# equivalent: poetry run pre-commit install --hook-type pre-commit --hook-type commit-msg --hook-type pre-push
```

Hook toggle:
- `pre-commit` and `commit-msg` run on every commit — no toggle, always active.
- `pre-push`: the Alembic migration heads check always runs and blocks a push whose migration history has more than one head (the same check runs first in the KRCI review pipeline, task `alembic-heads`, and stops the run when the MR merged with its target branch has more than one head; run it by hand with `make check-alembic`). The heavy part is opt-in (disabled by default to avoid blocking pushes while pre-existing test failures exist on main):
  - `CODEMIE_PREPUSH_ENABLED=false` (default) — pre-push hook is skipped
  - `CODEMIE_PREPUSH_ENABLED=true` — enables full pytest + sonar before every push
  - Add to `.env` (or `.env.local` for personal preference) or export in shell: `export CODEMIE_PREPUSH_ENABLED=true`

Commit flow (fast):
- `ruff format` + `ruff check --fix` on staged Python
- If files would change: lists changed files and blocks commit; stage and re-commit
- If no changes: `ruff check` + license headers; blocks commit on failures
- commit-msg: subject line must start with `EPMCDME-<n>:`; merge/revert/fixup!/squash! commits are bypassed automatically

Push flow (heavy):
- `pytest tests/ --ignore=tests/enterprise/` with coverage → `coverage.xml`
- `make sonar-local` reusing that coverage (no double test run)
- Nothing red reaches the remote

Manual:
- Run all hooks: `poetry run pre-commit run --all-files`
- Skip hooks for a single commit/push: `git commit --no-verify` / `git push --no-verify` (not recommended)

Troubleshooting:
- core.hooksPath set: `git config --unset-all core.hooksPath`; then `make install-hooks`
- Permission denied: `chmod +x scripts/git-hooks/pre_commit.sh scripts/git-hooks/pre_push.sh scripts/git-hooks/commit_msg.sh`; `git update-index --chmod=+x` each file

## Development

### Development Workflow

**Quick Reference**:
- Branch naming: `<TICKET-ID>_short-description`
- Commit format: `<TICKET-ID>: Short Description`
- Before commit: `make verify` (runs ruff, license-check, and tests)
- PR requirements: At least 1 approval, green CI pipeline
- Rerun pipeline: Comment `/recheck` on PR

### Testing 🧪

```bash
poetry run pytest tests/
```

Running the open-source version (without the `codemie-enterprise` optional extra installed)? Skip the tests that need it:
```bash
poetry run pytest tests/ --skip-enterprise
```

### Linting & Formatting 📝
#### Running Ruff

**Linting:**
```bash
poetry run ruff check
```

**Formatting:**
```bash
poetry run ruff format
```

### License Headers 📄

CodeMie uses Apache License 2.0 headers on all source files. Use these commands to manage license headers:

**Check for missing headers:**
```bash
make license-check                          # All files (CI-friendly)
make license-check FILE=path/to/file.py     # Single file
```

**Add missing headers:**
```bash
make license-fix                            # All files
make license-fix FILE=path/to/file.py       # Single file
```

**Fix and verify (recommended):**
```bash
make license                                # Fix then check all files
make license FILE=path/to/file.py           # Fix then check single file
```

**For CI pipelines:**
```bash
# Option 1: Direct command (quiet mode)
poetry run python scripts/license_headers/check_license_headers.py --check --quiet

# Option 2: Use verify target (includes ruff + license + tests)
make verify
```

The license checker:
- Automatically preserves shebangs, encoding declarations, and XML declarations
- Supports Python (`.py`) and Shell (`.sh`) files in `src/`, `scripts/`, and `tests/`
- Excludes auto-generated files, documentation, and infrastructure files
- Returns non-zero exit code if headers are missing (CI-friendly)

For more details, see [scripts/license_headers/README.md](scripts/license_headers/README.md).

### Local SonarQube Scan

Use this when you want a local pre-CI SonarQube check against the same remote project that JetBrains connected mode uses:

```bash
make sonar-local
```

This command:
- Reads the SonarQube server URL and project key from `.sonarlint/connectedMode.json`
- Reads the current git branch and sends it as `sonar.branch.name`
- Generates `coverage.xml` by running the test suite with coverage enabled
- Runs `sonar-scanner` and waits for the quality gate result

Requirements:
- `SONAR_TOKEN` must be set in your environment
- `poetry` and `sonar-scanner` must be available on your `PATH`
- Install the official SonarScanner CLI before running this command
- The repository must be on a named git branch, or `SONAR_BRANCH_NAME` must be set explicitly

Behavior:
- If `SONAR_TOKEN` is missing, the command prints a clear skip message and exits successfully
- If the configured SonarQube server is unreachable, the command prints a clear skip message and exits successfully
- Test failures, invalid Sonar credentials, and Sonar quality gate failures still fail the command

This same command is also executed by the repo pre-push hook after pytest passes.

### Tools (`src/codemie_tools/`)

All CodeMie tools are co-located in this repo under `src/codemie_tools/`. There is no separate
external package — tools are developed and shipped as part of the core repository.

#### Architecture

Two-layer design:
- **`src/codemie_tools/`** — foundational tool library: base classes (`CodeMieTool`, `BaseToolkit`,
  `DiscoverableToolkit`), all domain tool implementations, and `ToolMetadata` for SmartToolSelector
  discovery.
- **`src/codemie/agents/tools/`** — agent-facing toolkit layer: composes `codemie_tools` toolkits
  into `CodeToolkit`, `KBToolkit`, `IDEToolkit`, `PlatformToolkit`, `SkillTool`, and plugin tools.

#### Available Tool Categories

| Category | Path | Coverage |
|----------|------|----------|
| Base | `src/codemie_tools/base/` | `CodeMieTool`, `BaseToolkit`, `ToolMetadata`, utilities |
| Code | `src/codemie_tools/code/` | SonarQube, linter, AI-assisted code editing (diff-coder) |
| Cloud | `src/codemie_tools/cloud/` | AWS (S3, Bedrock, KMS), Azure (Blob, KeyVault), GCP (GCS, Vertex AI), Kubernetes |
| VCS / Git | `src/codemie_tools/core/vcs/` | GitHub, GitLab, Bitbucket, Azure DevOps Git |
| Project Management | `src/codemie_tools/core/project_management/` | Confluence, Jira |
| QA | `src/codemie_tools/qa/` | X-ray, Zephyr Scale |
| Data Management | `src/codemie_tools/data_management/` | Elasticsearch, SQL, file system, code executor |
| File Analysis | `src/codemie_tools/file_analysis/` | CSV, DOCX, PDF, PPTX, XLSX |
| Azure DevOps | `src/codemie_tools/azure_devops/` | Wiki, Work Items, Test Plans |
| Notifications | `src/codemie_tools/notification/` | Email, Telegram |
| ITSM | `src/codemie_tools/itsm/` | ServiceNow |
| Access Management | `src/codemie_tools/access_management/` | Keycloak |
| Research | `src/codemie_tools/research/` | Web research |
| Vision | `src/codemie_tools/vision/` | Image analysis |
| Open API | `src/codemie_tools/open_api/` | Generic REST/OpenAPI invocation |

#### Contributing to Tools

To add or modify a tool, work directly in `src/codemie_tools/`. For architecture patterns and step-by-step guides:
- `.ai-run/guides/agents/agent-tools.md` — base classes, execution flow, metadata
- `.ai-run/guides/agents/custom-tool-creation.md` — creating new tools
- `.ai-run/guides/agents/tool-overview.md` — SmartToolSelector and `DiscoverableToolkit`

## License Compliance

**Check licenses of production dependencies**:
```bash
poetry run pip-licenses --packages $(poetry show --only main | awk '{print $1}' | tr '\n' ' ')
```
This checks licenses only for production packages (excludes dev dependencies like `pytest`, etc.).

## Contributing

We welcome contributions! Please read our [Contributing Guide](CONTRIBUTING.md) and [Code of Conduct](CODE_OF_CONDUCT.md) before submitting a pull request.

## License

CodeMie is licensed under the [Apache License 2.0](LICENSE).
