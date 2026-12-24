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

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import MCPServerDetails, ToolDetails, ToolKitDetails
from codemie.rest_api.models.skill import (
    SkillCompanionFileMetadata,
    SkillDetailResponse,
    SkillVisibility,
)
from codemie.service.iac_export.document import ExportError, to_canonical_bytes
from codemie.rest_api.security.user import User
from codemie.service.iac_export.exporters.skill import SkillExporter
from codemie.service.iac_export.references import ExportScope, NameEntry, NameResolver
from tests.codemie.service.iac_export.envelope.conformance import assert_conforms

GOLDEN = Path(__file__).parent / "skill_golden.json"
SERVICE = "codemie.service.iac_export.exporters.skill.SkillService.get_skill_by_id"
MODULE = "codemie.service.iac_export.exporters.skill"


def _resolver() -> NameResolver:
    names = [NameEntry("cat-id-1", "Support"), NameEntry("cat-id-2", "Code Review")]
    return NameResolver(lookup=lambda kind, scope: names)


def _export(detail=None, resolver=None):
    with patch(SERVICE, return_value=detail or _detail()):
        return SkillExporter(resolver=resolver or _resolver()).export("skill-uuid-1", user=object())


def _detail() -> SkillDetailResponse:
    return SkillDetailResponse(
        id="skill-uuid-1",
        name="code-reviewer",
        description="Reviews code for correctness",
        content="# Review\n" + "Check the diff carefully, line by line, and report every problem you find. " * 2,
        project="demo",
        visibility=SkillVisibility.PROJECT,
        categories=["cat-id-1", "cat-id-2"],
        created_date=datetime(2026, 1, 1),
        updated_date=datetime(2026, 2, 2),
        assistants_count=3,
        user_abilities=["read", "write"],
        toolkits=[ToolKitDetails(toolkit="git", tools=[ToolDetails(name="diff")])],
        mcp_servers=[MCPServerDetails(name="docs", description="Docs server", mcp_config_id="cfg-id-1")],
        companion_files=[SkillCompanionFileMetadata(path="a/b.md", size_bytes=3, mime_type="text/markdown")],
    )


def test_export_matches_golden_content_only():
    doc = _export()
    body = to_canonical_bytes(doc)
    assert json.loads(body) == json.loads(GOLDEN.read_text())
    assert_conforms(json.loads(body))
    assert body == to_canonical_bytes(doc)
    for forbidden in (
        b"skill-uuid-1",
        b"cfg-id-1",
        b"cat-id-1",
        b"a/b.md",
        b"date",
        b"assistants_count",
        b"user_abilities",
    ):
        assert forbidden not in body


def test_categories_are_the_sorted_names_resolved_through_the_resolver_in_the_skills_project():
    resolver = MagicMock()
    resolver.resolve_many.return_value = {"cat-id-1": "Support", "cat-id-2": "Code Review"}

    spec = json.loads(to_canonical_bytes(_export(resolver=resolver)))["spec"]

    resolver.resolve_many.assert_called_once_with("category", ["cat-id-1", "cat-id-2"], ExportScope(project="demo"))
    assert spec["categories"] == ["Code Review", "Support"]


def test_a_skill_without_categories_exports_an_empty_list():
    detail = _detail()
    detail.categories = []

    assert json.loads(to_canonical_bytes(_export(detail)))["spec"]["categories"] == []


def test_a_category_that_no_longer_exists_is_an_export_error():
    detail = _detail()
    detail.categories = ["cat-id-1", "deleted-id"]

    with pytest.raises(ExportError, match="deleted-id"):
        _export(detail)


def test_default_resolver_is_built_for_the_requesting_user():
    built = {}

    def resolver_for(access=None, user_id=None):
        built.update(access=access, user_id=user_id)
        return _resolver()

    with patch(SERVICE, return_value=_detail()), patch(f"{MODULE}.NameResolver", side_effect=resolver_for):
        SkillExporter().export("skill-uuid-1", user=User(id="u-1", username="u"))

    assert callable(built["access"])
    assert built["user_id"] == "u-1"


def test_toolkits_mcp_servers_and_companion_files_are_not_in_the_document():
    # The envelope's skill spec has no slot for them (it forbids unknown fields); applying leaves them untouched.
    spec = json.loads(to_canonical_bytes(_export()))["spec"]
    assert not {"toolkits", "mcp_servers", "companion_files"} & set(spec)


def test_forbidden_user_gets_403():
    err = ExtendedHTTPException(code=403, message="denied")
    with patch(SERVICE, side_effect=err):
        with pytest.raises(ExtendedHTTPException) as exc:
            SkillExporter().export("skill-uuid-1", user=object())
    assert exc.value.code == 403


def test_missing_skill_gets_404():
    with patch(SERVICE, side_effect=ExtendedHTTPException(code=404, message="nf")):
        with pytest.raises(ExtendedHTTPException) as exc:
            SkillExporter().export("x", user=object())
    assert exc.value.code == 404
