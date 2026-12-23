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

from codemie_tools.base.execution_timing import INVOKED_BY_SCRIPT as _INVOKED_BY_SCRIPT

TOOLS_USAGE_TOTAL_METRIC = "codemie_tools_usage_total"
TOOLS_USAGE_TOKENS_METRIC = "codemie_tools_usage_tokens"
TOOLS_USAGE_ERRORS_METRIC = "codemie_tools_usage_errors_total"
SCRIPT_TOOL_CALLS_REFUSED_METRIC = "codemie_script_tool_calls_refused_total"
TOOL_EXECUTION_METRIC = "codemie_tool_execution"
TOOL_EXECUTION_SECONDS_METRIC = "codemie_tool_execution_seconds"
MCP_SERVERS_ASSISTANT_METRIC = "codemie_mcp_servers"
PLUGIN_KEYS_TOTAL_METRIC = "codemie_plugin_keys_usage_total"
PLUGIN_KEYS_ERRORS_METRIC = "codemie_plugin_keys_errors_total"
PLUGIN_KEYS_INIT_FAILURES_METRIC = "codemie_plugin_keys_init_failures_total"
PLUGIN_AUTH_METRIC = "codemie_plugin_auth_total"
LLM_HARD_BUDGET_LIMIT = "codemie_llm_hard_budget_limit"
LLM_SOFT_BUDGET_LIMIT = "codemie_llm_soft_budget_limit"
LITE_LLM_CREATE_BUDGET = "codemie_litellm_create_budget"
LITE_LLM_CREATE_CUSTOMER = "codemie_litellm_create_customer"
LITE_LLM_DELETE_CUSTOMER = "codemie_litellm_delete_customer"

ASSISTANT_GENERATOR_TOTAL_METRIC = "codemie_assistant_generator_total"
ASSISTANT_GENERATOR_ERRORS_METRIC = "codemie_assistant_generator_errors_total"
PROMPT_GENERATOR_TOTAL_METRIC = "codemie_prompt_generator_total"
PROMPT_GENERATOR_ERRORS_METRIC = "codemie_prompt_generator_errors_total"
MARKETPLACE_ASSISTANT_VALIDATION_SUCCESS_METRIC = "codemie_marketplace_assistant_validation_success"
MARKETPLACE_ASSISTANT_VALIDATION_FAILED_METRIC = "codemie_marketplace_assistant_validation_failed"
MARKETPLACE_ASSISTANT_VALIDATION_ERROR_METRIC = "codemie_marketplace_assistant_validation_error"
MARKETPLACE_ASSISTANT_VALIDATION_LLM_INVOKE_METRIC = "codemie_marketplace_assistant_validation_llm_invoke"
MARKETPLACE_ASSISTANT_VALIDATION_TOTAL_METRIC = "codemie_marketplace_assistant_validation_total"

KATA_MANAGEMENT_METRIC = "codemie_kata_management"
KATA_REACTION_METRIC = "codemie_kata_reaction"
KATA_PROGRESS_METRIC = "codemie_kata_progress"

LLM_ERROR_TOTAL_METRIC = "codemie_llm_error_total"

SKILL_MANAGEMENT_METRIC = "codemie_skill_management"
SKILL_ATTACHED_METRIC = "codemie_skill_attached"
SKILL_TOOL_INVOKED_METRIC = "codemie_skill_tool_invoked"
SKILL_TOOL_COMPANION_FILE_INVOKED_METRIC = "codemie_skill_tool_companion_file_invoked"
SKILL_EXPORTED_METRIC = "codemie_skill_exported"
SCRIPT_TOKENS_ESTIMATED_METRIC = "codemie_script_tokens_estimated"
CODE_EXECUTION_ATTEMPTS_METRIC = "codemie_code_execution_attempts_total"
CODE_EXECUTION_CAPACITY_WAITS_METRIC = "codemie_code_execution_capacity_waits_total"
CODE_EXECUTION_CAPACITY_REJECTIONS_METRIC = "codemie_code_execution_capacity_rejections_total"
CODE_EXECUTION_RUNS_METRIC = "codemie_code_execution_runs_total"
CODE_EXECUTION_RUN_METRIC = "codemie_code_execution_run"
CODE_EXECUTION_RUN_SECONDS_METRIC = "codemie_code_execution_run_seconds"
CODE_EXECUTION_ACQUIRE_SECONDS_METRIC = "codemie_code_execution_acquire_seconds"
CODE_EXECUTION_POD_START_SECONDS_METRIC = "codemie_code_execution_pod_start_seconds"
CODE_EXECUTION_POD_SECONDS_METRIC = "codemie_code_execution_pod_seconds"
SKILL_GENERATOR_TOTAL_METRIC = "codemie_skill_generator_total"
SKILL_GENERATOR_ERRORS_METRIC = "codemie_skill_generator_errors_total"
WORKFLOW_GENERATOR_TOTAL_METRIC = "codemie_workflow_generator_total"
WORKFLOW_GENERATOR_ERRORS_METRIC = "codemie_workflow_generator_errors_total"

WORKFLOW_OUTPUT_CHANGE_TOTAL_METRIC = "codemie_workflow_output_change_total"
WORKFLOW_OUTPUT_CHANGE_ERRORS_METRIC = "codemie_workflow_output_change_errors_total"

WORKFLOW_AI_REFINE_TOTAL_METRIC = "codemie_workflow_ai_refine_total"

CONVERSATION_ANALYSIS_TOTAL_METRIC = "codemie_conversation_analysis_total"

