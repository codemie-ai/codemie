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

"""Unit tests for the ToolkitService."""

from unittest.mock import Mock, patch

import pytest
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.models import Tool, ToolKit, ToolSet
from langchain_core.tools import BaseTool, ToolException

from codemie.agents.tools.code.tools_vars import CODE_SEARCH_TOOL_V2, REPO_TREE_TOOL_V2
from codemie.core.constants import CodeIndexType, ToolType
from codemie.core.exceptions import ModelNotWhitelistedException, NotFoundException, ValidationException
from codemie.core.models import AssistantChatRequest, CodeFields, IdeChatRequest, ToolConfig
from codemie.rest_api.models.assistant import Assistant, Context, ContextType, ToolDetails, ToolKitDetails
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.index import CodeIndexInfo, KnowledgeBaseIndexInfo, ProviderIndexInfo
from codemie.rest_api.security.user import User
from codemie_tools.data_management.workspace.tools_vars import GENERATE_WORKSPACE_IMAGE_TOOL_V2
from codemie.service.skill_workspace_preparation import _is_tool_selected
from codemie.service.llm.model_check import ModelCheck
from codemie.service.tools.toolkit_service import ToolkitService

pytestmark = pytest.mark.usefixtures("model_override_features_off")


class TestToolkitService:
    """Test suite for the ToolkitService class."""

    @pytest.fixture
    def mock_assistant(self):
        """Fixture for mocking Assistant."""
        assistant = Mock(spec=Assistant)
        assistant.id = "test-assistant-id"
        assistant.name = "Test Assistant"
        assistant.project = "test-project"
        assistant.toolkits = []
        assistant.context = []
        assistant.assistant_ids = []
        assistant.skill_ids = []
        assistant.mcp_servers = []
        assistant.llm_model_type = "gpt-4"
        assistant.enable_image_generation = False
        assistant.created_by = None
        assistant.disabled_context_tools = []
        return assistant

    @pytest.fixture
    def mock_user(self):
        """Fixture for mocking User."""
        user = Mock(spec=User)
        user.id = "test-user-id"
        user.name = "Test User"
        user.is_admin = False
        user.is_maintainer = False
        user.is_admin_or_maintainer = False
        return user

    @pytest.fixture
    def mock_request(self):
        """Fixture for mocking AssistantChatRequest."""
        request = Mock(spec=AssistantChatRequest)
        request.text = "Test request"
        request.history = []
        request.top_k = 5
        request.tools_config = []
        request.conversation_id = "test-conversation-id"
        request.history_index = None
        request.mcp_server_single_usage = False
        request.enable_web_search = None
        request.enable_code_interpreter = None
        request.enable_image_generation = None
        request.image_generation_model = None
        return request

    @pytest.fixture
    def mock_toolkit(self):
        """Fixture for mocking ToolKit."""
        toolkit = ToolKit(
            toolkit="test_toolkit",
            tools=[Tool(name="test_tool", description="Test tool", label="Test Tool")],
        )
        return toolkit

    @pytest.fixture
    def mock_tool(self):
        """Fixture for mocking BaseTool."""
        tool = Mock(spec=BaseTool)
        tool.name = "test_tool"
        tool.description = "Test tool description"
        return tool

    def test_get_toolkit_methods(self):
        """Test get_toolkit_methods returns proper mapping."""
        # Mock all dependencies to avoid DB connections and external calls
        with patch("codemie.service.tools.toolkit_service.ToolkitSettingService"):
            with patch("codemie.service.tools.toolkit_service.ResearchToolkit"):
                with patch("codemie.service.tools.toolkit_service.ResearchConfig"):
                    with patch("codemie.service.tools.toolkit_service.config") as mock_config:
                        with patch("codemie.service.tools.toolkit_service.ProviderToolkitsFactory") as mock_provider:
                            # Setup config mocks
                            mock_config.GOOGLE_SEARCH_API_KEY = "test_key"
                            mock_config.GOOGLE_SEARCH_CSE_ID = "test_cse_id"
                            mock_config.TAVILY_API_KEY = "test_tavily_key"

                            # Mock provider factory to return empty list (no provider toolkits)
                            mock_provider.get_toolkits.return_value = []

                            # Call the method
                            methods = ToolkitService.get_toolkit_methods()

                            # Verify that the returned value is a dictionary
                            assert isinstance(methods, dict)

                            # Verify known toolkit types are present
                            assert ToolSet.PLUGIN in methods
                            assert ToolSet.RESEARCH in methods
                            assert ToolSet.FILE_SYSTEM in methods

                            # Verify each value is a callable
                            for method in methods.values():
                                assert callable(method)

    @patch("codemie.service.tools.toolkit_service.ProviderToolkitsFactory")
    def test_get_provider_toolkits_methods(self, mock_factory):
        """Test get_provider_toolkits_methods retrieves provider toolkits."""
        # Setup mock provider toolkit
        mock_provider_toolkit = Mock()
        mock_provider_toolkit.get_tools_ui_info.return_value = {"toolkit": "test_provider"}
        mock_provider_toolkit.get_toolkit.return_value.get_tools.return_value = []
        mock_factory.get_toolkits.return_value = [mock_provider_toolkit]

        # Call method
        result = ToolkitService.get_provider_toolkits_methods()

        # Assertions
        assert isinstance(result, dict)
        assert "test_provider" in result
        assert callable(result["test_provider"])

    def test_get_core_tools(self, mock_toolkit):
        """Test get_core_tools processes toolkits correctly."""
        # Setup mocks
        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = "test_tool"

        with patch.object(ToolkitService, '_initialize_toolkit_tools', return_value=[mock_tool]):
            # Call method
            result = ToolkitService.get_core_tools(
                assistant_toolkits=[mock_toolkit],
                user_id="test-user-id",
                project_name="test-project",
                assistant_id="test-assistant-id",
                tools_config=None,
            )

        # Assertions
        assert len(result) == 1
        assert result[0].name == "test_tool"

    def test_initialize_toolkit_tools(self):
        """Test _initialize_toolkit_tools initializes tools from a toolkit."""
        # Setup mocks
        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = "test_tool"

        tools = [Tool(name="test_tool", description="Test tool", label="Test Tool")]

        with patch.object(ToolkitService, '_initialize_tool', return_value=mock_tool):
            # Call method
            result = ToolkitService._initialize_toolkit_tools(
                assistant_toolkit="test_toolkit",
                assistant_tools=tools,
                user_id="test-user-id",
                project_name="test-project",
                assistant_id="test-assistant-id",
                tools_config=None,
            )

        # Assertions
        assert len(result) == 1
        assert result[0].name == "test_tool"

    @patch("codemie.service.tools.tool_metadata_service.ToolMetadataService")
    def test_initialize_tool_without_config(self, mock_metadata_service):
        """Test _initialize_tool when tool doesn't require configuration."""
        # Setup mocks
        mock_tool_class = Mock()
        mock_tool_instance = Mock(spec=BaseTool)
        mock_tool_class.return_value = mock_tool_instance

        mock_tool_definition = Mock()
        mock_tool_definition.name = "test_tool"
        mock_tool_definition.tool_class = mock_tool_class
        mock_tool_definition.settings_config = False

        mock_toolkit_definition = Mock()
        mock_toolkit_definition.settings_config = False

        # Mock ToolMetadataService
        mock_metadata_service._get_tool_and_toolkit_definitions.return_value = (
            mock_tool_definition,
            mock_toolkit_definition,
        )

        # Call method
        tool_meta = Tool(name="test_tool", description="Test tool", label="Test Tool")
        result = ToolkitService._initialize_tool(
            assistant_toolkit="test_toolkit",
            assistant_tool=tool_meta,
            user_id="test-user-id",
            project_name="test-project",
            assistant_id="test-assistant-id",
            tools_config=None,
        )

        # Assertions
        assert result == mock_tool_instance
        mock_tool_class.assert_called_once()

    @patch("codemie.service.settings.settings.SettingsService")
    @patch("codemie.service.tools.tool_metadata_service.toolkit_provider")
    def test_initialize_tool_with_config(self, mock_toolkit_provider, mock_settings_service):
        """Test _initialize_tool when tool requires configuration."""
        # Setup mocks
        mock_config_class = Mock()
        mock_config_instance = Mock()

        mock_tool_class = Mock()
        mock_tool_instance = Mock(spec=BaseTool)
        mock_tool_class.return_value = mock_tool_instance

        mock_tool_definition = Mock()
        mock_tool_definition.name = "test_tool"
        mock_tool_definition.tool_class = mock_tool_class
        mock_tool_definition.settings_config = True
        mock_tool_definition.config_class = mock_config_class

        mock_toolkit = Mock()
        mock_toolkit_definition = Mock()
        mock_toolkit_definition.settings_config = True
        mock_toolkit.get_definition.return_value = mock_toolkit_definition

        mock_toolkit_provider.get_tool.return_value = mock_tool_definition
        mock_toolkit_provider.get_toolkit.return_value = mock_toolkit
        mock_settings_service.get_config.return_value = mock_config_instance

        # Call method
        tool_meta = Tool(name="test_tool", description="Test tool", label="Test Tool")
        result = ToolkitService._initialize_tool(
            assistant_toolkit="test_toolkit",
            assistant_tool=tool_meta,
            user_id="test-user-id",
            project_name="test-project",
            assistant_id="test-assistant-id",
            tools_config=None,
        )

        # Assertions
        assert result == mock_tool_instance
        mock_settings_service.get_config.assert_called_once()

    @patch("codemie.service.tools.tool_metadata_service.toolkit_provider")
    def test_initialize_tool_no_config_found(self, mock_toolkit_provider):
        """Test _initialize_tool when tool requires config but none is found."""
        # Setup mocks
        mock_tool_definition = Mock()
        mock_tool_definition.name = "test_tool"
        mock_tool_definition.settings_config = True
        mock_tool_definition.tool_class = Mock(spec=BaseTool)

        mock_toolkit = Mock()
        mock_toolkit_definition = Mock()
        mock_toolkit_definition.settings_config = True
        mock_toolkit.get_definition.return_value = mock_toolkit_definition

        mock_toolkit_provider.get_tool.return_value = mock_tool_definition
        mock_toolkit_provider.get_toolkit.return_value = mock_toolkit

        with patch("codemie.service.settings.settings.SettingsService") as mock_settings:
            mock_settings.get_config.return_value = None

            # Call method
            tool_meta = Tool(name="test_tool", description="Test tool", label="Test Tool")
            result = ToolkitService._initialize_tool(
                assistant_toolkit="test_toolkit",
                assistant_tool=tool_meta,
                user_id="test-user-id",
                project_name="test-project",
                assistant_id="test-assistant-id",
                tools_config=None,
            )

            # Assertions
            assert result is None

    @patch("codemie.service.tools.tool_metadata_service.toolkit_provider")
    def test_initialize_tool_toolkit_not_found(self, mock_toolkit_provider):
        """Test _initialize_tool when toolkit is not found."""
        # Setup mocks
        mock_toolkit_provider.get_toolkit.return_value = None

        # Call method
        tool_meta = Tool(name="test_tool", description="Test tool", label="Test Tool")
        result = ToolkitService._initialize_tool(
            assistant_toolkit="unknown_toolkit",
            assistant_tool=tool_meta,
            user_id="test-user-id",
            project_name="test-project",
            assistant_id="test-assistant-id",
            tools_config=None,
        )

        # Assertions
        assert result is None

    def test_find_tool_config_by_name(self):
        """Test _find_tool_config_by_name finds the right config."""
        # Setup test data
        tool_config_1 = Mock(spec=ToolConfig)
        tool_config_1.name = "tool_1"
        tool_config_2 = Mock(spec=ToolConfig)
        tool_config_2.name = "tool_2"
        tools_config = [tool_config_1, tool_config_2]

        # Test finding existing config
        result = ToolkitService._find_tool_config_by_name(tools_config, "tool_1")
        assert result == tool_config_1

        # Test finding non-existing config
        result = ToolkitService._find_tool_config_by_name(tools_config, "tool_3")
        assert result is None

        # Test with None config
        result = ToolkitService._find_tool_config_by_name(None, "tool_1")
        assert result is None

    def test_filter_tools(self, mock_assistant):
        """Test filter_tools filters tools based on assistant configuration."""
        # Setup mock tools
        mock_tool_1 = Mock(spec=BaseTool)
        mock_tool_1.name = "enabled_tool"
        mock_tool_1.metadata = {}

        mock_tool_2 = Mock(spec=BaseTool)
        mock_tool_2.name = "disabled_tool"
        mock_tool_2.metadata = {}

        mock_tool_3 = Mock(spec=BaseTool)
        mock_tool_3.name = "_internal_tool"
        mock_tool_3.metadata = {}

        agent_tools = [mock_tool_1, mock_tool_2, mock_tool_3]

        # Setup assistant toolkits - using Mock to avoid validation
        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = "test_toolkit"
        mock_tool = Mock(spec=Tool)
        mock_tool.name = "enabled_tool"
        mock_toolkit.tools = [mock_tool]
        assistant_toolkits = [mock_toolkit]

        # Test with internal tools included
        result = ToolkitService.filter_tools(
            assistant_toolkits=assistant_toolkits,
            toolkit_type="test_toolkit",
            agent_tools=agent_tools,
            include_internal_tools=True,
        )

        # Assertions
        assert len(result) == 2  # enabled_tool and _internal_tool
        assert mock_tool_1 in result
        assert mock_tool_3 in result
        assert mock_tool_2 not in result

        # Test with internal tools excluded
        result = ToolkitService.filter_tools(
            assistant_toolkits=assistant_toolkits,
            toolkit_type="test_toolkit",
            agent_tools=agent_tools,
            include_internal_tools=False,
        )

        # Assertions
        assert len(result) == 1  # only enabled_tool
        assert mock_tool_1 in result
        assert mock_tool_2 not in result
        assert mock_tool_3 not in result

    def test_filter_tools_with_plugin_tools(self, mock_assistant):
        """Test filter_tools filters plugin tools by configured names with cleanup."""
        # Setup plugin tools with suffixes and regular tool
        mock_plugin_1 = Mock(spec=BaseTool)
        mock_plugin_1.name = "_jira_tool_abc"
        mock_plugin_1.metadata = {'tool_type': ToolType.PLUGIN}

        mock_plugin_2 = Mock(spec=BaseTool)
        mock_plugin_2.name = "_slack_tool_xyz"
        mock_plugin_2.metadata = {'tool_type': ToolType.PLUGIN}

        mock_regular = Mock(spec=BaseTool)
        mock_regular.name = "regular_tool"
        mock_regular.metadata = {}

        agent_tools = [mock_plugin_1, mock_plugin_2, mock_regular]

        # Setup toolkit with specific plugin tool configured
        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = ToolSet.PLUGIN
        mock_tool = Mock(spec=Tool)
        mock_tool.name = "_jira_tool"
        mock_toolkit.tools = [mock_tool]
        assistant_toolkits = [mock_toolkit]

        # Test
        result = ToolkitService.filter_tools(
            assistant_toolkits=assistant_toolkits,
            toolkit_type=ToolSet.PLUGIN,
            agent_tools=agent_tools,
            include_internal_tools=False,
        )

        # Assertions - only configured jira tool should be included
        assert len(result) == 1
        assert mock_plugin_1 in result
        assert mock_plugin_2 not in result
        assert mock_regular not in result

    def test_filter_tools_multiple_plugin_toolkits(self, mock_assistant):
        """Test filter_tools collects tools from all plugin toolkits."""
        # Setup plugin tools
        mock_jira = Mock(spec=BaseTool)
        mock_jira.name = "_jira_tool_abc"
        mock_jira.metadata = {'tool_type': ToolType.PLUGIN}

        mock_confluence = Mock(spec=BaseTool)
        mock_confluence.name = "_confluence_tool_xyz"
        mock_confluence.metadata = {'tool_type': ToolType.PLUGIN}

        mock_slack = Mock(spec=BaseTool)
        mock_slack.name = "_slack_tool_def"
        mock_slack.metadata = {'tool_type': ToolType.PLUGIN}

        # Setup multiple plugin toolkits with different tools
        toolkit_1 = Mock(spec=ToolKitDetails)
        toolkit_1.toolkit = ToolSet.PLUGIN
        tool_1 = Mock(spec=Tool)
        tool_1.name = "_jira_tool"
        toolkit_1.tools = [tool_1]

        toolkit_2 = Mock(spec=ToolKitDetails)
        toolkit_2.toolkit = ToolSet.PLUGIN
        tool_2 = Mock(spec=Tool)
        tool_2.name = "_confluence_tool"
        toolkit_2.tools = [tool_2]

        # Test
        result = ToolkitService.filter_tools(
            assistant_toolkits=[toolkit_1, toolkit_2],
            toolkit_type=ToolSet.PLUGIN,
            agent_tools=[mock_jira, mock_confluence, mock_slack],
            include_internal_tools=False,
        )

        # Should include tools from both toolkits, exclude unconfigured
        assert len(result) == 2
        assert mock_jira in result
        assert mock_confluence in result
        assert mock_slack not in result

    def test_determine_mcp_server_lifecycle_from_request(self, mock_request):
        """Test _determine_mcp_server_lifecycle gets value from request."""
        # Setup
        mock_request.mcp_server_single_usage = True

        # Call method
        result = ToolkitService._determine_mcp_server_lifecycle(mock_request)

        # Assertions
        assert result is True

    @patch.object(Conversation, 'get_by_id')
    def test_determine_mcp_server_lifecycle_from_conversation(self, mock_get_by_id, mock_request):
        """Test _determine_mcp_server_lifecycle gets value from conversation."""
        # Setup
        mock_request.mcp_server_single_usage = False
        mock_conversation = Mock(spec=Conversation)
        mock_conversation.mcp_server_single_usage = True
        mock_get_by_id.return_value = mock_conversation

        # Call method
        result = ToolkitService._determine_mcp_server_lifecycle(mock_request)

        # Assertions
        assert result is True

    @patch.object(Conversation, 'get_by_id')
    def test_determine_mcp_server_lifecycle_default(self, mock_get_by_id, mock_request):
        """Test _determine_mcp_server_lifecycle returns default value."""
        # Setup
        mock_request.mcp_server_single_usage = False
        mock_get_by_id.return_value = None

        # Call method
        result = ToolkitService._determine_mcp_server_lifecycle(mock_request)

        # Assertions
        assert result is False

    @patch.object(Conversation, 'get_by_id')
    def test_determine_mcp_server_lifecycle_exception(self, mock_get_by_id, mock_request):
        """Test _determine_mcp_server_lifecycle handles exceptions."""
        # Setup
        mock_request.mcp_server_single_usage = False
        mock_get_by_id.side_effect = Exception("Database error")

        # Call method - should not raise exception
        result = ToolkitService._determine_mcp_server_lifecycle(mock_request)

        # Assertions
        assert result is False

    def test_toolkit_service_unaffected_when_query_returns_empty(
        self, mock_assistant, mock_user, mock_request, mock_tool
    ):
        """get_tools continues normally when smart selection runs but get_tools_by_query returns [].

        Exercises the real ToolkitService.get_tools production path: assistant has no configured
        toolkits so the smart-selection branch is entered, but the query returns nothing.
        Core tools must still be collected and returned — ordinary tool resolution must not be
        bypassed just because smart selection came up empty.
        """
        mock_assistant.toolkits = []
        mock_assistant.skill_ids = []

        with patch(
            "codemie.service.tools.toolkit_service.ToolkitLookupService.build_search_query_with_history",
            return_value="test query",
        ):
            with patch(
                "codemie.service.tools.toolkit_service.ToolkitLookupService.get_tools_by_query",
                return_value=[],
            ) as mock_gtbq:
                with patch.object(ToolkitService, "get_core_tools", return_value=[mock_tool]):
                    with patch.object(ToolkitService, "add_context_tools", return_value=[]):
                        with patch.object(ToolkitService, "_get_tools", return_value=([], [])):
                            result = ToolkitService.get_tools(
                                assistant=mock_assistant,
                                request=mock_request,
                                user=mock_user,
                                llm_model="gpt-4",
                                request_uuid="test-uuid",
                                smart_tool_selection_enabled=True,
                            )

        # Smart selection ran: a non-empty query was built so get_tools_by_query was called
        mock_gtbq.assert_called_once()
        # Core tool is present — ordinary tool resolution was not skipped
        assert mock_tool in result

    @patch("codemie.service.tools.toolkit_service.ToolsPreprocessorFactory")
    def test_process_final_tools_traditional(self, mock_preprocessor_factory, mock_assistant, mock_tool):
        """Test _process_final_tools_traditional processes tools correctly."""
        # Setup mocks
        mock_tool_2 = Mock(spec=BaseTool)
        mock_tool_2.name = "test_tool_2"

        tools = [mock_tool, mock_tool_2, mock_tool]  # Duplicate tool

        mock_preprocessor = Mock()
        mock_preprocessor.process.side_effect = lambda x: x  # Return tools unchanged
        mock_preprocessor_factory.create_preprocessor_chain.return_value = [mock_preprocessor]

        # Call method
        result = ToolkitService._process_final_tools_traditional(
            tools=tools, llm_model="gpt-4", assistant=mock_assistant, request_uuid="test-uuid"
        )

        # Assertions
        assert len(result) == 2  # Duplicates removed
        assert mock_tool in result
        assert mock_tool_2 in result

    def test_add_tools_with_creds(self, mock_assistant, mock_user, mock_request):
        """Test add_tools_with_creds adds credential-based tools."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = "test_tool"

        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = ToolSet.PLUGIN
        mock_toolkit_tool = Mock(spec=Tool)
        mock_toolkit_tool.name = "test_tool"
        mock_toolkit.tools = [mock_toolkit_tool]
        mock_assistant.toolkits = [mock_toolkit]

        # Mock the toolkit method to return tools
        with patch.object(ToolkitService, 'get_toolkit_methods') as mock_get_methods:
            mock_method = Mock(return_value=[mock_tool])
            mock_get_methods.return_value = {ToolSet.PLUGIN: mock_method}

            # Call method without filtering
            result = ToolkitService.add_tools_with_creds(
                assistant=mock_assistant,
                user=mock_user,
                llm_model="gpt-4",
                request_uuid="test-uuid",
                request=mock_request,
                skip_filtering=True,
            )

        # Assertions
        assert len(result) == 1
        assert result[0] == mock_tool

    def test_add_tools_with_creds_with_filtering(self, mock_assistant, mock_user, mock_request):
        """Test add_tools_with_creds with filtering enabled."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = "test_tool"

        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = ToolSet.PLUGIN
        mock_toolkit_tool = Mock(spec=Tool)
        mock_toolkit_tool.name = "test_tool"
        mock_toolkit.tools = [mock_toolkit_tool]
        mock_assistant.toolkits = [mock_toolkit]

        # Mock the toolkit method and filter
        with patch.object(ToolkitService, 'get_toolkit_methods') as mock_get_methods:
            mock_method = Mock(return_value=[mock_tool])
            mock_get_methods.return_value = {ToolSet.PLUGIN: mock_method}

            with patch.object(ToolkitService, 'filter_tools', return_value=[mock_tool]):
                # Call method with filtering (default)
                result = ToolkitService.add_tools_with_creds(
                    assistant=mock_assistant,
                    user=mock_user,
                    llm_model="gpt-4",
                    request_uuid="test-uuid",
                    request=mock_request,
                    skip_filtering=False,
                )

        # Assertions
        assert len(result) == 1

    @patch("codemie.service.tools.toolkit_service.ProviderToolkitsFactory")
    def test_add_tools_with_creds_propagates_request_headers(
        self, mock_provider_factory, mock_assistant, mock_user, mock_request
    ):
        """_build_invoke_headers is called and the pre-built dict reaches provider tool constructors."""
        mock_provider_toolkit = Mock()
        mock_provider_toolkit.get_tools_ui_info.return_value = {"toolkit": "my_provider_toolkit"}
        mock_provider_factory.get_toolkits.return_value = [mock_provider_toolkit]

        mock_tool_class = Mock()
        mock_provider_toolkit.get_toolkit.return_value.get_tools.return_value = [mock_tool_class]

        mock_assistant.toolkits = [Mock(toolkit="my_provider_toolkit", tools=[Mock(name="some_tool")])]
        mock_assistant.temperature = 0.7
        mock_assistant.top_p = None
        mock_request.conversation_id = "conv-abc"
        mock_request.history_index = 2
        mock_request.tools_config = None

        request_headers = {"X-Tenant-ID": "tenant-1"}

        ToolkitService.add_tools_with_creds(
            assistant=mock_assistant,
            user=mock_user,
            llm_model="gpt-4o",
            request_uuid="req-uuid",
            request=mock_request,
            request_headers=request_headers,
            skip_filtering=True,
        )

        mock_tool_class.assert_called_once()
        call_kwargs = mock_tool_class.call_args.kwargs
        invoke_headers = call_kwargs.get("invoke_headers")
        assert invoke_headers is not None
        assert invoke_headers.get("X-Tenant-ID") == "tenant-1"
        assert invoke_headers.get("X-Conversation-Id") == "conv-abc"
        assert invoke_headers.get("X-Conversation-Message-Id") == "2"
        assert invoke_headers.get("X-Assistant-Id") == mock_assistant.id
        assert invoke_headers.get("X-Assistant-LLM-Model") == "gpt-4o"
        assert invoke_headers.get("X-Assistant-Temperature") is not None

    @patch("codemie.service.tools.toolkit_service.KBToolkit")
    def test_add_kb_tools(self, mock_kb_toolkit, mock_assistant):
        """Test _add_kb_tools adds knowledge base tools."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_kb_index = Mock(spec=KnowledgeBaseIndexInfo)

        context = Context(context_type=ContextType.KNOWLEDGE_BASE, name="test-kb")
        mock_assistant.project = "test-project"

        mock_kb_toolkit.get_tools.return_value = [mock_tool]

        # Mock _find_index to return KB index
        with patch.object(ToolkitService, '_find_index', return_value=mock_kb_index):
            tools = []
            ToolkitService._add_kb_tools(tools, context, mock_assistant, "gpt-4")

        # Assertions
        assert len(tools) == 1
        assert tools[0] == mock_tool
        mock_kb_toolkit.get_tools.assert_called_once_with(kb_index=mock_kb_index, llm_model="gpt-4")

    @patch("codemie.service.tools.toolkit_service.KBToolkit")
    def test_add_kb_tools_no_index(self, mock_kb_toolkit, mock_assistant):
        """Test _add_kb_tools when KB index is not found."""
        # Setup
        context = Context(context_type=ContextType.KNOWLEDGE_BASE, name="test-kb")

        # Mock _find_index to return None
        with patch.object(ToolkitService, '_find_index', return_value=None):
            tools = []
            ToolkitService._add_kb_tools(tools, context, mock_assistant, "gpt-4")

        # Assertions
        assert len(tools) == 0
        mock_kb_toolkit.get_tools.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.KBToolkit")
    def test_add_kb_tools_skips_search_kb_when_deselected(self, mock_kb_toolkit, mock_assistant):
        """Test _add_kb_tools skips search_kb when it's deselected on the assistant."""
        # Setup
        mock_kb_index = Mock(spec=KnowledgeBaseIndexInfo)

        context = Context(context_type=ContextType.KNOWLEDGE_BASE, name="test-kb")
        mock_assistant.project = "test-project"
        mock_assistant.disabled_context_tools = ["search_kb"]

        # Mock _find_index to return KB index (resolves normally)
        with patch.object(ToolkitService, '_find_index', return_value=mock_kb_index):
            tools = []
            ToolkitService._add_kb_tools(tools, context, mock_assistant, "gpt-4")

        # Assertions
        assert len(tools) == 0
        mock_kb_toolkit.get_tools.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.ProviderToolkitsFactory")
    def test_add_provider_context_tools(self, mock_provider_factory, mock_assistant, mock_user):
        """Test _add_provider_context_tools adds provider tools."""
        # Setup
        mock_tool_class = Mock()
        mock_tool_instance = Mock(spec=BaseTool)
        mock_tool_class.return_value = mock_tool_instance
        mock_tool_class.base_name = "test_tool"

        # Create mock toolkit instance with get_datasource_tools method
        mock_toolkit_instance = Mock()
        mock_toolkit_instance.get_datasource_tools.return_value = [mock_tool_class]

        # Create mock toolkit class (callable that returns instance)
        mock_toolkit_class = Mock()
        mock_toolkit_class.return_value = mock_toolkit_instance

        # Provider factory returns list of toolkit classes (not instances)
        mock_provider_factory.get_toolkits_for_provider.return_value = [mock_toolkit_class]

        mock_index = Mock(spec=ProviderIndexInfo)
        mock_provider_fields = Mock()
        mock_provider_fields.provider_id = "test-provider"
        mock_index.provider_fields = mock_provider_fields

        context = Context(context_type=ContextType.PROVIDER, name="test-provider-context")
        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = "test"
        mock_toolkit_tool = Mock(spec=Tool)
        mock_toolkit_tool.name = "test_tool"
        mock_toolkit.tools = [mock_toolkit_tool]
        mock_assistant.toolkits = [mock_toolkit]
        mock_assistant.temperature = None
        mock_assistant.top_p = None

        # Mock _find_index
        with patch.object(ToolkitService, '_find_index', return_value=mock_index):
            tools = []
            ToolkitService._add_provider_context_tools(tools, mock_assistant, context, mock_user, "test-uuid")

        # Assertions
        assert len(tools) == 1
        assert tools[0] == mock_tool_instance

    @patch("codemie.service.tools.toolkit_service.ProviderToolkitsFactory")
    def test_add_provider_context_tools_propagates_request_headers(
        self, mock_provider_factory, mock_assistant, mock_user
    ):
        """request_headers must reach datasource tool constructors."""
        mock_index = Mock()
        mock_index.provider_fields.provider_id = "test-provider"

        mock_tool_class = Mock()
        mock_tool_class.base_name = "some_tool"
        mock_toolkit_instance = Mock()
        mock_toolkit_instance.get_datasource_tools.return_value = [mock_tool_class]
        mock_toolkit_class = Mock(return_value=mock_toolkit_instance)
        mock_provider_factory.get_toolkits_for_provider.return_value = [mock_toolkit_class]

        mock_tool_item = Mock()
        mock_tool_item.name = "some_tool"
        mock_toolkit_details = Mock()
        mock_toolkit_details.tools = [mock_tool_item]
        mock_assistant.toolkits = [mock_toolkit_details]
        mock_assistant.project = "proj"
        mock_assistant.id = "asst-99"
        mock_assistant.temperature = 0.8
        mock_assistant.top_p = None

        request_headers = {"X-Custom": "val"}

        with patch.object(ToolkitService, '_find_index', return_value=mock_index):
            tools = []
            ToolkitService._add_provider_context_tools(
                tools,
                mock_assistant,
                Mock(name="some-context"),
                mock_user,
                "req-uuid",
                request_headers=request_headers,
                conversation_id="conv-xyz",
                llm_model="gpt-4o",
                history_index=3,
            )

        mock_tool_class.assert_called_once()
        call_kwargs = mock_tool_class.call_args.kwargs
        invoke_headers = call_kwargs.get("invoke_headers")
        assert invoke_headers is not None
        assert invoke_headers.get("X-Custom") == "val"
        assert invoke_headers.get("X-Conversation-Id") == "conv-xyz"
        assert invoke_headers.get("X-Conversation-Message-Id") == "3"
        assert invoke_headers.get("X-Assistant-Id") == "asst-99"
        assert invoke_headers.get("X-Assistant-LLM-Model") == "gpt-4o"
        assert invoke_headers.get("X-Assistant-Temperature") == "0.8"

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools(self, mock_code_toolkit, mock_assistant, mock_request):
        """Test _add_code_tools adds code search and read tools."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.toolkits = []

        # Mock _get_code_fields
        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(tools, context, mock_assistant, mock_request, is_react=True)

        # Assertions
        assert len(tools) == 2  # repo_tree and code_search tools added by default

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_skips_repo_tree_when_deselected(self, mock_code_toolkit, mock_assistant, mock_request):
        """Test _add_code_tools skips the standard get_repository_file_tree when deselected and no V2
        variant is selected (exclude_extra_context_tools=True keeps the standard call gated)."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.disabled_context_tools = ["get_repository_file_tree"]
        mock_assistant.toolkits = []

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(
                tools, context, mock_assistant, mock_request, is_react=True, exclude_extra_context_tools=True
            )

        # Assertions: the standard repo tree tool is not appended
        mock_code_toolkit.get_repo_tree_tool.assert_not_called()
        mock_code_toolkit.search_code_tool.assert_not_called()
        assert len(tools) == 0

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_v2_repo_tree_unaffected_by_standard_deselection(
        self, mock_code_toolkit, mock_assistant, mock_request
    ):
        """AC9 / spec D1: deselecting the standard repo tree tool name must not suppress the
        independently-selected V2 (with filtering) variant — it still wins."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.disabled_context_tools = ["get_repository_file_tree"]
        # toolkits select the V2 (filtering) repo tree variant
        mock_toolkit_details = Mock(spec=ToolKitDetails)
        mock_v2_tool = Mock(spec=Tool)
        mock_v2_tool.name = REPO_TREE_TOOL_V2.name
        mock_toolkit_details.tools = [mock_v2_tool]
        mock_assistant.toolkits = [mock_toolkit_details]

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(tools, context, mock_assistant, mock_request, is_react=True)

        # Assertions: the V2 repo tree tool is appended with_filtering=True despite the deselection
        mock_code_toolkit.get_repo_tree_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=True,
            standard_tree_deselected=True,
        )
        mock_code_toolkit.search_code_tool.assert_called_once()
        assert len(tools) == 2

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_skips_search_code_when_deselected(self, mock_code_toolkit, mock_assistant, mock_request):
        """Test _add_code_tools skips the standard search_code_repo when deselected and no V2
        variant is selected (exclude_extra_context_tools=True keeps the standard call gated)."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.disabled_context_tools = ["search_code_repo"]
        mock_assistant.toolkits = []

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(
                tools, context, mock_assistant, mock_request, is_react=True, exclude_extra_context_tools=True
            )

        # Assertions: the standard search tool is not appended; the other default tool is also gated off
        mock_code_toolkit.search_code_tool.assert_not_called()
        mock_code_toolkit.get_repo_tree_tool.assert_not_called()
        assert len(tools) == 0

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_v2_search_code_unaffected_by_standard_deselection(
        self, mock_code_toolkit, mock_assistant, mock_request
    ):
        """AC9 / spec D1: deselecting the standard search_code_repo tool name must not suppress the
        independently-selected V2 (with filtering) variant — it still wins."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.disabled_context_tools = ["search_code_repo"]
        # toolkits select the V2 (filtering) code search variant
        mock_toolkit_details = Mock(spec=ToolKitDetails)
        mock_v2_tool = Mock(spec=Tool)
        mock_v2_tool.name = CODE_SEARCH_TOOL_V2.name
        mock_toolkit_details.tools = [mock_v2_tool]
        mock_assistant.toolkits = [mock_toolkit_details]

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(tools, context, mock_assistant, mock_request, is_react=True)

        # Assertions: the V2 search tool is appended with_filtering=True despite the deselection
        mock_code_toolkit.search_code_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            top_k=mock_request.top_k,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=True,
            standard_tree_deselected=False,
        )
        mock_code_toolkit.get_repo_tree_tool.assert_called_once()
        assert len(tools) == 2

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_search_drops_tree_reference_when_repo_tree_deselected(
        self, mock_code_toolkit, mock_assistant, mock_request
    ):
        """With Get Repo Tree deselected and no V2 tree selected, the remaining search tool must not refer to the tree."""
        mock_code_toolkit.search_code_tool.return_value = Mock(spec=BaseTool)
        mock_assistant.disabled_context_tools = ["get_repository_file_tree"]
        mock_assistant.toolkits = []

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, "_get_code_fields", return_value=mock_code_fields):
            ToolkitService._add_code_tools([], context, mock_assistant, mock_request, is_react=True)

        mock_code_toolkit.get_repo_tree_tool.assert_not_called()
        mock_code_toolkit.search_code_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            top_k=mock_request.top_k,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=False,
            standard_tree_deselected=True,
        )

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_passes_standard_tree_deselection_to_selected_v2_tree(
        self, mock_code_toolkit, mock_assistant, mock_request
    ):
        """A selected V2 tree stays, but its first-tool instruction follows the standard tree deselection."""
        mock_code_toolkit.get_repo_tree_tool.return_value = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = Mock(spec=BaseTool)
        mock_assistant.disabled_context_tools = ["get_repository_file_tree"]
        mock_v2_tree = Mock(spec=Tool)
        mock_v2_tree.name = REPO_TREE_TOOL_V2.name
        mock_assistant.toolkits = [Mock(spec=ToolKitDetails, tools=[mock_v2_tree])]

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, "_get_code_fields", return_value=mock_code_fields):
            ToolkitService._add_code_tools([], context, mock_assistant, mock_request, is_react=True)

        mock_code_toolkit.get_repo_tree_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=True,
            standard_tree_deselected=True,
        )
        mock_code_toolkit.search_code_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            top_k=mock_request.top_k,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=False,
            standard_tree_deselected=True,
        )

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_code_tools_keeps_defaults_when_nothing_deselected(
        self, mock_code_toolkit, mock_assistant, mock_request
    ):
        """Test _add_code_tools behavior is unchanged when disabled_context_tools is empty (no regression)."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_tool

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.toolkits = []
        mock_assistant.disabled_context_tools = []

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            tools = []
            ToolkitService._add_code_tools(tools, context, mock_assistant, mock_request, is_react=True)

        # Assertions
        mock_code_toolkit.get_repo_tree_tool.assert_called_once()
        mock_code_toolkit.search_code_tool.assert_called_once()
        assert len(tools) == 2  # repo_tree and code_search tools added by default

    @patch("codemie.service.tools.toolkit_service.ToolkitSettingService")
    def test_add_git_related_tools(self, mock_settings_service, mock_assistant, mock_user):
        """Test _add_git_related_tools adds Git tools."""
        # Setup
        mock_tool = Mock(spec=BaseTool)
        mock_settings_service.get_git_tools_with_creds.return_value = [mock_tool]

        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_toolkit = Mock(spec=ToolKitDetails)
        mock_toolkit.toolkit = ToolSet.GIT
        mock_toolkit.tools = []
        mock_assistant.toolkits = [mock_toolkit]

        # Mock dependencies
        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)
        with patch.object(ToolkitService, '_get_code_fields', return_value=mock_code_fields):
            with patch.object(ToolkitService, 'filter_tools', return_value=[mock_tool]):
                tools = []
                ToolkitService._add_git_related_tools(
                    tools=tools,
                    context=context,
                    assistant=mock_assistant,
                    user_id=mock_user.id,
                    request_uuid="test-uuid",
                    llm_model="gpt-4",
                    is_react=True,
                )

        # Assertions
        assert len(tools) == 1
        assert tools[0] == mock_tool

    def test_add_git_related_tools_non_code_context(self, mock_assistant, mock_user):
        """Test _add_git_related_tools ignores non-code contexts."""
        # Setup
        context = Context(context_type=ContextType.KNOWLEDGE_BASE, name="test-kb")

        tools = []
        ToolkitService._add_git_related_tools(
            tools=tools,
            context=context,
            assistant=mock_assistant,
            user_id=mock_user.id,
            request_uuid="test-uuid",
            llm_model="gpt-4",
            is_react=True,
        )

        # Assertions
        assert len(tools) == 0

    def test_add_context_tools_raises_when_retrieval_unavailable_for_kb_context(self, mock_assistant, mock_user):
        """Test add_context_tools raises ToolException for KB context when retrieval backend is disabled."""
        context = Context(context_type=ContextType.KNOWLEDGE_BASE, name="test-kb")
        mock_assistant.context = [context]

        with patch("codemie.service.tools.toolkit_service.config.RETRIEVAL_BACKEND", "none"):
            with patch.object(ToolkitService, "_add_kb_tools") as mock_add_kb_tools:
                with pytest.raises(ToolException):
                    ToolkitService.add_context_tools(
                        assistant=mock_assistant,
                        request=None,
                        llm_model="gpt-4",
                        user=mock_user,
                        request_uuid="test-uuid",
                    )

        mock_add_kb_tools.assert_not_called()

    def test_add_context_tools_raises_when_retrieval_unavailable_for_code_context(self, mock_assistant, mock_user):
        """Test add_context_tools raises ToolException for CODE context when retrieval backend is disabled."""
        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_assistant.context = [context]

        with patch("codemie.service.tools.toolkit_service.config.RETRIEVAL_BACKEND", "none"):
            with patch.object(ToolkitService, "_add_code_tools") as mock_add_code_tools:
                with pytest.raises(ToolException):
                    ToolkitService.add_context_tools(
                        assistant=mock_assistant,
                        request=None,
                        llm_model="gpt-4",
                        user=mock_user,
                        request_uuid="test-uuid",
                    )

        mock_add_code_tools.assert_not_called()

    def test_add_context_tools_unaffected_when_retrieval_available(self, mock_assistant, mock_user):
        """Test add_context_tools builds tools normally for PROVIDER context when retrieval is available."""
        context = Context(context_type=ContextType.PROVIDER, name="test-provider-context")
        mock_assistant.context = [context]

        mock_provider_tool = Mock(spec=BaseTool)

        def fake_add_provider_context_tools(tools, *args, **kwargs):
            tools.append(mock_provider_tool)

        with patch("codemie.service.tools.toolkit_service.config.RETRIEVAL_BACKEND", "elasticsearch"):
            with patch.object(
                ToolkitService, "_add_provider_context_tools", side_effect=fake_add_provider_context_tools
            ) as mock_add_provider_context_tools:
                tools = ToolkitService.add_context_tools(
                    assistant=mock_assistant,
                    request=None,
                    llm_model="gpt-4",
                    user=mock_user,
                    request_uuid="test-uuid",
                )

        mock_add_provider_context_tools.assert_called_once()
        assert tools == [mock_provider_tool]

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_workflow_referenced_assistant_keeps_deselected_tools(self, mock_code_toolkit, mock_user, mock_request):
        """A workflow step that references an existing, persisted assistant loads that Assistant record
        directly (Assistant.get_by_id) and runs it through the same ToolkitService.add_context_tools path
        used at chat time. Task 2 (field inheritance) and Task 4 (runtime gating) should already make the
        loaded assistant's disabled_context_tools take effect here with no extra wiring."""
        # A real, persisted-shape Assistant (not a Mock) with a CODE context and the repo-tree tool
        # deselected. toolkits selects the V2 (filtering) repo tree variant to prove the V2 variant
        # stays unaffected by deselecting the standard tool name (AC9 / spec D1).
        saved_assistant = Assistant(
            id="wf-ref-asst",
            name="Workflow Referenced Assistant",
            description="test description",
            system_prompt="test system prompt",
            project="test-project",
            toolkits=[ToolKitDetails(toolkit="Code", tools=[ToolDetails(name=REPO_TREE_TOOL_V2.name)])],
            context=[Context(context_type=ContextType.CODE, name="test-repo")],
            disabled_context_tools=["get_repository_file_tree"],
            llm_model_type="gpt-4",
            created_date="2022-01-02T00:00:00.000Z",
            update_date="2022-01-02T00:00:00.000Z",
        )

        mock_search_tool = Mock(spec=BaseTool)
        mock_repo_tree_tool = Mock(spec=BaseTool)
        mock_code_toolkit.search_code_tool.return_value = mock_search_tool
        mock_code_toolkit.get_repo_tree_tool.return_value = mock_repo_tree_tool

        mock_code_fields = CodeFields(app_name="test-project", repo_name="test-repo", index_type=CodeIndexType.CODE)

        with patch.object(Assistant, "get_by_id", return_value=saved_assistant) as mock_get_by_id:
            loaded_assistant = Assistant.get_by_id("wf-ref-asst")

        mock_get_by_id.assert_called_once_with("wf-ref-asst")

        with patch("codemie.service.tools.toolkit_service.config.RETRIEVAL_BACKEND", "elasticsearch"):
            with patch.object(ToolkitService, "_get_code_fields", return_value=mock_code_fields):
                tools = ToolkitService.add_context_tools(
                    assistant=loaded_assistant,
                    request=mock_request,
                    llm_model="gpt-4",
                    user=mock_user,
                    request_uuid="test-uuid",
                )

        # The V2 repo-tree tool (independently selected via toolkits) is present, with_filtering=True,
        # despite the standard tool name being deselected; the (non-deselected) search tool is too.
        mock_code_toolkit.get_repo_tree_tool.assert_called_once_with(
            code_fields=mock_code_fields,
            is_react=True,
            user_input=mock_request.text,
            with_filtering=True,
            standard_tree_deselected=True,
        )
        mock_code_toolkit.search_code_tool.assert_called_once()
        assert mock_repo_tree_tool in tools
        assert mock_search_tool in tools

    @patch.object(CodeIndexInfo, 'filter_by_project_and_repo')
    def test_find_code_index(self, mock_filter):
        """Test _find_code_index finds code index."""
        # Setup
        mock_code_index = Mock(spec=CodeIndexInfo)
        mock_filter.return_value = [mock_code_index]

        # Call method
        result = ToolkitService._find_code_index(project_name="test-project", repo_name="test-repo")

        # Assertions
        assert result == mock_code_index
        mock_filter.assert_called_once_with(project_name="test-project", repo_name="test-repo")

    @patch.object(CodeIndexInfo, 'filter_by_project_and_repo')
    def test_find_code_index_not_found(self, mock_filter):
        """Test _find_code_index when index is not found."""
        # Setup
        mock_filter.return_value = []

        # Call method
        result = ToolkitService._find_code_index(project_name="test-project", repo_name="test-repo")

        # Assertions
        assert result is None

    def test_get_code_fields(self, mock_assistant):
        """Test _get_code_fields returns CodeFields object."""
        # Setup
        context = Context(context_type=ContextType.CODE, name="test-repo")
        mock_code_index = Mock(spec=CodeIndexInfo)
        mock_code_index.index_type = "code"
        mock_code_index.repo_type = "git"

        # Mock _find_code_index
        with patch.object(ToolkitService, '_find_code_index', return_value=mock_code_index):
            # Call method
            result = ToolkitService._get_code_fields(mock_assistant, context)

        # Assertions
        assert isinstance(result, CodeFields)
        assert result.app_name == mock_assistant.project
        assert result.repo_name == context.name
        assert result.index_type == CodeIndexType.CODE

    def test_get_code_fields_raises_exception(self, mock_assistant):
        """Test _get_code_fields raises ToolException when index not found."""
        # Setup
        context = Context(context_type=ContextType.CODE, name="test-repo")

        # Mock _find_code_index to return None
        with patch.object(ToolkitService, '_find_code_index', return_value=None):
            # Call method - should raise ToolException
            with pytest.raises(ToolException) as exc_info:
                ToolkitService._get_code_fields(mock_assistant, context)

            # Assertions
            assert "Repository: test-repo is not found" in str(exc_info.value)

    def test_find_index(self):
        """Test _find_index finds index by type."""
        # Setup
        mock_index = Mock(spec=KnowledgeBaseIndexInfo)

        # Mock the filter method on the class
        with patch.object(KnowledgeBaseIndexInfo, 'filter_by_project_and_repo', return_value=[mock_index]):
            # Call method
            result = ToolkitService._find_index(
                klass=KnowledgeBaseIndexInfo, project_name="test-project", repo_name="test-repo"
            )

        # Assertions
        assert result == mock_index

    def test_find_index_not_found(self):
        """Test _find_index when index is not found."""
        # Mock the filter method to return empty list
        with patch.object(KnowledgeBaseIndexInfo, 'filter_by_project_and_repo', return_value=[]):
            # Call method
            result = ToolkitService._find_index(
                klass=KnowledgeBaseIndexInfo, project_name="test-project", repo_name="test-repo"
            )

        # Assertions
        assert result is None

    @patch("codemie.service.tools.toolkit_service.IdeToolkit")
    @patch("codemie.service.settings.settings.SettingsService")
    def test_add_ide_tools(self, mock_settings_service, mock_ide_toolkit, mock_user):
        """Test add_ide_tools adds IDE integration tools."""
        # Setup
        mock_request = Mock(spec=IdeChatRequest)
        mock_request.ide_installation_id = "test-ide-id"
        mock_request.ide_request_id = "test-request-id"

        mock_tool_def = Mock()
        mock_tool_def.subject = "plugin-key.test_tool"
        mock_request.tools = [mock_tool_def]

        mock_settings = Mock()
        mock_settings.credential.return_value = "plugin-key"
        mock_settings_service.get_ide_settings.return_value = mock_settings
        mock_settings_service.PLUGIN_KEY = "plugin_key"

        mock_tool = Mock(spec=BaseTool)
        mock_ide_toolkit.return_value.get_tools.return_value = [mock_tool]

        # Call method
        result = ToolkitService.add_ide_tools(mock_request, mock_user)

        # Assertions
        assert len(result) == 1

    @patch("codemie.service.settings.settings.SettingsService")
    def test_add_ide_tools_invalid_settings(self, mock_settings_service, mock_user):
        """Test add_ide_tools raises ToolException when settings are invalid."""
        # Setup
        mock_request = Mock(spec=IdeChatRequest)
        mock_request.ide_installation_id = "test-ide-id"
        mock_settings_service.get_ide_settings.return_value = None

        # Call method - should raise ToolException
        with pytest.raises(ToolException) as exc_info:
            ToolkitService.add_ide_tools(mock_request, mock_user)

        # Assertions
        assert "Invalid IDE request" in str(exc_info.value)

    @patch("codemie.service.tools.toolkit_service.get_decoded_csv", return_value={})
    @patch("codemie.service.tools.toolkit_service.MarkdownCacheService")
    @patch("codemie.service.tools.toolkit_service.EmailAnalysisTool")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisConfig")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit")
    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_add_file_tools(
        self,
        mock_get_llm,
        mock_llm_service,
        mock_file_toolkit,
        mock_file_config,
        mock_email_tool,
        mock_cache_service,
        mock_decoded_csv,
        mock_assistant,
    ):
        """Test add_file_tools adds file analysis tools including EmailAnalysisTool."""
        # Setup
        mock_file_object = Mock(spec=FileObject)
        mock_file_object.is_image.return_value = False

        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm

        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]

        mock_tool = Mock(spec=BaseTool)
        mock_file_toolkit.get_toolkit.return_value.get_tools.return_value = [mock_tool]

        mock_email_instance = Mock(spec=BaseTool)
        mock_email_instance.name = "email_analysis_tool"
        mock_email_tool.return_value = mock_email_instance

        result = ToolkitService.add_file_tools(mock_assistant, [mock_file_object], "test-uuid")

        # EmailAnalysisTool is always appended in addition to the file toolkit tool
        assert len(result) == 2
        tool_names = [getattr(t, "name", None) for t in result]
        assert "email_analysis_tool" in tool_names

    @patch("codemie.service.tools.toolkit_service.EmailAnalysisTool")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisConfig")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit")
    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_add_file_tools_always_includes_email_tool_without_files(
        self, mock_get_llm, mock_llm_service, mock_file_toolkit, mock_file_config, mock_email_tool, mock_assistant
    ):
        """EmailAnalysisTool is included even when no files are uploaded."""
        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm
        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]

        mock_email_instance = Mock(spec=BaseTool)
        mock_email_instance.name = "email_analysis_tool"
        mock_email_tool.return_value = mock_email_instance

        result = ToolkitService.add_file_tools(mock_assistant, [], "test-uuid")

        assert any(getattr(t, "name", None) == "email_analysis_tool" for t in result)
        mock_file_toolkit.get_toolkit.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.get_decoded_csv", return_value={})
    @patch("codemie.service.tools.toolkit_service.MarkdownCacheService")
    @patch("codemie.service.tools.toolkit_service.EmailAnalysisTool")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit")
    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_add_file_tools_no_duplicate_email_tool_when_already_provided(
        self,
        mock_get_llm,
        mock_llm_service,
        mock_file_toolkit,
        mock_email_tool,
        mock_cache_service,
        mock_decoded_csv,
        mock_assistant,
    ):
        """EmailAnalysisTool is not duplicated if FileAnalysisToolkit already returned one."""
        mock_file_object = Mock(spec=FileObject)
        mock_file_object.is_image.return_value = False

        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm
        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]

        # FileAnalysisToolkit already returns an EmailAnalysisTool-like tool
        existing_email_tool = Mock(spec=BaseTool)
        existing_email_tool.name = "email_analysis_tool"
        mock_file_toolkit.get_toolkit.return_value.get_tools.return_value = [existing_email_tool]

        result = ToolkitService.add_file_tools(mock_assistant, [mock_file_object], "test-uuid")

        email_tools = [t for t in result if getattr(t, "name", None) == "email_analysis_tool"]
        assert len(email_tools) == 1
        mock_email_tool.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.EmailAnalysisTool")
    @patch("codemie.service.tools.toolkit_service.FileAnalysisConfig")
    @patch("codemie.service.tools.toolkit_service.VisionToolkit")
    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_add_file_tools_with_images(
        self, mock_get_llm, mock_llm_service, mock_vision_toolkit, mock_file_config, mock_email_tool, mock_assistant
    ):
        """Test add_file_tools processes image files and still includes EmailAnalysisTool."""
        # Setup
        mock_file_object = Mock(spec=FileObject)
        mock_file_object.is_image.return_value = True

        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm

        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]  # Has multimodal but using non-multimodal

        mock_tool = Mock(spec=BaseTool)
        mock_vision_toolkit.get_toolkit.return_value.get_tools.return_value = [mock_tool]

        mock_email_instance = Mock(spec=BaseTool)
        mock_email_instance.name = "email_analysis_tool"
        mock_email_tool.return_value = mock_email_instance

        # Mock FileService - need to patch where it's actually used, not imported
        with patch(
            "codemie.service.file_service.file_service.FileService.get_file_object", return_value=mock_file_object
        ):
            result = ToolkitService.add_file_tools(mock_assistant, [mock_file_object], "test-uuid")

        # Assertions
        assert len(result) == 2  # vision tool + EmailAnalysisTool
        mock_vision_toolkit.get_toolkit.assert_called_once()

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_initialize_llm_for_files_multimodal(self, mock_get_llm, mock_llm_service, mock_assistant):
        """Test _initialize_llm_for_files with multimodal LLM."""
        # Setup
        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm

        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4-vision"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]

        # Call method
        llm, is_multimodal = ToolkitService._initialize_llm_for_files(mock_assistant, "test-uuid")

        # Assertions
        assert llm == mock_llm
        assert is_multimodal is True

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_initialize_llm_for_files_non_multimodal(self, mock_get_llm, mock_llm_service, mock_assistant):
        """Test _initialize_llm_for_files with non-multimodal LLM."""
        # Setup
        mock_llm = Mock()
        mock_get_llm.return_value = mock_llm

        mock_llm_service.get_llm_deployment_name.return_value = "gpt-4"
        mock_llm_service.get_multimodal_llms.return_value = ["gpt-4-vision"]

        # Call method
        llm, is_multimodal = ToolkitService._initialize_llm_for_files(mock_assistant, "test-uuid")

        # Assertions
        assert llm == mock_llm
        assert is_multimodal is False

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    def test_initialize_llm_for_files_uses_resolved_model(self, mock_get_llm, mock_llm_service, mock_assistant):
        """The file LLM follows the model build_agent resolved, not the assistant's own model."""
        mock_assistant.llm_model_type = "own-model"
        mock_llm_service.get_llm_deployment_name.side_effect = lambda name: name
        mock_llm_service.get_multimodal_llms.return_value = ["resolved-model", "own-model"]

        ToolkitService._initialize_llm_for_files(mock_assistant, "test-uuid", llm_model="resolved-model")

        mock_llm_service.get_llm_deployment_name.assert_called_once_with("resolved-model")
        assert mock_get_llm.call_args.kwargs["llm_model"] == "resolved-model"

    def test_get_non_image_files(self):
        """Test _get_non_image_files extracts non-image files."""
        # Setup
        mock_file_1 = Mock(spec=FileObject)
        mock_file_1.is_image.return_value = False

        mock_file_2 = Mock(spec=FileObject)
        mock_file_2.is_image.return_value = True

        mock_file_3 = Mock(spec=FileObject)
        mock_file_3.is_image.return_value = False

        # Call method
        result = ToolkitService._get_non_image_files([mock_file_1, mock_file_2, mock_file_3])

        # Assertions
        assert len(result) == 2

    @patch("codemie.service.tools.toolkit_service.VisionToolkit")
    def test_process_image_files(self, mock_vision_toolkit):
        """Test _process_image_files processes image files."""
        # Setup
        mock_file_1 = Mock(spec=FileObject)
        mock_file_1.is_image.return_value = True

        mock_file_2 = Mock(spec=FileObject)
        mock_file_2.is_image.return_value = False

        mock_llm = Mock()
        mock_tool = Mock(spec=BaseTool)
        mock_vision_toolkit.get_toolkit.return_value.get_tools.return_value = [mock_tool]

        # Call method
        result = ToolkitService._process_image_files([mock_file_1, mock_file_2], mock_llm)

        # Assertions
        assert len(result) == 1
        mock_vision_toolkit.get_toolkit.assert_called_once()

    @patch("codemie.service.tools.toolkit_service.config")
    @patch("codemie.service.tools.toolkit_service.ToolkitLookupService")
    def test_get_tools_with_smart_lookup(
        self, mock_lookup_service, mock_config, mock_assistant, mock_request, mock_user
    ):
        """Test get_tools with smart lookup enabled."""
        # Setup
        mock_config.TOOLS_SMART_LOOKUP_ENABLED = True
        mock_config.TOOL_SELECTION_MAX_BOUND_TOOLS = 128
        mock_assistant.toolkits = []  # No configured tools
        mock_assistant.skill_ids = []  # No attached skills

        mock_toolkit = ToolKit(toolkit="test_toolkit", tools=[Tool(name="test_tool", description="Test", label="Test")])

        mock_lookup_service.build_search_query_with_history.return_value = "test query"
        mock_lookup_service.get_tools_by_query.return_value = [mock_toolkit]

        # Mock dependencies
        with patch.object(ToolkitService, 'get_core_tools', return_value=[]):
            with patch.object(ToolkitService, 'add_context_tools', return_value=[]):
                with patch.object(ToolkitService, '_get_tools', return_value=([], [])):
                    # Call method
                    ToolkitService.get_tools(
                        assistant=mock_assistant,
                        request=mock_request,
                        user=mock_user,
                        llm_model="gpt-4",
                        request_uuid="test-uuid",
                        smart_tool_selection_enabled=True,
                    )

        # Assertions
        mock_lookup_service.build_search_query_with_history.assert_called_once_with(mock_request)
        mock_lookup_service.get_tools_by_query.assert_called_once()
        call_kwargs = mock_lookup_service.get_tools_by_query.call_args.kwargs
        assert call_kwargs["query"] == "test query"
        assert call_kwargs["limit"] is None
        assert call_kwargs["max_tools"] == 128

    def test_get_tools_binds_sharepoint_download_to_the_request_workspace(
        self, mock_assistant, mock_request, mock_user
    ):
        import json

        from codemie_tools.sharepoint.file_retrieval import DriveFile
        from codemie_tools.sharepoint.models import SharePointConfig
        from codemie_tools.sharepoint.tools import SharePointTool

        data = b"\x89PNG\r\n\x1a\n\x00\xff"
        config = SharePointConfig(auth_type="oauth", access_token="delegated-token")
        config.bind_delegated_user(mock_user.id)
        tool = SharePointTool(config=config)
        item = DriveFile("/drives/drive/items/item", "report.png", len(data), None)

        with (
            patch.object(ToolkitService, "get_core_tools", return_value=[tool]),
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            patch("codemie_tools.sharepoint.tools.resolve_file", return_value=item),
            patch("codemie_tools.sharepoint.tools.fetch_file", return_value=data),
            patch("codemie.service.sharepoint_workspace_service.AgentWorkspaceService") as service_class,
        ):
            workspace = service_class.return_value
            workspace.get_or_create_workspace_for_conversation.return_value.id = "active-workspace"
            workspace.upsert_binary_file.side_effect = lambda _workspace_id, path, *_args, **_kwargs: Mock(path=path)
            workspace.download_raw_bytes.return_value = data
            (result_tool,) = ToolkitService.get_tools(
                assistant=mock_assistant,
                request=mock_request,
                user=mock_user,
                llm_model="gpt-4",
                request_uuid="test-uuid",
            )
            service_class.assert_not_called()
            output = json.loads(
                result_tool.invoke({"method": "GET", "relative_url": item.path, "operation": "download_to_workspace"})
            )

        path = output["workspace_path"]
        assert path.startswith("sharepoint/") and path.endswith("/report.png")
        workspace.get_or_create_workspace_for_conversation.assert_called_once_with(
            mock_request.conversation_id, mock_user
        )
        workspace.upsert_binary_file.assert_called_once_with(
            "active-workspace", path, data, mock_user, mime_type="image/png"
        )

    @pytest.mark.parametrize("existing", [False, True])
    @pytest.mark.parametrize("policy", ["auto_approve", "approve_for_me", "ask_for_approval"])
    def test_sharepoint_download_creates_or_reuses_workspace_for_each_policy(
        self, mock_request, mock_user, existing, policy
    ):
        import json

        from codemie.agents.tool_confirmation.confirmation_gate import call_needs_confirmation
        from codemie.core.models import ToolCallPolicy
        from codemie.rest_api.models.agent_workspace import AgentWorkspace
        from codemie.service.agent_workspace_service import AgentWorkspaceService
        from codemie_tools.sharepoint.file_retrieval import DriveFile
        from codemie_tools.sharepoint.models import SharePointConfig
        from codemie_tools.sharepoint.tools import SharePointTool

        config = SharePointConfig(auth_type="oauth", access_token="delegated-token")
        config.bind_delegated_user(mock_user.id)
        tool = SharePointTool(config=config)
        service = AgentWorkspaceService.__new__(AgentWorkspaceService)
        service.repository = Mock()
        service.repository.get_folder_owner.return_value = None
        service.file_repository = Mock()
        service.file_repository.read_file.return_value.content = b"data"
        workspace = AgentWorkspace(
            id="workspace-id", conversation_id=mock_request.conversation_id, user_id=mock_user.id
        )
        store = {"workspace": workspace if existing else None, "files": {}}
        service.repository.get_by_conversation_for_user.side_effect = lambda *_: store["workspace"]
        service.repository.get_by_id_for_user.side_effect = lambda *_: store["workspace"]

        def save_workspace(item):
            item.id = "workspace-id"
            store["workspace"] = item

        service.repository.save_workspace.side_effect = save_workspace
        service.repository.get_file.side_effect = lambda _id, path, **_: store["files"].get(path)
        service.repository.save_file.side_effect = lambda item: store["files"].setdefault(item.path, item)
        service.repository.list_files.side_effect = lambda _id: list(store["files"].values())
        item = DriveFile("/drives/drive/items/item", "report.txt", 4, None)
        call = {
            "name": tool.name,
            "args": {"method": "GET", "relative_url": item.path, "operation": "download_to_workspace"},
        }

        with (
            patch("codemie.service.sharepoint_workspace_service.AgentWorkspaceService", return_value=service),
            patch("codemie.service.agent_workspace_service.ensure_conversation_readable"),
            patch.object(service, "sync_uploaded_files"),
            patch.object(service, "_get_conversation_uploaded_file_urls", return_value=[]),
            patch.object(service, "_get_conversation_uploaded_files", return_value=[]),
            patch("codemie_tools.sharepoint.tools.resolve_file", return_value=item),
            patch("codemie_tools.sharepoint.tools.fetch_file", return_value=b"data"),
        ):
            ToolkitService._bind_sharepoint_file_operations(
                [tool], mock_user, mock_request.conversation_id, "gpt-4", "request-id", "project"
            )
            assert call_needs_confirmation(ToolCallPolicy(policy), {tool.name: tool}, call) is (
                policy != "auto_approve"
            )
            output = json.loads(tool.invoke(call["args"]))
            files = service.list_files(store["workspace"].id, mock_user)

        path = output["workspace_path"]
        assert path.startswith("sharepoint/") and path.endswith("/report.txt")
        assert [item.path for item in files] == [path]
        assert service.repository.save_workspace.call_count == (0 if existing else 1)
        service.file_repository.write_file.assert_called_once()
        assert service.file_repository.write_file.call_args.kwargs["content"] == b"data"

    @pytest.mark.parametrize(
        "stage,error,expected",
        [
            (
                "get_or_create_workspace_for_conversation",
                PermissionError("secret"),
                "Workspace creation failed: storage permission was denied",
            ),
            ("upsert_binary_file", PermissionError("secret"), "storage permission was denied"),
            ("upsert_binary_file", TimeoutError("secret"), "operation timed out"),
            ("upsert_binary_file", ConnectionError("secret"), "storage connection failed"),
            ("upsert_binary_file", FileNotFoundError("secret"), "storage location was not found"),
            ("upsert_binary_file", RuntimeError("storage unavailable"), "storage is unavailable"),
            ("upsert_binary_file", RuntimeError("secret"), "cause could not be safely classified"),
            (
                "get_or_create_workspace_for_conversation",
                ValidationException("Workspace 'secret' not found"),
                "conversation is unavailable or access is denied",
            ),
            (
                "upsert_binary_file",
                ValidationException("file_path is invalid: secret"),
                "file path is invalid or reserved",
            ),
            (
                "upsert_binary_file",
                ValidationException("Workspace 'secret' not found"),
                "workspace is unavailable or access is denied",
            ),
        ],
    )
    def test_sharepoint_workspace_failure_reports_stage_and_type_without_secrets(
        self, mock_user, stage, error, expected
    ):
        from codemie_tools.sharepoint.file_retrieval import DriveFile
        from codemie_tools.sharepoint.models import SharePointConfig
        from codemie_tools.sharepoint.tools import SharePointTool

        config = SharePointConfig(auth_type="oauth", access_token="delegated-token")
        config.bind_delegated_user(mock_user.id)
        tool = SharePointTool(config=config)
        item = DriveFile("/drives/drive/items/item", "report.txt", 4, None)
        with (
            patch("codemie.service.sharepoint_workspace_service.AgentWorkspaceService") as service_class,
            patch("codemie_tools.sharepoint.tools.resolve_file", return_value=item),
            patch("codemie_tools.sharepoint.tools.fetch_file", return_value=b"data"),
            patch("codemie_tools.sharepoint.workspace_errors.logger") as error_logger,
        ):
            getattr(service_class.return_value, stage).side_effect = error
            ToolkitService._bind_sharepoint_file_operations(
                [tool], mock_user, "conversation", "model", "request", "project"
            )
            result = tool.invoke(
                {
                    "type": "tool_call",
                    "name": tool.name,
                    "id": "test-call",
                    "args": {"method": "GET", "relative_url": item.path, "operation": "download_to_workspace"},
                }
            )
        assert result.status == "error"
        assert expected in result.content
        assert "secret" not in result.content
        error_logger.error.assert_called_once()
        log_args = error_logger.error.call_args.args
        assert "secret" not in str(log_args)
        assert log_args[4] in result.content
        assert "Reference:" in result.content
        assert "SharePoint workspace failure:" in log_args[0]
        assert "workspace_path" not in result.content

    @pytest.mark.parametrize("backend", ["google", "aws"])
    @pytest.mark.parametrize(
        "stage", ["get_or_create_workspace_for_conversation", "upsert_binary_file", "download_raw_bytes"]
    )
    def test_sharepoint_storage_permission_errors_are_classified_at_each_stage(self, mock_user, backend, stage):
        from botocore.exceptions import ClientError
        from google.api_core.exceptions import Forbidden

        from codemie_tools.sharepoint.file_retrieval import DriveFile
        from codemie_tools.sharepoint.models import SharePointConfig
        from codemie_tools.sharepoint.tools import SharePointTool

        config = SharePointConfig(auth_type="oauth", access_token="delegated-token")
        config.bind_delegated_user(mock_user.id)
        tool = SharePointTool(config=config)
        item = DriveFile("/drives/drive/items/item", "report.txt", 4, None)
        if backend == "google":
            error = Forbidden("private-secret")
        else:
            error = ClientError(
                {
                    "Error": {"Code": "AccessDenied", "Message": "private-secret"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "PutObject",
            )
        with (
            patch("codemie.service.sharepoint_workspace_service.AgentWorkspaceService") as service_class,
            patch("codemie_tools.sharepoint.tools.resolve_file", return_value=item),
            patch("codemie_tools.sharepoint.tools.fetch_file", return_value=b"data"),
            patch("codemie_tools.sharepoint.workspace_errors.logger") as error_logger,
        ):
            service = service_class.return_value
            service.get_or_create_workspace_for_conversation.return_value.id = "workspace"
            service.upsert_binary_file.side_effect = lambda _wid, path, *_args, **_kwargs: Mock(path=path)
            getattr(service, stage).side_effect = error
            ToolkitService._bind_sharepoint_file_operations(
                [tool], mock_user, "conversation", "model", "request", "project"
            )
            result = tool.invoke(
                {
                    "type": "tool_call",
                    "name": tool.name,
                    "id": "call",
                    "args": {"method": "GET", "relative_url": item.path, "operation": "download_to_workspace"},
                }
            )
        assert result.status == "error"
        assert "authorization was denied" in result.content
        assert "private-secret" not in result.content
        assert "private-secret" not in str(error_logger.error.call_args)
        assert "workspace_path" not in result.content
        if stage == "download_raw_bytes":
            service.delete_file.assert_called_once()

    @staticmethod
    def _jira_tool():
        from codemie_tools.core.project_management.jira.models import JiraConfig
        from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

        return GenericJiraIssueTool(config=JiraConfig(url="https://jira.example.com", token="abc123"))

    def test_jira_attachment_operations_bound_to_user_and_conversation(self, mock_user):
        tool = self._jira_tool()
        other = Mock(spec=BaseTool)

        with (
            patch("codemie.service.stored_file_service.save_stored_file", return_value="attachments/1/a.xlsx") as save,
            patch("codemie.service.tools.toolkit_service.config.JIRA_ATTACHMENT_MAX_BYTES", 111),
            patch("codemie.service.tools.toolkit_service.config.JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES", 222),
        ):
            ToolkitService._bind_jira_attachment_operations([other, tool], mock_user, "conversation")
            assert tool._attachment_writer("attachments/1/a.xlsx", b"x", "mime/type") == "attachments/1/a.xlsx"
            assert tool.attachment_max_bytes == 111
            assert tool.attachment_max_uncompressed_bytes == 222
            assert tool._attachment_user_id == mock_user.id

        write = save.call_args.args[0]
        assert (write.conversation_id, write.user, write.path, write.content, write.mime) == (
            "conversation",
            mock_user,
            "attachments/1/a.xlsx",
            b"x",
            "mime/type",
        )
        assert save.call_args.kwargs == {"vendor": "Jira"}

    def test_jira_attachment_operations_absent_without_conversation(self, mock_user):
        tool = self._jira_tool()

        ToolkitService._bind_jira_attachment_operations([tool], mock_user, None)

        assert tool._attachment_writer is None

    def test_get_tools_wires_stored_file_bindings_for_jira_and_code_executor(
        self, mock_assistant, mock_request, mock_user
    ):
        from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
        from codemie_tools.data_management.code_executor.models import ExecutionMode
        from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

        jira_tool = self._jira_tool()
        executor = CodeExecutorTool(file_repository=Mock(), user_id=mock_user.id, execution_mode=ExecutionMode.SANDBOX)

        with (
            patch.object(ToolkitService, "get_core_tools", return_value=[jira_tool, executor]),
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
        ):
            result = ToolkitService.get_tools(
                assistant=mock_assistant,
                request=mock_request,
                user=mock_user,
                llm_model="gpt-4",
                request_uuid="test-uuid",
            )

        assert jira_tool._attachment_writer is not None
        assert executor.generated_files is not None
        assert any(isinstance(tool, StoredFileAnalysisTool) for tool in result)

    def test_real_assembly_binds_file_system_code_executor_to_stored_files(
        self, mock_assistant, mock_request, mock_user
    ):
        """The Code Executor comes from the File System toolkit, built after the core tools; it must still be bound."""
        from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
        from codemie_tools.data_management.file_system.toolkit import FileSystemToolkit

        mock_assistant.toolkits = [
            ToolKit(
                toolkit=ToolSet.FILE_SYSTEM,
                tools=[Tool(name="code_executor", description="Run code", label="Code Executor")],
            )
        ]
        mock_request.file_names = None
        mock_request.skill_ids = None
        mock_user.is_admin = False

        with (
            patch.object(FileSystemToolkit, "_is_code_executor_offered", return_value=True),
            patch.object(FileSystemToolkit, "_is_file_system_tools_enabled", return_value=False),
            patch("codemie.service.tools.toolkit_settings_service.ToolkitSettingService._build_image_generator"),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials"),
            patch("codemie.service.tools.toolkit_settings_service.FileRepositoryFactory.get_current_repository"),
            patch("codemie.service.settings.settings.SettingsService.get_file_system_config", return_value=None),
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
        ):
            result = ToolkitService.get_tools(
                assistant=mock_assistant,
                request=mock_request,
                user=mock_user,
                llm_model="gpt-4",
                request_uuid="test-uuid",
            )

        executors = [tool for tool in result if isinstance(tool, CodeExecutorTool)]
        assert executors, "the File System toolkit should have contributed a Code Executor"
        for executor in executors:
            assert executor.generated_files is not None

    def test_get_tools_leaves_stored_file_bindings_off_without_a_conversation(
        self, mock_assistant, mock_request, mock_user
    ):
        from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

        mock_request.conversation_id = None
        jira_tool = self._jira_tool()

        with (
            patch.object(ToolkitService, "get_core_tools", return_value=[jira_tool]),
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
        ):
            result = ToolkitService.get_tools(
                assistant=mock_assistant,
                request=mock_request,
                user=mock_user,
                llm_model="gpt-4",
                request_uuid="test-uuid",
            )

        assert jira_tool._attachment_writer is None
        assert not any(isinstance(tool, StoredFileAnalysisTool) for tool in result)

    @pytest.mark.parametrize("failure", ["missing", "mismatch"])
    def test_sharepoint_download_rejects_unverified_storage(self, mock_user, failure):
        from codemie.service.sharepoint_workspace_service import save_sharepoint_file

        with patch("codemie.service.sharepoint_workspace_service.AgentWorkspaceService") as service_class:
            service = service_class.return_value
            service.get_or_create_workspace_for_conversation.return_value.id = "workspace"
            service.upsert_binary_file.side_effect = lambda _wid, path, *_args, **_kwargs: Mock(path=path)
            if failure == "missing":
                service.download_raw_bytes.side_effect = FileNotFoundError("sensitive-storage-url")
            else:
                service.download_raw_bytes.return_value = b"different"
            with pytest.raises(ToolException, match="Workspace verification failed") as exc:
                save_sharepoint_file("report.txt", b"data", mock_user, "conversation")
            assert "sensitive-storage-url" not in str(exc.value)
            service.delete_file.assert_called_once()

    @patch("codemie.service.tools.toolkit_service.ToolkitSettingService.get_workspace_image_generation_tool")
    def test_get_tools_adds_workspace_image_tool_when_enabled(
        self, mock_get_workspace_image_tool, mock_assistant, mock_request, mock_user
    ):
        # Tool exposure is based on assistant capability. The request flag can only disable.
        mock_assistant.enable_image_generation = True
        mock_request.enable_image_generation = True
        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = GENERATE_WORKSPACE_IMAGE_TOOL_V2.name
        mock_get_workspace_image_tool.return_value = mock_tool

        with patch.object(ToolkitService, 'get_core_tools', return_value=[]):
            with patch.object(ToolkitService, 'add_context_tools', return_value=[]):
                with patch.object(ToolkitService, '_get_tools', return_value=([], [])):
                    result = ToolkitService.get_tools(
                        assistant=mock_assistant,
                        request=mock_request,
                        user=mock_user,
                        llm_model="gpt-4",
                        request_uuid="test-uuid",
                    )

        assert result == [mock_tool]
        mock_get_workspace_image_tool.assert_called_once_with(mock_assistant, mock_user, mock_request)

    @patch("codemie.service.tools.toolkit_service.ToolkitSettingService.get_workspace_image_generation_tool")
    def test_get_tools_does_not_add_workspace_image_tool_when_assistant_disabled(
        self, mock_get_workspace_image_tool, mock_assistant, mock_request, mock_user
    ):
        """
        Covers branch:
            if not assistant_enabled: return tools

        Assistant capability flag = False must block image tool even if request asks for it.
        """
        mock_assistant.enable_image_generation = False
        mock_request.enable_image_generation = True

        with patch.object(ToolkitService, 'get_core_tools', return_value=[]):
            with patch.object(ToolkitService, 'add_context_tools', return_value=[]):
                with patch.object(ToolkitService, '_get_tools', return_value=([], [])):
                    result = ToolkitService.get_tools(
                        assistant=mock_assistant,
                        request=mock_request,
                        user=mock_user,
                        llm_model="gpt-4",
                        request_uuid="test-uuid",
                    )

        assert result == []
        mock_get_workspace_image_tool.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.ToolkitSettingService.get_workspace_image_generation_tool")
    def test_get_tools_does_not_add_workspace_image_tool_when_request_explicitly_disables(
        self, mock_get_workspace_image_tool, mock_assistant, mock_request, mock_user
    ):
        """
        Covers branch:
            if request_override is False: return tools

        Even when assistant capability flag = True, request can explicitly disable.
        """
        mock_assistant.enable_image_generation = True
        mock_request.enable_image_generation = False

        with patch.object(ToolkitService, 'get_core_tools', return_value=[]):
            with patch.object(ToolkitService, 'add_context_tools', return_value=[]):
                with patch.object(ToolkitService, '_get_tools', return_value=([], [])):
                    result = ToolkitService.get_tools(
                        assistant=mock_assistant,
                        request=mock_request,
                        user=mock_user,
                        llm_model="gpt-4",
                        request_uuid="test-uuid",
                    )

        assert result == []
        mock_get_workspace_image_tool.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.ToolkitSettingService.get_workspace_image_generation_tool")
    def test_get_tools_adds_workspace_image_tool_when_assistant_enabled_and_request_unspecified(
        self, mock_get_workspace_image_tool, mock_assistant, mock_request, mock_user
    ):
        """
        Covers the intended "sub-assistant fix" behavior:
        - assistant.enable_image_generation = True enables the capability
        - request.enable_image_generation = None does not block the tool
        """
        mock_assistant.enable_image_generation = True
        mock_request.enable_image_generation = None

        mock_tool = Mock(spec=BaseTool)
        mock_tool.name = GENERATE_WORKSPACE_IMAGE_TOOL_V2.name
        mock_get_workspace_image_tool.return_value = mock_tool

        with patch.object(ToolkitService, 'get_core_tools', return_value=[]):
            with patch.object(ToolkitService, 'add_context_tools', return_value=[]):
                with patch.object(ToolkitService, '_get_tools', return_value=([], [])):
                    result = ToolkitService.get_tools(
                        assistant=mock_assistant,
                        request=mock_request,
                        user=mock_user,
                        llm_model="gpt-4",
                        request_uuid="test-uuid",
                    )

        assert result == [mock_tool]
        mock_get_workspace_image_tool.assert_called_once_with(mock_assistant, mock_user, mock_request)

    # Smart Tool Selection scope (EPMCDME-9163): ON is an uncapped lookup independent of manual toolkits;
    # OFF keeps the manual selection path unchanged.

    @staticmethod
    def _smart_lookup_toolkits():
        return [
            ToolKit(toolkit="search_tk_a", tools=[Tool(name="search_a", description="a", label="A")]),
            ToolKit(toolkit="search_tk_b", tools=[Tool(name="search_b", description="b", label="B")]),
        ]

    @staticmethod
    def _manual_toolkit():
        return Mock(toolkit="manual_toolkit", tools=[])

    def _run_get_tools(self, assistant, request, user, smart: bool):
        with (
            patch.object(ToolkitService, "get_core_tools", return_value=[]) as core,
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as lookup,
        ):
            lookup.build_search_query_with_history.return_value = "smart query"
            lookup.get_tools_by_query.return_value = self._smart_lookup_toolkits()
            ToolkitService.get_tools(
                assistant=assistant,
                request=request,
                user=user,
                llm_model="gpt-4",
                request_uuid="smart-scope-uuid",
                smart_tool_selection_enabled=smart,
            )
        return core, lookup

    def test_get_tools_smart_on_ignores_manual_toolkit_subset(self, mock_assistant, mock_request, mock_user):
        mock_assistant.toolkits = [self._manual_toolkit()]
        mock_assistant.skill_ids = []
        mock_assistant.context = []
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        core, lookup = self._run_get_tools(mock_assistant, mock_request, mock_user, smart=True)

        lookup.get_tools_by_query.assert_called_once()
        assert lookup.get_tools_by_query.call_args.kwargs["query"] == "smart query"
        assert lookup.get_tools_by_query.call_args.kwargs["limit"] is None
        names = [tk.toolkit for tk in core.call_args.kwargs["assistant_toolkits"]]
        assert names == ["search_tk_a", "search_tk_b"]
        assert "manual_toolkit" not in names

    def test_get_tools_smart_off_preserves_manual_toolkits(self, mock_assistant, mock_request, mock_user):
        manual = self._manual_toolkit()
        mock_assistant.toolkits = [manual]
        mock_assistant.skill_ids = []
        mock_assistant.context = []
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[manual]) as merge:
            core, lookup = self._run_get_tools(mock_assistant, mock_request, mock_user, smart=False)

        merge.assert_called_once_with(mock_assistant)
        lookup.get_tools_by_query.assert_not_called()
        assert core.call_args.kwargs["assistant_toolkits"] == [manual]

    def test_smart_on_includes_feature_flag_toolkits(self, mock_assistant, mock_request, mock_user):
        from codemie.configs.customer_config import CustomerConfig

        mock_assistant.toolkits = [self._manual_toolkit()]
        mock_assistant.skill_ids = []
        mock_assistant.context = []
        mock_request.enable_web_search = True
        mock_request.enable_code_interpreter = None

        with patch.object(CustomerConfig, "is_feature_enabled", return_value=True):
            core, _ = self._run_get_tools(mock_assistant, mock_request, mock_user, smart=True)

        names = [tk.toolkit for tk in core.call_args.kwargs["assistant_toolkits"]]
        assert ToolSet.RESEARCH in names
        assert "search_tk_a" in names

    def test_smart_on_empty_query_falls_back_deterministically(self, mock_assistant, mock_request, mock_user):
        mock_assistant.toolkits = []
        mock_assistant.skill_ids = []
        mock_assistant.context = []
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        results = []
        for _ in range(2):
            with (
                patch.object(ToolkitService, "get_core_tools", return_value=[]) as core,
                patch.object(ToolkitService, "add_context_tools", return_value=[]),
                patch.object(ToolkitService, "_get_tools", return_value=([], [])),
                patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as lookup,
            ):
                lookup.build_search_query_with_history.return_value = None
                ToolkitService.get_tools(
                    assistant=mock_assistant,
                    request=mock_request,
                    user=mock_user,
                    llm_model="gpt-4",
                    request_uuid="empty-query-uuid",
                    smart_tool_selection_enabled=True,
                )
                lookup.get_tools_by_query.assert_not_called()
                results.append(core.call_args.kwargs["assistant_toolkits"])

        assert results[0] == results[1] == []

    def test_smart_on_empty_query_falls_back_to_merged_skill_toolkits(self, mock_assistant, mock_request, mock_user):
        merged = ToolKitDetails(toolkit="author_tk", tools=[ToolDetails(name="author_tool")])
        with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[merged]) as merge:
            core = self._run_smart(mock_assistant, mock_request, mock_user, lookup_toolkits=[], query=None)

        merge.assert_called_once_with(mock_assistant)
        assert core.call_args.kwargs["assistant_toolkits"] == [merged]

    # Smart ON universe = lookup + skill toolkits, with the author's integration settings (review fix D1).

    def _run_smart(self, assistant, request, user, lookup_toolkits, query="smart query"):
        request.enable_web_search = None
        request.enable_code_interpreter = None
        # The skill tools are built from the spec'd user mock, whose User validator reads `roles` unless
        # config.ENV is "local"; an earlier test can leave ENV changed, so keep them out of the universe tests.
        with (
            patch.object(ToolkitService, "get_core_tools", return_value=[]) as core,
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as lookup,
            patch("codemie.service.tools.toolkit_service.create_skill_tool_if_needed", return_value=None),
            patch(
                "codemie.service.tools.toolkit_service.create_skill_companion_file_tool_if_needed", return_value=None
            ),
        ):
            lookup.build_search_query_with_history.return_value = query
            lookup.get_tools_by_query.return_value = lookup_toolkits
            ToolkitService.get_tools(
                assistant=assistant,
                request=request,
                user=user,
                llm_model="gpt-4",
                request_uuid="smart-universe-uuid",
                smart_tool_selection_enabled=True,
            )
        return core

    @staticmethod
    def _pinned_settings():
        from codemie.rest_api.models.settings import SettingsBase

        return SettingsBase.model_construct(id="pinned-int", project_name="test-project")

    @staticmethod
    def _toolkit_named(core, name):
        return next(tk for tk in core.call_args.kwargs["assistant_toolkits"] if tk.toolkit == name)

    def test_smart_on_lookup_toolkit_inherits_author_toolkit_settings(self, mock_assistant, mock_request, mock_user):
        pinned = self._pinned_settings()
        mock_assistant.toolkits = [
            ToolKitDetails(
                toolkit="search_tk_a",
                tools=[ToolDetails(name="search_a"), ToolDetails(name="manual_only")],
                settings=pinned,
                auto_credentials_lookup=False,
            )
        ]

        core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        toolkit = self._toolkit_named(core, "search_tk_a")
        assert toolkit.settings is pinned
        assert toolkit.auto_credentials_lookup is False
        assert [tool.name for tool in toolkit.tools] == ["search_a"]
        untouched = self._toolkit_named(core, "search_tk_b")
        assert getattr(untouched, "settings", None) is None

    def test_smart_on_lookup_tool_inherits_author_tool_settings(self, mock_assistant, mock_request, mock_user):
        pinned = self._pinned_settings()
        mock_assistant.toolkits = [
            ToolKitDetails(
                toolkit="search_tk_b",
                tools=[ToolDetails(name="search_b", settings=pinned, auto_credentials_lookup=False)],
            )
        ]

        core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        toolkit = self._toolkit_named(core, "search_tk_b")
        assert toolkit.settings is None
        assert toolkit.auto_credentials_lookup is True
        (tool,) = toolkit.tools
        assert tool.name == "search_b"
        assert tool.settings is pinned
        assert tool.auto_credentials_lookup is False

    def test_smart_on_author_tool_in_another_toolkit_is_not_inherited(self, mock_assistant, mock_request, mock_user):
        # The author map is keyed by (toolkit, tool name): a same-name tool in another toolkit is not a match.
        pinned = self._pinned_settings()
        mock_assistant.toolkits = [
            ToolKitDetails(
                toolkit="author_tk",
                tools=[ToolDetails(name="search_b", settings=pinned, auto_credentials_lookup=False)],
            )
        ]

        core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        toolkit = self._toolkit_named(core, "search_tk_b")
        assert type(toolkit) is ToolKit
        assert getattr(toolkit.tools[0], "settings", None) is None
        names = [tk.toolkit for tk in core.call_args.kwargs["assistant_toolkits"]]
        assert "author_tk" not in names

    def test_smart_on_partial_selection_splits_author_and_plain_entries(self, mock_assistant, mock_request, mock_user):
        pinned = self._pinned_settings()
        mock_assistant.toolkits = [
            ToolKitDetails(
                toolkit="search_tk_a",
                tools=[ToolDetails(name="search_a")],
                settings=pinned,
                auto_credentials_lookup=False,
            )
        ]
        lookup = [
            ToolKit(
                toolkit="search_tk_a",
                tools=[Tool(name="search_a", description="a"), Tool(name="search_x", description="x")],
            )
        ]

        core = self._run_smart(mock_assistant, mock_request, mock_user, lookup)

        entries = [tk for tk in core.call_args.kwargs["assistant_toolkits"] if tk.toolkit == "search_tk_a"]
        assert len(entries) == 2
        selected, unselected = entries
        assert isinstance(selected, ToolKitDetails)
        assert selected.settings is pinned
        assert selected.auto_credentials_lookup is False
        assert [tool.name for tool in selected.tools] == ["search_a"]
        assert type(unselected) is ToolKit
        assert [tool.name for tool in unselected.tools] == ["search_x"]
        assert getattr(unselected.tools[0], "settings", None) is None

    def test_smart_on_unselected_tools_of_author_toolkit_get_no_settings(self, mock_assistant, mock_request, mock_user):
        mock_assistant.toolkits = [
            ToolKitDetails(
                toolkit="search_tk_a",
                tools=[ToolDetails(name="manual_only")],
                settings=self._pinned_settings(),
                auto_credentials_lookup=False,
            )
        ]

        core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        toolkit = self._toolkit_named(core, "search_tk_a")
        assert type(toolkit) is ToolKit
        assert [tool.name for tool in toolkit.tools] == ["search_a"]

    def test_add_tools_with_creds_builds_a_duplicated_toolkit_name_once(self, mock_assistant, mock_user):
        entries = [
            ToolKitDetails(toolkit=ToolSet.RESEARCH, tools=[ToolDetails(name="google_search_tool_json")]),
            ToolKit(toolkit=ToolSet.RESEARCH, tools=[Tool(name="web_scrapper", description="w")]),
        ]
        factory = Mock(return_value=[])
        with patch.object(ToolkitService, "get_toolkit_methods", return_value={ToolSet.RESEARCH: factory}):
            ToolkitService.add_tools_with_creds(mock_assistant, mock_user, "gpt-4", "uuid", augmented_toolkits=entries)

        factory.assert_called_once()

    def test_smart_on_lookup_failure_falls_back_to_assistant_toolkits(self, mock_assistant, mock_request, mock_user):
        merged = ToolKitDetails(toolkit="author_tk", tools=[ToolDetails(name="author_tool")])
        with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[merged]) as merge:
            core = self._run_smart(mock_assistant, mock_request, mock_user, lookup_toolkits=[])

        merge.assert_called_once_with(mock_assistant)
        assert core.call_args.kwargs["assistant_toolkits"] == [merged]

    def test_smart_on_lookup_filtered_to_empty_falls_back(self, mock_assistant, mock_request, mock_user):
        gated_only = [ToolKit(toolkit=ToolSet.FILE_SYSTEM, tools=[Tool(name="code_executor", description="c")])]
        merged = ToolKitDetails(toolkit="author_tk", tools=[ToolDetails(name="author_tool")])
        with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[merged]):
            core = self._run_smart(mock_assistant, mock_request, mock_user, lookup_toolkits=gated_only)

        assert core.call_args.kwargs["assistant_toolkits"] == [merged]

    def test_smart_on_with_query_keeps_skill_toolkits(self, mock_assistant, mock_request, mock_user):
        mock_assistant.skill_ids = ["skill-1"]
        skill = Mock()
        skill.name = "skill"
        skill.toolkits = [
            ToolKitDetails(toolkit="skill_tk", tools=[ToolDetails(name="skill_tool")]),
            ToolKitDetails(toolkit="search_tk_a", tools=[ToolDetails(name="skill_dup")]),
        ]
        with patch(
            "codemie.service.tools.toolkit_service.SkillContributionsResolver.resolve_skills_for_assistant",
            return_value=[skill],
        ):
            core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        toolkits = core.call_args.kwargs["assistant_toolkits"]
        assert [tk.toolkit for tk in toolkits] == ["search_tk_a", "search_tk_b", "skill_tk", "search_tk_a"]
        # The skill's tool missing from the same-name lookup toolkit is kept, in an entry carrying the
        # skill toolkit's own details rather than merged into the lookup entry.
        search_tk_a_tools = [t.name for tk in toolkits if tk.toolkit == "search_tk_a" for t in tk.tools]
        assert search_tk_a_tools == ["search_a", "skill_dup"]
        assert toolkits[-1] is not skill.toolkits[1]
        assert isinstance(toolkits[-1], ToolKitDetails)

    def test_smart_on_skill_tool_already_in_lookup_is_not_duplicated(self, mock_assistant, mock_request, mock_user):
        mock_assistant.skill_ids = ["skill-1"]
        skill = Mock()
        skill.name = "skill"
        skill.toolkits = [ToolKitDetails(toolkit="search_tk_a", tools=[ToolDetails(name="search_a")])]
        with patch(
            "codemie.service.tools.toolkit_service.SkillContributionsResolver.resolve_skills_for_assistant",
            return_value=[skill],
        ):
            core = self._run_smart(mock_assistant, mock_request, mock_user, self._smart_lookup_toolkits())

        names = [tk.toolkit for tk in core.call_args.kwargs["assistant_toolkits"]]
        assert names == ["search_tk_a", "search_tk_b"]

    def test_smart_on_lookup_capped_at_max_bound_tools_with_gated_tools_excluded(
        self, mock_assistant, mock_request, mock_user
    ):
        # The ceiling is applied inside the lookup over the ranked tool order; gated tools are excluded there
        # so they do not take ceiling slots.
        with patch("codemie.service.tools.toolkit_service.config") as mock_config:
            mock_config.TOOL_SELECTION_MAX_BOUND_TOOLS = 7
            mock_config.DYNAMIC_WEB_SEARCH_TOOLS = ["web_scrapper"]
            mock_config.DYNAMIC_CODE_INTERPRETER_TOOLS = ["code_executor"]
            with patch("codemie.service.tools.smart_toolkit_universe.config", mock_config):
                core, lookup = self._run_get_tools(mock_assistant, mock_request, mock_user, smart=True)

        kwargs = lookup.get_tools_by_query.call_args.kwargs
        assert kwargs["limit"] is None
        assert kwargs["max_tools"] == 7
        # The mock assistant does not enable image generation, so the workspace image tool is gated too.
        assert set(kwargs["exclude_tool_names"]) == {"web_scrapper", "code_executor", "generate_workspace_image_v2"}

    def test_smart_on_empty_fallback_logs_warning(self, mock_assistant, mock_request, mock_user):
        with (
            patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[]),
            patch("codemie.service.tools.toolkit_service.logger") as mock_logger,
        ):
            core = self._run_smart(mock_assistant, mock_request, mock_user, lookup_toolkits=[])

        assert core.call_args.kwargs["assistant_toolkits"] == []
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert any("SmartToolLookup" in message for message in warnings)

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_smart_on_code_tools_not_gated_by_manual_config(self, mock_code_toolkit, mock_assistant, mock_request):
        mock_assistant.toolkits = []
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None
        context = Mock()

        with patch.object(ToolkitService, "_get_code_fields", return_value=Mock()):
            tools_on: list = []
            ToolkitService._add_code_tools(
                tools_on, context, mock_assistant, mock_request, True, False, smart_tool_selection_enabled=True
            )
            on_read_files = mock_code_toolkit.read_files_tool.called

            mock_code_toolkit.reset_mock()
            tools_off: list = []
            ToolkitService._add_code_tools(
                tools_off, context, mock_assistant, mock_request, True, False, smart_tool_selection_enabled=False
            )
            off_read_files = mock_code_toolkit.read_files_tool.called

        assert on_read_files is True
        assert off_read_files is False
        assert len(tools_on) > len(tools_off)

    def test_get_tools_forwards_smart_flag_to_add_context_tools(self, mock_assistant, mock_request, mock_user):
        mock_assistant.toolkits = []
        mock_assistant.skill_ids = []
        mock_assistant.context = [Context(context_type=ContextType.CODE, name="test-repo")]
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        for smart in (True, False):
            with (
                patch.object(ToolkitService, "get_core_tools", return_value=[]),
                patch.object(ToolkitService, "add_context_tools", return_value=[]) as add_context,
                patch.object(ToolkitService, "_get_tools", return_value=([], [])),
                patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as lookup,
            ):
                lookup.build_search_query_with_history.return_value = None
                ToolkitService.get_tools(
                    assistant=mock_assistant,
                    request=mock_request,
                    user=mock_user,
                    llm_model="gpt-4",
                    request_uuid="forward-flag-uuid",
                    smart_tool_selection_enabled=smart,
                )

            assert add_context.call_args.kwargs["smart_tool_selection_enabled"] is smart

    @patch("codemie.service.tools.toolkit_service.CodeToolkit")
    def test_add_context_tools_smart_on_adds_code_tools_without_manual_toolkits(
        self, mock_code_toolkit, mock_assistant, mock_request, mock_user
    ):
        mock_assistant.toolkits = []
        mock_assistant.context = [Context(context_type=ContextType.CODE, name="test-repo")]
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        results = {}
        for smart in (True, False):
            mock_code_toolkit.reset_mock()
            with (
                patch.object(ToolkitService, "_ensure_context_retrieval_available"),
                patch.object(ToolkitService, "_get_code_fields", return_value=Mock()),
                patch("codemie.service.tools.toolkit_service.ToolkitSettingService") as settings,
            ):
                settings.get_git_tools_with_creds.return_value = []
                results[smart] = ToolkitService.add_context_tools(
                    mock_assistant,
                    mock_request,
                    "gpt-4",
                    mock_user,
                    "context-flag-uuid",
                    smart_tool_selection_enabled=smart,
                )

        assert len(results[True]) > len(results[False])

    # Smart ON lookup results are filtered by the same customer flags and request opt-ins that gate the
    # dynamically added Research and code-interpreter toolkits (EPMCDME-9163 review CR-005).

    @staticmethod
    def _web_search_lookup_toolkit():
        return ToolKit(
            toolkit=ToolSet.RESEARCH,
            tools=[
                Tool(name="google_search_tool_json", description="g", label="G"),
                Tool(name="tavily_search_results_json", description="t", label="T"),
                Tool(name="web_scrapper", description="w", label="W"),
            ],
        )

    @staticmethod
    def _code_interpreter_lookup_toolkit():
        return ToolKit(
            toolkit=ToolSet.FILE_SYSTEM,
            tools=[
                Tool(name="code_executor", description="c", label="C"),
                Tool(name="read_file", description="r", label="R"),
            ],
        )

    def _run_smart_with_lookup(self, assistant, request, user, lookup_toolkits, flags=(), executor_enabled=True):
        from codemie.configs.customer_config import CustomerConfig

        with (
            patch.object(CustomerConfig, "is_feature_enabled", side_effect=lambda key: key in flags),
            patch.object(CustomerConfig, "configured_feature_enabled", side_effect=lambda key: key in flags),
            patch(
                "codemie_tools.data_management.file_system.toolkit.FileSystemToolkit.is_code_executor_enabled",
                return_value=executor_enabled,
            ),
            patch.object(ToolkitService, "get_core_tools", return_value=[]) as core,
            patch.object(ToolkitService, "add_context_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as lookup,
        ):
            lookup.build_search_query_with_history.return_value = "smart query"
            lookup.get_tools_by_query.return_value = lookup_toolkits
            ToolkitService.get_tools(
                assistant=assistant,
                request=request,
                user=user,
                llm_model="gpt-4",
                request_uuid="cr005-uuid",
                smart_tool_selection_enabled=True,
            )
        return {tool.name for tk in core.call_args.kwargs["assistant_toolkits"] for tool in tk.tools}

    @staticmethod
    def _prepare_smart_assistant(mock_assistant):
        mock_assistant.toolkits = []
        mock_assistant.skill_ids = []
        mock_assistant.context = []

    def test_smart_on_drops_web_search_tools_without_customer_flag(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = True
        mock_request.enable_code_interpreter = None

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._web_search_lookup_toolkit()],
            flags=(),
        )

        assert not names & {"google_search_tool_json", "tavily_search_results_json", "web_scrapper"}

    def test_smart_on_drops_web_search_tools_without_request_opt_in(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._web_search_lookup_toolkit()],
            flags=("webSearch",),
        )

        assert not names & {"google_search_tool_json", "tavily_search_results_json", "web_scrapper"}

    def test_smart_on_keeps_web_search_tools_when_flag_and_opt_in(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = True
        mock_request.enable_code_interpreter = None

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._web_search_lookup_toolkit()],
            flags=("webSearch",),
        )

        assert {"google_search_tool_json", "tavily_search_results_json", "web_scrapper"} <= names

    def test_smart_on_drops_code_executor_without_customer_flag(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = True

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._code_interpreter_lookup_toolkit()],
            flags=(),
        )

        assert "code_executor" not in names
        assert "read_file" in names  # FileSystem tools with no flag mapping stay ungated

    def test_smart_on_drops_code_executor_when_operator_disabled(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = True

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._code_interpreter_lookup_toolkit()],
            flags=("dynamicCodeInterpreter",),
            executor_enabled=False,
        )

        assert "code_executor" not in names

    def test_smart_on_drops_code_executor_without_request_opt_in(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            [self._code_interpreter_lookup_toolkit()],
            flags=("dynamicCodeInterpreter",),
        )

        assert "code_executor" not in names

    def test_smart_on_keeps_ungated_lookup_tools_with_all_flags_off(self, mock_assistant, mock_request, mock_user):
        self._prepare_smart_assistant(mock_assistant)
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None

        names = self._run_smart_with_lookup(
            mock_assistant,
            mock_request,
            mock_user,
            self._smart_lookup_toolkits() + [self._code_interpreter_lookup_toolkit()],
            flags=(),
        )

        assert {"search_a", "search_b", "read_file"} <= names

    # Git tools follow the Smart ON AC like the other code tools: manual picks do not gate them. Their credentials
    # follow the author's picks (see test_smart_toolkit_credential_scope.py).

    def test_smart_on_code_context_without_manual_toolkits_adds_git_tools(
        self, mock_assistant, mock_request, mock_user
    ):
        mock_assistant.toolkits = []
        mock_assistant.skill_ids = []
        mock_assistant.context = [Context(context_type=ContextType.CODE, name="repo")]
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None
        code_tool = Mock()
        code_tool.name = "search_code"
        git_tool = Mock()
        git_tool.name = "git_status"

        def add_code_tools(tools, *args, **kwargs):
            tools.append(code_tool)

        with (
            patch.object(ToolkitService, "_ensure_context_retrieval_available"),
            patch.object(ToolkitService, "_add_code_tools", side_effect=add_code_tools),
            patch.object(ToolkitService, "_get_code_fields", return_value=Mock()),
            patch("codemie.service.tools.toolkit_service.ToolkitSettingService") as settings,
        ):
            settings.get_git_tools_with_creds.return_value = [git_tool]
            tools = ToolkitService.add_context_tools(
                mock_assistant,
                mock_request,
                "gpt-4",
                mock_user,
                "cr006-uuid",
                True,
                False,
                smart_tool_selection_enabled=True,
            )

        assert code_tool in tools
        assert git_tool in tools
        settings.get_git_tools_with_creds.assert_called_once()
        assert settings.get_git_tools_with_creds.call_args.kwargs["assistant_id"] is None


