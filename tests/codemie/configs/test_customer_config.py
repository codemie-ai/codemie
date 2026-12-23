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

import os
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch
import yaml
from pydantic import ValidationError

from codemie.clients import redis as redis_client_module
from codemie.configs.customer_config import CustomerConfig, Component, ComponentSetting

# Imported eagerly: the code-executor check imports these lazily, and a first import under the
# Path.read_text patches below corrupts importlib.metadata lookups.
import codemie_tools.data_management.code_executor.k8s_client_manager  # noqa: F401
import codemie_tools.data_management.file_system.toolkit  # noqa: F401

SHIPPED_CUSTOMER_CONFIG = Path(__file__).resolve().parents[3] / "config/customer/customer-config.yaml"


class TestComponentSetting(unittest.TestCase):
    def test_component_setting_default(self):
        setting = ComponentSetting(enabled=True)
        self.assertTrue(setting.enabled)
        self.assertIsNone(setting.name)
        self.assertIsNone(setting.url)

    def test_component_setting_with_values(self):
        setting = ComponentSetting(enabled=True, name="test", url="http://test.com")
        self.assertTrue(setting.enabled)
        self.assertEqual(setting.name, "test")
        self.assertEqual(setting.url, "http://test.com")

    def test_component_setting_extra_fields(self):
        # Test that extra fields are allowed
        setting = ComponentSetting(enabled=True, extra_field="value")
        self.assertTrue(setting.enabled)
        self.assertEqual(getattr(setting, "extra_field"), "value")


class TestComponent(unittest.TestCase):
    def setUp(self):
        self.valid_settings = ComponentSetting(enabled=True)

    def test_component_default(self):
        component = Component(id="test_id", settings=self.valid_settings)
        self.assertEqual(component.id, "test_id")
        self.assertTrue(component.settings.enabled)

    def test_component_invalid_id(self):
        with self.assertRaises(ValidationError):
            Component(id=None, settings=self.valid_settings)

    def test_component_with_full_settings(self):
        settings = ComponentSetting(enabled=True, name="Test Component", url="http://test.com")
        component = Component(id="test_component", settings=settings)
        self.assertEqual(component.id, "test_component")
        self.assertEqual(component.settings.name, "Test Component")
        self.assertEqual(component.settings.url, "http://test.com")


