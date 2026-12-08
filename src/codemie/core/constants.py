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

from enum import Enum

from codemie.configs import llm_config
from codemie.service.llm_service.llm_service import LLMService

DEMO_PROJECT = "demo"
APP_DESCRIPTION = "Smart AI assistant 'CodeMie'"

# Attribute names for metrics and logging
REQUEST_ID = "request_id"
SESSION_ID = "session_id"
CLIENT_TYPE = "client_type"
USER_AGENT = "user_agent"
USER_ID = "user_id"
USER_NAME = "user_name"
USER_EMAIL = "user_email"
TOOL_TYPE = "tool_type"
LLM_MODEL = "llm_model"
AGENT_NAME = "agent_name"
ASSISTANT_ID = "assistant_id"
WORKFLOW_ID = "workflow_id"
PROJECT = "project"
# The reason of a gateway LLM refusal that the budget caused (LiteLLM's error type).
BUDGET_EXCEEDED = "budget_exceeded"
#: Key under which the project the spend row names travels on the proxy's `request_info`.
SPEND_ATTRIBUTION_PROJECT = "spend_attribution_project"
OUTPUT_FORMAT = "output_format"
CODEMIE_CLI = "codemie_cli"
CHROME_EXTENSION = "chrome_extension"
BRANCH = "branch"
REPOSITORY = "repository"
INTEGRATION = "integration_id"

# HTTP Header names
HEADER_CODEMIE_CLI = "X-CodeMie-CLI"
HEADER_CODEMIE_CLIENT = "X-CodeMie-Client"
# Frozen: CodeMie Code sends it on hosted-app management writes, and a rename would refuse released clients.
CODEMIE_CLI_CLIENT_VALUE = "codemie-cli"
HEADER_CODEMIE_CHROME_EXTENSION = "X-CodeMie-Chrome-Extension"
HEADER_CODEMIE_SESSION_ID = "X-CodeMie-Session-ID"
HEADER_CODEMIE_REQUEST_ID = "X-CodeMie-Request-ID"
HEADER_CODEMIE_CLI_MODEL = "X-CodeMie-CLI-Model"
HEADER_CODEMIE_INTEGRATION = "X-CodeMie-Integration"
HEADER_CODEMIE_CLI_BRANCH = "X-CodeMie-Branch"
HEADER_CODEMIE_CLI_REPOSITORY = "X-CodeMie-Repository"
HEADER_CODEMIE_CLI_PROJECT = "X-CodeMie-Project"
# CLI analytics evidence request headers (EPMCDME-16440); any of them present makes it an evidence request
HEADER_CODEMIE_ROUTED_VIA_CODEMIE = "X-CodeMie-Routed-Via-CodeMie"
HEADER_CODEMIE_ORGANIZATION = "X-CodeMie-Organization"
HEADER_CODEMIE_ORGANIZATION_ENCODED = "X-CodeMie-Organization-Encoded"
HEADER_CODEMIE_PROJECT_SOURCE = "X-CodeMie-Project-Source"
HEADER_CODEMIE_SUBSCRIPTION_TYPE = "X-CodeMie-Subscription-Type"
HEADER_CODEMIE_POLICY_VERSION = "X-CodeMie-Policy-Version"
HEADER_CODEMIE_REPO_REMOTE = "X-CodeMie-Repo-Remote"
HEADER_CODEMIE_VERSION = "X-CodeMie-Version"
# Publication contract headers (EPMCDME-16849)
HEADER_CODEMIE_PUBLICATION_CONTRACT = "X-CodeMie-Publication-Contract"
HEADER_CODEMIE_WORK_CONSENT = "X-CodeMie-Work-Consent"
HEADER_CODEMIE_FUNDING_ROUTE = "X-CodeMie-Funding-Route"
HEADER_CODEMIE_TAGGING_PROJECT = "X-CodeMie-Project"
LITELLM_CUSTOMER_ID_HEADER = "x-litellm-customer-id"

DEFAULT_MAX_OUTPUT_TOKENS_4K = 4096
DEFAULT_MAX_OUTPUT_TOKENS_8K = 8192

# Sensitive value masking
SENSITIVE_VALUE_MASK = "********"


METADATA_TITLE = "metadata.title"
METADATA_CHUNK_NUM = "metadata.chunk_num"
METADATA_FILE_NAME = "metadata.file_name"
METADATA_FILE_PATH = "metadata.file_path"
METADATA_SOURCE = "metadata.source"

# MCP image storage base name (storage-specific subdir computed via FileRepositoryFactory.build_subdir)
MCP_IMAGES_BASE = "mcp_images"

# Supervisor handoff tool prefix for LangGraph agents
SUPERVISOR_HANDOFF_TOOL_PREFIX = "transfer_to"

# Max length of tool name
MAX_TOOL_NAME_LENGTH = 64


# Max amount of Posgres query arguments
MAX_POSTGRES_QUERY_ARGUMENTS = 32000


ModelTypes = LLMService(llm_config).create_model_types_enum()


class CodeIndexType(str, Enum):
    CODE = "code"
    SUMMARY = "summary"
    CHUNK_SUMMARY = "chunk-summary"


class DatasourceTypes(str, Enum):
    GIT = "git"
    SVN = "svn"
    CONFLUENCE = "confluence"
    JIRA = "jira"
    FILE = "file"
    JSON = "json"
    GOOGLE = "google"
    GIT_FAQ = "git_faq"
    AZURE_DEVOPS_WIKI = "azure_devops_wiki"
    AZURE_DEVOPS_WORK_ITEM = "azure_devops_work_item"
    XRAY = "xray"
    XWIKI = "xwiki"


class ProviderIndexType(str, Enum):
    PROVIDER = "provider"


class BackgroundTaskStatus(str, Enum):
    STARTED = "STARTED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ChatRole(str, Enum):
    ASSISTANT = "Assistant"
    USER = "User"


class Environment(Enum):
    DEV = "dev"
    LOCAL = "local"
    PROD = "prod"


class IdentityProvider:
    LOCAL = "local"


class ToolType(str, Enum):
    INTERNAL = "internal"
    PLUGIN = "plugin"
    MCP = "mcp"
    DATASOURCE = "datasource"


class ToolMetadataKeys(str, Enum):
    TOOL_ID = "tool_id"
    TOOL_TYPE = "tool_type"


class ToolNamePrefix(str, Enum):
    AGENT = "_asst_tool"


class UniqueThoughtParentIds(str, Enum):
    LATEST = "latest"


class MermaidMimeType(str, Enum):
    PNG = "image/png"
    SVG = "image/svg+xml"


class MermaidContentType(str, Enum):
    PNG = "png"
    SVG = "svg"


class MermaidResponseType(str, Enum):
    FILE = "file"
    RAW = "raw"


class LLMProxyMode(str, Enum):
    lite_llm = "lite_llm"
    internal = "internal"


class StreamingEventType(str, Enum):
    LLM_START = "llm_start"
    LLM_END = "llm_end"
    LLM_ERROR = "llm_error"
    LLM_NEW_TOKEN = "llm_new_token"
    TOOL_START = "tool_start"
    TOOL_END = "tool_end"
    TOOL_ERROR = "tool_error"