class TestGetPluginToolsDelegate:
    """Tests for _get_plugin_tools_delegate method."""

    @pytest.fixture
    def sample_toolkits(self):
        """Create sample toolkits for testing."""
        return [
            ToolKit(toolkit=ToolSet.PLUGIN, tools=[Tool(name="plugin_tool", description="Plugin tool")]),
        ]

    @pytest.fixture
    def mock_assistant(self):
        """Create a mock assistant."""
        assistant = Mock(spec=Assistant)
        assistant.id = "test-assistant-id"
        assistant.project = "test-project"
        assistant.toolkits = []
        return assistant

    @pytest.fixture
    def mock_user(self):
        """Create a mock user."""
        user = Mock(spec=User)
        user.id = "test-user"
        return user

    @pytest.fixture
    def mock_request(self):
        """Create a mock request."""
        request = Mock(spec=AssistantChatRequest)
        request.tools_config = None
        request.conversation_id = "test-conversation-id"
        request.enable_web_search = None
        request.enable_code_interpreter = None
        return request

    @patch('codemie.service.tools.plugin_tools_delegate.is_plugin_enabled')
    @patch('codemie.service.tools.plugin_tools_delegate.get_plugin_tools_for_assistant')
    def test_get_plugin_tools_delegate_success(
        self, mock_get_plugin_tools, mock_is_enabled, mock_assistant, mock_user, mock_request, sample_toolkits
    ):
        """Test getting plugin tools successfully."""
        # Arrange
        mock_is_enabled.return_value = True
        mock_assistant.toolkits = sample_toolkits

        mock_tool = Mock()
        mock_tool.name = "plugin_tool_xyz"
        mock_get_plugin_tools.return_value = [mock_tool]

        # Act
        tools = ToolkitService._get_plugin_tools_delegate(
            assistant=mock_assistant,
            user=mock_user,
            request=mock_request,
            request_uuid="req-1",
        )

        # Assert
        assert len(tools) == 1
        mock_get_plugin_tools.assert_called_once_with(
            user_id="test-user",
            project_name="test-project",
            assistant_id="test-assistant-id",
            tool_config=None,
            conversation_id="test-conversation-id",
            request_uuid="req-1",
        )

    @patch('codemie.service.tools.plugin_tools_delegate.is_plugin_enabled')
    def test_get_plugin_tools_delegate_not_enabled(self, mock_is_enabled, mock_assistant, mock_user, mock_request):
        """Test getting plugin tools when plugin system is not enabled."""
        # Arrange
        mock_is_enabled.return_value = False

        # Act & Assert
        with pytest.raises(RuntimeError, match="Enterprise plugin system is not available or enabled"):
            ToolkitService._get_plugin_tools_delegate(
                assistant=mock_assistant,
                user=mock_user,
                request=mock_request,
            )

    @patch('codemie.enterprise.plugin.dependencies.PLUGIN_TOOL')
    @patch('codemie.service.tools.plugin_tools_delegate.is_plugin_enabled')
    @patch('codemie.service.tools.plugin_tools_delegate.get_plugin_tools_for_assistant')
    def test_get_plugin_tools_delegate_with_plugin_tool_returns_all(
        self, mock_get_plugin_tools, mock_is_enabled, mock_plugin_tool, mock_assistant, mock_user, mock_request
    ):
        """Test getting plugin tools when 'Plugin' tool exists - should return all tools."""
        # Arrange
        mock_is_enabled.return_value = True
        mock_plugin_tool.name = "Plugin"
        toolkits_with_plugin = [
            ToolKit(toolkit=ToolSet.PLUGIN, tools=[Tool(name="Plugin", description="Plugin tool")]),
        ]
        mock_assistant.toolkits = toolkits_with_plugin

        mock_tool1 = Mock()
        mock_tool1.name = "_jira_tool_abc"
        mock_tool2 = Mock()
        mock_tool2.name = "_confluence_tool_xyz"

        mock_get_plugin_tools.return_value = [mock_tool1, mock_tool2]

        # Act
        tools = ToolkitService._get_plugin_tools_delegate(
            assistant=mock_assistant,
            user=mock_user,
            request=mock_request,
        )

        # Assert
        assert len(tools) == 2
        assert mock_tool1 in tools
        assert mock_tool2 in tools

    @patch('codemie.service.tools.plugin_tools_delegate.is_plugin_enabled')
    @patch('codemie.service.tools.plugin_tools_delegate.get_plugin_tools_for_assistant')
    def test_get_plugin_tools_delegate_filters_by_configured_tools(
        self, mock_get_plugin_tools, mock_is_enabled, mock_assistant, mock_user, mock_request
    ):
        """Test plugin tools filtering when specific plugin tools are configured."""
        # Arrange
        mock_is_enabled.return_value = True
        toolkits_with_specific_tools = [
            ToolKit(
                toolkit=ToolSet.PLUGIN,
                tools=[
                    Tool(name="_jira_tool", description="Jira tool"),
                    Tool(name="_confluence_tool", description="Confluence tool"),
                ],
            ),
        ]
        mock_assistant.toolkits = toolkits_with_specific_tools

        mock_tool1 = Mock()
        mock_tool1.name = "_jira_tool_abc"
        mock_tool2 = Mock()
        mock_tool2.name = "_confluence_tool_xyz"
        mock_tool3 = Mock()
        mock_tool3.name = "_slack_tool_def"

        mock_get_plugin_tools.return_value = [mock_tool1, mock_tool2, mock_tool3]

        # Act
        tools = ToolkitService._get_plugin_tools_delegate(
            assistant=mock_assistant,
            user=mock_user,
            request=mock_request,
        )

        # Assert
        # When specific plugin tools are configured (not 'Plugin'), filter to matching tools
        assert len(tools) == 2  # Only _jira_tool and _confluence_tool match
        assert mock_tool1 in tools
        assert mock_tool2 in tools
        assert mock_tool3 not in tools

    def test_filter_plugin_tools_no_plugin_toolkit(self):
        """Test filter returns empty list when no Plugin toolkit configured."""
        from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate

        # Arrange
        toolkits = [
            ToolKit(toolkit=ToolSet.GIT, tools=[Tool(name="git_tool", description="Git tool")]),
        ]
        mock_tool = Mock()
        mock_tool.name = "_jira_tool_abc"

        # Act
        result = PluginToolsDelegate._filter_plugin_tools_by_assistant_tools(
            plugin_tools=[mock_tool], assistant_toolkits=toolkits
        )

        # Assert
        assert result == []

    def test_filter_plugin_tools_empty_plugin_toolkit(self):
        """Test filter returns empty list when Plugin toolkit has no tools."""
        from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate

        # Arrange
        toolkits = [
            ToolKit(toolkit=ToolSet.PLUGIN, tools=[]),
        ]
        mock_tool = Mock()
        mock_tool.name = "_jira_tool_abc"

        # Act
        result = PluginToolsDelegate._filter_plugin_tools_by_assistant_tools(
            plugin_tools=[mock_tool], assistant_toolkits=toolkits
        )

        # Assert
        assert result == []

    @patch('codemie.enterprise.plugin.dependencies.PLUGIN_TOOL')
    def test_has_all_plugin_tools_enabled_true(self, mock_plugin_tool):
        """Test checking for 'Plugin' tool when it exists."""
        from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate

        # Arrange
        mock_plugin_tool.name = "Plugin"
        toolkits = [
            ToolKit(toolkit=ToolSet.PLUGIN, tools=[Tool(name="Plugin", description="Plugin tool")]),
        ]

        # Act
        result = PluginToolsDelegate.has_all_plugin_tools_enabled(toolkits)

        # Assert
        assert result is True

    @patch('codemie.enterprise.plugin.dependencies.PLUGIN_TOOL')
    def test_has_all_plugin_tools_enabled_false_no_plugin_tool(self, mock_plugin_tool):
        """Test checking for 'Plugin' tool when it doesn't exist."""
        from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate

        # Arrange
        mock_plugin_tool.name = "Plugin"
        toolkits = [
            ToolKit(toolkit=ToolSet.PLUGIN, tools=[Tool(name="some_other_tool", description="Other tool")]),
        ]

        # Act
        result = PluginToolsDelegate.has_all_plugin_tools_enabled(toolkits)

        # Assert
        assert result is False

    @patch('codemie.enterprise.plugin.dependencies.PLUGIN_TOOL')
    def test_has_all_plugin_tools_enabled_false_no_plugin_toolkit(self, mock_plugin_tool):
        """Test checking for 'Plugin' tool when PLUGIN toolkit doesn't exist."""
        from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate

        # Arrange
        mock_plugin_tool.name = "Plugin"
        toolkits = [
            ToolKit(toolkit=ToolSet.GIT, tools=[Tool(name="git_tool", description="Git tool")]),
        ]

        # Act
        result = PluginToolsDelegate.has_all_plugin_tools_enabled(toolkits)

        # Assert
        assert result is False


