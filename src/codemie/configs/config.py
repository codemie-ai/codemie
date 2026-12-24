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

import logging
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self

from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, computed_field, field_validator, model_validator
from pydantic_settings import SettingsConfigDict, BaseSettings

from codemie.service.activity.activity_taxonomy import ActivityDomain, EVENT_TAXONOMY, UserManagementEvent


class PredefinedBudgetConfig(BaseModel):
    """Full definition of a budget that is managed via configuration.

    Predefined budgets are force-created/updated at startup and cannot be
    modified through the API or UI — configuration is the source of truth.
    """

    budget_id: str
    name: str
    description: str | None = None
    soft_budget: float = 0.0
    max_budget: float
    budget_duration: str = "30d"
    budget_category: str  # "platform" | "cli" | "premium_models"


ENV_LOCAL = "local"
_CRON_DAILY_MIDNIGHT = "0 0 * * *"


def _lenient_int(value):
    """Return an int for a numeric string; keep any other value so that Config still loads."""
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return value
    return value


def _lenient_float(value):
    """Return a float for a numeric string; keep any other value so that Config still loads."""
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return value
    return value


# Recovery numbers may hold a non-number: the recovery bridge names the bad setting and keeps recovery off.
LenientInt = Annotated[int | str, BeforeValidator(_lenient_int)]
LenientFloat = Annotated[float | str, BeforeValidator(_lenient_float)]


