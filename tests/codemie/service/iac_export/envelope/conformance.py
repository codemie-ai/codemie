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

"""Offline check that an export document parses in the IaC document envelope (EPMCDME-15309).

Shape conformance is validated against this repo's own export spec models (the same ones the exporters build),
each hardened to forbid an unknown field (EPMCDME-16402) — no vendored JSON Schema and no import of the other
repo. What a pydantic model cannot express is added here: ``CredentialRef`` values must match the envelope's
reference format.
"""

import re
from typing import Any

import pydantic
from pydantic import BaseModel

from codemie.rest_api.models.category import CategoryCreateRequest
from codemie.service.iac_export.document import ExportMeta
from codemie.service.iac_export.exporters.assistant import AssistantSpec
from codemie.service.iac_export.exporters.datasource.azure_devops_wiki import AzureDevOpsWikiSpec
from codemie.service.iac_export.exporters.datasource.azure_devops_work_item import AzureDevOpsWorkItemSpec
from codemie.service.iac_export.exporters.datasource.code import CodeSpec, SvnSpec
from codemie.service.iac_export.exporters.datasource.confluence import ConfluenceSpec
from codemie.service.iac_export.exporters.datasource.git_faq import GitFaqSpec
from codemie.service.iac_export.exporters.datasource.google import GoogleSpec
from codemie.service.iac_export.exporters.datasource.jira import JiraSpec
from codemie.service.iac_export.exporters.datasource.provider import ProviderSpec
from codemie.service.iac_export.exporters.datasource.sharepoint import SharePointSpec
from codemie.service.iac_export.exporters.datasource.xray import XraySpec
from codemie.service.iac_export.exporters.datasource.xwiki import XWikiSpec
from codemie.service.iac_export.exporters.integration import IntegrationSpec
from codemie.service.iac_export.exporters.skill import SkillSpec
from codemie.service.iac_export.exporters.workflow import WorkflowSpec

# codemie_iac.credentials: <known source>:<identifier>; "env" is the only source today.
CREDENTIAL_REF = re.compile(r"^env:[A-Za-z0-9_]+$")

# meta.kind -> the in-repo model its spec must satisfy.
_SPEC_BY_KIND: dict[str, type[BaseModel]] = {
    "assistant": AssistantSpec,
    "category": CategoryCreateRequest,
    "integration": IntegrationSpec,
    "skill": SkillSpec,
    "workflow": WorkflowSpec,
}

# A datasource's own `type` discriminator -> its `DatasourceSpec` subclass.
_DATASOURCE_SPEC_BY_TYPE: dict[str, type[BaseModel]] = {
    "knowledge_base_jira": JiraSpec,
    "knowledge_base_xray": XraySpec,
    "knowledge_base_confluence": ConfluenceSpec,
    "code": CodeSpec,
    "summary": CodeSpec,
    "chunk-summary": CodeSpec,
    "svn": SvnSpec,
    "llm_routing_google": GoogleSpec,
    "knowledge_base_sharepoint": SharePointSpec,
    "knowledge_base_azure_devops_wiki": AzureDevOpsWikiSpec,
    "knowledge_base_azure_devops_work_item": AzureDevOpsWorkItemSpec,
    "knowledge_base_git_faq": GitFaqSpec,
    "knowledge_base_xwiki": XWikiSpec,
    "provider": ProviderSpec,
}


def _is_dict(value: Any) -> bool:
    return isinstance(value, dict)


def _loc_suffix(loc: tuple) -> str:
    return "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in loc)


def _model_errors(model: type[BaseModel], value: Any, prefix: str) -> list[str]:
    try:
        model.model_validate(value)
    except pydantic.ValidationError as exc:
        return [f"{prefix}{_loc_suffix(e['loc'])}: {e['msg']}" for e in exc.errors()]
    return []


def _spec_model(kind: str | None, spec: Any) -> type[BaseModel] | str:
    """The model the spec must satisfy, or an error message naming why none applies."""
    if kind == "datasource":
        type_ = spec.get("type") if _is_dict(spec) else None
        model = _DATASOURCE_SPEC_BY_TYPE.get(type_)
        return model if model is not None else "spec.type: missing or unknown discriminator"
    model = _SPEC_BY_KIND.get(kind)
    return model if model is not None else f"meta.kind: unknown kind {kind!r}"


def schema_errors(document: dict[str, Any]) -> list[str]:
    """Violations as ``<json path>: <message>``; values are never echoed beyond pydantic's own message."""
    errors = _document_errors(document)
    meta = document.get("meta")
    errors += _model_errors(ExportMeta, meta, "meta")
    kind = meta.get("kind") if _is_dict(meta) else None
    spec = document.get("spec")
    model = _spec_model(kind, spec)
    if isinstance(model, str):
        return [*errors, model]
    errors += _model_errors(model, spec, "spec")
    errors += _credential_ref_errors(kind, spec if _is_dict(spec) else {})
    return errors


def _document_errors(document: dict[str, Any]) -> list[str]:
    """`Document` is `extra="forbid"` with required `version`, `meta` and `spec`."""
    keys = set(document)
    errors = [f"{key}: missing" for key in ("version", "meta", "spec") if key not in keys]
    errors += [f"{key}: extra fields not permitted" for key in sorted(keys - {"version", "meta", "spec"})]
    if "version" in keys and not isinstance(document["version"], str):
        errors.append("version: not a string")
    return errors


def _credential_ref_errors(kind: str | None, spec: dict[str, Any]) -> list[str]:
    refs: list[tuple[str, Any]] = [
        (f"spec.credential_values[{i}].ref", e.get("ref"))
        for i, e in enumerate(spec.get("credential_values") or [])
        if _is_dict(e)
    ]
    for i, server in enumerate(_mcp_servers(kind, spec)):
        config = server.get("config")
        if _is_dict(config) and config.get("auth_token") is not None:
            refs.append((f"mcp_servers[{i}].config.auth_token", config["auth_token"]))
    return [
        f"{path}: not a credential reference"
        for path, ref in refs
        if not (isinstance(ref, str) and CREDENTIAL_REF.fullmatch(ref))
    ]


def _mcp_servers(kind: str | None, spec: dict[str, Any]) -> list[dict[str, Any]]:
    if kind == "assistant":
        return [s for s in spec.get("mcp_servers") or [] if _is_dict(s)]
    if kind == "workflow":
        assistants = (spec.get("workflow") or {}).get("assistants") or {}
        return [s for a in assistants.values() if _is_dict(a) for s in a.get("mcp_servers") or [] if _is_dict(s)]
    return []


def assert_conforms(document: dict[str, Any]) -> None:
    errors = schema_errors(document)
    assert not errors, "document does not parse in the IaC envelope:\n" + "\n".join(errors)