# =============================================================================
# Merge Skill Toolkits Tests
# =============================================================================


class TestMergeSkillToolkits:
    """Tests for ToolkitService._merge_skill_toolkits"""

    def _make_toolkit(self, name: str):
        """Helper: create a Mock toolkit with the given toolkit name."""
        tk = Mock()
        tk.toolkit = name
        return tk

    def _make_assistant(self, skill_ids=None, toolkits=None):
        """Helper: create a Mock assistant with all attributes required by get_tools."""
        assistant = Mock(spec=Assistant)
        assistant.id = "test-assistant-id"
        assistant.name = "Test Assistant"
        assistant.project = "test-project"
        assistant.skill_ids = skill_ids if skill_ids is not None else []
        assistant.toolkits = toolkits if toolkits is not None else []
        assistant.context = []
        assistant.assistant_ids = []
        assistant.mcp_servers = []
        assistant.llm_model_type = "gpt-4"
        assistant.enable_image_generation = False
        assistant.created_by = None
        return assistant

    def _make_skill(self, name: str, toolkits=None):
        """Helper: create a Mock skill."""
        skill = Mock()
        skill.name = name
        skill.toolkits = toolkits if toolkits is not None else []
        return skill

    # ------------------------------------------------------------------
    # No skill_ids – returns assistant toolkits unchanged
    # ------------------------------------------------------------------

    def test_no_skill_ids_returns_assistant_toolkits(self):
        """When no skill_ids, returns copy of assistant.toolkits"""
        tk = self._make_toolkit("git")
        assistant = self._make_assistant(skill_ids=[], toolkits=[tk])

        result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == [tk]

    def test_no_skill_ids_empty_toolkits_returns_empty(self):
        """When no skill_ids and no toolkits, returns empty list"""
        assistant = self._make_assistant(skill_ids=[], toolkits=[])

        result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == []

    def test_no_skill_ids_none_toolkits_returns_empty(self):
        """When no skill_ids and toolkits is None, returns empty list"""
        assistant = self._make_assistant(skill_ids=[], toolkits=None)

        result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == []

    # ------------------------------------------------------------------
    # skill_ids present – merging logic
    # ------------------------------------------------------------------

    def test_merges_new_toolkit_from_skill(self):
        """Skill toolkit not present on assistant is appended"""
        tk_git = self._make_toolkit("git")
        tk_code = self._make_toolkit("code")
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[tk_git])
        skill = self._make_skill("skill-1", toolkits=[tk_code])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert len(result) == 2
        assert tk_git in result
        assert tk_code in result

    def test_deduplicates_existing_toolkit_by_name(self):
        """Skill toolkit with same name as assistant toolkit is not duplicated"""
        tk_git = self._make_toolkit("git")
        tk_git_dup = self._make_toolkit("git")  # Same name, different object
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[tk_git])
        skill = self._make_skill("skill-1", toolkits=[tk_git_dup])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert len(result) == 1
        assert result[0].toolkit == "git"

    def test_merges_toolkits_from_multiple_skills(self):
        """Each skill contributes its unique toolkits"""
        tk_git = self._make_toolkit("git")
        tk_code = self._make_toolkit("code")
        tk_research = self._make_toolkit("research")
        assistant = self._make_assistant(skill_ids=["skill-1", "skill-2"], toolkits=[tk_git])
        skill_1 = self._make_skill("skill-1", toolkits=[tk_code])
        skill_2 = self._make_skill("skill-2", toolkits=[tk_research])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill_1, skill_2]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert len(result) == 3
        names = {tk.toolkit for tk in result}
        assert names == {"git", "code", "research"}

    def test_skill_with_empty_toolkits_does_not_change_result(self):
        """Skill with empty toolkits list does not modify merged output"""
        tk_git = self._make_toolkit("git")
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[tk_git])
        skill = self._make_skill("skill-1", toolkits=[])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == [tk_git]

    def test_skill_with_none_toolkits_does_not_change_result(self):
        """Skill with None toolkits does not affect merged output"""
        tk_git = self._make_toolkit("git")
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[tk_git])
        skill = self._make_skill("skill-1", toolkits=None)

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == [tk_git]

    def test_no_skills_found_returns_assistant_toolkits(self):
        """When SkillRepository returns empty, only assistant toolkits are returned"""
        tk_git = self._make_toolkit("git")
        assistant = self._make_assistant(skill_ids=["nonexistent"], toolkits=[tk_git])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = []
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert result == [tk_git]

    def test_cross_skill_deduplication(self):
        """Two skills sharing a toolkit name result in only one entry"""
        tk_shared_1 = self._make_toolkit("shared-toolkit")
        tk_shared_2 = self._make_toolkit("shared-toolkit")
        assistant = self._make_assistant(skill_ids=["skill-1", "skill-2"], toolkits=[])
        skill_1 = self._make_skill("skill-1", toolkits=[tk_shared_1])
        skill_2 = self._make_skill("skill-2", toolkits=[tk_shared_2])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill_1, skill_2]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert len(result) == 1
        assert result[0].toolkit == "shared-toolkit"

    def test_get_tools_calls_merge_skill_toolkits(self):
        """get_tools delegates toolkit selection to _merge_skill_toolkits"""
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[])
        mock_merged_toolkit = self._make_toolkit("git")

        mock_request = Mock(spec=AssistantChatRequest)
        mock_request.text = "test"
        mock_request.history = []
        mock_request.tools_config = []
        mock_request.conversation_id = "test-conv"
        mock_request.mcp_server_single_usage = False
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None
        mock_request.enable_image_generation = None
        mock_request.image_generation_model = None
        mock_user = Mock(spec=User)
        mock_user.id = "test-user-id"
        mock_user.is_admin = False
        mock_user.is_maintainer = False
        mock_user.is_admin_or_maintainer = False
        mock_user.roles = []

        with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[mock_merged_toolkit]) as mock_merge:
            with patch.object(ToolkitService, "get_core_tools", return_value=[]):
                with patch.object(ToolkitService, "add_context_tools", return_value=[]):
                    with patch.object(ToolkitService, "_get_tools", return_value=([], [])):
                        ToolkitService.get_tools(
                            assistant=assistant,
                            request=mock_request,
                            user=mock_user,
                            llm_model="gpt-4",
                            request_uuid="test-uuid",
                            smart_tool_selection_enabled=False,
                        )

        mock_merge.assert_called_once_with(assistant)

    def test_get_tools_smart_selection_keeps_skill_toolkits(self):
        """Smart ON: the lookup runs uncapped and skill toolkits are kept alongside its result (review fix D1)"""
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[])
        skill = self._make_skill("skill", toolkits=[ToolKitDetails(toolkit="git", tools=[])])

        mock_request = Mock(spec=AssistantChatRequest)
        mock_request.text = "test"
        mock_request.history = []
        mock_request.tools_config = []
        mock_request.conversation_id = "test-conv"
        mock_request.mcp_server_single_usage = False
        mock_request.enable_web_search = None
        mock_request.enable_code_interpreter = None
        mock_request.enable_image_generation = None
        mock_request.image_generation_model = None
        mock_user = Mock(spec=User)
        mock_user.id = "test-user-id"
        mock_user.is_admin = False
        mock_user.is_maintainer = False
        mock_user.is_admin_or_maintainer = False
        mock_user.roles = []

        lookup_result = [ToolKit(toolkit="search_tk", tools=[Tool(name="search_tool", description="s")])]
        with patch(
            "codemie.service.tools.toolkit_service.SkillContributionsResolver.resolve_skills_for_assistant",
            return_value=[skill],
        ):
            with patch.object(ToolkitService, "get_core_tools", return_value=[]) as core:
                with patch.object(ToolkitService, "add_context_tools", return_value=[]):
                    with patch.object(ToolkitService, "_get_tools", return_value=([], [])):
                        with patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as mock_lookup:
                            mock_lookup.build_search_query_with_history.return_value = "test"
                            mock_lookup.get_tools_by_query.return_value = lookup_result
                            ToolkitService.get_tools(
                                assistant=assistant,
                                request=mock_request,
                                user=mock_user,
                                llm_model="gpt-4",
                                request_uuid="test-uuid",
                                smart_tool_selection_enabled=True,
                            )

        # Smart ON runs the uncapped lookup and keeps the skill toolkits next to its result
        mock_lookup.get_tools_by_query.assert_called_once()
        assert mock_lookup.get_tools_by_query.call_args.kwargs["limit"] is None
        names = [tk.toolkit for tk in core.call_args.kwargs["assistant_toolkits"]]
        assert names == ["search_tk", "git"]

    def test_merges_the_real_ado_work_item_toolkit_from_an_attached_skill(self):
        """A real ToolKitDetails/ToolSet pair attached via a skill reaches the merge output.

        Unlike this class's other tests, this uses a real ToolKitDetails/ToolSet pair (not a
        bare Mock), so the test actually fails if the enum value or the merge logic drifts.
        """
        ado_toolkit = ToolKitDetails(toolkit=ToolSet.AZURE_DEVOPS_WORK_ITEM, tools=[], label="Azure DevOps Work Item")
        assistant = self._make_assistant(skill_ids=["skill-1"], toolkits=[])
        skill = self._make_skill("skill-1", toolkits=[ado_toolkit])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_toolkits(assistant)

        assert any(tk.toolkit == ToolSet.AZURE_DEVOPS_WORK_ITEM for tk in result)


