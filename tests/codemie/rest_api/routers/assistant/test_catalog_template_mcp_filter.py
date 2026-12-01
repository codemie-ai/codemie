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

from types import SimpleNamespace

from codemie.rest_api.routers.assistant.catalog import _apply_template_filters


def _tpl(name, *servers):
    return SimpleNamespace(name=name, categories=[], created_by=None, mcp_servers=list(servers))


def _srv(cid, enabled=True, custom=False):
    return SimpleNamespace(mcp_config_id=cid, enabled=enabled, use_custom_config=custom)


def test_templates_filtered_by_mcp_config_ids():
    a = _tpl("a", _srv("c1"))
    b = _tpl("b", _srv("c2"))
    c = _tpl("c", _srv("c1", custom=True))
    d = _tpl("d")
    e = _tpl("e", _srv("c1", enabled=False, custom=True))
    assert _apply_template_filters([a, b, c, d, e], {"mcp_config_ids": ["c1"]}) == [a, c]


def test_templates_empty_mcp_config_ids_is_no_filter():
    templates = [_tpl("a", _srv("c1")), _tpl("b")]
    assert _apply_template_filters(templates, {"mcp_config_ids": []}) == templates


def test_templates_none_mcp_config_ids_is_no_filter():
    a = _tpl("a")
    assert _apply_template_filters([a], {"mcp_config_ids": None, "search": "a"}) == [a]