class Config(BaseSettings):
    """
    Variables contained in this model will attempt to load from .env or environment and if variable is missing,
    it will throw exception.
    """

    APP_VERSION: str = "0.16.0"
    ENV: str = ENV_LOCAL
    MODELS_ENV: str = "dial"
    LOG_LEVEL: str = "INFO"
    CALLBACK_API_BASE_URL: str = "http://host.docker.internal:8080"
    API_ROOT_PATH: str = ""
    TIMEZONE: str = "UTC"

    OPENAI_API_TYPE: str = "azure"
    OPENAI_API_VERSION: str = "2025-04-01-preview"
    AZURE_OPENAI_API_KEY: str = ""
    AZURE_OPENAI_URL: str = ""
    AZURE_OPENAI_MAX_RETRIES: int = 5

    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MAX_RETRIES: int = 2

    IMAGE_GENERATION_MODEL: str = "gemini-3.1-flash-image"

    STT_API_URL: str = ""
    STT_API_KEY: str = ""
    STT_API_DEPLOYMENT_NAME: str = ""
    STT_MODEL_NAME: str = ""

    ELASTIC_URL: str = "http://localhost:9200"
    ELASTIC_PASSWORD: str = ""
    ELASTIC_USERNAME: str = ""
    ELASTIC_DATASOURCE_REPLICAS: int = 1

    RETRIEVAL_BACKEND: Literal["elasticsearch", "none"] = "elasticsearch"

    # Mermaid diagram rendering configuration
    MERMAID_SERVER_URL: str = "http://localhost:8082"  # URL of the local Mermaid rendering server
    MERMAID_SERVER_TIMEOUT: int = 50  # Timeout (in seconds) for requests to the Mermaid server
    MERMAID_USE_MERMAID_INC: bool = False  # Use Mermaid Inc. hosted service if True, otherwise use local server
    MERMAID_ENABLED: bool = True  # Publish Mermaid availability to the UI (standalone only; needs a renderer)

    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "postgres"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "password"

    PG_URL: str = ""
    PG_POOL_SIZE: int = 10
    # Connections the application pool may open above PG_POOL_SIZE (SQLAlchemy's default, now set explicitly so the
    # integration gateway's pool budget reads the same value).
    PG_MAX_OVERFLOW: int = Field(default=10, ge=0)
    DEFAULT_DB_SCHEMA: str = "codemie"

    # Hosted applications (EPMCDME-16001): static web apps that users upload and open from a separate
    # content domain. The customer-config feature `features:hostedApplications` turns them on; these
    # settings describe the deployment (hosted-applications/README.md).
    # Wildcard content domain on its own registrable domain, e.g. "apps-content.example.net".
    # Local development uses "apps.localhost:<backend port>" with ENV=local.
    HOSTED_APPS_CONTENT_DOMAIN: str = ""
    # At least 32 random characters. Signs launch tickets, viewing sessions and page cursors.
    HOSTED_APPS_CREDENTIAL_SECRET: str = ""
    # Absolute path of the volume shared by all API replicas, outside FILES_STORAGE_DIR.
    HOSTED_APPS_STORAGE_DIR: str = ""
    # Dedicated bucket for hosted applications when FILES_STORAGE_TYPE is aws or gcp.
    HOSTED_APPS_STORAGE_BUCKET: str = ""
    # S3 only: seconds S3 cleanup waits after a writer's lease ends, to cover clock skew between the
    # database, the pods and S3. Startup refuses S3 when the measured skew exceeds it.
    HOSTED_APPS_STORAGE_S3_GRACE_SECONDS: int = 30
    # Seconds between reconciliation sweeps that delete old orphaned objects from the hosted bucket.
    HOSTED_APPS_STORAGE_SWEEP_SECONDS: int = 3600
    # Longest time one sweep run spends walking the bucket before it saves its place and stops.
    HOSTED_APPS_STORAGE_SWEEP_BUDGET_SECONDS: int = 20
    # The private validator service (loopback in local development) and its key (at least 32 characters).
    HOSTED_APPS_VALIDATOR_URL: str = "http://127.0.0.1:8091"
    HOSTED_APPS_VALIDATOR_KEY: str = ""
    # DNS TXT record with the newest ClamAV daily signature version. The API checks it itself before it accepts a
    # validation done with signatures past the policy age; empty accepts no such validation.
    HOSTED_APPS_CLAMAV_UPSTREAM_RECORD: str = "current.cvd.clamav.net"
    # Storage per owner: every retained version, covers and uploads in progress.
    HOSTED_APPS_QUOTA_BYTES: int = Field(default=2147483648, ge=1048576)
    # Workspace sends one API process works on at once. A send holds its files and packed archive in memory until
    # it ends; further sends wait up to the queue time below, then are refused as busy.
    HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT: int = Field(default=2, ge=1)
    HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS: int = Field(default=30, ge=1)

    # CodeMinions sessions (EPMCDME-17375). The sandbox provider reads its own settings, not Config.
    # Sandbox provider that runs the sessions; empty means the default provider. An unknown name keeps CodeMinions
    # unavailable with a reason naming this setting.
    CODEMINIONS_SANDBOX_PROVIDER: str = ""

    # Integration gateway internal listener (EPMCDME-17376): mTLS ext_authz endpoint for agentgateway.
    # An empty host or port 0 keeps the listener stopped.
    INTEGRATION_GATEWAY_LISTENER_HOST: str = ""
    INTEGRATION_GATEWAY_LISTENER_PORT: int = Field(default=0, ge=0, le=65535)
    # Server certificate and key bundle (PEM) and the CA that signs the gateway's client certificate.
    INTEGRATION_GATEWAY_TLS_BUNDLE_PATH: str = ""
    INTEGRATION_GATEWAY_CLIENT_CA_PATH: str = ""
    # JSON list of {kind, issuer, jwks_uri|discovery_url} caller issuers; must not overlap JWKS_TRUSTED_ISSUERS.
    INTEGRATION_GATEWAY_CALLER_ISSUERS: str = ""
    # PEM CA bundle for the caller issuers' discovery and JWKS fetches. It replaces the default roots, so public roots
    # must be in the file if any issuer needs them. Read once at gateway start; empty means the default trust store.
    INTEGRATION_GATEWAY_CALLER_CA_PATH: str = ""
    # Concurrent decisions allowed. A decision uses at most one application-pool connection at a time (an approved
    # write: one app-pool plus one audit-pool connection). The gateway's app-pool budget (decisions, decision notes
    # and the fast lane's database workers) is `integration_gateway_app.app_pool_budget`; the listener warns when it
    # is not below PG_POOL_SIZE plus the pool's overflow.
    INTEGRATION_GATEWAY_MAX_IN_FLIGHT: int = Field(default=8, ge=1)
    # Concurrent fast-lane decisions (requests on a public host, customer config `public_host_groups`), a bound of their
    # own. A request finding the lane full waits up to INTEGRATION_GATEWAY_FAST_WAIT_MS for a slot, counted in the
    # decision budget, then gets 503; 0 refuses at once.
    INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT: int = Field(default=64, ge=1)
    INTEGRATION_GATEWAY_FAST_WAIT_MS: int = Field(default=200, ge=0)
    # Concurrent LLM calls on the gateway listener, streams included. The default is the LiteLLM proxy HTTP client's
    # own connection limit (httpx default max_connections=100, `enterprise.litellm.client`). An LLM call uses the app
    # pool only for short pre-stream checks, never during the stream, so this is not part of the app-pool budget. The
    # 503 a call gets past the bound is overload protection only, not a working limit.
    INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT: int = Field(default=100, ge=1)
    # Days to keep gateway audit rows; 0 keeps them forever.
    INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS: int = Field(default=365, ge=0, le=36500)
    # Days to keep fast-lane audit rows; 0 keeps them forever. It may not keep them longer than a non-zero
    # INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS; left unset, it is lowered to that value when that one is shorter.
    INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS: int = Field(default=30, ge=0, le=36500)
    # Deadline in seconds for one snapshot step before another caller may take it over.
    CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S: int = 300
    # Seconds a snapshot is kept for restore, continue and fork after it is taken (7 days).
    CODEMINIONS_RETENTION_S: int = 604800
    # Seconds a session may stay starting before it is failed (provisional).
    CODEMINIONS_START_DEADLINE_S: int = 1800
    # Seconds the host may take to load the agent (start it and have it answer) before the start fails; sent as
    # ``agent_load_timeout_s`` in ``session.start``. 1 to 3600; another value is replaced by 900 with a warning.
    CODEMINIONS_AGENT_LOAD_TIMEOUT_S: int = 900
    # Seconds a session may stay resuming before it is failed.
    CODEMINIONS_RESUME_DEADLINE_S: int = Field(default=900, ge=1)
    # Seconds a session in work may see no user or agent activity before it is suspended; 0 or less disables it.
    CODEMINIONS_IDLE_S: int = 900
    # Seconds between passes of the reconciliation loop.
    CODEMINIONS_RECONCILE_INTERVAL_S: int = 60
    # Seconds an actor or snapshot tag without a record is left alone before it counts as an orphan.
    CODEMINIONS_ORPHAN_GRACE_S: int = 600
    # Delete orphans (True) or only report them (False, the default).
    # Precondition for True: exactly one CodeMie database owns the sandbox scope. Actor names carry no installation
    # identity, so the brake does not protect a second installation sharing it: that installation's actors would
    # look like orphans and be deleted. Single-database installations must set CODEMINIONS_ORPHAN_DELETE=true
    # to keep orphan cleanup.
    CODEMINIONS_ORPHAN_DELETE: bool = False
    # Most orphans one pass may delete; more than this stops the pass as suspicious.
    CODEMINIONS_ORPHAN_BRAKE: int = 10
    # Seconds an owner lease lives without renewal, and the seconds between renewals and supervisor passes.
    CODEMINIONS_OWNER_TTL_S: int = 15
    CODEMINIONS_OWNER_RENEW_S: int = 5
    # Seconds shutdown waits for background snapshot steps before cancelling them. The whole stop budget (this drain
    # + 2 x CODEMINIONS_OWNER_RENEW_S + hosted-apps stop + uvicorn drain + the default-executor join of cancelled
    # steps' writes, each up to the pool timeout) must fit the pod grace period (~30 s by default); lower this
    # (15 is safer) until the real budget is measured.
    CODEMINIONS_SHUTDOWN_DRAIN_S: float = 20
    # Seconds the chat Stop (POST /v1/conversations/{id}/stop) waits for the session stop, its admission settle and
    # any sandbox delete or replace they start. Past it the request answers success (the stop intent is recorded) and
    # the stop finishes as a tracked background snapshot step.
    CODEMINIONS_CHAT_STOP_DEADLINE_S: float = 10
    # How long the answer to a question a session fell asleep on waits for the woken host to ask it again; past it the
    # answer goes as a message (the host's queue then runs it after the turn).
    CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S: float = 30
    CODEMINIONS_OWNER_SUPERVISOR_PERIOD_S: int = 5
    # Most sessions one process owns at once (measured polls stay below this; the router pool is 200).
    CODEMINIONS_OWNER_MAX_SESSIONS: int = 40
    # Attempts to route one stored event to its hook before it is parked.
    CODEMINIONS_OWNER_ROUTE_MAX_ATTEMPTS: int = 5
    # Most events requested in one page from the channel.
    CODEMINIONS_EVENTS_PAGE_MAX: int = 200
    # Most live (non-terminal) sessions one user may hold at once through the user API.
    CODEMINIONS_USER_LIVE_MAX: int = 3
    # Seconds between polls of the stored events by the user event stream.
    CODEMINIONS_EVENTS_POLL_S: float = 0.5
    # Most stored events one user event-stream scan reads.
    CODEMINIONS_EVENTS_SCAN_MAX: int = 1000
    # E4 egress of session.start: the gateway base URL (listener A-int) and the LLM base URL (listener A-llm).
    # Both are required; a session start is refused (503) while either is unset. `https` in production.
    # Changing either URL or its scheme strands sessions continued or restored within CODEMINIONS_RETENTION_S; start
    # them anew.
    CODEMINIONS_GATEWAY_BASE_URL: str = ""
    # `https` in production. Changing either URL or its scheme strands sessions continued or restored within
    # CODEMINIONS_RETENTION_S; start them anew.
    CODEMINIONS_LLM_BASE_URL: str = ""
    # `http` egress URLs only on a stand whose sandbox-to-gateway network is private; production keeps it off. With it
    # off, start, continue and restore answer 503 for an `http` URL and an error is logged at startup.
    # Release note: the stand sets the new allow-http setting before this build reaches it, and only where the
    # sandbox-to-gateway network is private to the stand; production leaves it off and uses `https` URLs.
    CODEMINIONS_ALLOW_HTTP_EGRESS: bool = False

    # Database batch operation limits
    # PostgreSQL has two relevant limits:
    # 1. Parameter limit: 32,767-65,535 parameters per query (varies by server config)
    # 2. Stack depth limit: 2048kB (can be exceeded with complex IN clauses)
    DB_INSERT_BATCH_SIZE: int = 1000  # Rows per INSERT batch (11 columns × 1000 = 11,000 params)
    DB_IN_CLAUSE_BATCH_SIZE: int = 500  # Items per IN clause in complex SELECT queries

    # Cloud IAM authentication for PostgreSQL (replaces static POSTGRES_PASSWORD)
    PG_IAM_AUTH_PROVIDER: Literal["", "gcp", "aws", "azure"] = ""
    # AWS RDS: region for auth token generation; falls back to AWS_DEFAULT_REGION when empty
    PG_AWS_RDS_REGION: str = ""

    PROJECT_ROOT: Path = Path(__file__).absolute().parents[1]
    LLM_TEMPLATES_ROOT: Path = Path(__file__).absolute().parents[3] / "config/llms"
    DATASOURCES_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/datasources"
    ASSISTANT_TEMPLATES_DIR: Path = Path(__file__).absolute().parents[3] / "config/templates/assistant"
    WORKFLOW_TEMPLATES_DIR: Path = Path(__file__).absolute().parents[3] / "config/templates/workflow"
    SKILL_TEMPLATES_DIR: Path = Path(__file__).absolute().parents[3] / "config/templates/skill"
    CUSTOMER_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/customer"
    BUDGETS_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/budgets"
    ASSISTANT_CATEGORIES_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/categories"
    KATA_TAGS_CONFIG_PATH: Path = Path(__file__).absolute().parents[3] / "config/categories/kata-tags.yaml"
    KATA_ROLES_CONFIG_PATH: Path = Path(__file__).absolute().parents[3] / "config/categories/kata-roles.yaml"
    SUBAGENTS_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/subagents"
    BUILTIN_SUBAGENTS_CONFIG_PATH: Path = SUBAGENTS_CONFIG_DIR / "subagents.yaml"
    KATAS_SOURCE_DIR: Path = Path(__file__).absolute().parents[3] / "config/katas"
    KATAS_REPO_URL: str = "https://github.com/codemie-ai/codemie-katas.git"
    KATAS_MAX_FILE_SIZE: int = 1 * 1024 * 1024  # 1 MB per file
    KATAS_MAX_YAML_SIZE: int = 100 * 1024  # 100 KB for YAML
    KATAS_MAX_MARKDOWN_SIZE: int = 1000 * 1024  # 1000 KB for Markdown
    KATAS_ALLOWED_EXTENSIONS: list[str] = [".yaml", ".yml", ".md"]  # Only these files are validated; images are ignored
    LEADERBOARD_FRAMEWORK_METADATA_PATH: Path = (
        Path(__file__).absolute().parents[3] / "config/leaderboard/framework_metadata.yaml"
    )
    # PEM used to authenticate Control Plane and encrypt its integration credentials.
    CONTROL_PLANE_PUBLIC_KEY_PATH: Path | None = None

    AUTHORIZED_APPS_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/authorized_applications"
    # Domains permitted to host authorized-application public_key_url JWKS/keys.
    # A URL host matches if it equals a listed domain or is a subdomain of one.
    # Empty list => reject all URL-based keys (only local public_key_path allowed).
    AUTHORIZED_APPS_ALLOWED_KEY_DOMAINS: list[str] = []
    PROVISIONING_CLIENTS_CONFIG_DIR: Path = Path(__file__).absolute().parents[3] / "config/provisioning_clients"
    INDEX_DUMPS_DIR: Path = Path(__file__).absolute().parents[3] / "config/index-dumps"
    ALEMBIC_MIGRATIONS_DIR: Path = Path(__file__).absolute().parents[2] / "external/alembic"
    ALEMBIC_INI_PATH: Path = Path(__file__).absolute().parents[2] / "external/alembic/alembic.ini"
    REPOS_LOCAL_DIR: str = "./codemie-repos"
    FILES_STORAGE_DIR: str = "./codemie-storage"
    FILES_STORAGE_TYPE: Literal["filesystem", "aws", "azure", "gcp"] = 'filesystem'
    FILES_STORAGE_MAX_UPLOAD_SIZE: int = 100 * 1024 * 1024  # 100 MB
    FILE_DATASOURCE_MAX_UPLOAD_COUNT: int = Field(default=10, gt=0)
    # Max input files accepted on one workflow run request.
    WORKFLOW_RUN_FILES_MAX_COUNT: int = Field(default=20, gt=0)
    RUN_ATTRIBUTES_MAX_KEYS: int = 4
    # Aggregate cap across all files in one upload request. The file-count limit above used to
    # be a de facto aggregate size cap (count x FILES_STORAGE_MAX_UPLOAD_SIZE); now that the
    # count is independently configurable, this restores that ceiling explicitly.
    FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE: int = 10 * FILES_STORAGE_MAX_UPLOAD_SIZE
    # Concurrent workers for FileDatasourceService.process_files_batch. Each worker holds a full
    # file's content (and, for ZIP archives, up to _ZIP_MAX_UNCOMPRESSED_BYTES of decompressed
    # content) resident in memory, so raising this trades peak RSS for upload throughput.
    FILE_DATASOURCE_UPLOAD_MAX_WORKERS: int = Field(default=3, gt=0)
    # Concurrent workers used to build subagent executors (custom and built-in) for ONE chat request.
    # Scope is per call, not global. 1 = serial. Each in-flight child build can load toolkits and start
    # MCP server subprocesses, so many simultaneous chats multiply to chats x workers concurrent builds
    # and can exhaust processes, the DB pool and MCP server limits. Lower it on constrained deployments.
    SUBAGENT_BUILD_MAX_WORKERS: int = Field(default=4, gt=0)
    IMAGE_INDEXING_MAX_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MB
    JIRA_COPY_MAX_ATTACHMENT_BYTES: int = -1
    JIRA_COPY_MAX_ATTACHMENTS: int = -1
    JIRA_ATTACHMENT_MAX_BYTES: int = 26214400  # 25 MB
    JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES: int = 104857600  # 100 MB
    FILES_STORAGE_GCP_REGION: str = "US"
    LLM_REQUEST_ADD_MARKDOWN_PROMPT: bool = True

    VERTEX_AI_ANTHROPIC_ENABLE_PROMPT_CACHE: bool = False

    ELASTIC_APPLICATION_INDEX: str = "applications"
    ELASTIC_GIT_REPO_INDEX: str = "repositories"
    ELASTIC_LOGS_INDEX: str = "logs-codemie-infra*"
    ELASTIC_METRICS_INDEX: str = "codemie_metrics_logs*"

    # Override customer attibution settings
    USAGE_ATTRIBUTION_ES_CONCURRENCY: int | None = None
    USAGE_ATTRIBUTION_ANALYSIS_TIMEOUT_SECONDS: int | None = None

    FEEDBACK_INDEX_NAME: str = "ca_feedback"
    BACKGROUND_TASKS_INDEX: str = "background_tasks"
    USER_CONVERSATION_INDEX: str = "codemie_raw_user_conversations"
    USER_CONVERSATION_FOLDER_INDEX: str = "codemie_conversation_folder"
    CONVERSATIONS_METRICS_INDEX: str = "codemie_conversation_metrics"
    SHARED_CONVERSATION_INDEX: str = "codemie_shared_conversations"
    CONVERSATION_HISTORY_UPSERT_NOOP_ENABLED: bool = False
    KZ_USERS_INDEX: str = "codemie_kz_users_data"
    ASSISTANTS_INDEX: str = "codemie_assistants"
    WORKFLOWS_INDEX: str = "workflows"
    SETTINGS_INDEX: str = "codemie_user_settings"
    USER_DATA_INDEX: str = "codemie_user_data"
    INDEX_STATUS_INDEX: str = "index_status"
    PROVIDERS_INDEX: str = "providers"
    WORKFLOW_EXECUTION_INDEX: str = "workflows_execution_history"
    WORKFLOW_EXECUTION_STATE_INDEX: str = "workflows_execution_states"
    WORKFLOW_EXECUTION_STATE_THOUGHTS_INDEX: str = "workflows_execution_state_thoughts"

    WORKFLOW_MAX_CONCURRENCY: int = 5
    WORKFLOW_DEFAULT_CONCURRENCY: int = 2

    SUBWORKFLOW_MAX_NESTING_DEPTH: int = 1
    SUBWORKFLOW_POOL_ENABLED: bool = True

    DATASOURCE_CONCURRENCY_LIMIT_ENABLED: bool = False
    MAX_CONCURRENT_DATASOURCE_INDEXING: int = 5
    DATASOURCE_QUEUE_TIMEOUT: int = 3600  # seconds; 0 disables the timeout
    DATASOURCE_REQUEST_TIMEOUT_SECONDS: int = 600

    # Analytics dashboard configuration
    ANALYTICS_DEFAULT_PAGE_SIZE: int = 20  # Default number of rows for analytics endpoints

    # Analytics ingest endpoints: the largest request body accepted
    ANALYTICS_INGEST_MAX_BODY_BYTES: int = 5_242_880

    # OTel CLI Analytics storage (codemie.repository.cli_analytics), written by the API directly.
    # Analytics database; empty means the application database (PG_URL / POSTGRES_*). Large installs
    # should point this at a separate database so vacuum, backups and I/O do not compete.
    CLI_ANALYTICS_PG_URL: str = ""
    CLI_ANALYTICS_PG_SCHEMA: str = Field(default="codemie_analytics", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    CLI_ANALYTICS_PG_POOL_SIZE: int = Field(default=8, ge=1)  # dedicated pool, never the application pool
    # Pool connections only ingest may take, and the connections each other lane may hold at once: heavy and light
    # dashboard requests, and the background jobs. Unset lanes default to heavy 3, light 2 and jobs 1 (less in a
    # small pool; a reserve that would leave no connection is cut to pool size minus 1); lanes set explicitly must add
    # up to at most pool size minus reserve, or the storage settings are refused.
    CLI_ANALYTICS_PG_INGEST_RESERVE: int = Field(default=2, ge=0)
    CLI_ANALYTICS_PG_HEAVY_SLOTS: int | None = Field(default=None, ge=1)
    CLI_ANALYTICS_PG_LIGHT_SLOTS: int | None = Field(default=None, ge=1)
    CLI_ANALYTICS_PG_JOBS_SLOTS: int | None = Field(default=None, ge=1)
    CLI_ANALYTICS_PG_STATEMENT_TIMEOUT_MS: int = Field(default=30_000, ge=1)
    CLI_ANALYTICS_PG_WORK_MEM: str = Field(default="32MB", pattern=r"^[0-9]+(kB|MB|GB)$")
    # An ingest request that cannot get a connection this fast gets 503 (the plugin retries)
    # instead of queueing past the plugin's 2 s hook timeout.
    CLI_ANALYTICS_PG_INGEST_ACQUIRE_TIMEOUT_MS: int = Field(default=1_000, ge=1)
    # Statements of one ingest request. Above the plugin's 2 s wait on purpose: a large spool (up to
    # the 5 MB body limit) takes seconds, and a lower limit would reject it on every re-send.
    CLI_ANALYTICS_PG_INGEST_STATEMENT_TIMEOUT_MS: int = Field(default=10_000, ge=1)
    CLI_ANALYTICS_RAW_RETENTION_DAYS: int = Field(default=90, ge=1)
    CLI_ANALYTICS_ROLLUP_RETENTION_DAYS: int = Field(default=365, ge=1)
    # 0 keeps the per-session tables (session_usage, session_usage_hourly, subagent_invocations,
    # session_dims) as before. Above 0, a whole session is purged once idle for this many days;
    # the value is checked against the raw retention when the storage settings are read.
    CLI_ANALYTICS_SESSION_RETENTION_DAYS: int = Field(default=0, ge=0)
    # Sessions per statement, beside the row cap.
    CLI_ANALYTICS_SESSION_PURGE_BATCH_SIZE: int = Field(default=5_000, ge=1)
    # Re-sent records are recognised and dropped for this many days after the record's own day, or
    # after its first delivery when it arrives later than that.
    CLI_ANALYTICS_DEDUP_RETENTION_DAYS: int = Field(default=14, ge=1)
    CLI_ANALYTICS_ROLLUP_REFRESH_SECONDS: int = Field(default=30, ge=1)  # dashboard freshness
    CLI_ANALYTICS_ROLLUP_BATCH_SIZE: int = Field(default=5_000, ge=1)
    CLI_ANALYTICS_PARTITION_PREMAKE_WEEKS: int = Field(default=4, ge=1)
    CLI_ANALYTICS_MAINTENANCE_INTERVAL_MINUTES: int = Field(default=60, ge=1)
    COHORT_MAX_SELECTION: int = Field(default=10_000, ge=1)  # max members of one custom cohort
    COHORT_CREATION_TIMEOUT_MINUTES: int = Field(default=15, ge=1)  # Creating older than this reads Failed
    # The Sessions list reads the stored sort keys unless more than this many sessions of the whole table lack a usable
    # stamp (the count is not bounded by the request's window); above it the request runs the per-session statements
    # over the whole window.
    CLI_ANALYTICS_SORT_KEYS_S_CAP: int = Field(default=5_000, ge=0)
    # Wall-clock budget of one dashboard request (/overview, /efficiency, /repositories, /tools, /users, /user-charts,
    # /cost), below the 600 s proxy-read-timeout.
    CLI_ANALYTICS_DASHBOARD_REQUEST_BUDGET_S: float = Field(default=540, gt=0)
    # Dashboard requests (the same seven routes) one pod runs at once; each holds a pooled connection for its whole
    # run, so the rest queue (the wait counts against the budget). 0: the lanes at their sizes. A value
    # above a lane's size is cut to it; it caps each lane, not their sum.
    CLI_ANALYTICS_DASHBOARD_MAX_CONCURRENT: int = Field(default=0, ge=0)
    # Seconds a dashboard request waits for its lane's slot and for a share of the pool before it gives up with a 504
    # (the pod is busy). A wait for a pooled connection of a store that cannot be reached stays a 503.
    CLI_ANALYTICS_DASHBOARD_ACQUIRE_TIMEOUT_S: float = Field(default=30, gt=0)
    # Seconds a /users, /user-charts or /cost answer is reused by the pod that computed it (identical requests that
    # arrive meanwhile share one computation). The default is the rollup refresh interval. 0 turns the cache off.
    CLI_ANALYTICS_DASHBOARD_CACHE_TTL_S: float = Field(default=30, ge=0)
    # The per-user start-day rollup that serves /users and /user-charts in seconds (EPMCDME-17051): a job keeps one
    # row per session start day and developer current, and a request whose filters it can express reads it instead
    # of pricing every session of the window; anything else, and any day it does not hold, takes the live statements.
    CLI_ANALYTICS_USER_ROLLUP_ENABLED: bool = True
    CLI_ANALYTICS_USER_ROLLUP_INTERVAL_S: int = Field(default=30, ge=5)
    CLI_ANALYTICS_USER_ROLLUP_DAYS: int = Field(default=90, ge=1)
    CLI_ANALYTICS_USER_ROLLUP_RUN_S: float = Field(default=25.0, gt=0)
    # A day whose sessions changed is rebuilt at most this often (a past day, ten times as rarely).
    CLI_ANALYTICS_USER_ROLLUP_MIN_REBUILD_S: int = Field(default=120, ge=0)
    # Seconds between the checks that the rollup of the last 30 days equals the live statements (a mismatch seen on two
    # consecutive runs is warned about and counted; the check writes nothing). Default 4 hours. 0 turns the check off.
    CLI_ANALYTICS_USER_ROLLUP_PARITY_S: int = Field(default=14400, ge=0)
    # Seconds one parity check may hold the one job slot, the wait for it included. Under the 30 s other jobs wait for
    # the slot, as the rollup job's run (CLI_ANALYTICS_USER_ROLLUP_RUN_S) is; held below half the freshness max age.
    CLI_ANALYTICS_USER_ROLLUP_PARITY_TIMEOUT_S: float = Field(default=25.0, gt=0)
    # Seconds between refreshes of the rollup answer for the last 7 and 30 days in memory (only while the rollup is in
    # use); 0 turns the warm-up off.
    CLI_ANALYTICS_USER_ROLLUP_WARM_S: int = Field(default=60, ge=0)

    INDEXES_PERMITTED_FOR_SEARCH: list[str] = [
        KZ_USERS_INDEX,
    ]

    IDP_PROVIDER: Literal[
        "keycloak",
        "local",
        "oidc",
        "entraid-oidc",
    ] = "local"
    KEYCLOAK_LOGOUT_URL: str = ""
    ADMIN_USER_ID: str = ""
    TEAMS_SERVICE_ACCOUNT_ID: str = "codemie-teams-bot"
    # User name of the one service account allowed to call /v1/idp-sync/ (and nothing else), e.g.
    # service-account-<client-id>. The caller must also have user_type=service_account.
    # Empty = API closed for everyone.
    IDP_SYNC_SERVICE_ACCOUNT_USERNAME: str = ""
    ADMIN_ROLE_NAME: str = "admin"

    # ===========================================
    # User Management
    # ===========================================
    USER_PROJECT_LIMIT: int = 3  # Max number of shared projects per user
    COST_CENTER_NAME_PATTERN: str = r"^[a-z0-9]+-[a-z0-9]+$"

    # ===========================================
    # Provisioning API
    # ===========================================
    PROVISIONING_API_ENABLED: bool = False

    # ===========================================
    # Admin Bootstrap
    # ===========================================
    SUPERADMIN_EMAIL: str = ""  # Auto-create SuperAdmin if set and none exists
    SUPERADMIN_PASSWORD: str = ""

    # ===========================================
    # Keycloak Migration
    # ===========================================
    # The identity provider owns users, platform admin and project membership, and a sync job writes them through
    # the management API.
    IDP_MANAGED_ENABLED: bool = False

    KEYCLOAK_MIGRATION_ENABLED: bool = False
    KEYCLOAK_ADMIN_URL: str = ""  # e.g. https://keycloak.example.com
    KEYCLOAK_ADMIN_REALM: str = ""  # realm to migrate, e.g. "codemie"
    KEYCLOAK_ADMIN_CLIENT_ID: str = ""  # service-account client ID
    KEYCLOAK_ADMIN_CLIENT_SECRET: str = ""  # service-account client secret
    KEYCLOAK_MIGRATION_BATCH_SIZE: int = 100  # users per page
    KEYCLOAK_MIGRATION_LOCK_TIMEOUT_MINUTES: int = 30  # stale lock threshold
    KEYCLOAK_MIGRATION_WAIT_INTERVAL_SECONDS: int = 5  # follower poll interval

    # ===========================================
    # JWT (RS256) for Local Authentication
    # ===========================================
    JWT_ALGORITHM: str = "RS256"
    JWT_EXPIRATION_HOURS: int = 24
    JWT_PRIVATE_KEY_PATH: str = ".keys/jwt_private.pem"
    JWT_PUBLIC_KEY_PATH: str = ".keys/jwt_public.pem"
    JWT_ISSUER: str = "codemie-local"  # Issuer claim for local JWTs

    # ===========================================
    # JWKS signature validation (Serrala integration)
    # ===========================================
    # Opt-in defence-in-depth: cryptographically verify inbound bearer JWTs
    # against the configured trusted issuers' JWKS endpoints before any IDP
    # claim extraction. Enable with JWKS_VALIDATION_ENABLED=true.
    JWKS_VALIDATION_ENABLED: bool = False
    # JSON list of {issuer, audience, jwks_uri?, discovery_url?} dicts.
    # Either jwks_uri or discovery_url must be set per entry.
    JWKS_TRUSTED_ISSUERS: str = ""
    JWKS_CACHE_TTL_SECONDS: int = 300
    JWKS_HTTP_TIMEOUT_SECONDS: float = 3.0
    JWKS_LEEWAY_SECONDS: int = 30

    # ===========================================
    # Cookie-Based Authentication (Local Auth)
    # ===========================================
    RATE_LIMIT_LOGIN: str = "5/15minutes"

    AUTH_COOKIE_NAME: str = "codemie_access_token"
    AUTH_COOKIE_HTTPONLY: bool = True  # Prevent JS access (XSS protection)
    AUTH_COOKIE_SECURE: bool = False  # Set True in production (HTTPS only)
    AUTH_COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"
    AUTH_COOKIE_PATH: str = "/"

    # Auth token cache — skips DB for repeated requests with the same token within TTL
    AUTH_TOKEN_CACHE_MAX_SIZE: int = 10000
    AUTH_TOKEN_CACHE_TTL: int = 30  # seconds

    # Budget assignment cache — skips DB for user→category→budget_id lookups
    BUDGET_ASSIGNMENT_CACHE_TTL: int = 60  # seconds
    BUDGET_ASSIGNMENT_CACHE_MAX_SIZE: int = 50000

    # Budget resolution cache — skips DB for project scope resolution per (project, category, user)
    BUDGET_RESOLUTION_CACHE_TTL: int = 60  # seconds
    BUDGET_RESOLUTION_CACHE_MAX_SIZE: int = 50000

    # ===========================================
    # Email Verification & Password Reset
    # ===========================================
    EMAIL_VERIFICATION_ENABLED: bool = True  # Enable/disable email verification for local auth
    BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED: bool = False  # Send email to notification_owner_email on soft limit
    BUDGET_SOFT_LIMIT_EMAIL_ENABLED: bool = False  # Allow email dispatch (UI/owner assignment still works when False)
    EMAIL_SMTP_HOST: str = ""
    EMAIL_SMTP_PORT: int = 587
    EMAIL_SMTP_USERNAME: str = ""
    EMAIL_SMTP_PASSWORD: str = ""
    EMAIL_FROM_ADDRESS: str = ""
    EMAIL_FROM_NAME: str = ""
    EMAIL_USE_TLS: bool = True
    FRONTEND_URL: str = "http://localhost:5173"  # For email links

    # ===========================================
    # Password Policy
    # ===========================================
    PASSWORD_MIN_LENGTH: int = 12  # Configurable minimum password length

    # Broker Token Exchange configuration (multi-hop token exchange)
    # Comma-separated lists for each hop in the token exchange chain
    # Example: "https://auth1.example.com,https://auth2.example.com"
    BROKER_TOKEN_URLS: str = ""  # Comma-separated base URLs for each broker hop
    BROKER_TOKEN_REALMS: str = ""  # Comma-separated realm names for each hop
    BROKER_TOKEN_BROKERS: str = ""  # Comma-separated broker identifiers for each hop
    BROKER_TOKEN_TIMEOUT: float = 5.0
    BROKER_AUTH_LOCATION_URL: str = ""  # Value for x-user-mcp-auth-location header on broker auth failures

    # OIDC Token Exchange configuration (RFC 8693)
    # Used when an MCP server requires an audience-scoped token via Keycloak token exchange
    # Example: TOKEN_EXCHANGE_URL="https://access.epam.com/auth/realms/plusx/protocol/openid-connect/token"
    TOKEN_EXCHANGE_URL: str = ""  # Keycloak/Okta token endpoint URL
    TOKEN_EXCHANGE_GRANT_TYPE: str = "urn:ietf:params:oauth:grant-type:token-exchange"
    TOKEN_EXCHANGE_CLIENT_ID: str = ""  # OAuth2 client ID
    TOKEN_EXCHANGE_CLIENT_SECRET: str = ""  # OAuth2 client secret
    TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE: str = "urn:ietf:params:oauth:token-type:access_token"
    TOKEN_EXCHANGE_TIMEOUT: float = 5.0
    # keycloak: credentials in request body (client_secret_post)
    # okta: credentials in Authorization header (client_secret_basic)
    TOKEN_EXCHANGE_SERVICE: str = "keycloak"

    # External user configuration
    EXTERNAL_USER_TYPE: str = "external"
    EXTERNAL_USER_ALLOWED_PROJECTS: list[str] = ["codemie"]

    GOOGLE_SEARCH_API_KEY: str = ""
    GOOGLE_SEARCH_CSE_ID: str = ""
    TAVILY_API_KEY: str = ""

    KUBERNETES_API_URL: str = ""
    KUBERNETES_API_TOKEN: str = ""

    TRIGGER_ENGINE_ENABLED: bool = False
    STALE_INDEXING_WATCHDOG_ENABLED: bool = False
    SCHEDULER_PROMPT_SIZE_LIMIT: int = 4000
    CRON_SCHEDULER_MAX_WORKERS: int = 20
    SCHEDULER_RUN_QUEUED_TIMEOUT: int = 900  # seconds; unclaimed manual run is failed after this
    SCHEDULER_RUN_MAX_DURATION: int = 21600  # seconds; any running run is failed after this

    ACTIVITY_EVENTS_ENABLED: bool = True
    # Default retention, in days, for domains without an entry in the maps below; 0 or negative keeps
    # those forever. It does not disable the maps: to keep everything, also set both maps to {}.
    ACTIVITY_EVENTS_RETENTION_DAYS: int = 90
    # Per-domain retention, in days; 0 means keep forever. Keys must be a known ActivityDomain value.
    ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN: dict[str, int] = {
        ActivityDomain.BUDGET_MANAGEMENT: 2555,
        ActivityDomain.USER_MANAGEMENT: 2555,
        ActivityDomain.PROJECT_MANAGEMENT: 2555,
    }
    # Per-event-type overrides, in days; 0 means keep forever. Keys must be a known EVENT_TAXONOMY event_type.
    # An event_type listed here is purged on its own schedule instead of its domain's.
    ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE: dict[str, int] = {
        UserManagementEvent.USER_LOGIN: 90,
        UserManagementEvent.USER_LOGOUT: 90,
    }

    NATS_PLUGIN_KEY_CHECK_ENABLED: bool = False
    NATS_SERVERS_URI: str = "nats://nats:4222"
    NATS_CLIENT_CONNECT_URI: str = ""
    NATS_USER: str = "codemie"
    NATS_PASSWORD: str = "codemie"
    NATS_SKIP_TLS_VERIFY: bool = False
    NATS_MAX_RECONNECT_ATTEMPTS: int = -1
    NATS_CONNECT_TIMEOUT: int = 5
    NATS_RECONNECT_TIME_WAIT: int = 10
    NATS_VERBOSE: bool = False
    NATS_MAX_OUTSTANDING_PINGS: int = 5  # Set Max Pings Outstanding to 5
    NATS_PING_INTERVAL: int = 120  # Set Ping Interval to 120 seconds
    NATS_PLUGIN_PING_TIMEOUT_SECONDS: int = 1
    NATS_PLUGIN_UPDATE_INTERVAL: int = 60
    NATS_PLUGIN_LIST_TIMEOUT_SECONDS: int = 15
    NATS_PLUGIN_MAX_VALIDATION_ATTEMPTS: int = 3
    NATS_PLUGIN_V2_ENABLED: bool = True
    NATS_PLUGIN_TOOL_TIMEOUT: int = 302
    NATS_CONNECTION_POOL_SIZE: int = 20  # Size of the NATS connection pool
    NATS_CONNECTION_POOL_MAX_AGE: int = 300  # Maximum age of connections in the pool in seconds
    NATS_CONNECTION_POOL_ACQUIRE_TIMEOUT: float = 10.0  # Timeout in seconds for acquiring a connection from the pool
    NATS_PLUGIN_EXECUTE_TIMEOUT: int = 302

    AZURE_SUBSCRIPTION_ID: str = ""
    AZURE_TENANT_ID: str = ""
    AZURE_CLIENT_ID: str = ""
    AZURE_CLIENT_SECRET: str = ""
    AZURE_KEY_VAULT_URL: str = ""  # Azure Key Vault URL
    AZURE_KEY_NAME: str = ""  # Azure Key Vault Key Name
    AZURE_STORAGE_CONNECTION_STRING: str = ""  # Azure Blob Storage configurations
    AZURE_STORAGE_ACCOUNT_NAME: str = ""  # Azure StorageAccount name

    AWS_KMS_KEY_ID: str = ""
    AWS_DEFAULT_REGION: str = ""  # Standard AWS region; fallback for AWS_S3_REGION and AWS_KMS_REGION when not set
    AWS_S3_REGION: str = ""
    AWS_S3_BUCKET_NAME: str = ""
    AWS_BEDROCK_MAX_RETRIES: int = 5
    AWS_BEDROCK_READ_TIMEOUT: int = 60000
    AWS_KMS_REGION: str = ""
    AWS_BEDROCK_REGION: str = ""

    # Accepts GCP service account key(additionally "base64 -w 0" encoded by a user)
    GCP_API_KEY: str = ""
    GOOGLE_PROJECT_ID: str = ""
    GOOGLE_REGION: str = ""

    # GCP KMS configuration specifics
    GOOGLE_KMS_PROJECT_ID: str = GOOGLE_PROJECT_ID
    GOOGLE_KMS_KEY_RING: str = "codemie"
    GOOGLE_KMS_CRYPTO_KEY: str = "codemie"
    GOOGLE_KMS_REGION: str = GOOGLE_REGION

    # GCP models configuration specifics
    GOOGLE_VERTEXAI_REGION: str = ""
    GOOGLE_CLAUDE_VERTEXAI_REGION: str = ""
    GOOGLE_VERTEXAI_MAX_RETRIES: int = 5

    # HashiCorp Vault configuration
    VAULT_URL: str = ""
    VAULT_TOKEN: str = ""
    VAULT_NAMESPACE: str = ""
    VAULT_TRANSIT_KEY_NAME: str = "codemie"
    VAULT_TRANSIT_MOUNT_POINT: str = "transit"

    ENCRYPTION_TYPE: str = "plain"

    STATE_IMPORT_DIR: str = "./state_import"
    STATE_IMPORT_ENABLED: bool = False
    CODEMIE_EXPORT_ROOT: str = "/app"
    THREAD_POOL_MAX_WORKERS: int = 20
    ASSISTANT_THREAD_POOL_MAX_WORKERS: int = 60
    ASSISTANT_CHAT_THREAD_POOL_MAX_WORKERS: int = Field(default=32, ge=1, le=256)
    CODEMIE_STORAGE_BUCKET_NAME: str = "codemie-global-storage"
    AZURE_SPEECH_REGION: str = ""
    AZURE_SPEECH_SERVICE_KEY: str = ""

    GITHUB_IDENTIFIERS: list[str] = ["github"]
    GITLAB_IDENTIFIERS: list[str] = ["gitlab"]
    BITBUCKET_IDENTIFIERS: list[str] = ["bitbucket"]
    AZURE_DEVOPS_REPOS_IDENTIFIERS: list[str] = ["dev.azure.com"]

    A2A_AGENT_CARD_FETCH_TIMEOUT: float = 30.0
    A2A_AGENT_REQUEST_TIMEOUT: float = 30.0
    A2A_PROVIDER_ORGANIZATION: str = ""
    A2A_PROVIDER_URL: str = ""

    # Google OAuth Configuration
    GOOGLE_OAUTH_CLIENT_ID: str = Field(default="", description="OAuth 2.0 Client ID from Google Cloud Console")
    GOOGLE_OAUTH_CLIENT_SECRET: str = Field(default="", description="OAuth 2.0 Client Secret from Google Cloud Console")

    # SharePoint OAuth (delegated auth via Authorization Code + PKCE)
    # Requires Redis. Disabled by default to avoid breaking OSS deployments without Redis.
    SHAREPOINT_PKCE_ENABLED: bool = False
    SHAREPOINT_OAUTH_CLIENT_ID: str = ""
    # Directory (tenant) ID of the app above. "common" only works for multi-tenant app
    # registrations; single-tenant ones must use a tenant-specific endpoint (AADSTS50194).
    SHAREPOINT_OAUTH_TENANT_ID: str = "common"
    # ReadWrite is required by the SharePoint agent tool, which creates and edits site content.
    # Delegated scopes are bounded by the signed-in user's own SharePoint permissions, so this
    # grants no access the user does not already have. Requires admin consent once per tenant.
    SHAREPOINT_OAUTH_SCOPES: str = "Sites.ReadWrite.All Files.ReadWrite.All offline_access User.Read"

    # Google OAuth (Authorization Code + PKCE). Requires Redis (state is stored there), so in
    # Standalone this stays disabled unless Redis is also configured — see redis_configured().
    GOOGLE_OAUTH_ENABLED: bool = False

    # GitLab OAuth (Authorization Code + PKCE). App credentials (client_id/client_secret) are
    # supplied per integration through the UI; the callback base URL is derived server-side from
    # CALLBACK_API_BASE_URL.
    GITLAB_OAUTH_ENABLED: bool = False
    GITLAB_OAUTH_SCOPES: str = "api read_user"
    GITLAB_OAUTH_DEFAULT_INSTANCE_URL: str = "https://gitlab.com"
    GITLAB_OAUTH_ALLOWED_INSTANCE_URLS: str = Field(
        default="",
        description=(
            "Comma-separated allowlist of GitLab instance URLs the OAuth client_secret may be sent "
            "to. Empty => only GITLAB_OAUTH_DEFAULT_INSTANCE_URL is allowed."
        ),
    )

    # --- Atlassian (Jira) OAuth 2.0 (3LO) ---
    # Like GitLab OAuth, the application id / secret are supplied per integration through the UI;
    # the callback base URL is derived server-side from CALLBACK_API_BASE_URL. Atlassian Cloud always
    # authorizes at auth.atlassian.com and products are reached via
    # https://api.atlassian.com/ex/jira/{cloudId}.
    JIRA_OAUTH_ENABLED: bool = False
    # offline_access is required to receive a refresh token.
    JIRA_OAUTH_SCOPES: str = "offline_access read:jira-work read:jira-user write:jira-work manage:jira-project"

    # --- Atlassian (Confluence) OAuth 2.0 (3LO) ---
    CONFLUENCE_OAUTH_ENABLED: bool = False
    CONFLUENCE_OAUTH_SCOPES: str = (
        "offline_access read:confluence-content.all write:confluence-content "
        "read:confluence-space.summary search:confluence"
    )

    # Escape hatch for local/OSS development only. When False (default), enabling an OAuth provider
    # with a non-confidential encryption backend (plain/base64) blocks the OAuth flow (fail closed).
    OAUTH_ALLOW_INSECURE_TOKEN_STORAGE: bool = Field(default=False)

    # Comma-separated allowlist of callback base URLs the OAuth flow may redirect back to. The
    # deployment's own CALLBACK_API_BASE_URL is always allowed; empty => only that default is allowed.
    # A caller-supplied callback_base_url outside this set is rejected so /initiate cannot be pointed
    # at an attacker-controlled host to intercept the authorization code.
    OAUTH_CALLBACK_ALLOWED_BASE_URLS: str = Field(default="")

    MCP_AUTH_ENABLED: bool = False
    MCP_AUTH_HMAC_SECRET: str = ""
    # Key for the short sender hash in the CLI analytics gate-discard log line. Empty: no hash is logged.
    CLI_ANALYTICS_LOG_HMAC_KEY: str = ""
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str = ""
    REDIS_SSL: bool = False
    # SSL certificate verification mode: "required", "optional", or "none".
    REDIS_SSL_CERT_REQS: str = "none"
    REDIS_CONNECT_TIMEOUT_SECONDS: float = 5.0
    REDIS_TIMEOUT_SECONDS: float = 5.0

    # Workflow recovery (flag: customer config `features:workflowRecovery`). Validated by the recovery bridge.
    PLATFORM_HEARTBEAT_INTERVAL_SECONDS: LenientInt = 10
    PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS: LenientInt = 60
    PLATFORM_HEARTBEAT_RETENTION_SECONDS: LenientInt = 3600
    WORKFLOW_RECOVERY_DETECTOR_INTERVAL_SECONDS: LenientInt = 30
    WORKFLOW_RECOVERY_LAUNCHER_INTERVAL_SECONDS: LenientInt = 10
    WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS: LenientInt = 10
    WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS: LenientInt = 90
    WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS: LenientInt = 10
    WORKFLOW_RECOVERY_MAX_LAUNCHES_PER_PASS: LenientInt = 5
    # Counts every root workflow run of the process: user runs and each evaluation item. A pod at or above
    # the limit claims no recovery work; recovery waits until some pod drops below it.
    WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD: LenientInt = 5
    WORKFLOW_RECOVERY_JITTER: LenientFloat = 0.25
    WORKFLOW_RECOVERY_MASS_ORPHAN_THRESHOLD: LenientFloat = 0.5
    WORKFLOW_RECOVERY_INLINE_MAX_WAIT_SECONDS: LenientInt = 10
    WORKFLOW_RECOVERY_DEFAULT_MAX_ATTEMPTS: LenientInt = 3
    WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS: LenientInt = 30
    WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS: LenientInt = 10
    WORKFLOW_RECOVERY_DRAIN_WINDOW_SECONDS: LenientInt = 20
    WORKFLOW_RECOVERY_RETENTION_SECONDS: LenientInt = 604800
    WORKFLOW_RECOVERY_MISSING_RECORD_ACTION: str = "needs_triage"
    WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS: LenientInt = 5
    # Own Redis URL for recovery; unset: the bridge builds one from REDIS_*. Dropped from to_safe_dict.
    WORKFLOW_RECOVERY_REDIS_URL: str | None = None

    # Webhook rate limiting (Redis-backed fixed window counter)
    WEBHOOK_RATE_LIMIT_ENABLED: bool = True
    WEBHOOK_RATE_LIMIT_MAX_REQUESTS: int = 10
    WEBHOOK_RATE_LIMIT_WINDOW_SECONDS: int = 60
    WEBHOOK_RATE_LIMIT_REDIS_KEY_NAMESPACE: str = "codemie:webhook_rate_limit"

    # Enables PostgreSQL-backed enterprise Token Management System instead of the mock in-memory TMS.
    MCP_AUTH_TMS_ENABLED: bool = False
    # Logical KMS key id used by enterprise TMS envelope encryption; required when TMS is enabled.
    MCP_AUTH_TMS_KMS_KEY_ID: str = ""
    # Stable encryption context prefix used in encrypted credential AAD; changing it breaks old token decryption.
    MCP_AUTH_TMS_ENCRYPTION_CONTEXT_PREFIX: str = "codemie-enterprise:mcp-auth:tms"
    # OAuth2 refresh request timeout; enterprise validation requires this to be > 0 and <= 3 seconds.
    MCP_AUTH_TMS_REFRESH_TIMEOUT_SECONDS: float = 2.5
    # Enables Redis refresh locks to reduce duplicate refreshes across clustered backend instances.
    MCP_AUTH_TMS_REDIS_LOCK_ENABLED: bool = True
    # Redis refresh lock TTL in seconds; must be greater than MCP_AUTH_TMS_REFRESH_TIMEOUT_SECONDS.
    MCP_AUTH_TMS_REDIS_LOCK_TTL_SECONDS: int = 10
    # Requires durable audit write before successful credential operations return.
    MCP_AUTH_TMS_AUDIT_REQUIRED: bool = True
    # Enables durable fallback audit sink when the primary audit write path is unavailable.
    MCP_AUTH_TMS_AUDIT_FALLBACK_ENABLED: bool = False
    # Confirms that a durable fallback audit sink is configured when fallback audit is enabled.
    MCP_AUTH_TMS_AUDIT_FALLBACK_SINK_CONFIGURED: bool = False
    # Sanitizes sensitive diagnostic details from audit records before storage.
    MCP_AUTH_TMS_AUDIT_SANITIZE_DIAGNOSTICS: bool = True
    # Allows mock TMS only in non-production environments when real TMS is disabled.
    MCP_AUTH_TMS_ALLOW_MOCK: bool = False
    # Redis key namespace prefix for all MCP auth stores; must not end with ':'.
    MCP_AUTH_REDIS_KEY_NAMESPACE: str = "codemie:mcp_auth"
    # Enforce HTTPS for all MCP auth redirect/callback URLs.
    MCP_AUTH_ENFORCE_HTTPS: bool = True
    MCP_AUTH_ALLOW_LOCAL_CLIENT_METADATA_URL: bool = False
    # Turn off the client metadata document (CIMD) so MCP OAuth registration goes through DCR.
    MCP_AUTH_CIMD_DISABLED: bool = False
    MCP_AUTH_DISCOVERY_CONCURRENCY_LIMIT: int = 5
    MCP_AUTH_AS_METADATA_DISCOVERY_TIMEOUT_SECONDS: float = 30.0
    MCP_AUTH_DCR_REGISTRATION_TIMEOUT_SECONDS: float = 30.0
    MCP_AUTH_DISCOVERY_PROBE_OVERALL_TIMEOUT_SECONDS: float = 30.0
    MCP_AUTH_RESOURCE_METADATA_DISCOVERY_TIMEOUT_SECONDS: float = 30.0
    # Diagnostic: keep the OAuth2 callback tab open after successful auth instead of
    # calling window.close(), so its console/URL can be inspected. Default False
    # preserves the auto-close UX.
    MCP_AUTH_CALLBACK_KEEP_TAB_OPEN: bool = False
    STANDALONE: bool = False
    MCP_CONNECT_ENABLED: bool = True
    MCP_CONNECT_URL: str = "http://localhost:3000"
    MCP_CONNECT_BUCKETS_COUNT: int = 10
    MCP_TOOL_TOKENS_SIZE_LIMIT: int = 30000
    TOOL_TOKENS_SIZE_LIMIT: int = 30000
    # Process-wide cap on concurrent workspace-script tool calls, shared by all runs.
    WORKSPACE_SCRIPT_TOOL_CALLS_MAX_CONCURRENT: int = 10
    # Gives a call's place back after this long, even if the call is still running (see ToolRunGate).
    WORKSPACE_SCRIPT_TOOL_CALL_MAX_HOLD_SECONDS: float = 480.0
    # Most files one workspace "download all" archive may hold; more is refused with 413.
    WORKSPACE_DOWNLOAD_MAX_FILES: int = 200
    # Most uncompressed bytes one workspace "download all" archive may hold (100 MiB); more is refused with 413.
    WORKSPACE_DOWNLOAD_MAX_BYTES: int = 104857600

    # Cache configuration for MCP toolkit instances
    MCP_TOOLKIT_SERVICE_CACHE_SIZE: int = 100
    MCP_TOOLKIT_SERVICE_CACHE_TTL: int = 3600

    # Cache configuration for MCP toolkit factory
    MCP_TOOLKIT_FACTORY_CACHE_SIZE: int = 50
    MCP_TOOLKIT_FACTORY_CACHE_TTL: int = 600

    # Shared key for MCP server instruction delimiters (>= 32 chars). Unset, each process uses its own key,
    # so the same conversation can get a different delimiter on another instance (prompt-cache misses).
    MCP_INSTRUCTIONS_NONCE_SECRET: str | None = None

    # Token Exchange Factory configuration
    TOKEN_CACHE_TTL: int = 600  # 10 mins for exchanged tokens
    TOKEN_CACHE_MAX_SIZE: int = 1024  # max entries across all token caches (per-user + per-audience)
    # Bounds the best-effort TMS token cleanup and the Keycloak logout user lookup,
    # so a stalled backend cannot hang logout
    LOGOUT_TOKEN_CLEANUP_TIMEOUT_SECONDS: float = 5.0

    # MCP Client configuration
    MCP_CLIENT_TIMEOUT: float = 300.0  # Timeout in seconds for MCP client requests
    MCP_SERVER_INIT_TIMEOUT: float = (
        300.0  # Timeout in seconds for MCP server initialization (matches MCP_CLIENT_TIMEOUT ceiling)
    )

    # Comma-separated header names (case-insensitive) blocked from forwarding to downstream services (MCP, providers)
    FORWARDED_HEADERS_BLOCKLIST: str = (
        "authorization,cookie,set-cookie,x-api-key,x-auth-token,x-internal-secret,x-internal-token"
    )

    # Sub-workflow pool settings
    SUBWORKFLOW_POOL_MAX_SIZE: int = 5
    SUBWORKFLOW_POOL_WARMUP_INTERVAL_SECONDS: int = 60

    # Headroom context compression (sidecar). The compression call is blocking (sync) and its cost is
    # paid on every model call; HEADROOM_TIMEOUT_SECONDS bounds it.
    # HEADROOM_MODE selects the backend: "off", "sdk" (in-process, optional `headroom-sdk` extra) or "sidecar".
    HEADROOM_MODE: Literal["off", "sdk", "sidecar"] = "off"
    # SDK mode only: let the in-process SDK download the Kompress model (default HEADROOM_OFFLINE=0 instead of 1).
    HEADROOM_SDK_ALLOW_MODEL_DOWNLOAD: bool = False
    HEADROOM_SIDECAR_URL: str = "http://localhost:8787"
    HEADROOM_PROXY_TOKEN: str = ""  # Secret: never log this value
    HEADROOM_TIMEOUT_SECONDS: int = 10
    HEADROOM_MIN_TOKENS: int = 1000
    # Kompress keep fraction: lower = more aggressive compression.
    # Has an effect only where the ML compressor runs.
    HEADROOM_AGGRESSIVE_TARGET_RATIO: float = 0.2

    # AMNA-AIRN feature flags
    AMNA_AIRN_PRECREATE_WORKFLOWS: bool = False
    WORKERS: int = 1
    LANGFUSE_TRACES: bool = False
    LANGFUSE_BLOCKED_INSTRUMENTATION_SCOPES: list[str] = [
        "elasticsearch-api",
        "opentelemetry.instrumentation.fastapi",
        "opentelemetry.instrumentation.sqlalchemy",
        "opentelemetry.instrumentation.httpx",
    ]

    # Observability provider selection: "langfuse" | "phoenix" | "none"
    # Backward-compat: if unset/none AND LANGFUSE_TRACES=True, Langfuse is used automatically.
    OBSERVABILITY_PROVIDER: str = "none"

    # Phoenix (Arize) settings — used when OBSERVABILITY_PROVIDER=phoenix
    PHOENIX_HOST: str = "http://localhost:6006"
    PHOENIX_PROJECT_NAME: str = "codemie"
    PHOENIX_API_KEY: str | None = None
    PHOENIX_BATCH_SPAN_PROCESSOR: bool = True

    # ===========================================
    # OpenTelemetry Configuration
    # ===========================================
    # OTEL_ENABLED controls whether tracing is bootstrapped at all.
    # All other OTEL settings use standard SDK env vars read directly by the SDK:
    #   OTEL_SERVICE_NAME            — service name (default: "codemie")
    #   OTEL_EXPORTER_OTLP_ENDPOINT  — OTLP endpoint; triggers OTLP export when set
    #   OTEL_EXPORTER_OTLP_HEADERS   — "key=val,key2=val2" auth headers
    #   OTEL_RESOURCE_ATTRIBUTES     — extra resource tags, e.g. "k8s.cluster.name=dev"
    OTEL_ENABLED: bool = False
    OTEL_EXCLUDED_URLS: str = "healthcheck,metrics"  # comma-separated URL fragment exclusions

    # ===========================================
    # Grafana Pyroscope Continuous Profiling
    # ===========================================
    # ===========================================
    # Prometheus Metrics
    # ===========================================
    PROMETHEUS_ENABLED: bool = False
    PROMETHEUS_ENDPOINT: str = "/metrics"
    PROMETHEUS_METRICS_HOST: str = "0.0.0.0"
    PROMETHEUS_METRICS_PORT: int = 9091

    PYROSCOPE_ENABLED: bool = False
    PYROSCOPE_SERVER_URL: str = "http://localhost:4040"
    PYROSCOPE_APP_NAME: str = "codemie"
    PYROSCOPE_SAMPLE_RATE: int = 100  # samples per second
    PYROSCOPE_ONCPU: bool = True  # CPU profiling via wall-clock sampling
    PYROSCOPE_GIL_ONLY: bool = False  # restrict sampling to GIL-holding threads
    PYROSCOPE_ENABLE_LOGGING: bool = False
    PYROSCOPE_DETECT_SUBPROCESSES: bool = False
    # Global tags appended to every profile — JSON object or "key=value,key=value" pairs
    # e.g. '{"region": "us-east", "cluster": "prod"}' or "region=us-east,cluster=prod"
    PYROSCOPE_TAGS: str = ""

    CODEMIE_SUPPORT: str = "https://epa.ms/codemie-support"
    CODEMIE_SUPPORT_MSG: str = f"For assistance, please contact support at {CODEMIE_SUPPORT}"

    # Langgraph agent version
    ENABLE_LANGGRAPH_AITOOLS_AGENT: bool = True

    # Dynamic tools configuration - tool name mappings
    DYNAMIC_WEB_SEARCH_TOOLS: list[str] = [
        "google_search_tool_json",  # Google Search
        "tavily_search_results_json",  # Tavily Search
        "web_scrapper",  # Web Scraper
    ]

    DYNAMIC_CODE_INTERPRETER_TOOLS: list[str] = [
        "code_executor",
    ]

    # Tools denied for direct HTTP invocation via POST /v1/tools/{tool_name}/invoke.
    HTTP_BLOCKED_TOOLS: list[str] = [
        "code_executor",
    ]
    DISABLE_PARALLEL_TOOLS_CALLING_MODELS: list[str] = [
        "gpt-4.1",
        "gpt-5-2025-08-07",
        "gpt-5-mini-2025-08-07",
        "gpt-5-nano-2025-08-07",
        "gpt-5-2-2025-12-11",
        "gpt-5.4-2026-03-05",
    ]
    # LiteLLM args
    LLM_PROXY_MODE: Literal["internal", "lite_llm"] = "internal"
    LLM_PROXY_ENABLED: bool = False
    LLM_PROXY_BUDGET_CHECK_ENABLED: bool = False
    LLM_PROXY_BUDGET_RECONCILIATION_ENABLED: bool = False  # Run budget reconciliation after app readiness
    LLM_PROXY_BUDGET_RECONCILIATION_TIMEOUT_SECONDS: int = 600  # Timeout for a single reconciliation run
    # A shared asset never runs on the user's non-global personal key, so a budget pays (EPMCDME-16625 AR-11)
    LLM_PROXY_SHARED_ASSET_PROJECT_BUDGET_ROUTING_ENABLED: bool = True
    LLM_PROXY_EMBEDDINGS_DISABLED: bool = False  # Bypass LiteLLM for embeddings, use native providers
    LITE_LLM_URL: str = ""
    LITE_LLM_APP_KEY: str = ""
    # Optional key for proxy endpoints used by coding agents; falls back to LITE_LLM_APP_KEY
    LITE_LLM_PROXY_APP_KEY: str = ""
    LITE_LLM_MASTER_KEY: str = ""
    LLM_PROXY_TIMEOUT: int = 300
    LLM_PROXY_LANGFUSE_TRACES: bool = False
    LLM_PROXY_TRACK_USAGE: bool = True
    # Send model max_output_tokens as max_tokens to LiteLLM proxy; False falls back to proxy defaults
    LLM_PROXY_FORWARD_MAX_OUTPUT_TOKENS: bool = True

    # --- Spend ledger coverage (read ONCE, at the ledger's composition root) -------------
    # Two published boundary values and two bounding parameters. Only the first partitions a
    # range. None is ever derived from a query: a floor is a deployment-level value every
    # consumer observes at the same instant, which is what makes activation atomic for readers.
    # The floors and SPEND_LEDGER_READY apply only where some call class routes to LiteLLM; a
    # deployment without it ignores them and keeps the Elasticsearch-backed default ledger.
    #
    # F, the coverage floor: the earliest start_time the COMPLETED load contains, published once
    # at activation. Empty means unactivated, and an unactivated ledger reports unavailable
    # everywhere - never zero. Never a live MIN(start_time): a minimum over a table still being
    # filled reports coverage the table does not have.
    SPEND_LEDGER_COVERAGE_FLOOR: str = "2026-11-01T00:00:00Z"  # ISO-8601 UTC; empty leaves the ledger unactivated
    # E, the explicit-identity floor: the identity rollout's COMPLETION instant on this
    # deployment. Legitimately empty until that rollout lands, and a correct steady state for a
    # deployment that never performs it - project figures are then labelled partial indefinitely.
    SPEND_LEDGER_IDENTITY_FLOOR: str = ""  # ISO-8601 UTC
    # Readiness is a state a named unit HOLDS, not a health check the ledger runs. It is set
    # false when retention deletes at or above F, or when per-request spend logging stops.
    SPEND_LEDGER_READY: bool = True
    # L, the metric emission-lag allowance. Never a floor and never a per-report argument. The
    # default errs high on purpose: the gap is the remaining duration of the execution a row
    # belongs to, not a network lag. Under-widening is a defect; over-widening only costs a
    # larger id set, which the range predicate discards.
    SPEND_LEDGER_EMISSION_LAG_HOURS: int = 24
    # N, the id-set size at which a dimension-grouped report PAGES. Never a truncation point:
    # a narrowed report answers a smaller question than the one asked.
    SPEND_LEDGER_MAX_METRIC_IDS: int = 50_000
    SPEND_LEDGER_REQUEST_COST_BATCH_SIZE: int = 1_000
    # Settle margin for a CodeMinion turn: seconds past the uploader's watermark that must pass before
    # the turn is final. It covers LiteLLM's async spend-log write (60 s) plus the longest uploader cycle
    # (from its source read to its last page's commit). The floor of 180 is the uploader's `end_margin`.
    SPEND_LEDGER_TURN_SETTLE_MARGIN_S: int = Field(default=240, ge=180)
    # G: longest LLM call of a turn plus the copy lag.
    SPEND_LEDGER_TURN_WATERMARK_LAG_S: int = Field(default=600, gt=0)
    # Seconds after a turn is saved with unset (None) tokens before its ledger rows are read. Applies ONLY
    # when there is no `feed` row in litellm_spend_upload_state. Otherwise the backend reads
    # `feed.updated_at` and `watermark` (in `ConversationService`) to decide when a CodeMinion turn is final.
    SPEND_LEDGER_TURN_INGEST_ALLOWANCE_S: int = 600
    # Below F: reported absent, or served by the LEGACY engine. False - the default - keeps current
    # behaviour, where a period reaching below F is reported unavailable. True routes that portion to
    # the legacy Elasticsearch engine (attributes.money_spent), which is what production shows today
    # for dates the completed load never covered, so behaviour changes only where a deployment opts
    # in. Read ONCE at the ledger's composition root like every other value in this block, never deep
    # in a reader: a reader that consulted it per query could answer one request from two engines.
    # Deliberately NOT paired with a cutover date of its own - the cutover reuses F above. Two
    # independently configured instants are exactly the "two surfaces on opposite sides of one floor"
    # failure this coverage design exists to prevent: they drift apart, and the interval between them
    # is then either counted by both engines or claimed by neither.
    SPEND_LEDGER_LEGACY_BELOW_FLOOR: bool = True
    # Whether windowed ledger sums and row counts are answered from the exact hourly projection `litellm_spend_hourly`
    # (EPMCDME-15537): whole hours from the projection, the partial edge hours and the metric store's
    # resolved ids from raw rows, in one statement. Exact either way. False reverts every read to raw
    # rows - the rollback lever for reads only: the triggers keep maintaining the projection. Read once, where the
    # ledger is composed (`build_spend_logs_ledger`).
    SPEND_LEDGER_PROJECTION_ENABLED: bool = True
    # Ledger read isolation (EPMCDME-15537), prepared but NOT active: every default keeps today's
    # behaviour. 0 - the default - lets ledger reads share the application pool; above 0 they get a
    # dedicated pool of that size. Activate only once ledger reads are fast: while one still takes
    # tens of seconds, a small pool or a statement timeout turns a slow figure into a missing one.
    # Activation prerequisites: instrument the dedicated engine for OTel SQLAlchemy spans and add
    # pool gauges for it; size it against total workers x replicas, since each worker holds its own
    # pool; set the timeouts from multi-viewer measurements once the projection makes ledger reads fast.
    SPEND_LEDGER_POOL_SIZE: int = Field(default=0, ge=0)
    # How long a ledger read waits for a dedicated-pool connection; ignored on the shared pool.
    SPEND_LEDGER_POOL_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    # Server-side cap on one ledger statement, dedicated pool only; 0 means none. Never applied to
    # the shared pool, where it would cut every application query along with the ledger's. Size it for
    # one statement per table: a per-row spend table reads all its rows in one, and a timeout blanks them all.
    SPEND_LEDGER_STATEMENT_TIMEOUT_MS: int = Field(default=0, ge=0)
    # A ledger read at or above this duration is logged as a WARNING; every read is also timed.
    SPEND_LEDGER_SLOW_READ_SECONDS: float = Field(default=5.0, gt=0)
    # How often the event loop's scheduling lag is sampled; 0 disables the monitor. A lag is time the
    # loop was held - by a blocking call or by CPU saturation - which every request on that worker
    # spent waiting.
    EVENT_LOOP_LAG_MONITOR_INTERVAL_SECONDS: float = Field(default=1.0, ge=0)
    # A sampled lag at or above this is logged as a WARNING; every sample is also recorded.
    EVENT_LOOP_LAG_WARN_SECONDS: float = Field(default=0.5, gt=0)

    # LiteLLM model tagging configuration
    # The comma-separated list of project names to be used as tags for "x-litellm-tags" HTTP Header
    LITE_LLM_PROJECTS_TO_TAGS_LIST: str = ""
    # The default value to be used for "x-litellm-tags" HTTP Header when no project is specified or matched
    LITE_LLM_TAGS_HEADER_VALUE: str = "default"
    # LiteLLM Proxy Endpoints Configuration
    # Each endpoint can be configured with specific HTTP methods
    # Based on official spec: https://litellm-api.up.railway.app/
    # Format: List of dicts with 'path' and 'methods' keys
    # Note: Can be overridden via environment variable as JSON string
    LITE_LLM_PROXY_ENDPOINTS: list[dict] = [
        # Chat & Completions (OpenAI-compatible) - both /v1 and non-/v1 versions
        {"path": "/v1/chat/completions", "methods": ["POST"]},
        {"path": "/chat/completions", "methods": ["POST"]},
        {"path": "/v1/completions", "methods": ["POST"]},
        {"path": "/completions", "methods": ["POST"]},
        # Messages (Claude/Anthropic API - required for Claude Code CLI)
        # See: https://docs.anthropic.com/en/api/messages
        {"path": "/v1/messages", "methods": ["POST"]},
        {"path": "/messages", "methods": ["POST"]},
        {"path": "/v1/messages/count_tokens", "methods": ["POST"]},
        {"path": "/messages/count_tokens", "methods": ["POST"]},
        # Responses (required for Codex CLI)
        {"path": "/v1/responses", "methods": ["POST"]},
        {"path": "/responses", "methods": ["POST"]},
        # Embeddings
        {"path": "/v1/embeddings", "methods": ["POST"]},
        {"path": "/embeddings", "methods": ["POST"]},
        # Endpoints that used codemie-cli when connecting via litellm provider
        {"path": "/v1/health", "methods": ["GET"]},
        {"path": "/health", "methods": ["GET"]},
        {"path": "/v1/models", "methods": ["GET"]},
        {"path": "/models", "methods": ["GET"]},
        # Google/Gemini API endpoints (with path parameters)
        # See: https://ai.google.dev/api/generate-content
        {"path": "/v1/models/{model_name}:generateContent", "methods": ["POST"]},
        {"path": "/models/{model_name}:generateContent", "methods": ["POST"]},
        {"path": "/v1/models/{model_name}:streamGenerateContent", "methods": ["POST"]},
        {"path": "/models/{model_name}:streamGenerateContent", "methods": ["POST"]},
        {"path": "/v1/models/{model_name}:countTokens", "methods": ["POST"]},
        {"path": "/models/{model_name}:countTokens", "methods": ["POST"]},
        # v1beta endpoints for Gemini (no /v1 prefix for these)
        {"path": "/v1beta/models/{model_name}:generateContent", "methods": ["POST"]},
        {"path": "/v1beta/models/{model_name}:streamGenerateContent", "methods": ["POST"]},
    ]
    # List of model name aliases for premium/costly model detection (partial match, case-insensitive).
    # A model is considered premium if its name contains any alias (e.g. ["opus", "claude-4"]).
    # Only active when a budget with budget_category="premium_models" is in budgets config.
    LITELLM_PREMIUM_MODELS_ALIASES: list[str] = []
    # Minimum supported CodeMie CLI version for proxy requests.
    CODEMIE_MIN_CLI_VERSION: str = "0.15.6"

    # LiteLLM Cache and Optimization Configuration
    LITELLM_CUSTOMER_CACHE_TTL: int = 300  # 5 minutes - cache customer info TTL
    LITELLM_USER_CREDENTIALS_CACHE_TTL: int = 600  # 10 minutes - cache user LiteLLM credential lookup TTL
    LITELLM_MODELS_CACHE_TTL: int = 1800  # 30 minutes - cache available models TTL
    LITELLM_MODELS_RETRY_INTERVAL_SECONDS: int = 30  # Initial delay of the background LiteLLM models load retry
    LITELLM_REQUEST_TIMEOUT: float = 5.0  # 5 seconds - HTTP request timeout
    LITELLM_LIST_REQUEST_TIMEOUT: float = 30.0  # 30 seconds - timeout for list/bulk endpoints
    LITELLM_FAIL_OPEN_ON_503: bool = True  # Fail open - allow requests on 503 errors
    # Worker threads (and in-flight cap) for blocking LiteLLM calls of batch project member budget sync
    LITELLM_PROJECT_MEMBER_SYNC_WORKERS: int = Field(default=8, ge=1, le=32)
    # Worker threads (and in-flight cap) for one-member syncs started by a chat. Up to
    # ASSISTANT_CHAT_THREAD_POOL_MAX_WORKERS chats can wait on distinct members at once; syncs beyond this cap queue,
    # and the queue wait counts against the 30 s runtime sync deadline, after which the chat start fails closed.
    LITELLM_PROJECT_MEMBER_SINGLE_SYNC_WORKERS: int = Field(default=8, ge=1, le=32)

    AI_AGENT_RECURSION_LIMIT: int = 150
    AI_AGENT_MAX_CONSECUTIVE_TOOL_ERRORS: int = 5
    # When a run stops at the output token limit, one extra model call (no tools) writes what was and was not
    # done. False keeps only the code-built list of completed tool calls (EPMCDME-16835)
    AGENT_TRUNCATION_STATUS_REPORT_ENABLED: bool = True
    # Longest wait for that extra call (also its request timeout); on expiry the code-built list is shown instead.
    # Keep it well below the stream inactivity timeout (AI_AGENT_QUEUE_POLL_TIMEOUT_SECONDS), which the wait counts
    # against on the streaming path
    AGENT_TRUNCATION_STATUS_REPORT_TIMEOUT_SECONDS: float = 30.0
    # Inactivity timeout of the stream consumer: no chunk for this long ends the run. None derives it from the
    # longest tool timeout plus AI_AGENT_QUEUE_POLL_TIMEOUT_MARGIN_SECONDS (see ai_agent_queue_poll_timeout_default)
    AI_AGENT_QUEUE_POLL_TIMEOUT_SECONDS: int | None = None
    AI_AGENT_QUEUE_POLL_TIMEOUT_MARGIN_SECONDS: int = 120
    AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED: bool = True
    AI_AGENT_HISTORY_REPLAY_FULL_TOOL_TURNS: int = 4
    AI_AGENT_HISTORY_REPLAY_SUMMARIZED_TOOL_TURNS: int = 6
    AI_AGENT_HISTORY_REPLAY_FULL_TOOL_RESULT_LIMIT: int = 2500
    AI_AGENT_HISTORY_REPLAY_SUMMARY_TOOL_RESULT_LIMIT: int = 600
    AI_AGENT_HISTORY_REPLAY_LOG_CONTENT_LIMIT: int = 800
    AI_AGENT_HISTORY_COMPACTION_ENABLED: bool = False
    AI_AGENT_HISTORY_COMPACTION_TOKEN_LIMIT: int = 120000
    AI_AGENT_HISTORY_COMPACTION_TRIGGER_RATE: float = 0.8
    AI_AGENT_HISTORY_COMPACTION_TARGET_RATE: float = 0.5
    AI_AGENT_HISTORY_COMPACTION_PRESERVE_GROUPS: int = 6
    AI_AGENT_HISTORY_COMPACTION_BATCH_TOKEN_LIMIT: int = 24000
    AI_AGENT_HISTORY_COMPACTION_SUMMARY_PREFIX: str = "[Compacted conversation summary]"

    # AICE integration configuration
    CODE_ANALYSIS_SERVICE_PROVIDER_NAME: str = "CodeAnalysisServiceProvider"
    CODE_EXPLORATION_SERVICE_PROVIDER_NAME: str = "CodeExplorationServiceProvider"

    # TOOLS
    MAX_CODE_TOOLS_OUTPUT_SIZE: int = 50000

    # Smart Tool Selection Configuration
    # Enables both:
    # 1. Dynamic tool selection for agents (selecting subset from available tools)
    # 2. Smart tool lookup when no toolkits configured (finding relevant tools from all available)
    TOOL_SELECTION_ENABLED: bool = False
    ADMIN_LOG_LOOKUP_ENABLED: bool = True  # default True; standalone (non-ES) deployments must set False
    # Minimum number of tools required to trigger smart selection (below this uses all tools)
    TOOL_SELECTION_THRESHOLD: int = 3
    # Maximum number of tools to select per query
    TOOL_SELECTION_LIMIT: int = 3
    # Minimum KNN similarity for the uncapped (Smart ON) tool lookup, so it returns relevant tools rather than the
    # whole index. Raw cosine (the tools index uses the ElasticsearchStore default metric); calibrate per
    # deployment. None disables the cutoff; any other value must be a cosine similarity in [-1, 1].
    TOOL_SELECTION_MIN_SIMILARITY: float | None = Field(default=0.3, ge=-1.0, le=1.0)
    # Provider-safety ceiling on tools bound in Smart ON (uncapped) mode: OpenAI and Azure reject more than 128.
    # At least 1: a zero or negative ceiling would empty or mis-slice the Smart ON universe.
    TOOL_SELECTION_MAX_BOUND_TOOLS: int = Field(default=128, ge=1)
    # Tool search configuration for semantic tool indexing and selection
    TOOLS_INDEX_NAME: str = "codemie_tools"

    # Platform datasources configuration
    PLATFORM_MARKETPLACE_DATASOURCE_NAME: str = "marketplace_assistants"
    PLATFORM_DATASOURCES_SYNC_ENABLED: bool = False

    MARKETPLACE_LLM_VALIDATION_ON_PUBLISH_ENABLED: bool = True

    # Kill switch for the marketplace management (moderation) feature. When false the
    # /v1/marketplace-management router is not mounted at all.
    # Ships OFF so the feature is dark on first release; enable per environment.
    MARKETPLACE_MANAGEMENT_ENABLED: bool = False
    # Publish-time approval gate: when true, publishing an assistant to the marketplace
    # runs the deterministic quality gates (a CRITICAL finding is a 422) and leaves the
    # assistant PENDING_REVIEW and private until a moderator approves it.
    #
    # Ships OFF for the initial release (feature dark). With it off, publish self-approves
    # straight to APPROVED + is_global on nothing more than write access to the assistant —
    # there is no approval gate and no quality gate. Turn it ON (together with
    # MARKETPLACE_MANAGEMENT_ENABLED) to roll the feature out. The gate is only armed when
    # both are on (`is_approval_gate_armed()`): without management there is no route to
    # approve a submission. `features:marketplaceApprovalGate` reports the armed state
    # (see `CustomerConfig._get_runtime_config`).
    # Ensure at least one user account with moderation rights exists before enabling, or
    # PENDING_REVIEW assistants will accumulate with no reviewer.
    MARKETPLACE_APPROVAL_GATE_ENABLED: bool = False
    # Days of marketplace audit history to keep. 0 (the default) keeps everything:
    # the purge is destructive and irreversible, so switching it on is a deliberate
    # operator decision, not something an upgrade does on its own. Whatever the
    # value, the newest SUCCEEDED run of each entity kind is never deleted -- it is
    # what the Overview, Cleanup and facet endpoints are served from.
    MARKETPLACE_AUDIT_RETENTION_DAYS: int = 0
    # How long an audit run may go without a heartbeat before the reaper declares
    # its worker dead, fails the run and releases `uq_mm_audit_run_active`
    # (design-persistence.md 7, F4). The audit worker is a `daemon=True` thread, so
    # it dies with its pod; without this, one crashed pod locks every pod out of
    # auditing that entity kind forever. 0 disables the reaper.
    #
    # 60 minutes, not 10: see audit_service.AUDIT_HEARTBEAT_TIMEOUT for the
    # worst-case wall-clock sizing this value must cover (engine scoring + ES
    # knn_batch, both of which run before the first heartbeat is written). A
    # shorter value here reaps audits that are still legitimately running
    # (MR !4070 review comment #19) — this must stay aligned with that
    # constant, not drift to a different number "for faster feedback".
    MARKETPLACE_AUDIT_HEARTBEAT_TIMEOUT_MINUTES: int = 60
    # How often each pod checks for abandoned runs. Only the pod holding the
    # advisory lock issues the statement.
    MARKETPLACE_AUDIT_REAPER_INTERVAL_MINUTES: int = 5

    # Memory profiling configuration
    MEMORY_PROFILING_ENABLED: bool = False  # Enable tracemalloc-based memory profiling
    MEMORY_PROFILING_INTERVAL_MINUTES: int = (
        10  # Interval between automatic snapshots (reduced from 5 to 10 for lower CPU impact)
    )
    MEMORY_PROFILING_DETAIL_LEVEL: str = (
        "file"  # Detail level: "file" (fast, groups by file), "line" (slower, shows exact lines)
    )
    MEMORY_PROFILING_SNAPSHOT_PREFIX: str = "memory_snapshots"  # Prefix path for snapshot storage

    # Conversation Analysis Configuration
    CONVERSATION_HISTORY_STATS_ENABLED: bool = False  # Compute very_first/last_msg_at via history scan on list requests
    CONVERSATION_ANALYSIS_ENABLED: bool = False
    CONVERSATION_ANALYSIS_SCHEDULE: str = _CRON_DAILY_MIDNIGHT  # Midnight daily (cron format)
    CONVERSATION_ANALYSIS_START_DATE: str = "2025-12-01"  # Only analyze conversations from this date onwards
    CONVERSATION_ANALYSIS_LOOKBACK_DAYS: int = 1  # Analyze conversations older than N days
    CONVERSATION_ANALYSIS_BATCH_SIZE: int = 20  # Conversations per batch per pod
    CONVERSATION_ANALYSIS_MAX_RETRIES: int = 3  # Max retry attempts for failed analyses
    CONVERSATION_ANALYSIS_LLM_MODEL: str = "gemini-3-flash"
    WORKFLOW_GENERATION_ENABLED: bool = False
    WORKFLOW_CONTRACT_LINKING_ENABLED: bool = False  # Save-time workflow contract linking and validation
    WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED: bool = False  # Runtime checks of declared workflow contracts
    WORKFLOW_GENERATOR_LLM_MODEL: str = ""  # Workflow generator model; falls back to global default when empty
    CONVERSATION_ANALYSIS_PROJECTS_FILTER: list[str] = ["demo", "codemie", "epm-cdme"]  # Project filter

    # Chat Contextual Naming Configuration
    CHAT_CONTEXTUAL_NAMING_ENABLED: bool = False
    CUSTOMER_CONFIG_CACHE_TTL_SECONDS: int = 60
    CHAT_CONTEXTUAL_NAMING_LLM_MODEL: str = "gpt-5-nano-2025-08-07"

    # Leaderboard Configuration
    LEADERBOARD_ENABLED: bool = False  # Enables the leaderboard nightly computation job
    LEADERBOARD_SCHEDULE: str = "0 2 * * *"  # Cron schedule (UTC) — 2 AM daily
    LEADERBOARD_PERIOD_DAYS: int = 30  # Rolling period for scoring window
    LEADERBOARD_KEEP_ROLLING_SNAPSHOTS: int = 30  # Number of rolling snapshots to retain
    LEADERBOARD_KEEP_ADHOC_SNAPSHOTS: int = 10  # Number of non-final adhoc/manual snapshots to retain

    # Metrics Index Rotation Configuration
    METRICS_ROTATION_ENABLED: bool = False  # Enables quarterly ES index rotation for codemie_metrics_logs

    # LiteLLM Budget Reset Reconciliation Configuration
    LITELLM_BUDGET_RESET_RECONCILIATION_ENABLED: bool = False  # Enables the daily reset reconciliation job
    LITELLM_BUDGET_RESET_RECONCILIATION_SCHEDULE: str = (
        "10 0 * * *"  # Cron schedule (UTC) for reset reconciliation — daily at 12:10 AM
    )
    LITELLM_BUDGET_RESET_RECONCILIATION_WINDOW_MINUTES: int = 10  # Allowed midnight UTC execution window
    # LiteLLM Spend Uploader (enterprise): copies LiteLLM_SpendLogs rows into the litellm_spend_logs ledger
    LITELLM_SPEND_UPLOADER_ENABLED: bool = False  # Enables the spend uploader APScheduler job
    LITELLM_SPEND_UPLOADER_SCHEDULE: str = "*/2 * * * *"  # Cron schedule (UTC) for the spend uploader — every 2 minutes
    LITELLM_SPEND_UPLOADER_LITELLM_DB_URL: str = (
        ""  # postgresql:// URL of the LiteLLM database (read-only access); wins over the parts below
    )
    # The same database as separate parts, so the password can come from its own secret (special characters are
    # percent-encoded when the URL is built). Used only when the URL above is empty.
    LITELLM_SPEND_UPLOADER_LITELLM_DB_HOST: str = ""
    LITELLM_SPEND_UPLOADER_LITELLM_DB_PORT: int = 5432
    LITELLM_SPEND_UPLOADER_LITELLM_DB_NAME: str = "litellm"
    LITELLM_SPEND_UPLOADER_LITELLM_DB_USER: str = ""
    LITELLM_SPEND_UPLOADER_LITELLM_DB_PASSWORD: str = ""
    LITELLM_SPEND_UPLOADER_LITELLM_DB_SSLMODE: str = ""  # libpq sslmode (e.g. require); empty keeps the driver default
    # Spend backfill: after each successful spend uploader feed, overwrites metric document money with ledger figures
    SPEND_BACKFILL_ENABLED: bool = False  # Master switch, read after each spend uploader feed
    SPEND_BACKFILL_DRY_RUN: bool = False  # Compute and log only, write nothing
    SPEND_BACKFILL_MAX_AGE_HOURS: int = Field(default=48, ge=0)  # Documents newer than this are rescanned every run
    SPEND_BACKFILL_BATCH: int = Field(default=1000, ge=1, le=10_000)  # Documents per Elasticsearch page
    SPEND_BACKFILL_TIMEOUT_SECONDS: int = Field(default=60, ge=1)  # Wall time per run
    # ISO-8601 with a timezone: start of the one-off history pass; empty turns it off
    SPEND_BACKFILL_HISTORY_START: AwareDatetime | None = None
    SPEND_BACKFILL_PROJECTS: str = ""  # Comma-separated project names; empty means all
    BUDGET_STOP_ENABLED: bool = False  # Master flag — enables all inactive budget stop and restore jobs
    INACTIVE_PROJECT_BUDGET_STOP_SCHEDULE: str = _CRON_DAILY_MIDNIGHT  # Cron schedule (UTC) — daily midnight
    INACTIVE_COST_CENTER_BUDGET_STOP_SCHEDULE: str = _CRON_DAILY_MIDNIGHT  # Cron schedule (UTC) — daily midnight
    ACTIVE_PROJECT_BUDGET_RESTORE_SCHEDULE: str = "0 1 * * *"  # Cron schedule (UTC) — daily 1 AM

    # Access Control System
    ACS_LIST_STATEMENT_TIMEOUT_MS: int = Field(default=2000, ge=1)
    ACS_DECISION_LOG_QUEUE_LIMIT: int = Field(default=10000, ge=1)
    ACS_HISTORY_DIGEST_INTERVAL_MINUTES: int = Field(default=60, ge=1)

    # Stale Datasource Detection Configuration
    STALE_DATASOURCE_ENABLED: bool = False  # Enables nightly stale datasource detection job
    STALE_DATASOURCE_SCHEDULE: str = "0 3 * * *"  # Cron schedule (UTC) — 3 AM daily
    STALE_DATASOURCE_NO_USAGE_DAYS: int = 90  # Days without usage metrics to mark datasource as stale
    STALE_DATASOURCE_NO_UPDATE_DAYS: int = 120  # Days without update (fallback criterion when no usage metrics)
    STALE_DATASOURCE_GRACE_DAYS: int = 7  # Grace period: newly created datasources are never marked stale
    STALE_DATASOURCE_BATCH_SIZE: int = 100  # Elasticsearch query batch size for metrics aggregation
    STALE_DATASOURCE_DELETION_ENABLED: bool = False  # Enables ES index deletion phase
    STALE_DATASOURCE_MAX_DELETIONS_PER_RUN: int = 100  # Circuit-breaker cap

    # Derived from PROJECT_ROOT (src/codemie) rather than a fresh parents[N]
    # literal, so there's a single named anchor instead of a second magic index.
    _REPO_ROOT_FOR_ENV_FILES: ClassVar[Path] = PROJECT_ROOT.parent.parent
    model_config = SettingsConfigDict(
        env_file=(
            str(_REPO_ROOT_FOR_ENV_FILES / ".env"),
            str(_REPO_ROOT_FOR_ENV_FILES / ".env.local"),
        ),
        extra="ignore",
    )

    GLOBAL_FALLBACK_MSG: str = "External Service Exception"
    # ===========================================
    # LiteLLM custom error responses to user
    # ===========================================
    LITELLM_MSG_BUDGET_EXCEEDED: str = (
        "Your LLM usage budget has been exceeded. Please contact your administrator to increase the limit."
    )
    LITELLM_MSG_RATE_LIMITED: str = (
        "The LLM service is temporarily overloaded due to rate limiting. Please wait a moment and try again."
    )
    LITELLM_MSG_TPM_LIMIT: str = (
        "The tokens-per-minute limit for the LLM has been reached. Please wait a moment and try again."
    )
    LITELLM_MSG_RPM_LIMIT: str = (
        "The requests-per-minute limit for the LLM has been reached. Please wait a moment and try again."
    )
    LITELLM_MSG_UNAVAILABLE: str = (
        "The LLM service is currently unavailable. Please try again later or contact support."
    )
    LITELLM_MSG_INTERNAL_ERROR: str = (
        "An internal error occurred in the LLM service. Please try again later or contact support."
    )
    LITELLM_MSG_CONTEXT_LENGTH: str = (
        "The input is too long for the selected model's context window. Please reduce the input size and try again."
    )
    LITELLM_MSG_CONTENT_POLICY: str = (
        "The request was rejected due to the LLM provider's content policy. Please modify your input and try again."
    )
    LITELLM_MSG_LANGUAGE_VALIDATION: str = (
        "Sorry, I currently support only English. Please ask your question in this language."
    )
    LITELLM_MSG_AUTHENTICATION: str = "LLM authentication failed. Please verify your credentials or contact support."
    LITELLM_MSG_PERMISSION_DENIED: str = (
        "Access to the LLM model was denied. Please check your permissions or contact support."
    )
    LITELLM_MSG_TIMEOUT: str = "The LLM request timed out. Please try again."
    LITELLM_MSG_TRANSITIVE_ERROR: str = (
        "A transient connectivity error occurred with the LLM service. Please try again."
    )
    LITELLM_MSG_INVALID_REQUEST: str = (
        "The LLM request was invalid or could not be processed. Please check your input and try again."
    )
    LITELLM_MSG_UNKNOWN_ERROR: str = "An unexpected LLM error occurred. Please try again or contact support."
    # ===========================================
    # Agent custom error responses to user
    # ===========================================
    AGENT_MSG_TIMEOUT: str = "The agent request timed out. Please try again."
    AGENT_MSG_TOKEN_LIMIT: str = (
        "The configured output token limit was reached. Try asking for a shorter response, "
        "or breaking the request into smaller steps."
    )
    AGENT_MSG_TOOL_ERROR_LIMIT: str = (
        "The assistant stopped after several consecutive tool failures. "
        "Check that the integrations or tools used by this assistant are available, then try again."
    )
    AGENT_MSG_BUDGET_EXCEEDED: str = "Budget limit has been reached. Please contact your administrator."
    AGENT_MSG_CALLBACK_FAILURE: str = "An agent callback failed. Please try again or contact support."
    AGENT_MSG_NETWORK_ERROR: str = "A network error occurred during agent execution. Please try again."
    AGENT_MSG_CONFIGURATION_ERROR: str = "Agent configuration is invalid. Please contact support."
    AGENT_MSG_INTERNAL_ERROR: str = "An internal agent error occurred. Please try again or contact support."
    AGENT_MSG_EMPTY_ANSWER: str = (
        "The assistant finished without producing an answer. Please try again or rephrase your request."
    )
    AGENT_MSG_FALLBACK: str = "An agent error occurred. Please try again or contact support."

    # MDDA-AIAD feature flags
    HIDE_AGENT_STREAMING_EXCEPTIONS: bool = False

    # HHTP requests configuration
    HTTPS_VERIFY_SSL: bool = True  # verify SSL context of request, for development and testing configure to `False`

    # File Datasource multiprocessing
    ENABLE_FILE_MULTIPROCESSING: bool = False
    FILE_DATASOURCE_MULTIPROCESSING_MAX_WORKERS: int = 2
    FILE_MULTIPROCESSING_MAX_EXECUTED_TASK_PER_WORKER: int = 100

    @staticmethod
    def _parse_daily_utc_cron(cron_expression: str) -> tuple[int, int] | None:
        parts = cron_expression.split()
        if len(parts) != 5:
            return None

        minute, hour, day, month, day_of_week = parts
        if day != "*" or month != "*" or day_of_week != "*":
            return None
        if not minute.isdigit() or not hour.isdigit():
            return None

        minute_value = int(minute)
        hour_value = int(hour)
        if not (0 <= minute_value <= 59 and 0 <= hour_value <= 23):
            return None
        return minute_value, hour_value

    @field_validator("SPEND_BACKFILL_HISTORY_START", mode="before")
    @classmethod
    def _parse_empty_spend_backfill_history_start(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("MCP_INSTRUCTIONS_NONCE_SECRET")
    @classmethod
    def _check_mcp_instructions_nonce_secret(cls, value: str | None) -> str | None:
        if value and len(value) < 32:
            raise ValueError("MCP_INSTRUCTIONS_NONCE_SECRET must be at least 32 characters")
        return value

    @field_validator("HEADROOM_MODE", mode="before")
    @classmethod
    def _normalize_headroom_mode(cls, value: Any) -> Any:
        """Blank (`HEADROOM_MODE=` from a `${HEADROOM_MODE:-}` template) means "off"; case is not significant."""
        if isinstance(value, str):
            value = value.strip().lower()
            return value or "off"
        return value

    @model_validator(mode="after")
    def _check_cli_analytics_retention(self) -> Self:
        # Dashboard windows reach as far back as the raw rows: rollups dropped earlier read as zero.
        if self.CLI_ANALYTICS_ROLLUP_RETENTION_DAYS < self.CLI_ANALYTICS_RAW_RETENTION_DAYS:
            raise ValueError("CLI_ANALYTICS_ROLLUP_RETENTION_DAYS must be at least CLI_ANALYTICS_RAW_RETENTION_DAYS")
        return self

    @model_validator(mode="after")
    def _check_integration_gateway_audit_retention(self) -> Self:
        integration_days = self.INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS
        if integration_days == 0:
            return self
        if "INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS" not in self.model_fields_set:
            # A deployment that only shortened the integration retention must still load.
            self.INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS = min(
                self.INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS, integration_days
            )
        elif not 0 < self.INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS <= integration_days:
            raise ValueError(
                "INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS must be between 1 and "
                "INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS unless the latter is 0"
            )
        return self

    @model_validator(mode="after")
    def _check_activity_events_retention_maps(self) -> Self:
        known_domains = {value for name, value in vars(ActivityDomain).items() if not name.startswith("_")}
        for domain, days in self.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN.items():
            if domain not in known_domains:
                raise ValueError(f"ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN has unknown domain {domain!r}")
            if days < 0:
                raise ValueError(f"ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN[{domain!r}] must be >= 0")
        for event_type, days in self.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.items():
            if event_type not in EVENT_TAXONOMY:
                raise ValueError(f"ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE has unknown event_type {event_type!r}")
            if days < 0:
                raise ValueError(f"ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE[{event_type!r}] must be >= 0")
        return self

    @model_validator(mode="after")
    def finalize_settings(self) -> Self:
        if not self.AWS_S3_REGION and self.AWS_DEFAULT_REGION:
            self.AWS_S3_REGION = self.AWS_DEFAULT_REGION
        if not self.AWS_KMS_REGION and self.AWS_DEFAULT_REGION:
            self.AWS_KMS_REGION = self.AWS_DEFAULT_REGION

        if self.LITELLM_BUDGET_RESET_RECONCILIATION_ENABLED:
            parsed = self._parse_daily_utc_cron(self.LITELLM_BUDGET_RESET_RECONCILIATION_SCHEDULE)
            if parsed is None:
                raise ValueError(
                    "LITELLM_BUDGET_RESET_RECONCILIATION_SCHEDULE must be a daily UTC cron "
                    "with fixed hour and minute, for example '10 0 * * *'"
                )

            minute_value, hour_value = parsed
            scheduled_minutes = hour_value * 60 + minute_value
            if scheduled_minutes > self.LITELLM_BUDGET_RESET_RECONCILIATION_WINDOW_MINUTES:
                raise ValueError(
                    "LITELLM_BUDGET_RESET_RECONCILIATION_SCHEDULE must run between 00:00 UTC "
                    "and 00:00 + LITELLM_BUDGET_RESET_RECONCILIATION_WINDOW_MINUTES"
                )

        if self.STALE_DATASOURCE_ENABLED:
            try:
                CronTrigger.from_crontab(self.STALE_DATASOURCE_SCHEDULE)
            except ValueError as exc:
                raise ValueError(
                    f"STALE_DATASOURCE_SCHEDULE is not a valid cron expression: "
                    f"{self.STALE_DATASOURCE_SCHEDULE!r} ({exc})"
                ) from exc

        if self.STALE_DATASOURCE_DELETION_ENABLED and not self.STALE_DATASOURCE_ENABLED:
            raise ValueError("STALE_DATASOURCE_DELETION_ENABLED=True requires STALE_DATASOURCE_ENABLED=True")

        self._apply_idp_managed_mode()

        return self

    def _apply_idp_managed_mode(self) -> None:
        """IdP-managed mode cannot run with the local identity provider."""
        if not self.IDP_MANAGED_ENABLED:
            return
        if self.IDP_PROVIDER == "local":
            raise ValueError(
                "IDP_MANAGED_ENABLED=true cannot be used with IDP_PROVIDER=local: the local provider accepts only "
                "platform tokens, so the sync job cannot authenticate. Set IDP_PROVIDER to an external provider."
            )

    @computed_field
    @property
    def google_oauth_redirect_uri(self) -> str:
        """Computed redirect URI for Google OAuth."""
        from codemie.core.utils import get_api_root_path

        return f"{self.CALLBACK_API_BASE_URL}{get_api_root_path()}/v1/google-oauth/callback"

    @computed_field
    @property
    def gitlab_oauth_redirect_uri(self) -> str:
        """Redirect URI for GitLab OAuth, built from CALLBACK_API_BASE_URL.

        The effective redirect URI is derived server-side from CALLBACK_API_BASE_URL (optionally
        one of OAUTH_CALLBACK_ALLOWED_BASE_URLS); integrations no longer supply their own.
        """
        from codemie.core.utils import get_api_root_path

        return f"{self.CALLBACK_API_BASE_URL}{get_api_root_path()}/v1/gitlab-oauth/callback"

    @computed_field
    @property
    def jira_oauth_redirect_uri(self) -> str:
        """Redirect URI for Jira (Atlassian) OAuth, built from CALLBACK_API_BASE_URL.

        The effective redirect URI is derived server-side from CALLBACK_API_BASE_URL (optionally
        one of OAUTH_CALLBACK_ALLOWED_BASE_URLS); integrations no longer supply their own.
        """
        from codemie.core.utils import get_api_root_path

        return f"{self.CALLBACK_API_BASE_URL}{get_api_root_path()}/v1/atlassian-oauth/callback"

    @computed_field
    @property
    def confluence_oauth_redirect_uri(self) -> str:
        """Fallback redirect URI for Confluence (Atlassian) OAuth. Shared with Jira on the single
        /v1/atlassian-oauth/callback so only one Callback URL is registered on the Atlassian app."""
        from codemie.core.utils import get_api_root_path

        return f"{self.CALLBACK_API_BASE_URL}{get_api_root_path()}/v1/atlassian-oauth/callback"

    @property
    def ai_agent_queue_poll_timeout_default(self) -> int:
        """Stream inactivity timeout that sits above the longest legitimate tool silence.

        A running tool emits nothing, so the timeout must exceed every tool timeout, otherwise a healthy but
        slow call ends the run with the generic timeout message. Raising any tool timeout raises this value.
        """
        from codemie_tools.data_management.code_executor.tool_calling_limits import MAX_RUN_TIMEOUT_SECONDS

        longest_tool_timeout = max(
            self.MCP_CLIENT_TIMEOUT,
            self.NATS_PLUGIN_TOOL_TIMEOUT,
            self.NATS_PLUGIN_EXECUTE_TIMEOUT,
            MAX_RUN_TIMEOUT_SECONDS,
        )
        return int(longest_tool_timeout) + self.AI_AGENT_QUEUE_POLL_TIMEOUT_MARGIN_SECONDS

    @property
    def verbose(self) -> bool:
        """Verbose setting used for LLM logging"""
        return False

    def to_safe_dict(self):
        """
        Convert the config to a dictionary and exclude sensitive information.
        """
        sensitive_keywords = ['key', 'password', 'secret', 'token']
        sensitive_keys = [
            "AZURE_STORAGE_CONNECTION_STRING",
            "PG_URL",
            "CLI_ANALYTICS_PG_URL",
            "LITELLM_SPEND_UPLOADER_LITELLM_DB_URL",
            "ELASTIC_URL",
        ]
        # Left out entirely: the URL can embed a password and callers must not see the key at all
        omitted_keys = {"WORKFLOW_RECOVERY_REDIS_URL"}
        config_dict = self.model_dump()
        safe_dict = {}

        for k, v in config_dict.items():
            if isinstance(v, Path):
                v = str(v)
            if k in omitted_keys:
                continue
            if not any(k.lower().endswith(keyword) for keyword in sensitive_keywords) and k not in sensitive_keys:
                safe_dict[k] = v
            else:
                safe_dict[k] = "******"  # Mask sensitive information

        return safe_dict

    @property
    def is_local(self) -> bool:
        """Check if the environment is local"""
        return self.ENV == ENV_LOCAL


def retrieval_available(cfg: Config) -> bool:
    """Whether the retrieval backend is usable. Outside standalone this depends only on
    ``RETRIEVAL_BACKEND`` (zero behavior change); in standalone a non-empty ``ELASTIC_URL``
    is the single switch, and any non-empty value counts as configured."""
    if cfg.STANDALONE:
        return bool(cfg.ELASTIC_URL)
    return cfg.RETRIEVAL_BACKEND != "none"


def retrieval_disabled_reason(cfg: Config) -> str:
    """The setting to name in messages about disabled retrieval: standalone switches on ``ELASTIC_URL``."""
    return "ELASTIC_URL is empty" if cfg.STANDALONE else "RETRIEVAL_BACKEND=none"


def mcp_connect_available(cfg: Config) -> bool:
    """Whether MCP Connect is actually usable. Outside standalone this is exactly
    ``MCP_CONNECT_ENABLED`` (zero behavior change); in standalone it also requires a
    configured ``MCP_CONNECT_URL``."""
    if not cfg.STANDALONE:
        return cfg.MCP_CONNECT_ENABLED
    return cfg.MCP_CONNECT_ENABLED and bool(cfg.MCP_CONNECT_URL)


class HealthCheckFilter(logging.Filter):
    """
    Filter healthcheck logs from logs to avoid spamming.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.args[2].endswith("healthcheck")


# Populate os.environ too, for the modules that read env vars directly (e.g. OTEL_*, LANGFUSE_*)
# instead of through the Config object — pydantic-settings' env_file only feeds Config's fields.
def load_env_files(root: Path) -> None:
    """Populate os.environ from .env.local and .env without overriding what is already set.

    Precedence: process environment > .env.local > .env. With override=False the first value set wins,
    so .env.local is loaded before .env.
    """
    load_dotenv(root / ".env.local", override=False)
    load_dotenv(root / ".env", override=False)


load_env_files(Config._REPO_ROOT_FOR_ENV_FILES)

config = Config()  # type: ignore
logging.getLogger("uvicorn.access").addFilter(HealthCheckFilter())