# =============================================================================
# Merge Skill MCP Servers Tests
# =============================================================================


class TestMergeSkillMcpServers:
    """Tests for ToolkitService._merge_skill_mcp_servers"""

    def _make_mcp_server(self, name: str):
        """Helper: create a Mock MCP server with the given name."""
        server = Mock()
        server.name = name
        return server

    def _make_assistant(self, skill_ids=None, mcp_servers=None):
        """Helper: create a Mock assistant."""
        assistant = Mock(spec=Assistant)
        assistant.id = "test-assistant-id"
        assistant.name = "Test Assistant"
        assistant.project = "test-project"
        assistant.skill_ids = skill_ids if skill_ids is not None else []
        assistant.mcp_servers = mcp_servers if mcp_servers is not None else []
        return assistant

    def _make_skill(self, name: str, mcp_servers=None):
        """Helper: create a Mock skill."""
        skill = Mock()
        skill.name = name
        skill.mcp_servers = mcp_servers if mcp_servers is not None else []
        return skill

    # ------------------------------------------------------------------
    # No skill_ids – returns assistant mcp_servers unchanged
    # ------------------------------------------------------------------

    def test_no_skill_ids_returns_assistant_mcp_servers(self):
        """When no skill_ids, returns copy of assistant.mcp_servers"""
        server = self._make_mcp_server("my-server")
        assistant = self._make_assistant(skill_ids=[], mcp_servers=[server])

        result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == [server]

    def test_no_skill_ids_empty_mcp_servers_returns_empty(self):
        """When no skill_ids and no mcp_servers, returns empty list"""
        assistant = self._make_assistant(skill_ids=[], mcp_servers=[])

        result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == []

    def test_no_skill_ids_none_mcp_servers_returns_empty(self):
        """When no skill_ids and mcp_servers is None, returns empty list"""
        assistant = self._make_assistant(skill_ids=[], mcp_servers=None)

        result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == []

    # ------------------------------------------------------------------
    # skill_ids present – merging logic
    # ------------------------------------------------------------------

    def test_merges_new_mcp_server_from_skill(self):
        """Skill MCP server not present on assistant is appended"""
        server_a = self._make_mcp_server("server-a")
        server_b = self._make_mcp_server("server-b")
        assistant = self._make_assistant(skill_ids=["skill-1"], mcp_servers=[server_a])
        skill = self._make_skill("skill-1", mcp_servers=[server_b])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert len(result) == 2
        assert server_a in result
        assert server_b in result

    def test_deduplicates_existing_mcp_server_by_name(self):
        """Skill MCP server with same name as assistant server is not duplicated"""
        server_a = self._make_mcp_server("server-a")
        server_a_dup = self._make_mcp_server("server-a")
        assistant = self._make_assistant(skill_ids=["skill-1"], mcp_servers=[server_a])
        skill = self._make_skill("skill-1", mcp_servers=[server_a_dup])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert len(result) == 1
        assert result[0].name == "server-a"

    def test_merges_mcp_servers_from_multiple_skills(self):
        """Each skill contributes its unique MCP servers"""
        server_a = self._make_mcp_server("server-a")
        server_b = self._make_mcp_server("server-b")
        server_c = self._make_mcp_server("server-c")
        assistant = self._make_assistant(skill_ids=["skill-1", "skill-2"], mcp_servers=[server_a])
        skill_1 = self._make_skill("skill-1", mcp_servers=[server_b])
        skill_2 = self._make_skill("skill-2", mcp_servers=[server_c])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill_1, skill_2]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert len(result) == 3
        names = {s.name for s in result}
        assert names == {"server-a", "server-b", "server-c"}

    def test_skill_with_empty_mcp_servers_does_not_change_result(self):
        """Skill with empty mcp_servers list does not modify merged output"""
        server_a = self._make_mcp_server("server-a")
        assistant = self._make_assistant(skill_ids=["skill-1"], mcp_servers=[server_a])
        skill = self._make_skill("skill-1", mcp_servers=[])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == [server_a]

    def test_skill_with_none_mcp_servers_does_not_change_result(self):
        """Skill with None mcp_servers does not affect merged output"""
        server_a = self._make_mcp_server("server-a")
        assistant = self._make_assistant(skill_ids=["skill-1"], mcp_servers=[server_a])
        skill = self._make_skill("skill-1", mcp_servers=None)

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == [server_a]

    def test_no_skills_found_returns_assistant_mcp_servers(self):
        """When SkillRepository returns empty, only assistant mcp_servers are returned"""
        server_a = self._make_mcp_server("server-a")
        assistant = self._make_assistant(skill_ids=["nonexistent"], mcp_servers=[server_a])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = []
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert result == [server_a]

    def test_cross_skill_deduplication(self):
        """Two skills sharing an MCP server name result in only one entry"""
        server_shared_1 = self._make_mcp_server("shared-server")
        server_shared_2 = self._make_mcp_server("shared-server")
        assistant = self._make_assistant(skill_ids=["skill-1", "skill-2"], mcp_servers=[])
        skill_1 = self._make_skill("skill-1", mcp_servers=[server_shared_1])
        skill_2 = self._make_skill("skill-2", mcp_servers=[server_shared_2])

        with patch("codemie.service.skills.skill_contributions.SkillRepository") as mock_repo:
            mock_repo.get_by_ids.return_value = [skill_1, skill_2]
            result = ToolkitService._merge_skill_mcp_servers(assistant)

        assert len(result) == 1
        assert result[0].name == "shared-server"


