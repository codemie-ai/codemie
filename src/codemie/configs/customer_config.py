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
import logging
import yaml
from functools import reduce
from pathlib import Path
from typing import Optional
from pydantic import BaseModel, Field, ConfigDict, field_validator
from codemie.configs.config import config
from codemie.configs.component_resolution import (  # re-exported: five modules import these from here
    Component,
    ComponentSetting,
    resolve as _resolve_component,
    resolve_all as _resolve_all_components,
)
from codemie.configs.public_hosts import PublicHostGroup, PublicHostGroupsReader, parse_public_host_groups

CONFIG_IDS = {
    "enterpriseEdition": "features:enterpriseEdition",
    "userManagement": "features:userManagement",
    "idpProvider": "idpProvider",
    "mcpAuthOrigin": "mcpAuthOrigin",
    "passwordMinLength": "passwordMinLength",
    "chatContextualNaming": "features:chatContextualNaming",
    "budgetSoftLimitNotification": "features:budgetSoftLimitNotification",
    "budgetSoftLimitEmail": "features:budgetSoftLimitEmail",
    "gitlabOauth": "features:gitlabOauth",
    "jiraOauth": "features:jiraOauth",
    "confluenceOauth": "features:confluenceOauth",
    "knowledgeBases": "features:knowledgeBases",
    "datasources": "features:datasources",
    "codeIndexing": "features:codeIndexing",
    "conversationAnalytics": "features:conversationAnalytics",
    "smartToolSelection": "features:smartToolSelection",
    "metricsAnalytics": "features:metricsAnalytics",
    "marketplaceManagement": "features:marketplaceManagement",
    "marketplaceApprovalGate": "features:marketplaceApprovalGate",
    "mermaid": "features:mermaid",
    "dynamicCodeInterpreter": "features:dynamicCodeInterpreter",
    "workspaceScriptRunner": "features:workspaceScriptRunner",
    "googleOauth": "features:googleOauth",
    "sharepointPkce": "features:sharepointPkce",
    "core": "features:core",
    "costCenters": "features:costCenters",
    "budgetManagement": "features:budgetManagement",
    "projectChargeback": "features:projectChargeback",
    "analyticsInsights": "features:analyticsInsights",
    "analyticsCLIInsights": "features:analyticsCLIInsights",
    "usageAttribution": "features:usageAttribution",
    "workflowContracts": "features:workflowContracts",
    "workflowContractRuntimeChecks": "features:workflowContractRuntimeChecks",
}


class AssistantSetting(BaseModel):
    enabled: bool = Field()
    index_name: Optional[str] = Field(default=None)
    llm_model_type: Optional[str] = Field(default=None, description="Model override applied on every deployment")

    model_config = ConfigDict(extra="allow")


class PreconfiguredAssistant(BaseModel):
    id: str = Field()
    settings: AssistantSetting
    project: Optional[str] = Field(default=None)

    @field_validator('id')
    def validate_id(cls, v: str) -> str:
        if not v or not isinstance(v, str):
            raise ValueError("Assistant ID must be a non-empty string")
        return v


