# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

import json

import pytest
from jsonschema import Draft202012Validator, ValidationError

from codemie.service.integration_gateway.contract import loader

FILES = ["e5.schema.json", "e6.schema.json", "e8.schema.json", "vectors.schema.json"]


def test_current_and_window():
    assert loader.current() == 1
    assert loader.window() == [1]


@pytest.mark.parametrize("name", FILES)
def test_schema_files_are_valid(name):
    schema = loader.load_schema(name)
    Draft202012Validator.check_schema(schema)


def test_contract_path_points_inside_package():
    assert loader.contract_path("index.json").is_file()


def test_e6_identity_validates():
    v = loader.validator("e6.schema.json")
    v.validate({"kind": "sandbox", "iss": "i", "sub": "s", "aud": ["a"], "exp": 1, "claims": {}})
    with pytest.raises(ValidationError):
        v.validate({"kind": "sandbox"})


def test_e5_request_validates():
    v = loader.validator("e5.schema.json#/$defs/request")
    v.validate({"header_names": ["host"], "body_prefix": "", "body_complete": True, "caller_token": None})
    with pytest.raises(ValidationError):
        v.validate({"header_names": [], "body_prefix": ""})


def test_e5_answers_validate():
    v = loader.validator("e5.schema.json#/$defs/answer")
    v.validate(
        {"decision": "allow", "kind": "allow", "upstream_host": "h", "upstream_port": 1, "tls": True, "path": "/"}
    )
    v.validate({"decision": "allow", "kind": "allow+credential", "authorization": "Bearer x"})
    v.validate({"decision": "deny", "kind": "approval_required", "reason": "approval_required", "message": "m"})
    v.validate({"decision": "deny", "kind": "deny", "reason": "write_denied", "message": "no"})
    with pytest.raises(ValidationError):
        v.validate({"decision": "deny", "kind": "deny", "reason": "bogus", "message": "no"})
    with pytest.raises(ValidationError):
        v.validate({"decision": "allow", "kind": "allow", "authorization": "Bearer x"})
    with pytest.raises(ValidationError):
        v.validate({"decision": "allow", "kind": "allow+credential"})
    with pytest.raises(ValidationError):
        v.validate({"decision": "allow", "authorization": "Bearer x"})
    loader.validator("e5.schema.json#/$defs/deny_body").validate(
        {
            "decision": "deny",
            "kind": "approval_required",
            "reason": "approval_required",
            "approval_id": "a",
            "message": "m",
        }
    )


def test_e8_catalogue_validates():
    route = {"route_id": "i", "listener": "a-int", "prefix": "/i/", "class": "integration"}
    llm = {
        "route_id": "llm",
        "listener": "a-llm",
        "prefix": "/llm/",
        "upstream_base": "https://h:8443/llm/",
        "class": "llm",
    }
    loader.validator("e8.schema.json").validate({"routes": [route, llm]})
    loader.validator("e8.schema.json#/$defs/route").validate(route)
    with pytest.raises(ValidationError):
        loader.validator("e8.schema.json#/$defs/route").validate({**llm, "upstream_host": "h:8443"})
    with pytest.raises(ValidationError):
        loader.validator("e8.schema.json#/$defs/route").validate({**llm, "class": "mirror"})


def test_e8_rule_kinds():
    """AC11: two rule kinds; no rule names a host (`allow` rows are gone: public hosts are the customer config's), no
    entry names a format."""
    rule = loader.validator("e8.schema.json#/$defs/rule")
    entry = {"glob": "**", "class": "api"}
    base = {"integration_type": "t", "credential_class": "C", "paths": [entry]}
    for kind in ("credential", "approval"):
        rule.validate({**base, "kind": kind})
    refused = [
        base,
        {**base, "kind": "mirror"},
        {**base, "kind": "allow", "upstream": "https://h.example/p"},
        {**base, "kind": "credential", "mirror": "npm"},
        {**base, "kind": "approval", "mirror": "npm"},
        {**base, "kind": "credential", "paths": [{**entry, "format": "bearer"}]},
        {**base, "kind": "credential", "upstream": "https://h.example"},
    ]
    for document in refused:
        with pytest.raises(ValidationError):
            rule.validate(document)


def test_vectors_defs_exist():
    defs = loader.load_schema("vectors.schema.json")["$defs"]
    assert {"c73", "url", "caller_credentials"} <= set(defs)


def test_index_is_read_once_and_cached():
    from codemie.service.integration_gateway.contract import loader

    assert loader._index() is loader._index()


def test_e8_names_method_overrides_once_and_no_caller_credentials_per_rule():
    """AC17 (§5.8): the override names have one owner, the catalogue, and are global; a rule lists no credentials."""
    rule = {
        "integration_type": "gitlab",
        "kind": "credential",
        "credential_class": "Git",
        "paths": [{"glob": "api/**", "class": "api"}],
    }
    route = {"route_id": "i", "listener": "a-int", "prefix": "/i/", "class": "integration"}
    overrides = {"headers": ["x-http-method-override"], "params": ["_method"]}
    e8 = loader.validator("e8.schema.json")
    e8.validate({"routes": [route], "rules": [rule], "method_overrides": overrides})
    with pytest.raises(ValidationError):
        e8.validate({"routes": [route], "rules": [{**rule, "caller_credentials": {"headers": [], "params": []}}]})
    with pytest.raises(ValidationError):
        e8.validate({"routes": [route], "rules": [{**rule, "method_overrides": overrides}]})
    packaged = json.loads(loader.contract_path("catalogue.json").read_text())
    e8.validate(packaged)
    assert packaged["method_overrides"]["params"] == ["_method"]
    assert packaged["rules"] == []
    assert all("caller_credentials" not in r for r in packaged["rules"])
