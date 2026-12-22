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

from __future__ import annotations

import dataclasses

import pytest

from codemie.configs import config
from codemie_acs.service.registry.operations import operation_key
from codemie_acs.service.registry.proxy_routes import lite_llm_proxy_routes, proxy_route_links
from codemie_acs.service.registry.route_links import ROUTE_LINKS
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType

LINKS = {(link.method, link.path): set(link.operations) for link in SHIPPED_REGISTRY.route_links}
A, DS, W = ObjectType.ASSISTANT, ObjectType.DATA_SOURCE, ObjectType.WORKFLOW
H = ObjectType.HOSTED_APPLICATION
HA = "/v1/hosted-applications"
APP = f"{HA}/{{app_id}}"
VER = f"{APP}/versions/{{version_id}}"
HOSTED_READ = {("hosted-application.read", H)}
HOSTED_UPDATE = {("hosted-application.update", H)}
HOSTED_SHARE = {("hosted-application.share", H)}
HOSTED_DELETE = {("hosted-application.delete", H)}
HOSTED_LINKS = {
    ("GET", f"{HA}/capabilities"): {("hosted-application.read-capabilities", None)},
    ("GET", f"{HA}/usage"): {("hosted-application.self-service", None)},
    ("POST", f"{HA}/sessions/revoke"): {("hosted-application.self-service", None)},
    ("GET", HA): {("hosted-application.list", H)},
    ("GET", f"{HA}/users"): {("hosted-application.list", H)},
    ("POST", f"{HA}/share-links/open"): {("hosted-application.open-invite-link", None)},
    ("POST", HA): {("hosted-application.create", None)},
    ("GET", APP): HOSTED_READ,
    ("GET", f"{APP}/thumbnail"): HOSTED_READ,
    ("GET", f"{APP}/shared-with"): HOSTED_READ,
    ("POST", f"{APP}/launch"): {("hosted-application.use", H), ("hosted-application.update", H)},
    ("PATCH", APP): HOSTED_UPDATE,
    ("PUT", f"{APP}/cover"): HOSTED_UPDATE,
    ("DELETE", f"{APP}/cover"): HOSTED_UPDATE,
    ("GET", f"{APP}/original"): HOSTED_UPDATE,
    ("POST", f"{APP}/select-version"): HOSTED_UPDATE,
    ("POST", f"{APP}/activate"): HOSTED_UPDATE,
    ("GET", f"{APP}/versions"): HOSTED_UPDATE,
    ("POST", f"{APP}/versions"): HOSTED_UPDATE,
    ("GET", VER): HOSTED_UPDATE,
    ("PUT", f"{VER}/artifact"): HOSTED_UPDATE,
    ("POST", f"{VER}/reset-upload"): HOSTED_UPDATE,
    ("POST", f"{VER}/complete"): HOSTED_UPDATE,
    ("GET", f"{VER}/original"): HOSTED_UPDATE,
    ("GET", f"{VER}/validation"): HOSTED_UPDATE,
    ("PUT", f"{VER}/configuration"): HOSTED_UPDATE,
    ("POST", f"{VER}/cancel"): HOSTED_UPDATE,
    ("POST", f"{VER}/retry"): HOSTED_UPDATE,
    ("GET", f"{APP}/sharable-users"): HOSTED_SHARE,
    ("POST", f"{APP}/share"): HOSTED_SHARE,
    ("DELETE", f"{APP}/share"): HOSTED_SHARE,
    ("GET", f"{APP}/share-link"): HOSTED_SHARE,
    ("POST", f"{APP}/share-link"): HOSTED_SHARE,
    ("DELETE", f"{APP}/share-link"): HOSTED_SHARE,
    ("POST", f"{APP}/marketplace/unpublish"): HOSTED_SHARE,
    ("POST", f"{APP}/marketplace/publish"): {("marketplace.publish", H)},
    ("DELETE", APP): HOSTED_DELETE,
    ("GET", f"{APP}/deletion-status"): HOSTED_DELETE,
    ("POST", "/v1/admin/hosted-applications/{app_id}/security/{action}"): {("hosted-application.suspend", None)},
    ("GET", "/v1/analytics/hosted-applications/usage"): {
        ("analytics.read-all", None),
        ("analytics.read-project", None),
        ("analytics.read", None),
    },
    ("GET", "/v1/analytics/hosted-applications/{app_id}/usage"): {
        ("hosted-application.update", H),
        ("analytics.read-all", None),
    },
}
SCHEDULER_RUN_ROUTES = (
    ("GET", "/v1/scheduler-runs"),
    ("GET", "/v1/scheduler-runs/stats"),
    ("GET", "/v1/scheduler-runs/{run_id}"),
    ("GET", "/v1/scheduler-runs/{run_id}/logs"),
    ("DELETE", "/v1/scheduler-runs/{run_id}"),
)
GUARDRAIL_TARGET_ROUTES = (
    ("DELETE", "/v1/guardrails/{guardrail_id}"),
    ("PUT", "/v1/guardrails/{guardrail_id}/assignments"),
)
SCHEDULER_LIST_ROUTES = (("GET", "/v1/schedulers"), ("GET", "/v1/schedulers/filter-options"))
PROXY_INVOKE = (("llm-proxy.invoke", None),)
PROXY_ENDPOINTS_THE_ROUTER_TOLERATES = [
    "not an endpoint",
    {"methods": ["POST"]},
    {"path": 7},
    {"path": ["/v1/list-path"], "methods": ["POST"]},
    {"path": "/v1/null-methods", "methods": None},
    {"path": "/v1/text-methods", "methods": "POST"},
    {"path": "/v1/number-method", "methods": [1]},
    {"path": "/v1/chat/completions"},
    {"path": "/v1/chat/completions", "methods": ["post"]},
    {"path": "/v1/models", "methods": ["get"]},
    {"path": "/v1/info", "methods": ["GET"]},
    {"path": "v1/no-leading-slash", "methods": ["POST"]},
]
ASSISTANT_FIELDS = {
    "assistant.update.system-prompt",
    "assistant.update.model",
    "assistant.update.tools",
    "assistant.update.skills",
    "assistant.update.data-sources",
    "assistant.update.guardrails",
}
DATA_SOURCE_INTEGRATION = {"data-source.update.integration"}
FIELD_ROWS = {
    ("PUT", "/v1/assistants/{assistant_id}"): ASSISTANT_FIELDS,
    ("POST", "/v1/assistants/{assistant_id}/versions/{version_number}/rollback"): ASSISTANT_FIELDS,
    ("POST", "/v1/assistants/{assistant_id}/skills"): {"assistant.update.skills"},
    ("DELETE", "/v1/assistants/{assistant_id}/skills/{skill_id}"): {"assistant.update.skills"},
    ("POST", "/v1/skills/{skill_id}/assistants/bulk-attach"): {"assistant.update.skills"},
    ("PUT", "/v1/application/{app_name}/index/svn/{repo_name}"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/application/{app_name}/index/{repo_name}"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/confluence"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/jira"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/xray"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/azure_devops_wiki"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/azure_devops_work_item"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/file"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/git_faq"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/google"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/sharepoint"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/knowledge_base/xwiki"): DATA_SOURCE_INTEGRATION,
    ("PUT", "/v1/index/provider/{index_info_id}"): DATA_SOURCE_INTEGRATION,
    ("POST", "/v1/settings/project"): {"workflow.update.triggers"},
    ("PUT", "/v1/settings/project/{setting_id}"): {"integration.update.credentials", "workflow.update.triggers"},
    ("POST", "/v1/settings/user"): {"workflow.update.triggers"},
    ("PUT", "/v1/settings/user/{setting_id}"): {"workflow.update.triggers"},
    ("PUT", "/v1/admin/project-budget-groups/{group_id}"): {"budget-group.update.limits"},
    ("GET", "/v1/projects"): {"project.read.cli-analytics"},
    ("GET", "/v1/projects/{projectName}"): {"project.read.cli-analytics"},
    ("POST", "/v1/projects"): {"project.update.cli-analytics"},
    ("PATCH", "/v1/projects/{projectName}"): {"project.update.allowed-models", "project.update.cli-analytics"},
    ("PATCH", "/v1/projects/{projectName}/allowed-models"): {"project.update.allowed-models"},
    ("DELETE", "/v1/projects/{projectName}/allowed-models"): {"project.update.allowed-models"},
}
FIELD_PERMISSIONS = {entry.code for entry in SHIPPED_REGISTRY.permissions if entry.parent_code}
FIELD_OPERATIONS = {entry.name for entry in SHIPPED_REGISTRY.operations if entry.permission_code in FIELD_PERMISSIONS}


def test_each_hosted_route_links_exactly_its_operations():
    assert len(HOSTED_LINKS) == 41
    assert {key: LINKS.get(key) for key in HOSTED_LINKS} == HOSTED_LINKS


def test_each_field_level_operation_is_named_by_the_routes_that_can_make_its_change():
    named = {key: {name for name, _ in LINKS[key] if name in FIELD_OPERATIONS} for key in LINKS}

    assert len(FIELD_OPERATIONS) == 13
    assert {key: names for key, names in named.items() if names} == FIELD_ROWS
    assert set().union(*FIELD_ROWS.values()) == FIELD_OPERATIONS


def test_the_resolve_route_links_the_anonymous_resolve_operation():
    assert LINKS[("POST", "/v1/internal/integrations/resolve")] == {("public.resolve-integration", None)}


@pytest.mark.parametrize("key", SCHEDULER_RUN_ROUTES, ids=" ".join)
def test_the_scheduler_run_routes_link_use_and_manage_runs_of_each_target(key):
    assert LINKS[key] == {
        ("workflow.use", W),
        ("workflow.manage-runs", W),
        ("assistant.use", A),
        ("assistant.manage-runs", A),
        ("data-source.use", DS),
        ("data-source.manage-runs", DS),
    }


@pytest.mark.parametrize("key", GUARDRAIL_TARGET_ROUTES, ids=" ".join)
def test_the_guardrail_target_routes_link_manage_on_each_target(key):
    assert LINKS[key] == {
        ("guardrail.manage", None),
        ("assistant.delete", A),
        ("workflow.delete", W),
        ("data-source.delete", DS),
        ("project.update", None),
    }


@pytest.mark.parametrize("key", SCHEDULER_LIST_ROUTES, ids=" ".join)
def test_the_scheduler_list_and_options_link_view_on_each_target(key):
    assert LINKS[key] == {("workflow.read", W), ("assistant.read", A), ("data-source.read", DS)}


def test_the_webhook_links_its_anonymous_grant_and_use_on_its_targets():
    assert LINKS[("POST", "/v1/webhooks/{webhook_id}")] == {
        ("public.invoke-webhook", None),
        ("assistant.use", A),
        ("workflow.use", W),
    }


def test_vendor_import_links_create_on_each_target_type():
    assert LINKS[("POST", "/v1/vendors/{origin}/{entity}")] == {
        ("vendor.import", None),
        ("assistant.create", None),
        ("workflow.create", None),
        ("data-source.create", None),
    }


def test_vendor_unimport_links_delete_on_each_target_type_and_the_guardrail():
    assert LINKS[("DELETE", "/v1/vendors/{origin}/{entity}/{entity_id}")] == {
        ("vendor.import", None),
        ("assistant.delete", A),
        ("workflow.delete", W),
        ("data-source.delete", DS),
        ("guardrail.manage", None),
    }


def test_each_configured_proxy_path_links_the_proxy_operation():
    for key in lite_llm_proxy_routes(config):
        assert LINKS[key] == {("llm-proxy.invoke", None)}


def test_a_proxy_config_the_router_tolerates_still_builds_the_registry(monkeypatch):
    monkeypatch.setattr(config, "LITE_LLM_PROXY_ENDPOINTS", PROXY_ENDPOINTS_THE_ROUTER_TOLERATES)

    registry = dataclasses.replace(
        SHIPPED_REGISTRY, route_links=(*ROUTE_LINKS, *proxy_route_links(config, ROUTE_LINKS))
    )

    assert [(link.method, link.path) for link in registry.route_links if link.operations == PROXY_INVOKE] == [
        ("POST", "/v1/chat/completions"),
        ("GET", "/v1/models"),
    ]


def test_a_proxy_path_without_a_leading_slash_is_skipped_with_a_warning(monkeypatch, captured_logs):
    monkeypatch.setattr(config, "LITE_LLM_PROXY_ENDPOINTS", [{"path": "v1/no-leading-slash", "methods": ["POST"]}])

    assert lite_llm_proxy_routes(config) == ()
    assert "acs_proxy_route_skipped: path='v1/no-leading-slash', cause=no leading slash, domain=acs" in [
        record.message for record in captured_logs
    ]


def test_a_bare_name_of_several_types_names_the_types_to_choose_from():
    with pytest.raises(ValueError, match=r"'access-list\.read'.*'assistant'.*'workflow'"):
        operation_key("access-list.read")