class CustomerConfig(BaseModel):
    components: list[Component] = Field(default_factory=list)
    preconfigured_assistants: list[PreconfiguredAssistant] = Field(default_factory=list)
    tool_defaults: dict[str, dict[str, str | bool]] = Field(default_factory=dict)
    # Admin-defined public host groups a CodeMinion may pick per phase; none by default. As loaded at start: read the
    # current ones through `public_host_groups_reader`, which re-reads the file (a removed group closes within 30 s;
    # a value set in the admin form reaches pods within the 60 s snapshot TTL).
    public_host_groups: list[PublicHostGroup] = Field(default_factory=list)
    config_path: Path = Field(default=Path(f'{config.CUSTOMER_CONFIG_DIR}/customer-config.yaml'))

    @staticmethod
    @field_validator("components")
    def _validate_components(cls, v: list[Component]) -> list[Component]:
        if not v:
            raise FileNotFoundError(f"Customer config file not found at: {v}")
        return v

    def model_post_init(self, _) -> None:
        self._load_config()

    def _read_config_file(self) -> str:
        return self.config_path.read_text()

    def _load_config(self) -> None:
        try:
            config_data = yaml.safe_load(self._read_config_file())
            if not isinstance(config_data, dict):
                raise ValueError("Invalid YAML structure: root must be a dictionary")

            components_data = config_data.get('components', [])
            if not isinstance(components_data, list) or not components_data:
                raise ValueError("Invalid YAML structure: 'components' must be a non-empty list")

            self.components = [
                self._apply_feature_env_override(
                    Component(id=comp_data['id'], settings=ComponentSetting(**comp_data['settings']))
                )
                for comp_data in components_data
            ]

            # Load preconfigured assistants configuration
            preconfigured_assistants_data = config_data.get('preconfigured_assistants', [])
            if isinstance(preconfigured_assistants_data, list):
                self.preconfigured_assistants = [
                    PreconfiguredAssistant(
                        id=assistant_data['id'], settings=AssistantSetting(**assistant_data['settings'])
                    )
                    for assistant_data in preconfigured_assistants_data
                ]
            else:
                self.preconfigured_assistants = []

            self.tool_defaults = config_data.get("tool_defaults", {})
            self.public_host_groups = parse_public_host_groups(config_data.get("public_host_groups"))

            logging.debug(f"Successfully loaded {len(self.components)} components")
        except yaml.YAMLError as exc:
            raise ValueError(f"Error parsing YAML configuration: {exc}")
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid component configuration: {exc}")
        except Exception as exc:
            raise ValueError(f"Error processing configuration: {exc}")

    @staticmethod
    def _apply_feature_env_override(component: Component) -> Component:
        """Apply FEATURE_* env override to YAML-backed feature components at load time."""
        if not component.id.startswith("features:"):
            return component

        underscore_component_id = reduce(
            lambda acc, char: acc + ('_' + char if char.isupper() else char.upper()),
            component.id.replace('features:', ''),
            '',
        )
        feature_env_variable_name = f'FEATURE_{underscore_component_id}'
        if feature_env_variable_name not in os.environ:
            return component

        settings = component.settings.model_dump(exclude_none=True)
        settings["enabled"] = os.getenv(feature_env_variable_name) == 'true'
        return Component(id=component.id, settings=ComponentSetting(**settings))

    def _yaml_declared_enabled(self, component_id: str) -> bool:
        """YAML-plus-override value for one component, never touching runtime computation.

        Safe to call from inside `_get_runtime_config()` itself: unlike `is_feature_enabled`/
        `is_component_enabled`/`resolve_component`, this always passes an empty `runtime_ids`
        set, so it takes the YAML-plus-override branch only and cannot recurse into the
        method currently building the runtime list. An absent component resolves to `False`,
        the same default `is_component_enabled()` already applies elsewhere.
        """
        component = _resolve_component(component_id, self.components, [], set())
        return component is not None and component.settings.enabled

    def _get_runtime_config(self) -> list[Component]:  # noqa: PLR0915  # one flat append per runtime feature flag
        """Generate runtime-computed configuration components.

        These components are determined by actual system state rather than YAML configuration.
        Includes both boolean feature flags and string config values.
        """
        runtime_config = []

        # Enterprise Edition - automatic detection via package presence
        from codemie.enterprise import has_enterprise  # noqa: PLC0415

        from codemie.clients.elasticsearch import ElasticSearchClient  # noqa: PLC0415

        is_enterprise = has_enterprise()

        runtime_config.append(
            Component(
                id=CONFIG_IDS["enterpriseEdition"],
                settings=ComponentSetting(enabled=is_enterprise),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["userManagement"],
                settings=ComponentSetting(enabled=True),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["idpProvider"],
                settings=ComponentSetting(enabled=True, value=config.IDP_PROVIDER),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["mcpAuthOrigin"],
                settings=ComponentSetting(enabled=True, value=config.CALLBACK_API_BASE_URL),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["passwordMinLength"],
                settings=ComponentSetting(enabled=True, value=config.PASSWORD_MIN_LENGTH),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["chatContextualNaming"],
                settings=ComponentSetting(enabled=config.CHAT_CONTEXTUAL_NAMING_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["budgetSoftLimitNotification"],
                settings=ComponentSetting(enabled=config.BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["budgetSoftLimitEmail"],
                settings=ComponentSetting(enabled=config.BUDGET_SOFT_LIMIT_EMAIL_ENABLED),
            )
        )

        # OAuth provider availability. Each flag is env-driven and, like the other runtime features,
        # never overridable from YAML or the database; the UI hides the OAuth sign-in toggle for a
        # provider whose flag is off (the OAuth routers already 503 on the same flags).
        runtime_config.append(
            Component(
                id=CONFIG_IDS["gitlabOauth"],
                settings=ComponentSetting(enabled=config.GITLAB_OAUTH_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["jiraOauth"],
                settings=ComponentSetting(enabled=config.JIRA_OAUTH_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["confluenceOauth"],
                settings=ComponentSetting(enabled=config.CONFLUENCE_OAUTH_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["knowledgeBases"],
                settings=ComponentSetting(enabled=ElasticSearchClient.is_configured()),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["datasources"],
                settings=ComponentSetting(enabled=ElasticSearchClient.is_configured()),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["codeIndexing"],
                settings=ComponentSetting(enabled=ElasticSearchClient.is_configured()),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["conversationAnalytics"],
                settings=ComponentSetting(enabled=config.CONVERSATION_ANALYSIS_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["smartToolSelection"],
                settings=ComponentSetting(enabled=config.TOOL_SELECTION_ENABLED),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["metricsAnalytics"],
                settings=ComponentSetting(enabled=is_enterprise),
            )
        )

        from codemie.enterprise.litellm import is_litellm_enabled  # noqa: PLC0415

        runtime_config.append(
            Component(
                id=CONFIG_IDS["analyticsInsights"],
                settings=ComponentSetting(enabled=is_litellm_enabled()),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["analyticsCLIInsights"],
                settings=ComponentSetting(enabled=is_litellm_enabled()),
            )
        )

        # Usage Attribution: the YAML flag AND LiteLLM. Keeps the YAML-declared analysis settings
        # (weights, tuning, ...) because a runtime component replaces the YAML one outright.
        usage_attribution = _resolve_component("features:usageAttribution", self.components, [], set())
        usage_attribution_settings = (
            usage_attribution.settings.model_dump(exclude_none=True) if usage_attribution else {}
        )
        usage_attribution_settings["enabled"] = bool(usage_attribution_settings.get("enabled")) and is_litellm_enabled()
        runtime_config.append(
            Component(
                id=CONFIG_IDS["usageAttribution"],
                settings=ComponentSetting(**usage_attribution_settings),
            )
        )

        # Marketplace management (moderation) console. Runtime-computed, like the
        # OAuth flags above, so the UI and the backend read the same source of
        # truth (`is_marketplace_management_enabled()`) instead of the UI tracking
        # its own YAML-only flag that could drift from the backend's env-driven
        # kill switch — see MR !4070 review comment #22.
        from codemie.configs.marketplace_management import is_approval_gate_armed, is_marketplace_management_enabled

        runtime_config.append(
            Component(
                id=CONFIG_IDS["marketplaceManagement"],
                settings=ComponentSetting(enabled=is_marketplace_management_enabled()),
            )
        )

        # Approval gate (queue-on-publish, re-review-on-edit). Reports the gate the
        # backend actually enforces (`is_approval_gate_armed()`: the gate flag AND
        # marketplace management), so the UI's edit warnings follow the same switch.
        runtime_config.append(
            Component(
                id=CONFIG_IDS["marketplaceApprovalGate"],
                settings=ComponentSetting(enabled=is_approval_gate_armed()),
            )
        )

        # Mermaid rendering. Always available outside standalone; in standalone it needs
        # both the MERMAID_ENABLED flag and a configured renderer.
        from codemie.service.file_service.mermaid_service import MermaidService  # noqa: PLC0415

        mermaid_available = (
            True if not config.STANDALONE else bool(config.MERMAID_ENABLED and MermaidService.is_configured())
        )
        runtime_config.append(
            Component(
                id=CONFIG_IDS["mermaid"],
                settings=ComponentSetting(enabled=mermaid_available),
            )
        )

        # Code Executor. The configured (YAML/DB) flag is the starting point; standalone adds the
        # operator and cluster prerequisites. The script runner follows availability, never settable.
        from codemie.configs.code_executor_availability import code_executor_available  # noqa: PLC0415

        available = code_executor_available(config)
        runtime_config.append(
            Component(
                id=CONFIG_IDS["dynamicCodeInterpreter"],
                settings=ComponentSetting(enabled=available),
            )
        )
        runtime_config.append(
            Component(
                id=CONFIG_IDS["workspaceScriptRunner"],
                settings=ComponentSetting(enabled=available if config.STANDALONE else True),
            )
        )

        # Core (LLM-backed features). Provider settings are only consulted in standalone mode.
        core_enabled = True
        if config.STANDALONE:
            from codemie.configs.llm_provider_availability import core_availability  # noqa: PLC0415

            core_enabled = core_availability(config)[0]
        runtime_config.append(Component(id=CONFIG_IDS["core"], settings=ComponentSetting(enabled=core_enabled)))

        # Google OAuth. Shares the router's enable-gate, so the UI and the router agree.
        from codemie.clients.redis import google_oauth_available  # noqa: PLC0415

        runtime_config.append(
            Component(
                id=CONFIG_IDS["googleOauth"],
                settings=ComponentSetting(enabled=google_oauth_available()),
            )
        )

        # SharePoint PKCE. Flat — always equal to SHAREPOINT_PKCE_ENABLED, never Redis-gated —
        # matching the GitLab/Jira/Confluence OAuth shape above. No new disable logic: the flag
        # alone governs this, same as today.
        runtime_config.append(
            Component(
                id=CONFIG_IDS["sharepointPkce"],
                settings=ComponentSetting(enabled=config.SHAREPOINT_PKCE_ENABLED),
            )
        )

        # Cost Centers / Budget Management / Chargeback: the YAML flag alone raises nothing;
        # `is_enterprise` (computed above) is the hard ceiling, mirroring enterpriseEdition's
        # shape. A future cross-flag AND (e.g. projectChargeback AND costCenters) must read the
        # costCenters Component already appended below off this in-progress `runtime_config`
        # list, not re-derive it independently.
        runtime_config.append(
            Component(
                id=CONFIG_IDS["costCenters"],
                settings=ComponentSetting(
                    enabled=self._yaml_declared_enabled("features:costCenters") and is_enterprise
                ),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["budgetManagement"],
                settings=ComponentSetting(
                    enabled=self._yaml_declared_enabled("features:budgetManagement") and is_enterprise
                ),
            )
        )

        runtime_config.append(
            Component(
                id=CONFIG_IDS["projectChargeback"],
                settings=ComponentSetting(
                    enabled=self._yaml_declared_enabled("features:projectChargeback") and is_enterprise
                ),
            )
        )

        # Save-time contract linking is env-only (WORKFLOW_CONTRACT_LINKING_ENABLED, restart to flip); the UI
        # hides contract editing and Check while it is off, since nothing would analyse the contracts.
        runtime_config.append(
            Component(
                id=CONFIG_IDS["workflowContracts"],
                settings=ComponentSetting(enabled=config.WORKFLOW_CONTRACT_LINKING_ENABLED),
            )
        )

        # Runtime contract checks are env-only too (WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED); the UI hides the
        # runtime validation setting while they are off, since no run would read it.
        runtime_config.append(
            Component(
                id=CONFIG_IDS["workflowContractRuntimeChecks"],
                settings=ComponentSetting(enabled=config.WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED),
            )
        )

        return runtime_config

    def configured_feature_enabled(self, feature_key: str) -> bool:
        """A feature's YAML/database value, ignoring runtime computation."""
        component = _resolve_component(f"features:{feature_key}", self.components, [], set())
        return component is not None and component.settings.enabled

    def get_runtime_components(self) -> list[Component]:
        """Runtime-computed components, which are never overridable from YAML or the database."""
        return self._get_runtime_config()

    def get_enabled_components(self) -> list[Component]:
        """Get enabled components including runtime-computed config"""
        runtime_config_ids = set(CONFIG_IDS.values())

        # Get YAML-based components
        yaml_components = [
            component
            for component in self.components
            if component.settings.enabled and component.id not in runtime_config_ids
        ]

        # Add runtime config
        runtime_config = [c for c in self._get_runtime_config() if c.settings.enabled]

        return yaml_components + runtime_config

    def is_assistant_enabled(self, assistant_slug: str) -> bool:
        """
        Check if a preconfigured assistant is enabled.
        If the assistant is not in the configuration, it defaults to True (enabled).
        """
        return next(
            (
                assistant.settings.enabled
                for assistant in self.preconfigured_assistants
                if assistant.id == assistant_slug
            ),
            True,
        )

    def get_all_configured_assistant_slugs(self) -> list[str]:
        """
        Get all assistant slugs that are configured (both enabled and disabled).
        """
        return [assistant.id for assistant in self.preconfigured_assistants]

    def has_assistant_config(self, assistant_slug: str) -> bool:
        return any(assistant.id == assistant_slug for assistant in self.preconfigured_assistants)

    def get_assistant_config(self, assistant_slug: str) -> Optional[dict]:
        return next(
            (
                assistant.settings.model_dump()
                for assistant in self.preconfigured_assistants
                if assistant.id == assistant_slug
            ),
            None,
        )

    def get_assistant_target_project(self, assistant_slug: str) -> Optional[str]:
        return next(
            (assistant.project for assistant in self.preconfigured_assistants if assistant.id == assistant_slug),
            None,
        )

    def get_assistant_model_override(self, assistant_slug: str) -> Optional[str]:
        return next(
            (
                assistant.settings.llm_model_type
                for assistant in self.preconfigured_assistants
                if assistant.id == assistant_slug
            ),
            None,
        )

    def resolve_component(self, component_id: str) -> Component | None:
        """One component, resolved through the shared rule.

        The runtime list is built only for a runtime-computed id: assembling it scans
        distribution metadata and validates six models, which is far too much for the
        flag reads that sit on request paths.
        """
        runtime_ids = set(CONFIG_IDS.values())
        runtime = self._get_runtime_config() if component_id in runtime_ids else []
        return _resolve_component(component_id, self.components, runtime, runtime_ids)

    def resolve_all(self) -> list[Component]:
        """Every known component, resolved through the shared rule."""
        return _resolve_all_components(
            self.components,
            self._get_runtime_config(),
            set(CONFIG_IDS.values()),
        )

    def is_component_enabled(self, component_id: str) -> bool:
        """
        Check if a component is enabled (includes runtime-computed config and dynamic overrides).
        If the component is not in the configuration, it defaults to False (disabled).
        """
        component = self.resolve_component(component_id)
        return component is not None and component.settings.enabled

    def is_feature_enabled(self, feature_key: str) -> bool:
        """
        Check if a feature is enabled.
        If the feature is not in the configuration, it defaults to False (disabled).

        Args:
            feature_key: The feature key (e.g., 'webSearch', 'dynamicCodeInterpreter')

        Returns:
            True if feature is enabled, False otherwise
        """
        component_id = f"features:{feature_key}"
        return self.is_component_enabled(component_id)

    def get_tool_default(self, tool: str, field: str) -> str | bool | None:
        return (self.tool_defaults.get(tool) or {}).get(field)

    def get_feature_setting(self, feature_key: str, setting_name: str, default=None):
        """Read an extra setting from a ``features:<feature_key>`` component's settings.

        ``ComponentSetting`` allows extra fields, so features can carry structured config
        (e.g. an interactive-elements ``catalog``). Returns ``default`` when absent.
        """
        component = self.resolve_component(f"features:{feature_key}")
        if component is None:
            return default
        return getattr(component.settings, setting_name, default)


customer_config = CustomerConfig()
# The public host groups, re-read from the file without a restart (see `codemie.configs.public_hosts`).
public_host_groups_reader = PublicHostGroupsReader(customer_config.config_path, customer_config.public_host_groups)