SPEND_LEDGER_READ_FAILURES_METRIC = "codemie_spend_ledger_read_failures_total"
SPEND_LEDGER_READ_DURATION_METRIC = "codemie_spend_ledger_read_duration_seconds"
SPEND_LEDGER_CONNECTION_WAIT_METRIC = "codemie_spend_ledger_connection_wait_seconds"
EVENT_LOOP_LAG_METRIC = "codemie_event_loop_lag_seconds"
MODEL_AVAILABILITY_VALIDATIONS_TOTAL_METRIC = "codemie_model_availability_validations_total"
MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC = "codemie_model_availability_fallbacks_total"
COHORT_STEP_SKIPPED_TOTAL_METRIC = "codemie_cohort_step_skipped_total"
EMPTY_ANSWER_TOTAL_METRIC = "codemie_empty_answer_total"


class ScriptCallKind:
    """How a tool call made from a workspace script ended; also the ``status`` value of its usage record."""

    SUCCESS = "success"
    ABANDONED = "abandoned"
    ERROR = "error"
    REFUSED = "refused"


#: ``invoked_by`` value of a call made from a workspace script (a direct call carries no such attribute).
# One definition for the tools library and the platform (a tool run by a script is counted under this value).
INVOKED_BY_SCRIPT = _INVOKED_BY_SCRIPT


class ScriptEstimateSide:
    """The ``side`` value of a ``codemie_script_tokens_estimated`` record."""

    INNER_CALLS = "inner_calls"
    SCRIPT_TOOL = "script_tool"


class MetricsAttributes:
    FALLBACK_SOURCE = "fallback_source"
    DIRECTION = "direction"
    SIDE = "side"
    ESTIMATOR = "estimator"
    BRIDGE_OK = "bridge_ok"
    RUN_OK = "run_ok"
    BRIDGE_CALLS = "bridge_calls"
    INVOKED_BY = "invoked_by"
    ERROR_CODE = "error_code"
    ERROR_CLASS = "error_class"
    BASE_TOOL_NAME = "base_tool_name"
    USER_ID = "user_id"
    USER_NAME = "user_name"
    USER_EMAIL = "user_email"
    EMBEDDINGS_MODEL = "embeddings_model"
    PROJECT = "project"
    REPOSITORY = "repository"
    BRANCH = "branch"
    BUDGET_FALLBACK_FROM = "budget_fallback_from"
    # Where a fallen-back request was charged: "default_project" or "personal" (EPMCDME-16625)
    BUDGET_FALLBACK_KIND = "budget_fallback_kind"
    # A funded check failed when the payer was decided, so a fallback may only mean funding was unreadable
    BUDGET_FUNDING_UNKNOWN = "budget_funding_unknown"
    REPO_NAME = "repo_name"
    DATASOURCE_TYPE = "datasource_type"
    STATUS = "status"
    ERROR = "error"
    WORKFLOW_NAME = "workflow_name"
    MODE = "mode"
    WORKFLOW_ID = "workflow_id"
    EXECUTION_ID = "execution_id"
    ASSISTANT_ID = "assistant_id"
    ASSISTANT_NAME = "assistant_name"
    ASSISTANT_DESCRIPTION = "assistant_description"
    LLM_MODEL = "llm_model"
    TOOL_NAME = "tool_name"
    SANDBOX_MODE = "sandbox_mode"
    OUTCOME = "outcome"
    SLUG = "slug"
    INPUT_TOKENS = "input_tokens"
    OUTPUT_TOKENS = "output_tokens"
    CACHE_READ_INPUT_TOKENS = "cache_read_input_tokens"
    CACHE_CREATION_TOKENS = "cache_creation_tokens"
    MONEY_SPENT = "money_spent"
    CACHED_TOKENS_MONEY_SPENT = "cached_tokens_money_spent"
    CACHE_CREATION_TOKENS_MONEY_SPENT = "cache_creation_tokens_money_spent"
    EXECUTION_TIME = "execution_time"
    CONVERSATION_ID = "conversation_id"
    REQUEST_UUID = "request_uuid"
    REQUEST_ID = "request_id"
    # AD-29's two-stage join needs codemie_run_id on the metric side too - it did not
    # exist before this attribute was added for llm_proxy_monitoring_service.py.
    RUN_ID = "run_id"
    SESSION_ID = "session_id"
    WEBHOOK_ID = "webhook_id"
    WEBHOOK_ALIAS = "webhook_alias"
    WEBHOOK_RESOURCE_TYPE = "resource_type"
    WEBHOOK_RESOURCE_ID = "resource_id"
    MCP_SERVER_NAME = "mcp_name"
    MCP_SERVER_CONFIG = "mcp_config"
    TOOL_TYPE = "tool_type"
    NESTED_ASSISTANTS_COUNT = "nested_assistants_count"
    PLUGIN_KEY = "plugin_key"
    PLUGIN_SUBJECT = "plugin_subject"
    FAILURE_TYPE = "failure_type"
    KATA_ID = "kata_id"
    KATA_TITLE = "kata_title"
    KATA_STATUS = "kata_status"
    REACTION_TYPE = "reaction_type"
    PROGRESS_STATUS = "progress_status"
    OPERATION = "operation"
    CODEMIE_CLI = "codemie_cli"
    CODEMIE_CLIENT = "codemie_client"
    CLIENT_SOURCE = "client_source"
    CHROME_EXTENSION = "chrome_extension"
    SKILL_ID = "skill_id"
    SKILL_NAME = "skill_name"
    SKILL_COMPANION_FILE = "skill_companion_file"
    SKILL_VISIBILITY = "skill_visibility"
    SKILL_CATEGORIES = "skill_categories"
    LLM_ERROR_CODE = "llm_error_code"
    HOSTED_APP_ID = "hosted_app_id"
    HOSTED_APP_PROJECT = "hosted_app_project"
    HOSTED_APP_VERSION_ID = "hosted_app_version_id"
    HOSTED_APP_PURPOSE = "hosted_app_purpose"