class TestInitializeToolOcrModelFactory:
    """Host boundary: EnrichBodyTool must receive chat_model and an ocr_model_factory."""

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    @patch("codemie.service.settings.settings.SettingsService.get_config")
    @patch("codemie.service.tools.tool_metadata_service.ToolMetadataService._get_tool_and_toolkit_definitions")
    def test_enrich_body_tool_gets_chat_model_and_ocr_factory(self, mock_defs, mock_get_config, mock_get_llm, mock_llm):
        from codemie_tools.ms_exchange.tools import EnrichBodyTool

        tool_def = Mock(tool_class=EnrichBodyTool, settings_config=True, config_class=Mock())
        tool_def.name = "exchange_enrich_body"
        mock_defs.return_value = (tool_def, Mock(settings_config=True))
        from codemie_tools.ms_exchange.models import ExchangeToolConfig

        mock_get_config.return_value = ExchangeToolConfig(
            auth_type="ntlm",
            mailbox="a@b.c",
            ews_url="https://ews.example/EWS/Exchange.asmx",
            service_account_username="svc",
            service_account_password="pw",
        )
        mock_llm.get_multimodal_llms.return_value = ["vision-default", "vision-x"]
        mock_llm.get_multimodal_llm_names.return_value = {"vision-default", "vision-x"}
        default_model, named_model = Mock(name="default"), Mock(name="named")
        mock_get_llm.side_effect = lambda llm_model, **_: named_model if llm_model == "vision-x" else default_model
        assistant_tool = Mock()
        assistant_tool.name = "exchange_enrich_body"

        with patch.object(ToolkitService, "_tool_reporting_the_missing_integration", return_value=None):
            tool = ToolkitService._initialize_tool(
                "ms_exchange", assistant_tool, "u", "p", "a", None, llm_model="gpt-4", request_uuid="r"
            )

        assert tool.chat_model is default_model
        assert tool.ocr_model_factory is not None
        assert tool.ocr_model_factory("vision-x") is named_model