class TestCustomerConfig(unittest.TestCase):
    def setUp(self):
        armed = patch("codemie.configs.marketplace_management.is_approval_gate_armed", return_value=False)
        self.armed = armed.start()
        self.addCleanup(armed.stop)
        self.valid_yaml = {
            'components': [
                {
                    'id': 'component1',
                    'settings': {'enabled': True, 'name': 'Component 1', 'url': 'http://component1.com'},
                },
                {'id': 'component2', 'settings': {'enabled': False, 'name': 'Component 2'}},
            ]
        }

    @patch("codemie.configs.customer_config.Path.read_text")
    def test_load_config_successful(self, mock_read_text):
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        config = CustomerConfig()
        self.assertEqual(len(config.components), 2)
        self.assertEqual(config.components[0].id, 'component1')
        self.assertTrue(config.components[0].settings.enabled)
        self.assertEqual(config.components[0].settings.name, 'Component 1')
        self.assertEqual(config.components[0].settings.url, 'http://component1.com')

    @patch("codemie.configs.customer_config.Path.read_text")
    def test_load_config_invalid_yaml(self, mock_read_text):
        mock_read_text.return_value = "invalid_yaml: ["
        with self.assertRaises(ValueError) as context:
            CustomerConfig()
        self.assertIn("Error parsing YAML", str(context.exception))

    @patch("codemie.configs.customer_config.Path.read_text")
    def test_load_config_invalid_structure(self, mock_read_text):
        # Test invalid root structure
        mock_read_text.return_value = yaml.dump([1, 2, 3])
        with self.assertRaises(ValueError) as context:
            CustomerConfig()
        self.assertIn("Invalid YAML structure: root must be a dictionary", str(context.exception))

        # Test invalid components structure
        mock_read_text.return_value = yaml.dump({'components': 'not_a_list'})
        with self.assertRaises(ValueError) as context:
            CustomerConfig()
        self.assertIn("Invalid YAML structure: 'components' must be a non-empty list", str(context.exception))

    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_get_enabled_components(self, mock_config, mock_es_configured, _mock_litellm):
        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(self.valid_yaml)
            mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
            mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
            mock_config.IDP_PROVIDER = "local"
            mock_config.PASSWORD_MIN_LENGTH = 12
            mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
            mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
            mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
            mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
            mock_config.GITLAB_OAUTH_ENABLED = False
            mock_config.JIRA_OAUTH_ENABLED = False
            mock_config.CONFLUENCE_OAUTH_ENABLED = False
            mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
            mock_config.RETRIEVAL_BACKEND = "elasticsearch"
            mock_config.CONVERSATION_ANALYSIS_ENABLED = False
            mock_config.TOOL_SELECTION_ENABLED = False
            mock_config.STANDALONE = False
            mock_config.SHAREPOINT_PKCE_ENABLED = False

            config = CustomerConfig()
            enabled_components = config.get_enabled_components()

            # 1 YAML component + 2 enterprise runtime features (enterpriseEdition, metricsAnalytics)
            # + 3 runtime values (idpProvider, mcpAuthOrigin, passwordMinLength)
            # + 3 retrieval features (knowledgeBases, datasources, codeIndexing)
            # + 1 mermaid (always available outside standalone)
            # + 1 core (always available outside standalone)
            # + 1 googleOauth (always available outside standalone; sharepointPkce off)
            # + 1 userManagement (always enabled)
            # + 2 LiteLLM-gated analytics features (analyticsInsights, analyticsCLIInsights)
            self.assertEqual(len(enabled_components), 17)

            yaml_components = [c for c in enabled_components if c.id == "component1"]
            self.assertEqual(len(yaml_components), 1)
            self.assertTrue(yaml_components[0].settings.enabled)

    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_allowed_image_domains_configured(self, mock_config, mock_es_configured):
        """A configured image allow-list is exposed as a raw comma-separated string."""
        yaml_with_domains = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
                {
                    'id': 'allowedImageDomains',
                    'settings': {'enabled': True, 'value': 'raw.githubusercontent.com,.example.com'},
                },
            ]
        }

        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(yaml_with_domains)
            mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
            mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
            mock_config.IDP_PROVIDER = "local"
            mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
            mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False

            config = CustomerConfig()
            component = next(c for c in config.get_enabled_components() if c.id == "allowedImageDomains")

            self.assertEqual(component.settings.value, "raw.githubusercontent.com,.example.com")
            # Visible to external users — the allow-list is not a secret
            self.assertTrue(component.settings.availableForExternal)

    def test_allowed_image_domains_default_is_empty(self):
        """The shipped default must reach the endpoint empty (UI default-deny), never a domain list."""
        # Pinned to the repo's shipped file: CUSTOMER_CONFIG_DIR is a BaseSettings field and so is
        # env-overridable. Asserted through get_enabled_components() — the list /v1/config serves.
        config = CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)
        component = next((c for c in config.get_enabled_components() if c.id == "allowedImageDomains"), None)

        self.assertIsNotNone(component)
        self.assertEqual(component.settings.value, "")

    def test_shipped_config_component_ids_are_unique(self):
        """A component declared twice is a silent merge artifact: /v1/config would serve both
        entries, an operator would edit only one, and which value wins is left to the UI."""
        config = CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)

        # Raw list catches duplicates among disabled components too; the served list also
        # catches a YAML id colliding with a runtime-computed one.
        for label, components in (("YAML", config.components), ("served", config.get_enabled_components())):
            duplicates = sorted(cid for cid, count in Counter(c.id for c in components).items() if count > 1)
            self.assertEqual(duplicates, [], f"duplicate {label} component ids: {duplicates}")

    def test_preconfigured_assistants_default_behavior(self):
        """Test that assistants default to enabled when not configured"""
        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(self.valid_yaml)
            config = CustomerConfig()

            # Assistant not in config should default to enabled
            self.assertTrue(config.is_assistant_enabled("unconfigured-assistant"))

    def test_preconfigured_assistants_configuration(self):
        """Test preconfigured assistants configuration"""
        yaml_with_assistants = {
            'components': [{'id': 'component1', 'settings': {'enabled': True}}],
            'preconfigured_assistants': [
                {'id': 'assistant1', 'settings': {'enabled': True}},
                {'id': 'assistant2', 'settings': {'enabled': False}},
                {'id': 'assistant3', 'settings': {'enabled': True}},
            ],
        }

        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(yaml_with_assistants)
            config = CustomerConfig()

            # Test enabled assistants
            self.assertTrue(config.is_assistant_enabled("assistant1"))
            self.assertTrue(config.is_assistant_enabled("assistant3"))

            # Test disabled assistant
            self.assertFalse(config.is_assistant_enabled("assistant2"))

            # Test unconfigured assistant (should default to enabled)
            self.assertTrue(config.is_assistant_enabled("unconfigured"))

    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    def test_is_feature_enabled(self):
        """Test is_feature_enabled checks feature flags by component id prefix 'features:'"""
        yaml_with_features = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
                {'id': 'features:webSearch', 'settings': {'enabled': True}},
                {'id': 'features:codeIndexingLegacy', 'settings': {'enabled': False}},
            ]
        }

        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(yaml_with_features)
            config = CustomerConfig()

            # Enabled feature returns True
            self.assertTrue(config.is_feature_enabled("webSearch"))

            # Disabled feature returns False
            self.assertFalse(config.is_feature_enabled("codeIndexingLegacy"))

            # Unconfigured feature defaults to False (is_component_enabled defaults to False)
            self.assertFalse(config.is_feature_enabled("unknownFeature"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    def test_is_feature_enabled_project_chargeback_enterprise_installed(self, mock_read_text):
        """Enterprise installed: the YAML flag alone decides (today's behavior, no regression)."""
        yaml_disabled = {'components': [{'id': 'features:projectChargeback', 'settings': {'enabled': False}}]}
        yaml_enabled = {'components': [{'id': 'features:projectChargeback', 'settings': {'enabled': True}}]}
        yaml_absent = {'components': [{'id': 'features:otherFeature', 'settings': {'enabled': True}}]}

        mock_read_text.return_value = yaml.dump(yaml_disabled)
        self.assertFalse(CustomerConfig().is_feature_enabled("projectChargeback"))

        mock_read_text.return_value = yaml.dump(yaml_enabled)
        self.assertTrue(CustomerConfig().is_feature_enabled("projectChargeback"))

        mock_read_text.return_value = yaml.dump(yaml_absent)
        self.assertFalse(CustomerConfig().is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    def test_is_feature_enabled_project_chargeback_enterprise_not_installed(self, mock_read_text):
        """No enterprise package: YAML true is not enough — AC1/AC3's hard ceiling."""
        yaml_enabled = {'components': [{'id': 'features:projectChargeback', 'settings': {'enabled': True}}]}

        mock_read_text.return_value = yaml.dump(yaml_enabled)
        self.assertFalse(CustomerConfig().is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    def test_yaml_declared_enabled(self, mock_read_text):
        """`_yaml_declared_enabled` never touches runtime computation: absent/false/true only."""
        yaml_data = {
            'components': [
                {'id': 'features:costCenters', 'settings': {'enabled': False}},
                {'id': 'features:budgetManagement', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        config = CustomerConfig()

        self.assertFalse(config._yaml_declared_enabled("features:costCenters"))
        self.assertTrue(config._yaml_declared_enabled("features:budgetManagement"))
        # Absent from YAML entirely
        self.assertFalse(config._yaml_declared_enabled("features:projectChargeback"))

    def test_get_all_configured_assistant_slugs(self):
        """Test getting all configured assistant slugs"""
        yaml_with_assistants = {
            'components': [{'id': 'component1', 'settings': {'enabled': True}}],
            'preconfigured_assistants': [
                {'id': 'assistant1', 'settings': {'enabled': True}},
                {'id': 'assistant2', 'settings': {'enabled': False}},
                {'id': 'assistant3', 'settings': {'enabled': True}},
            ],
        }

        with patch("codemie.configs.customer_config.Path.read_text") as mock_read_text:
            mock_read_text.return_value = yaml.dump(yaml_with_assistants)
            config = CustomerConfig()

            all_slugs = config.get_all_configured_assistant_slugs()
            expected = ['assistant1', 'assistant2', 'assistant3']
            self.assertEqual(sorted(all_slugs), sorted(expected))


class TestRuntimeFeatures(unittest.TestCase):
    """Test runtime-computed feature flags (enterpriseEdition, userManagement)"""

    def setUp(self):
        armed = patch("codemie.configs.marketplace_management.is_approval_gate_armed", return_value=False)
        self.armed = armed.start()
        self.addCleanup(armed.stop)
        self.valid_yaml = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
                {'id': 'features:webSearch', 'settings': {'enabled': True}},
            ]
        }

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_features_password_min_length(self, mock_config, mock_read_text):
        """passwordMinLength mirrors config.PASSWORD_MIN_LENGTH on every build"""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.STANDALONE = False

        for value in (12, 14):
            mock_config.PASSWORD_MIN_LENGTH = value
            components = CustomerConfig().get_enabled_components()
            found = [c for c in components if c.id == "passwordMinLength"]
            self.assertEqual(len(found), 1)
            self.assertTrue(found[0].settings.enabled)
            self.assertEqual(found[0].settings.value, value)
            self.assertIsInstance(found[0].settings.value, int)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_features_enterprise_installed(
        self, mock_config, mock_es_configured, _mock_litellm, mock_read_text
    ):
        """Test runtime features when enterprise package is installed"""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.PASSWORD_MIN_LENGTH = 12
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "elasticsearch"
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False
        mock_config.SHAREPOINT_PKCE_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # 2 YAML components + 6 runtime features
        # (enterpriseEdition, metricsAnalytics, userManagement, idpProvider, mcpAuthOrigin, passwordMinLength)
        # + 3 retrieval features (knowledgeBases, datasources, codeIndexing)
        # + 1 mermaid (always available outside standalone)
        # + 2 code-execution features (dynamicCodeInterpreter, workspaceScriptRunner)
        # + 1 core (always available outside standalone)
        # + 1 googleOauth (always available outside standalone; sharepointPkce off)
        # + 2 LiteLLM-gated analytics features (analyticsInsights, analyticsCLIInsights)
        self.assertEqual(len(components), 18)

        # Check enterprise edition is enabled
        enterprise_components = [c for c in components if c.id == "features:enterpriseEdition"]
        self.assertEqual(len(enterprise_components), 1)
        self.assertTrue(enterprise_components[0].settings.enabled)

        # Check user management is enabled
        user_mgmt_components = [c for c in components if c.id == "features:userManagement"]
        self.assertEqual(len(user_mgmt_components), 1)
        self.assertTrue(user_mgmt_components[0].settings.enabled)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_user_management_is_enabled_without_any_config_input(self, mock_config, mock_read_text):
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.IDP_PROVIDER = "local"

        config = CustomerConfig()
        components = [c for c in config.get_enabled_components() if c.id == "features:userManagement"]

        self.assertEqual(len(components), 1)
        self.assertTrue(components[0].settings.enabled)
        self.assertTrue(config.is_feature_enabled("userManagement"))

    @patch("codemie.configs.marketplace_management.is_marketplace_management_enabled", return_value=False)
    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.configs.customer_config.config")
    def test_runtime_marketplace_approval_gate_follows_armed_state(self, mock_config, mock_read_text, mock_is_enabled):
        """The UI approval-gate flag reports the armed gate the backend enforces
        (gate flag AND management), not the raw gate flag or the console switch."""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False

        # gate armed (implies management on)
        self.armed.return_value = True
        mock_is_enabled.return_value = True
        config = CustomerConfig()
        self.assertTrue(config.is_component_enabled("features:marketplaceApprovalGate"))
        self.assertTrue(config.is_component_enabled("features:marketplaceManagement"))

        # management on, gate not armed
        self.armed.return_value = False
        config = CustomerConfig()
        self.assertFalse(config.is_component_enabled("features:marketplaceApprovalGate"))
        self.assertTrue(config.is_component_enabled("features:marketplaceManagement"))

        # gate flag on but management off: not armed, so the UI must not show gate warnings
        mock_is_enabled.return_value = False
        config = CustomerConfig()
        self.assertFalse(config.is_component_enabled("features:marketplaceApprovalGate"))
        self.assertFalse(config.is_component_enabled("features:marketplaceManagement"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_features_enterprise_not_installed(self, mock_config, mock_es_configured, mock_read_text):
        """Test runtime features when enterprise package is NOT installed"""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "elasticsearch"
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False
        mock_config.SHAREPOINT_PKCE_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # 2 YAML components + 3 runtime features (userManagement, idpProvider, mcpAuthOrigin)
        # + 3 retrieval features (knowledgeBases, datasources, codeIndexing)
        # + 1 mermaid (always available outside standalone)
        # + 2 code-execution features (dynamicCodeInterpreter, workspaceScriptRunner)
        # + 1 core (always available outside standalone)
        # + 1 googleOauth (always available outside standalone; sharepointPkce off)
        self.assertEqual(len(components), 14)

        enterprise_components = [c for c in components if c.id == "features:enterpriseEdition"]
        self.assertEqual(len(enterprise_components), 0)

        user_mgmt_components = [c for c in components if c.id == "features:userManagement"]
        self.assertEqual(len(user_mgmt_components), 1)

        self.assertFalse(config.is_feature_enabled("enterpriseEdition"))
        self.assertTrue(config.is_feature_enabled("userManagement"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.configs.customer_config.config")
    def test_is_feature_enabled_runtime_features(self, mock_config, mock_read_text):
        """Test is_feature_enabled works for runtime-computed features"""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False

        config = CustomerConfig()

        self.assertTrue(config.is_feature_enabled("enterpriseEdition"))
        self.assertTrue(config.is_feature_enabled("userManagement"))

        self.assertTrue(config.is_feature_enabled("webSearch"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_features_override_yaml(self, mock_config, mock_es_configured, _mock_litellm, mock_read_text):
        """Test that runtime features override any YAML configuration with same ID"""
        # YAML with runtime feature IDs (should be ignored)
        yaml_with_runtime_ids = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
                {'id': 'features:enterpriseEdition', 'settings': {'enabled': False}},  # Will be ignored
                {'id': 'features:userManagement', 'settings': {'enabled': False}},  # Will be ignored
            ]
        }

        mock_read_text.return_value = yaml.dump(yaml_with_runtime_ids)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "elasticsearch"
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False
        mock_config.SHAREPOINT_PKCE_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # 1 YAML component + 5 runtime features (YAML runtime IDs filtered out)
        # (enterpriseEdition, metricsAnalytics, userManagement, idpProvider, mcpAuthOrigin)
        # + 3 retrieval features (knowledgeBases, datasources, codeIndexing)
        # + 1 mermaid (always available outside standalone)
        # + 2 code-execution features (dynamicCodeInterpreter, workspaceScriptRunner)
        # + 1 core (always available outside standalone)
        # + 1 googleOauth (always available outside standalone; sharepointPkce off)
        # + 2 LiteLLM-gated analytics features (analyticsInsights, analyticsCLIInsights)
        self.assertEqual(len(components), 17)

        # Runtime features should be True (not False from YAML)
        self.assertTrue(config.is_feature_enabled("enterpriseEdition"))
        self.assertTrue(config.is_feature_enabled("userManagement"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.configs.customer_config.config")
    def test_is_component_enabled_runtime_features(self, mock_config, mock_read_text):
        """Test is_component_enabled works for runtime features"""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False

        config = CustomerConfig()

        # Runtime features via is_component_enabled
        self.assertTrue(config.is_component_enabled("features:enterpriseEdition"))
        self.assertTrue(config.is_component_enabled("features:userManagement"))

        # YAML components should still work
        self.assertTrue(config.is_component_enabled("features:webSearch"))

    @staticmethod
    def _set_full_runtime_mock_config(mock_config) -> None:
        """Every attribute `_get_runtime_config()` reads, so the whole method can run."""
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "elasticsearch"
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False

    @staticmethod
    def _yaml_with_gated_flags(cost_centers=None, budget_management=None, project_chargeback=None) -> dict:
        """A YAML fixture declaring only the gated flags that are not None."""
        components = [{'id': 'component1', 'settings': {'enabled': True}}]
        for flag_id, value in (
            ("features:costCenters", cost_centers),
            ("features:budgetManagement", budget_management),
            ("features:projectChargeback", project_chargeback),
        ):
            if value is not None:
                components.append({'id': flag_id, 'settings': {'enabled': value}})
        return {'components': components}

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_cost_centers_budget_management_chargeback_enterprise_installed_flag_true(
        self, mock_config, mock_es_configured, mock_read_text
    ):
        """AC4/AC7: enterprise installed + YAML true -> enabled (today's behavior, no regression)."""
        self._set_full_runtime_mock_config(mock_config)
        mock_read_text.return_value = yaml.dump(
            self._yaml_with_gated_flags(cost_centers=True, budget_management=True, project_chargeback=True)
        )

        config = CustomerConfig()

        self.assertTrue(config.is_feature_enabled("costCenters"))
        self.assertTrue(config.is_feature_enabled("budgetManagement"))
        self.assertTrue(config.is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_cost_centers_budget_management_chargeback_enterprise_installed_flag_false(
        self, mock_config, mock_es_configured, mock_read_text
    ):
        """AC7: enterprise installed + YAML false -> disabled."""
        self._set_full_runtime_mock_config(mock_config)
        mock_read_text.return_value = yaml.dump(
            self._yaml_with_gated_flags(cost_centers=False, budget_management=False, project_chargeback=False)
        )

        config = CustomerConfig()

        self.assertFalse(config.is_feature_enabled("costCenters"))
        self.assertFalse(config.is_feature_enabled("budgetManagement"))
        self.assertFalse(config.is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: True)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_cost_centers_budget_management_chargeback_enterprise_installed_flag_absent(
        self, mock_config, mock_es_configured, mock_read_text
    ):
        """AC6: enterprise installed + YAML-absent -> disabled, never accidentally True."""
        self._set_full_runtime_mock_config(mock_config)
        mock_read_text.return_value = yaml.dump(self._yaml_with_gated_flags())

        config = CustomerConfig()

        self.assertFalse(config.is_feature_enabled("costCenters"))
        self.assertFalse(config.is_feature_enabled("budgetManagement"))
        self.assertFalse(config.is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_cost_centers_budget_management_chargeback_enterprise_not_installed_flag_true(
        self, mock_config, mock_es_configured, mock_read_text
    ):
        """AC1/AC2/AC3: no enterprise package -> disabled even though YAML says true."""
        self._set_full_runtime_mock_config(mock_config)
        mock_read_text.return_value = yaml.dump(
            self._yaml_with_gated_flags(cost_centers=True, budget_management=True, project_chargeback=True)
        )

        config = CustomerConfig()

        self.assertFalse(config.is_feature_enabled("costCenters"))
        self.assertFalse(config.is_feature_enabled("budgetManagement"))
        self.assertFalse(config.is_feature_enabled("projectChargeback"))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=False)
    @patch("codemie.configs.customer_config.config")
    def test_disabled_runtime_features_excluded_like_yaml(self, mock_config, mock_es_configured, mock_read_text):
        """Test that disabled runtime features are excluded from get_enabled_components(), matching YAML behavior"""
        # YAML with one enabled, one disabled component
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
                {'id': 'component2', 'settings': {'enabled': False}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "none"
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False
        mock_config.SHAREPOINT_PKCE_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # 1 YAML component + 3 feature components (userManagement, idpProvider, mcpAuthOrigin)
        # retrieval features excluded since RETRIEVAL_BACKEND == "none"
        # + 1 mermaid (always available outside standalone)
        # + 2 code-execution features (dynamicCodeInterpreter, workspaceScriptRunner)
        # + 1 core (always available outside standalone)
        # + 1 googleOauth (always available outside standalone; sharepointPkce off)
        self.assertEqual(len(components), 10)

        yaml_components = [c for c in components if c.id == "component1"]
        self.assertEqual(len(yaml_components), 1)
        self.assertEqual(yaml_components[0].id, "component1")

        # Verify disabled YAML component NOT in response
        self.assertFalse(any(c.id == "component2" for c in components))

        # Verify disabled runtime features NOT in response (same behavior as YAML)
        self.assertFalse(any(c.id == "features:enterpriseEdition" for c in components))

        # Verify disabled retrieval features NOT in response
        self.assertFalse(any(c.id == "features:knowledgeBases" for c in components))
        self.assertFalse(any(c.id == "features:datasources" for c in components))
        self.assertFalse(any(c.id == "features:codeIndexing" for c in components))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_runtime_features_oauth_flags(self, mock_config, mock_read_text):
        """OAuth env flags surface as enabled-only runtime components."""
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = True
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = True

        config = CustomerConfig()

        # presence == enabled: the disabled provider is omitted entirely
        self.assertTrue(config.is_component_enabled("features:gitlabOauth"))
        self.assertTrue(config.is_component_enabled("features:confluenceOauth"))
        self.assertFalse(config.is_component_enabled("features:jiraOauth"))

        ids = {c.id for c in config.get_enabled_components()}
        self.assertIn("features:gitlabOauth", ids)
        self.assertIn("features:confluenceOauth", ids)
        self.assertNotIn("features:jiraOauth", ids)

    @patch("codemie.configs.customer_config.config")
    def test_runtime_workflow_contracts_follows_linking_flag(self, mock_config):
        """The UI shows contract editing and Check only when the backend actually links contracts."""
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False

        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = enabled

                # Only the customer config read is patched: other config modules read their own YAML files
                with patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(self.valid_yaml)):
                    customer_config = CustomerConfig()
                components = {c.id: c for c in customer_config.get_runtime_components()}

                self.assertIn("features:workflowContracts", components)
                self.assertIs(components["features:workflowContracts"].settings.enabled, enabled)

    @patch("codemie.configs.customer_config.config")
    def test_runtime_workflow_contract_runtime_checks_follows_runtime_flag(self, mock_config):
        """The UI shows the runtime validation setting only when runs actually check contracts (AC17)."""
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False

        # Each switch is reported on its own, whatever the other one says.
        for linking, runtime in ((False, True), (True, False), (True, True), (False, False)):
            with self.subTest(linking=linking, runtime=runtime):
                mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = linking
                mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = runtime

                with patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(self.valid_yaml)):
                    customer_config = CustomerConfig()
                components = {c.id: c for c in customer_config.get_runtime_components()}

                self.assertIs(components["features:workflowContracts"].settings.enabled, linking)
                self.assertIs(components["features:workflowContractRuntimeChecks"].settings.enabled, runtime)

    @patch("codemie.configs.marketplace_management.is_marketplace_management_enabled")
    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.configs.customer_config.config")
    def test_runtime_marketplace_management_tracks_backend_flag(self, mock_config, mock_read_text, mock_is_enabled):
        """MR !4070 comment #22: the UI flag must come from the same source of
        truth as the backend gate (`is_marketplace_management_enabled()`),
        not a separately-maintained YAML entry that can drift from it.
        """
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED = False
        mock_config.GITLAB_OAUTH_ENABLED = False
        mock_config.JIRA_OAUTH_ENABLED = False
        mock_config.CONFLUENCE_OAUTH_ENABLED = False
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False

        mock_is_enabled.return_value = False
        config = CustomerConfig()
        self.assertFalse(config.is_component_enabled("features:marketplaceManagement"))
        self.assertNotIn("features:marketplaceManagement", {c.id for c in config.get_enabled_components()})

        mock_is_enabled.return_value = True
        config = CustomerConfig()
        self.assertTrue(config.is_component_enabled("features:marketplaceManagement"))
        self.assertIn("features:marketplaceManagement", {c.id for c in config.get_enabled_components()})

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_idp_provider_system_component(self, mock_config, mock_read_text):
        """Test that IDP provider is exposed as a feature component with correct value"""
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "keycloak"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # Find the IDP provider component
        idp_components = [c for c in components if c.id == "idpProvider"]
        self.assertEqual(len(idp_components), 1)

        idp_component = idp_components[0]
        self.assertTrue(idp_component.settings.enabled)
        self.assertEqual(idp_component.settings.model_dump()["value"], "keycloak")

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_idp_provider_default_value(self, mock_config, mock_read_text):
        """Test that IDP provider defaults to 'local' when not set"""
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        # Find the IDP provider component
        idp_components = [c for c in components if c.id == "idpProvider"]
        self.assertEqual(len(idp_components), 1)

        idp_component = idp_components[0]
        self.assertTrue(idp_component.settings.enabled)
        self.assertEqual(idp_component.settings.model_dump()["value"], "local")

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_mcp_auth_origin_component(self, mock_config, mock_read_text):
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "https://codemie.example.com"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        mcp_components = [c for c in components if c.id == "mcpAuthOrigin"]
        self.assertEqual(len(mcp_components), 1)

        mcp_component = mcp_components[0]
        self.assertTrue(mcp_component.settings.enabled)
        self.assertEqual(mcp_component.settings.model_dump()["value"], "https://codemie.example.com")

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_mcp_auth_origin_default_value(self, mock_config, mock_read_text):
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://host.docker.internal:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False

        config = CustomerConfig()
        components = config.get_enabled_components()

        mcp_components = [c for c in components if c.id == "mcpAuthOrigin"]
        self.assertEqual(len(mcp_components), 1)

        mcp_component = mcp_components[0]
        self.assertTrue(mcp_component.settings.enabled)
        self.assertEqual(mcp_component.settings.model_dump()["value"], "http://host.docker.internal:8080")

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_retrieval_features_enabled_when_backend_available(self, mock_config, mock_es_configured, mock_read_text):
        """Test that knowledgeBases/datasources/codeIndexing are enabled when RETRIEVAL_BACKEND != 'none'"""
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "elasticsearch"

        config = CustomerConfig()

        self.assertTrue(config.is_component_enabled("features:knowledgeBases"))
        self.assertTrue(config.is_component_enabled("features:datasources"))
        self.assertTrue(config.is_component_enabled("features:codeIndexing"))

        components = config.get_enabled_components()
        self.assertTrue(any(c.id == "features:knowledgeBases" for c in components))
        self.assertTrue(any(c.id == "features:datasources" for c in components))
        self.assertTrue(any(c.id == "features:codeIndexing" for c in components))

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=False)
    @patch("codemie.configs.customer_config.config")
    def test_retrieval_features_disabled_when_backend_none(self, mock_config, mock_es_configured, mock_read_text):
        """Test that knowledgeBases/datasources/codeIndexing are disabled when RETRIEVAL_BACKEND == 'none'"""
        yaml_data = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }
        mock_read_text.return_value = yaml.dump(yaml_data)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.RETRIEVAL_BACKEND = "none"

        config = CustomerConfig()

        self.assertFalse(config.is_component_enabled("features:knowledgeBases"))
        self.assertFalse(config.is_component_enabled("features:datasources"))
        self.assertFalse(config.is_component_enabled("features:codeIndexing"))

        components = config.get_enabled_components()
        self.assertFalse(any(c.id == "features:knowledgeBases" for c in components))
        self.assertFalse(any(c.id == "features:datasources" for c in components))
        self.assertFalse(any(c.id == "features:codeIndexing" for c in components))


class TestMermaidRuntimeFeature(unittest.TestCase):
    """features:mermaid: always available outside standalone; flag AND renderer inside standalone."""

    def _mermaid_enabled(self, *, standalone, flag, server_url, use_inc=False):
        yaml_data = {'components': [{'id': 'component1', 'settings': {'enabled': True}}]}
        with (
            patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(yaml_data)),
            patch("codemie.enterprise.has_enterprise", new=lambda: False),
            patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True),
            patch("codemie.configs.marketplace_management.is_approval_gate_armed", return_value=False),
            patch("codemie.configs.customer_config.config") as mock_config,
            patch("codemie.service.file_service.mermaid_service.config") as mermaid_config,
        ):
            mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
            mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
            mock_config.IDP_PROVIDER = "local"
            mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
            mock_config.STANDALONE = standalone
            mock_config.MERMAID_ENABLED = flag
            mermaid_config.MERMAID_SERVER_URL = server_url
            mermaid_config.MERMAID_USE_MERMAID_INC = use_inc
            return CustomerConfig().is_component_enabled("features:mermaid")

    def test_mermaid_available_outside_standalone_regardless_of_flag_or_config(self):
        self.assertTrue(self._mermaid_enabled(standalone=False, flag=False, server_url=""))

    def test_mermaid_unavailable_in_standalone_without_renderer(self):
        self.assertFalse(self._mermaid_enabled(standalone=True, flag=True, server_url=""))

    def test_mermaid_unavailable_in_standalone_when_flag_off(self):
        self.assertFalse(self._mermaid_enabled(standalone=True, flag=False, server_url="http://mermaid:8082"))

    def test_mermaid_available_in_standalone_when_flag_on_and_configured(self):
        self.assertTrue(self._mermaid_enabled(standalone=True, flag=True, server_url="http://mermaid:8082"))

    def test_mermaid_available_in_standalone_with_mermaid_ink_only(self):
        self.assertTrue(self._mermaid_enabled(standalone=True, flag=True, server_url="", use_inc=True))


class TestPublishedAvailabilityComponents(unittest.TestCase):
    """features:googleOauth: same Standalone/flag/Redis shape as the router gate.
    features:sharepointPkce: flat, always equal to SHAREPOINT_PKCE_ENABLED, never Redis-gated.
    """

    def _enabled(self, *, standalone, google_oauth_enabled, redis_host, sharepoint_pkce_enabled):
        yaml_data = {'components': [{'id': 'component1', 'settings': {'enabled': True}}]}
        with (
            patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(yaml_data)),
            patch("codemie.enterprise.has_enterprise", new=lambda: False),
            patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True),
            patch("codemie.configs.marketplace_management.is_approval_gate_armed", return_value=False),
            patch("codemie.configs.customer_config.config") as mock_config,
            patch.object(redis_client_module.config, "REDIS_HOST", redis_host),
            patch.object(redis_client_module.config, "STANDALONE", standalone),
            patch.object(redis_client_module.config, "GOOGLE_OAUTH_ENABLED", google_oauth_enabled),
        ):
            mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
            mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
            mock_config.IDP_PROVIDER = "local"
            mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
            mock_config.STANDALONE = standalone
            mock_config.SHAREPOINT_PKCE_ENABLED = sharepoint_pkce_enabled
            config = CustomerConfig()
            return (
                config.is_component_enabled("features:googleOauth"),
                config.is_component_enabled("features:sharepointPkce"),
            )

    def test_non_standalone_both_always_available_regardless_of_redis(self):
        google_oauth, sharepoint_pkce = self._enabled(
            standalone=False, google_oauth_enabled=False, redis_host="", sharepoint_pkce_enabled=False
        )
        self.assertTrue(google_oauth)
        self.assertFalse(sharepoint_pkce)

    def test_standalone_no_redis_flag_off(self):
        google_oauth, sharepoint_pkce = self._enabled(
            standalone=True, google_oauth_enabled=False, redis_host="", sharepoint_pkce_enabled=False
        )
        self.assertFalse(google_oauth)
        self.assertFalse(sharepoint_pkce)

    def test_standalone_redis_configured_flag_on(self):
        google_oauth, sharepoint_pkce = self._enabled(
            standalone=True, google_oauth_enabled=True, redis_host="localhost", sharepoint_pkce_enabled=False
        )
        self.assertTrue(google_oauth)
        self.assertFalse(sharepoint_pkce)

    def test_standalone_no_redis_sharepoint_pkce_still_reports_its_own_flag(self):
        """SharePoint PKCE availability is flat — no Redis gate — even with Redis absent."""
        google_oauth, sharepoint_pkce = self._enabled(
            standalone=True, google_oauth_enabled=False, redis_host="", sharepoint_pkce_enabled=True
        )
        self.assertFalse(google_oauth)
        self.assertTrue(sharepoint_pkce)


# Helper that patches CustomerConfig to load from a YAML string.
def _make_config(yaml_text: str) -> "CustomerConfig":
    """Build a CustomerConfig from an inline YAML string (no real file needed)."""
    import yaml as _yaml
    from unittest.mock import patch

    data = _yaml.safe_load(yaml_text) or {}
    # Minimal valid components required by CustomerConfig validator
    full_data = {
        "components": [{"id": "adminActions", "settings": {"enabled": True}}],
        **data,
    }
    with patch.object(CustomerConfig, "_read_config_file", return_value=_yaml.dump(full_data)):
        return CustomerConfig()


def _make_config_with_tool_permissions(enabled: bool, tool_call_policy=None) -> "CustomerConfig":
    component: dict = {"id": "features:tool_permissions", "settings": {"enabled": enabled}}
    if tool_call_policy is not None:
        component["settings"]["min_tool_call_policy"] = tool_call_policy
    import yaml as _yaml
    from unittest.mock import patch

    full_data = {
        "components": [
            {"id": "adminActions", "settings": {"enabled": True}},
            component,
        ]
    }
    with patch.object(CustomerConfig, "_read_config_file", return_value=_yaml.dump(full_data)):
        return CustomerConfig()


class TestCustomerConfigToolPermissions(unittest.TestCase):
    def test_tool_permissions_absent(self):
        cfg = _make_config("")
        self.assertFalse(cfg.is_feature_enabled("tool_permissions"))
        self.assertIsNone(cfg.get_feature_setting("tool_permissions", "min_tool_call_policy"))

    def test_tool_permissions_loaded_with_floor(self):
        cfg = _make_config_with_tool_permissions(enabled=True, tool_call_policy="ask_for_approval")
        self.assertTrue(cfg.is_feature_enabled("tool_permissions"))
        self.assertEqual(cfg.get_feature_setting("tool_permissions", "min_tool_call_policy"), "ask_for_approval")

    def test_tool_permissions_loaded_enabled_only(self):
        cfg = _make_config_with_tool_permissions(enabled=True)
        self.assertTrue(cfg.is_feature_enabled("tool_permissions"))
        self.assertIsNone(cfg.get_feature_setting("tool_permissions", "min_tool_call_policy"))

    def test_tool_permissions_disabled(self):
        cfg = _make_config_with_tool_permissions(enabled=False, tool_call_policy="ask_for_approval")
        self.assertFalse(cfg.is_feature_enabled("tool_permissions"))


PRE_EXISTING_SHIPPED_COMPONENT_IDS: tuple[str, ...] = (
    "videoPortal",
    "youtubeChannel",
    "learningCourses",
    "userGuide",
    "userGuideOld",
    "adminActions",
    "feedbackAssistant",
    "customerSupport",
    "mcpConnect",
    "skills",
    "likeForm",
    "confluenceIntegrationMessage",
    "remoteAssistant",
    "defaultConversationAssistant",
    "userSurvey",
    "workflowDocumentation",
    "googleDocsDocumentation",
    "workflowYamlDocumentation",
    "applications:technology-copilot",
    "applications:aice",
    "applications:angular-upgrade-app",
    "aiChampionsLeaderboard",
    "vendorIntegrationAWS",
    "features:cliAnalytics",
    "features:katas",
    "features:routingAnalytics",
    "features:schedulersView",
    "features:webSearch",
    "features:dynamicCodeInterpreter",
    "features:generatedAssistantIcons",
    "features:userAbilityToCreateProject",
    "features:providersDatasourceImport",
    "features:costCenters",
    "features:userEnrichmentEnabled",
    "features:favorites",
    "features:pinnedAssistants",
    "features:favoritesPage",
    "features:requestHedging",
    "features:workflowAI",
    "features:interactiveElements",
    "features:personalLiteLLMIntegrations",
    "features:budgetManagement",
    "features:showAllProjects",
    "features:tool_permissions",
    "mcpCustomServersDisabled",
    "features:sharepointCodeMieOAuth",
    "features:teamsBotIntegration",
    "features:projectModelOverride",
    "features:userModelOverride",
    "mcpAuthTimeoutSeconds",
    "chatDisclaimer",
    "releaseNotesRecentCount",
    "banner",
    "features:projectChargeback",
    "subWorkflowNode",
    "features:subWorkflow",
    "allowedImageDomains",
)


class TestShippedWorkspaceScriptToolCalls(unittest.TestCase):
    """The shipped default must carry the script tool-calls component, disabled."""

    def _load_shipped(self) -> CustomerConfig:
        # The FEATURE_* override is applied at load time; keep the host env out of the assertion.
        with patch.dict("os.environ"):
            os.environ.pop("FEATURE_WORKSPACE_SCRIPT_BRIDGE", None)
            return CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)

    def test_component_present_disabled_with_default_timeout(self) -> None:
        config = self._load_shipped()

        component = next((c for c in config.components if c.id == "features:workspaceScriptBridge"), None)

        self.assertIsNotNone(component)
        assert component is not None
        self.assertFalse(component.settings.enabled)
        self.assertEqual(getattr(component.settings, "timeoutSeconds"), 120)
        self.assertTrue(component.settings.name)
        self.assertTrue(getattr(component.settings, "description"))

    def test_feature_is_disabled_by_default(self) -> None:
        self.assertFalse(self._load_shipped().is_feature_enabled("workspaceScriptBridge"))

    def test_shipped_yaml_flag_off(self) -> None:
        config = self._load_shipped()
        self.assertTrue(any(c.id == "features:workflowRecovery" for c in config.components))
        self.assertFalse(config.is_feature_enabled("workflowRecovery"))

    def test_pre_existing_component_ids_are_unchanged(self) -> None:
        ids = [c.id for c in self._load_shipped().components]

        self.assertEqual(ids[: len(PRE_EXISTING_SHIPPED_COMPONENT_IDS)], list(PRE_EXISTING_SHIPPED_COMPONENT_IDS))
        self.assertEqual(
            ids[len(PRE_EXISTING_SHIPPED_COMPONENT_IDS) :],
            [
                "features:workspaceScriptBridge",
                "features:workflowRecovery",
                "features:usageAttribution",
                "features:headroom",
                "features:mcpServerInstructions",
                "features:hostedApplications",
                "features:codeminions",
                "features:cohortsEnabled",
            ],
        )


class TestShippedKatasFlag(unittest.TestCase):
    """features:katas ships disabled; FEATURE_KATAS opts in."""

    def _load(self, path=SHIPPED_CUSTOMER_CONFIG, env=None) -> CustomerConfig:
        with patch.dict("os.environ"):
            os.environ.pop("FEATURE_KATAS", None)
            if env is not None:
                os.environ["FEATURE_KATAS"] = env
            return CustomerConfig(config_path=path)

    def test_component_present_and_disabled(self) -> None:
        cfg = self._load()
        component = next((c for c in cfg.components if c.id == "features:katas"), None)
        assert component is not None
        self.assertFalse(component.settings.enabled)
        self.assertFalse(cfg.is_feature_enabled("katas"))

    def test_env_override_enables(self) -> None:
        self.assertTrue(self._load(env="true").is_feature_enabled("katas"))

    def test_missing_component_is_off(self) -> None:
        self.assertFalse(_make_config("").is_feature_enabled("katas"))


class TestCapabilityHidingFlags(unittest.TestCase):
    """T4: conversationAnalytics and smartToolSelection runtime projections."""

    def setUp(self):
        self.valid_yaml = {
            'components': [
                {'id': 'component1', 'settings': {'enabled': True}},
            ]
        }

    def _base_mock(self, mock_config, mock_read_text):
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
        mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_conversation_analytics_absent_when_disabled(self, mock_config, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False

        cfg = CustomerConfig()
        ids = [c.id for c in cfg.get_enabled_components()]

        self.assertNotIn("features:conversationAnalytics", ids)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_conversation_analytics_present_when_enabled(self, mock_config, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        mock_config.CONVERSATION_ANALYSIS_ENABLED = True
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False

        cfg = CustomerConfig()
        ids = [c.id for c in cfg.get_enabled_components()]

        self.assertIn("features:conversationAnalytics", ids)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_smart_tool_selection_absent_when_disabled(self, mock_config, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False

        cfg = CustomerConfig()
        ids = [c.id for c in cfg.get_enabled_components()]

        self.assertNotIn("features:smartToolSelection", ids)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.configs.customer_config.config")
    def test_smart_tool_selection_present_when_enabled(self, mock_config, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = True

        cfg = CustomerConfig()
        ids = [c.id for c in cfg.get_enabled_components()]

        self.assertIn("features:smartToolSelection", ids)


class TestAnalyticsInsightsCliInsightsFlags(unittest.TestCase):
    def setUp(self):
        self.valid_yaml = {'components': [{'id': 'component1', 'settings': {'enabled': True}}]}

    def _base_mock(self, mock_config, mock_read_text):
        mock_read_text.return_value = yaml.dump(self.valid_yaml)
        mock_config.IDP_PROVIDER = "local"
        mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
        mock_config.CHAT_CONTEXTUAL_NAMING_ENABLED = False
        mock_config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED = False
        mock_config.CONVERSATION_ANALYSIS_ENABLED = False
        mock_config.TOOL_SELECTION_ENABLED = False
        mock_config.STANDALONE = False

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=False)
    @patch("codemie.configs.customer_config.config")
    def test_analytics_insights_absent_when_litellm_disabled(self, mock_config, _mock_litellm, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        ids = [c.id for c in CustomerConfig().get_enabled_components()]
        self.assertNotIn("features:analyticsInsights", ids)
        self.assertNotIn("features:analyticsCLIInsights", ids)

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_analytics_insights_present_when_litellm_enabled(self, mock_config, _mock_litellm, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        ids = [c.id for c in CustomerConfig().get_enabled_components()]
        self.assertIn("features:analyticsInsights", ids)
        self.assertIn("features:analyticsCLIInsights", ids)


class TestUsageAttributionRequiresLiteLLM(TestAnalyticsInsightsCliInsightsFlags):
    def setUp(self):
        env = patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FEATURE_USAGE_ATTRIBUTION", None)
        self.valid_yaml = {
            'components': [
                {'id': 'features:usageAttribution', 'settings': {'enabled': True, 'fallbackFieldSince': '2026-10-09'}}
            ]
        }

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=False)
    @patch("codemie.configs.customer_config.config")
    def test_off_when_litellm_disabled(self, mock_config, _mock_litellm, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        cfg = CustomerConfig()
        self.assertFalse(cfg.is_feature_enabled("usageAttribution"))
        self.assertNotIn("features:usageAttribution", [c.id for c in cfg.get_enabled_components()])

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_on_with_litellm_and_keeps_yaml_settings(self, mock_config, _mock_litellm, mock_read_text):
        self._base_mock(mock_config, mock_read_text)
        cfg = CustomerConfig()
        self.assertTrue(cfg.is_feature_enabled("usageAttribution"))
        settings = cfg.resolve_component("features:usageAttribution").settings
        self.assertEqual(settings.model_dump()["fallbackFieldSince"], "2026-10-09")

    @patch("codemie.configs.customer_config.Path.read_text")
    @patch("codemie.enterprise.has_enterprise", new=lambda: False)
    @patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True)
    @patch("codemie.configs.customer_config.config")
    def test_off_when_yaml_flag_off(self, mock_config, _mock_litellm, mock_read_text):
        self.valid_yaml = {'components': [{'id': 'features:usageAttribution', 'settings': {'enabled': False}}]}
        self._base_mock(mock_config, mock_read_text)
        self.assertFalse(CustomerConfig().is_feature_enabled("usageAttribution"))


class TestShippedHostedApplications(unittest.TestCase):
    """The shipped default carries the custom (hosted) applications switch, turned off."""

    def _load_shipped(self) -> CustomerConfig:
        with patch.dict("os.environ"):
            os.environ.pop("FEATURE_HOSTED_APPLICATIONS", None)
            return CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)

    def test_component_present_and_disabled(self) -> None:
        config = self._load_shipped()
        component = next((c for c in config.components if c.id == "features:hostedApplications"), None)
        assert component is not None
        self.assertFalse(component.settings.enabled)
        self.assertTrue(component.settings.name)
        self.assertFalse(config.is_feature_enabled("hostedApplications"))

    def test_environment_override_turns_it_on(self) -> None:
        with patch.dict("os.environ", {"FEATURE_HOSTED_APPLICATIONS": "true"}):
            config = CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)
        self.assertTrue(config.is_feature_enabled("hostedApplications"))


class TestShippedCodeminions(unittest.TestCase):
    """The shipped default carries the CodeMinions switch, turned off."""

    def _load_shipped(self) -> CustomerConfig:
        with patch.dict("os.environ"):
            os.environ.pop("FEATURE_CODEMINIONS", None)
            return CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)

    def test_component_present_and_disabled(self) -> None:
        config = self._load_shipped()
        component = next((c for c in config.components if c.id == "features:codeminions"), None)
        assert component is not None
        self.assertFalse(component.settings.enabled)
        self.assertFalse(config.is_feature_enabled("codeminions"))

    def test_environment_override_turns_it_on(self) -> None:
        with patch.dict("os.environ", {"FEATURE_CODEMINIONS": "true"}):
            config = CustomerConfig(config_path=SHIPPED_CUSTOMER_CONFIG)
        self.assertTrue(config.is_feature_enabled("codeminions"))


class TestCoreRuntimeComponent(unittest.TestCase):
    """features:core: on outside standalone (provider never checked); in standalone follows core_availability."""

    def _core(self, *, standalone, availability=(False, None, ["X"])):
        yaml_data = {'components': [{'id': 'component1', 'settings': {'enabled': True}}]}
        with (
            patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(yaml_data)),
            patch("codemie.enterprise.has_enterprise", new=lambda: False),
            patch("codemie.clients.elasticsearch.ElasticSearchClient.is_configured", return_value=True),
            patch("codemie.configs.marketplace_management.is_approval_gate_armed", return_value=False),
            patch("codemie.configs.customer_config.config") as mock_config,
            patch(
                "codemie.configs.llm_provider_availability.core_availability", return_value=availability
            ) as availability_mock,
        ):
            mock_config.WORKFLOW_CONTRACT_LINKING_ENABLED = False
            mock_config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED = False
            mock_config.IDP_PROVIDER = "local"
            mock_config.CALLBACK_API_BASE_URL = "http://localhost:8080"
            mock_config.STANDALONE = standalone
            cfg = CustomerConfig()
            return cfg.is_feature_enabled("core"), availability_mock, cfg.resolve_all()

    def test_core_component_enabled_outside_standalone_without_checking_provider(self):
        enabled, availability_mock, _ = self._core(standalone=False)
        self.assertTrue(enabled)
        availability_mock.assert_not_called()

    def test_core_component_disabled_in_standalone_without_provider(self):
        enabled, _, _ = self._core(standalone=True)
        self.assertFalse(enabled)

    def test_core_component_enabled_in_standalone_with_provider(self):
        enabled, _, _ = self._core(standalone=True, availability=(True, "anthropic", []))
        self.assertTrue(enabled)

    def test_payload_has_core_and_no_standalone_key(self):
        for standalone in (True, False):
            _, _, components = self._core(standalone=standalone)
            ids = [c.id for c in components]
            self.assertIn("features:core", ids)
            self.assertNotIn("STANDALONE", str([c.model_dump() for c in components]))