class TestInitializeToolOcrFactoryIndependentOfChatModel:
    """The factory is wired even when chat_model injection is unavailable (workflow path, LLM failure)."""

    @staticmethod
    def _build(mock_defs, mock_get_config, **kwargs):
        from codemie_tools.ms_exchange.models import ExchangeToolConfig
        from codemie_tools.ms_exchange.tools import EnrichBodyTool

        tool_def = Mock(tool_class=EnrichBodyTool, settings_config=True, config_class=Mock())
        tool_def.name = "exchange_enrich_body"
        mock_defs.return_value = (tool_def, Mock(settings_config=True))
        mock_get_config.return_value = ExchangeToolConfig(
            auth_type="ntlm",
            mailbox="a@b.c",
            ews_url="https://ews.example/EWS/Exchange.asmx",
            service_account_username="svc",
            service_account_password="pw",
        )
        assistant_tool = Mock()
        assistant_tool.name = "exchange_enrich_body"
        with patch.object(ToolkitService, "_tool_reporting_the_missing_integration", return_value=None):
            return ToolkitService._initialize_tool("ms_exchange", assistant_tool, "u", "p", "a", None, **kwargs)

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    @patch("codemie.service.settings.settings.SettingsService.get_config")
    @patch("codemie.service.tools.tool_metadata_service.ToolMetadataService._get_tool_and_toolkit_definitions")
    def test_factory_injected_without_llm_model(self, mock_defs, mock_get_config, mock_get_llm, mock_llm):
        mock_llm.get_multimodal_llms.return_value = ["vision-x"]
        mock_llm.get_multimodal_llm_names.return_value = {"vision-x"}
        named = Mock(name="named")
        mock_get_llm.return_value = named

        tool = self._build(mock_defs, mock_get_config, request_uuid="r")

        assert tool.chat_model is None
        assert tool.ocr_model_factory is not None
        assert tool.ocr_model_factory("vision-x") is named

    @patch("codemie.service.tools.toolkit_service.llm_service")
    @patch("codemie.service.tools.toolkit_service.get_llm_by_credentials")
    @patch("codemie.service.settings.settings.SettingsService.get_config")
    @patch("codemie.service.tools.tool_metadata_service.ToolMetadataService._get_tool_and_toolkit_definitions")
    def test_factory_injected_when_chat_model_injection_fails(self, mock_defs, mock_get_config, mock_get_llm, mock_llm):
        mock_llm.get_multimodal_llms.return_value = ["vision-default", "vision-x"]
        mock_llm.get_multimodal_llm_names.return_value = {"vision-default", "vision-x"}
        named = Mock(name="named")

        def fake(llm_model, **_):
            if llm_model == "vision-default":
                raise RuntimeError("boom")
            return named

        mock_get_llm.side_effect = fake

        tool = self._build(mock_defs, mock_get_config, llm_model="gpt-4", request_uuid="r")

        assert tool.chat_model is None
        assert tool.ocr_model_factory("vision-x") is named


class TestBuildOcrModel:
    def test_rejects_model_outside_multimodal_allowlist(self):
        with (
            patch('codemie.service.tools.toolkit_service.llm_service') as svc,
            patch('codemie.service.tools.toolkit_service.get_llm_by_credentials') as build,
        ):
            svc.get_multimodal_llm_names.return_value = {'vision-ok', 'vision'}
            with pytest.raises(ValueError):
                ToolkitService._build_ocr_model('text-only', 'req')
            build.assert_not_called()

    def test_builds_allowed_multimodal_model(self):
        with (
            patch('codemie.service.tools.toolkit_service.llm_service') as svc,
            patch('codemie.service.tools.toolkit_service.get_llm_by_credentials') as build,
        ):
            svc.get_multimodal_llm_names.return_value = {'vision-ok', 'vision'}
            assert ToolkitService._build_ocr_model('vision-ok', 'req') is build.return_value
            build.assert_called_once_with(
                llm_model='vision-ok', streaming=False, request_id='req', model_check=ModelCheck()
            )

    def test_builds_model_referenced_by_base_name(self):
        with (
            patch('codemie.service.tools.toolkit_service.llm_service') as svc,
            patch('codemie.service.tools.toolkit_service.get_llm_by_credentials') as build,
        ):
            svc.get_multimodal_llm_names.return_value = {'vision-ok', 'vision'}
            assert ToolkitService._build_ocr_model('vision', 'req') is build.return_value
            build.assert_called_once_with(
                llm_model='vision', streaming=False, request_id='req', model_check=ModelCheck()
            )


class TestBuildOcrModelProjectWhitelist:
    """With projectModelOverride on, the project's whitelist narrows the multimodal allowlist."""

    @staticmethod
    def _patches(*, override_on=True, allowed_models=None, default_model='gpt-4', project_exists=True):
        project = Mock(allowed_models=allowed_models, default_model=default_model)
        get_by_id = Mock(return_value=project) if project_exists else Mock(side_effect=KeyError("p"))
        return (
            patch('codemie.service.tools.toolkit_service.llm_service'),
            patch('codemie.service.tools.toolkit_service.get_llm_by_credentials'),
            patch(
                'codemie.service.llm.model_availability_service.customer_config',
                Mock(is_feature_enabled=Mock(return_value=override_on)),
            ),
            patch('codemie.core.models.Application.get_by_id', get_by_id),
        )

    def _build(self, name='vision-ok', project_name='proj', **kwargs):
        svc_p, build_p, flag_p, project_p = self._patches(**kwargs)
        with svc_p as svc, build_p as build, flag_p as flag, project_p as get_by_id:
            svc.get_multimodal_llm_names.return_value = {'vision-ok', 'vision-other'}
            try:
                result = ToolkitService._build_ocr_model(name, 'req', project_name)
            finally:
                self.build, self.flag, self.get_by_id = build, flag.is_feature_enabled, get_by_id
        return result

    def test_builds_model_the_project_allows(self):
        self._build(allowed_models=['vision-ok', 'gpt-4'])

        self.build.assert_called_once_with(
            llm_model='vision-ok', streaming=False, request_id='req', model_check=ModelCheck('proj')
        )
        self.flag.assert_called_once_with('projectModelOverride')
        self.get_by_id.assert_called_once_with('proj')

    def test_rejects_multimodal_model_the_project_excludes(self):
        with pytest.raises(ModelNotWhitelistedException) as info:
            self._build(name='vision-other', allowed_models=['vision-ok'])

        assert info.value.code == 400
        self.build.assert_not_called()

    def test_whitelist_without_default_still_checks_membership_only(self):
        self._build(allowed_models=['vision-ok'], default_model=None)

        self.build.assert_called_once_with(
            llm_model='vision-ok', streaming=False, request_id='req', model_check=ModelCheck('proj')
        )

    def test_whitelist_without_default_rejects_excluded_model(self):
        with pytest.raises(ModelNotWhitelistedException):
            self._build(name='vision-other', allowed_models=['vision-ok'], default_model=None)

        self.build.assert_not_called()

    def test_empty_whitelist_denies_every_model(self):
        with pytest.raises(ModelNotWhitelistedException):
            self._build(allowed_models=[])

        self.build.assert_not_called()

    def test_project_without_whitelist_is_unrestricted(self):
        self._build(allowed_models=None)

        self.build.assert_called_once()

    def test_override_off_ignores_whitelist_and_skips_project_lookup(self):
        self._build(name='vision-other', override_on=False, allowed_models=['vision-ok'])

        self.build.assert_called_once()
        self.get_by_id.assert_not_called()

    def test_no_project_skips_lookup(self):
        self._build(project_name=None, allowed_models=['vision-ok'])

        self.build.assert_called_once()
        self.get_by_id.assert_not_called()

    def test_missing_project_fails_closed(self):
        with pytest.raises(NotFoundException):
            self._build(project_exists=False)

        self.build.assert_not_called()

    def test_multimodal_check_runs_before_project_lookup(self):
        with pytest.raises(ValueError):
            self._build(name='text-only', allowed_models=['text-only'])

        self.get_by_id.assert_not_called()
        self.build.assert_not_called()

    @patch("codemie.service.tools.toolkit_service.ToolkitService._build_ocr_model")
    @patch("codemie.service.settings.settings.SettingsService.get_config")
    @patch("codemie.service.tools.tool_metadata_service.ToolMetadataService._get_tool_and_toolkit_definitions")
    def test_initialize_tool_passes_its_project_to_the_factory(self, mock_defs, mock_get_config, mock_build):
        from codemie_tools.ms_exchange.models import ExchangeToolConfig
        from codemie_tools.ms_exchange.tools import EnrichBodyTool

        tool_def = Mock(tool_class=EnrichBodyTool, settings_config=True, config_class=Mock())
        tool_def.name = "exchange_enrich_body"
        mock_defs.return_value = (tool_def, Mock(settings_config=True))
        mock_get_config.return_value = ExchangeToolConfig(
            auth_type="ntlm",
            mailbox="a@b.c",
            ews_url="https://ews.example/EWS/Exchange.asmx",
            service_account_username="svc",
            service_account_password="pw",
        )
        assistant_tool = Mock()
        assistant_tool.name = "exchange_enrich_body"

        with patch.object(ToolkitService, "_tool_reporting_the_missing_integration", return_value=None):
            tool = ToolkitService._initialize_tool(
                "ms_exchange", assistant_tool, "u", "project-x", "a", None, request_uuid="r"
            )
        tool.ocr_model_factory("vision-x")

        mock_build.assert_called_once_with("vision-x", "r", "project-x", "u", None)


class TestBuildOcrModelUserOverride:
    """A user's model override is their whole model set for the OCR model too; it rejects, never falls back."""

    _SERVICE = 'codemie.service.tools.toolkit_service.ModelAvailabilityService.user_override_allows_model'

    def _build(self, override_allows, name='vision-ok'):
        with (
            patch('codemie.service.tools.toolkit_service.llm_service') as svc,
            patch('codemie.service.tools.toolkit_service.get_llm_by_credentials') as build,
            patch(self._SERVICE, return_value=override_allows) as allows,
            patch.object(ToolkitService, '_ensure_project_allows_model') as project_check,
        ):
            svc.get_multimodal_llm_names.return_value = {'vision-ok', 'vision-other'}
            try:
                result = ToolkitService._build_ocr_model(name, 'req', 'proj', 'u1')
            finally:
                self.build, self.allows, self.project_check = build, allows, project_check
        return result

    def test_override_allowing_the_model_builds_it_without_the_project_whitelist(self):
        assert self._build(True) is self.build.return_value

        self.allows.assert_called_once_with('vision-ok', 'u1', 'proj')
        self.project_check.assert_not_called()
        self.build.assert_called_once_with(
            llm_model='vision-ok', streaming=False, request_id='req', model_check=ModelCheck('proj')
        )

    def test_override_excluding_the_model_rejects_it(self):
        with pytest.raises(ModelNotWhitelistedException) as info:
            self._build(False)

        assert info.value.code == 400
        self.project_check.assert_not_called()
        self.build.assert_not_called()

    def test_without_an_override_the_project_whitelist_applies(self):
        assert self._build(None) is self.build.return_value

        self.project_check.assert_called_once_with('vision-ok', 'proj')

    def test_model_outside_the_multimodal_allowlist_is_rejected_before_the_override_is_read(self):
        with pytest.raises(ValueError):
            self._build(True, name='text-only')

        self.allows.assert_not_called()
        self.build.assert_not_called()


class TestAgentWorkspaceScriptToolSelection:
    """prepare_skill_workspace decides from the merged toolkits whether execute_workspace_script is selected."""

    @staticmethod
    def _workspace_toolkit(*tool_names: str) -> ToolKitDetails:
        return ToolKitDetails(toolkit="AgentWorkspace", tools=[ToolDetails(name=name) for name in tool_names])

    def test_script_tool_selected(self):
        toolkits = [self._workspace_toolkit("read_workspace_file", "execute_workspace_script")]

        assert _is_tool_selected(toolkits, "AgentWorkspace", "execute_workspace_script") is True

    def test_script_tool_not_selected(self):
        toolkits = [self._workspace_toolkit("read_workspace_file")]

        assert _is_tool_selected(toolkits, "AgentWorkspace", "execute_workspace_script") is False

    def test_toolkit_contributed_by_a_skill_counts(self):
        # The assistant has no toolkits of its own; the workspace toolkit arrives only through an attached skill.
        assistant = Mock(project="demo", toolkits=[], skill_ids=["skill-1"])
        assistant.name = "a"
        skill = Mock(toolkits=[self._workspace_toolkit("execute_workspace_script")])
        skill.name = "s"
        with patch(
            "codemie.service.tools.toolkit_service.SkillContributionsResolver.resolve_skills_for_assistant",
            return_value=[skill],
        ):
            merged = ToolkitService._merge_skill_toolkits(assistant)

        assert _is_tool_selected(merged, "AgentWorkspace", "execute_workspace_script") is True

    def test_no_selection_means_not_selected(self):
        assert _is_tool_selected(None, "AgentWorkspace", "execute_workspace_script") is False

    def test_the_toolkit_method_table_no_longer_takes_the_selection(self):
        import inspect

        assert "selected_toolkits" not in inspect.signature(ToolkitService.get_toolkit_methods).parameters


class TestInitializeToolPassesEachVcsToolsOwnNameToTheLookup:
    """EPMCDME-9907: two VCS tools of one assistant, the settings lookup replaced by a fake keyed by tool name.

    The real tool definitions, config classes and tool classes run; the database-backed resolution itself is
    exercised with the real handler chain in tests/codemie/service/settings/test_tool_name_resolution.py.
    """

    GITHUB_VALUES = {"url": "https://github.com", "token": "tk-gh"}
    GITLAB_VALUES = {"url": "https://git.epam.com", "token": "tk-gl"}

    @classmethod
    def _fake_get_config(cls, **kwargs):
        from codemie_tools.core.vcs.github.models import GithubConfig
        from codemie_tools.core.vcs.gitlab.models import GitlabConfig

        by_name = {
            "github": (GithubConfig, cls.GITHUB_VALUES),
            "gitlab": (GitlabConfig, cls.GITLAB_VALUES),
        }
        expected_class, values = by_name[kwargs["tool_name"]]
        assert kwargs["config_class"] is expected_class
        return expected_class(**values)

    @pytest.mark.parametrize(
        "order", [["github", "gitlab"], ["gitlab", "github"]], ids=["github_first", "gitlab_first"]
    )
    def test_each_tool_is_built_with_the_config_resolved_for_its_own_name(self, order):
        from codemie_tools.core.vcs.github.models import GithubConfig
        from codemie_tools.core.vcs.gitlab.models import GitlabConfig

        tools = [ToolDetails(name=name, description=name, label=name) for name in order]

        with patch(
            "codemie.service.settings.settings.SettingsService.get_config", side_effect=self._fake_get_config
        ) as get_config:
            built = ToolkitService._initialize_toolkit_tools("VCS", tools, "u1", "p", "a1", None)

        assert [call.kwargs["tool_name"] for call in get_config.call_args_list] == order
        configs = {tool.name: tool.config for tool in built}
        assert isinstance(configs["github"], GithubConfig)
        assert isinstance(configs["gitlab"], GitlabConfig)
        assert (configs["github"].url, configs["github"].token) == ("https://github.com", "tk-gh")
        assert (configs["gitlab"].url, configs["gitlab"].token) == ("https://git.epam.com", "tk-gl")
