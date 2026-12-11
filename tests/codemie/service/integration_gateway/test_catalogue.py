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

import dataclasses
import json

import pytest

from codemie.service.integration_gateway import patterns
from codemie.service.integration_gateway.catalogue import (
    Catalogue,
    CatalogueError,
    Override,
    PathEntry,
    Route,
    Rule,
    load_catalogue,
)
from codemie.service.integration_gateway.contract.loader import contract_path, validator


def _route(**changes) -> dict:
    entry = {"route_id": "i", "listener": "a-int", "prefix": "/i/", "class": "integration"}
    entry.update(changes)
    return entry


def _llm_route(**changes) -> dict:
    entry = {
        "route_id": "llm",
        "listener": "a-llm",
        "prefix": "/llm/",
        "upstream_base": "https://backend.example:8443/v1/integration-gateway/llm/",
        "class": "llm",
    }
    entry.update(changes)
    return entry


def _write(tmp_path, routes: list[dict]):
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps({"routes": routes}))
    return path


# --- patterns.match -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "remainder", "expected"),
    [
        ("projects/*", "projects/a", True),
        ("projects/*", "projects/a/b", False),
        ("projects/*", "projects/a%2Fb", True),
        ("projects/*", "projects/", True),
        ("projects/**", "projects/a/b/c", True),
        ("**", "", True),
        ("**", "a/b", True),
        ("**/info/refs", "group/repo.git/info/refs", True),
        ("**/info/refs", "group/repo.git/info/refs2", False),
        ("info/refs", "x/info/refs", False),
        ("*.git/info/refs", "repo.git/info/refs", True),
        ("*.git/info/refs", "g/repo.git/info/refs", False),
    ],
)
def test_match(pattern, remainder, expected):
    assert patterns.match(pattern, remainder) is expected


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("**", "projects/*", True),
        ("projects/*", "users/*", False),
        ("projects/*", "projects/*/merge_requests", False),
        ("projects/**", "*/merge_requests", True),
        ("a*", "*b", True),
        ("a/*", "a/b/c", False),
        ("info/refs", "info/refs", True),
    ],
)
def test_may_overlap(a, b, expected):
    assert patterns.may_overlap(a, b) is expected
    assert patterns.may_overlap(b, a) is expected


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("**", True),
        ("**/git-upload-pack", True),
        ("*/*", True),
        ("info/refs", False),
        ("**/info/refs", False),
        ("git-upload-pack/*", True),
        ("git-upload-pack/info", False),
        ("*/info/refs", False),
    ],
)
def test_can_match_final(pattern, expected):
    assert patterns.can_match_final(pattern, "git-upload-pack") is expected


# --- the packaged catalogue -----------------------------------------------------------------------------------------


def test_packaged_catalogue_loads_from_default_path():
    catalogue = load_catalogue()
    assert {route.route_id for route in catalogue.routes} == {"llm", "i"}
    llm = catalogue.route("llm")
    assert isinstance(llm, Route)
    assert (llm.listener, llm.route_class) == ("a-llm", "llm")
    assert catalogue.route("missing") is None


def test_host_routes_and_their_legacy_fields_are_gone():
    catalogue = load_catalogue()
    assert catalogue.route("gitlab-git") is None and catalogue.route("gitlab-api") is None
    for name in ("upstream_host", "kind", "format", "classification_overrides"):
        assert not hasattr(catalogue.route("i"), name)
    assert not hasattr(catalogue, "format_for")


def test_packaged_llm_route_targets_the_backend_llm_routes_over_tls():
    """AR-3: the gateway's LLM listener goes through the backend (revocation, attribution), never to a stub."""
    from urllib.parse import urlsplit

    from codemie.rest_api.routers.integration_gateway_llm import PREFIX

    llm = load_catalogue().route("llm")
    base = urlsplit(llm.upstream_base)
    assert base.scheme == "https"
    assert base.path == PREFIX + "/"
    assert base.port is not None
    assert "stub" not in llm.upstream_base


def test_packaged_catalogue_entries_validate_against_route_schema():
    document = json.loads(contract_path("catalogue.json").read_text())
    validator("e8.schema.json").validate(document)
    for entry in document["routes"]:
        validator("e8.schema.json#/$defs/route").validate(entry)


# --- refusals -------------------------------------------------------------------------------------------------------


def test_invalid_document_is_refused(tmp_path):
    with pytest.raises(CatalogueError):
        load_catalogue(_write(tmp_path, [_route(listener="b-unknown")]))


def test_unreadable_document_is_refused(tmp_path):
    path = tmp_path / "catalogue.json"
    path.write_text("{not json")
    with pytest.raises(CatalogueError):
        load_catalogue(path)


def test_duplicate_route_id_is_refused(tmp_path):
    routes = [_route(), _route(prefix="/other/")]
    with pytest.raises(CatalogueError, match="duplicate"):
        load_catalogue(_write(tmp_path, routes))


@pytest.mark.parametrize("prefix", ["/i/", "/i/sub/", "/"])
def test_overlapping_prefix_on_one_listener_is_refused(tmp_path, prefix):
    routes = [_route(), _route(route_id="other", prefix=prefix)]
    with pytest.raises(CatalogueError, match="prefix"):
        load_catalogue(_write(tmp_path, routes))


def test_same_prefix_on_different_listeners_is_accepted(tmp_path):
    routes = [_route(), _route(route_id="other", listener="a-llm")]
    assert [route.route_id for route in load_catalogue(_write(tmp_path, routes)).routes] == ["i", "other"]


@pytest.mark.parametrize("route", [_route(upstream_host="gitlab.example:80"), _llm_route(upstream_host="h:8443")])
def test_route_carrying_upstream_host_fails_the_schema(tmp_path, route):
    assert next(validator("e8.schema.json#/$defs/route").iter_errors(route), None) is not None
    with pytest.raises(CatalogueError, match="E8 schema"):
        load_catalogue(_write(tmp_path, [route]))


@pytest.mark.parametrize("changes", [{"kind": "git"}, {"format": {"**": "bearer"}}, {"classification_overrides": []}])
def test_route_carrying_a_legacy_host_route_field_fails_the_schema(changes):
    assert next(validator("e8.schema.json#/$defs/route").iter_errors(_route(**changes)), None) is not None


def test_integration_route_with_an_upstream_base_is_refused(tmp_path):
    route = _route(upstream_base="http://gitlab.example/")
    assert next(validator("e8.schema.json#/$defs/route").iter_errors(route), None) is not None
    with pytest.raises(CatalogueError, match="upstream_base"):
        Catalogue(
            [Route(route_id="i", listener="a-int", prefix="/i/", route_class="integration", upstream_base="http://h/")]
        )


@pytest.mark.parametrize(("method", "pattern"), [("POST", "**/git-receive-pack"), ("POST", "**/git-upload-pack")])
def test_override_on_a_rule_with_git_paths_on_a_pack_endpoint_is_refused(tmp_path, method, pattern):
    override = {"method": method, "path_pattern": pattern, "classification": "read"}
    with pytest.raises(CatalogueError, match="override"):
        load_catalogue(_write_doc(tmp_path, [_route()], [_rule(classification_overrides=[override])]))


def test_safe_override_on_a_rule_with_git_paths_is_accepted(tmp_path):
    override = {"method": "POST", "path_pattern": "info/refs", "classification": "read"}
    catalogue = load_catalogue(_write_doc(tmp_path, [_route()], [_rule(classification_overrides=[override])]))
    assert catalogue.rule("gitlab").classification_overrides == (
        Override(method="POST", path_pattern="info/refs", classification="read"),
    )


def test_constructor_runs_checks_without_the_loader():
    route = Route(route_id="r", listener="a-int", prefix="/r/", route_class="integration")
    with pytest.raises(CatalogueError, match="duplicate"):
        Catalogue([route, route])


# --- constructor shape checks ---------------------------------------------------------------------------------------


def _route_obj(**changes) -> Route:
    return Route.from_json(_route(**changes))


@pytest.mark.parametrize("pattern", ["**/git-receive-pack/", "**/git-upload-pack/", "*/git-upload-pack/", "**/*-pack/"])
def test_git_override_matching_pack_with_trailing_slash_is_refused(pattern):
    override = {"method": "POST", "path_pattern": pattern, "classification": "read"}
    with pytest.raises(CatalogueError, match="override"):
        Catalogue([_route_obj()], [Rule.from_json(_rule(classification_overrides=[override]))])


@pytest.mark.parametrize(
    "base",
    ["http://gitlab.example", "http://gitlab.example/api", "http://gitlab.example/?x=1", "http://gitlab.example/#f"],
)
def test_malformed_upstream_base_is_refused(base):
    with pytest.raises(CatalogueError, match="upstream_base"):
        Catalogue([Route.from_json(_llm_route(upstream_base=base))])


@pytest.mark.parametrize("prefix", ["", "i/", "/i", "i"])
def test_prefix_without_slashes_is_refused(prefix):
    with pytest.raises(CatalogueError, match="prefix"):
        Catalogue([_route_obj(prefix=prefix)])


@pytest.mark.parametrize(
    "changes",
    [
        {"prefix": "/llm"},
        {"upstream_base": "http://backend.example"},
        {"upstream_base": "http://backend.example/?x=1/"},
    ],
)
def test_schema_refuses_malformed_prefix_and_upstream_base(changes):
    assert next(validator("e8.schema.json#/$defs/route").iter_errors(_llm_route(**changes)), None) is not None


def test_schema_error_names_the_failing_route_field(tmp_path):
    with pytest.raises(CatalogueError, match="routes/0/listener"):
        load_catalogue(_write(tmp_path, [_route(listener="b-unknown")]))


# --- rules and the /i/ route ----------------------------------------------------------------------------------------


def _rule(**changes) -> dict:
    entry = {
        "integration_type": "gitlab",
        "kind": "credential",
        "credential_class": "Git",
        "paths": [
            {"glob": "api/v4/**", "class": "api"},
            {"glob": "**/info/refs", "class": "git"},
        ],
    }
    entry.update(changes)
    return entry


def _write_doc(tmp_path, routes: list[dict], rules: list[dict]):
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps({"routes": routes, "rules": rules}))
    return path


def _integration_route(**changes) -> dict:
    return _route(**changes)


def test_rule_with_paths_that_do_not_shadow_loads(tmp_path):
    catalogue = load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule()]))
    rule = catalogue.rule("gitlab")
    assert isinstance(rule, Rule)
    assert [entry.glob for entry in rule.paths] == ["api/v4/**", "**/info/refs"]
    assert catalogue.rule("jira") is None


def test_rule_path_shadowed_by_an_earlier_one_is_refused(tmp_path):
    paths = [
        {"glob": "api/v4/**", "class": "api"},
        {"glob": "api/v4/projects/**", "class": "api"},
    ]
    with pytest.raises(CatalogueError, match="shadowed"):
        load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule(paths=paths)]))


def test_later_path_wider_than_an_earlier_one_is_accepted(tmp_path):
    paths = [
        {"glob": "rest/**", "class": "api"},
        {"glob": "**", "class": "other"},
    ]
    catalogue = load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule(integration_type="x", paths=paths)]))
    assert catalogue.path_entry("x", "rest/api/2/issue").path_class == "api"
    assert catalogue.path_entry("x", "secure/x").path_class == "other"


def test_duplicate_rule_integration_type_is_refused(tmp_path):
    with pytest.raises(CatalogueError, match="duplicate"):
        load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule(), _rule()]))


def test_schema_refuses_a_rule_with_a_host():
    assert next(validator("e8.schema.json#/$defs/rule").iter_errors(_rule(upstream_host="h:80")), None) is not None
    assert next(validator("e8.schema.json#/$defs/rule").iter_errors(_rule()), None) is None


@pytest.mark.parametrize("credential_format", ["bearer", "basic", "none", "private-token"])
def test_schema_refuses_a_path_format(credential_format):
    """The per-path credential formats are gone: the integration's Api plans the credential."""
    paths = [{"glob": "**", "class": "api", "format": credential_format}]
    assert next(validator("e8.schema.json#/$defs/rule").iter_errors(_rule(paths=paths)), None) is not None


def test_no_packaged_rule_or_path_entry_names_an_integration_type_or_a_format():
    """AC9: the type rules and their per-path formats are deleted (and the `allow` rows with them)."""
    document = json.loads(contract_path("catalogue.json").read_text())
    integration_types = {"gitlab", "github", "jira", "jira-cloud"}
    assert all(entry["integration_type"] not in integration_types for entry in document["rules"])
    assert all(set(path) == {"glob", "class"} for entry in document["rules"] for path in entry["paths"])
    assert all(rule.integration_type not in integration_types for rule in load_catalogue().rules)
    schema = json.loads(contract_path("schemas/v1/e8.schema.json").read_text())
    assert "format" not in schema["$defs"]["path"]["properties"]
    assert "credential_format" not in schema["$defs"]
    assert "format" not in {f.name for f in dataclasses.fields(PathEntry)}


def test_integration_route_loads_without_upstream(tmp_path):
    catalogue = load_catalogue(_write_doc(tmp_path, [_integration_route(), _llm_route()], [_rule()]))
    route = catalogue.route("i")
    assert (route.prefix, route.route_class, route.upstream_base) == ("/i/", "integration", None)


def test_llm_route_without_upstream_base_is_refused(tmp_path):
    route = _integration_route(route_id="llm", listener="a-llm", prefix="/llm/", **{"class": "llm"})
    with pytest.raises(CatalogueError, match="upstream_base"):
        Catalogue([Route.from_json(route)])


@pytest.mark.parametrize(("method", "pattern"), [("POST", "**/git-upload-pack"), ("POST", "**"), ("GET", "*/*")])
def test_override_on_a_rule_with_git_paths_that_can_match_pack_is_refused(tmp_path, method, pattern):
    override = {"method": method, "path_pattern": pattern, "classification": "read"}
    with pytest.raises(CatalogueError, match="override"):
        load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule(classification_overrides=[override])]))


def test_wide_override_on_a_rule_without_git_paths_is_accepted(tmp_path):
    override = {"method": "POST", "path_pattern": "**", "classification": "read"}
    paths = [{"glob": "rest/**", "class": "api"}]
    rule = _rule(integration_type="jira", paths=paths, classification_overrides=[override])
    catalogue = load_catalogue(_write_doc(tmp_path, [_integration_route()], [rule]))
    assert catalogue.rule("jira").classification_overrides == (Override("POST", "**", "read"),)


def test_packaged_integration_route_and_no_type_rule():
    catalogue = load_catalogue()
    route = catalogue.route("i")
    assert (route.listener, route.prefix, route.route_class, route.upstream_base) == (
        "a-int",
        "/i/",
        "integration",
        None,
    )
    assert catalogue.rule("gitlab") is None


def test_path_entry_of_an_unknown_rule_is_none():
    assert load_catalogue().path_entry("unknown-type", "rest/api/2/issue") is None


def test_packaged_rules_validate_against_rule_schema():
    document = json.loads(contract_path("catalogue.json").read_text())
    for entry in document["rules"]:
        validator("e8.schema.json#/$defs/rule").validate(entry)


def test_no_per_type_caller_credentials():
    """AC17 (§5.8): one caller-credential rule for every type; no rule, schema or loader lists caller credentials."""
    from jsonschema import ValidationError

    from codemie.service.integration_gateway.catalogue import NameList

    document = json.loads(contract_path("catalogue.json").read_text())
    assert all("caller_credentials" not in entry for entry in document["rules"])
    assert "caller_credentials" not in json.dumps(json.loads(contract_path("schemas/v1/e8.schema.json").read_text()))
    rule = dict(_rule(), caller_credentials={"headers": ["private-token"], "params": []})
    with pytest.raises(ValidationError):
        validator("e8.schema.json#/$defs/rule").validate(rule)
    catalogue = load_catalogue()
    assert not hasattr(Rule, "caller_credentials")
    assert not any(hasattr(r, "caller_credentials") for r in catalogue.rules)
    assert not hasattr(catalogue, "refused_names")
    assert catalogue.method_overrides == NameList(
        headers=frozenset({"x-http-method-override", "x-http-method", "x-method-override"}),
        params=frozenset({"_method"}),
    )


# --- AC11: rule kinds -----------------------------------------------------------------------------------------------


def _rule_errors(rule: dict) -> bool:
    return next(validator("e8.schema.json#/$defs/rule").iter_errors(rule), None) is not None


def test_packaged_catalogue_has_no_rules():
    """The catalogue keeps routes; public hosts are the customer config's `public_host_groups`."""
    assert load_catalogue().rules == ()


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "allow", "upstream": "https://registry.example/npm"},
        {"kind": "allow"},
        {"upstream": "https://registry.example"},
        {"mirror": "npm"},
    ],
    ids=["allow-row", "allow-kind", "upstream", "mirror"],
)
def test_allow_rows_upstreams_and_mirrors_are_gone(tmp_path, changes):
    rule = _rule(**changes)
    assert _rule_errors(rule)
    with pytest.raises(CatalogueError, match="E8 schema"):
        load_catalogue(_write_doc(tmp_path, [_integration_route()], [rule]))
    assert not hasattr(Rule("t", "C", (PathEntry("**", "api"),)), "upstream")
    assert not hasattr(Rule("t", "C", (PathEntry("**", "api"),)), "mirror")


def test_an_allow_kind_is_refused_by_the_constructor_too():
    with pytest.raises(CatalogueError, match="kind"):
        Catalogue([_route_obj()], [Rule("t", "C", (PathEntry("**", "api"),), kind="allow")])


@pytest.mark.parametrize("kind", ["credential", "approval"])
def test_credential_and_approval_rules_load(tmp_path, kind):
    catalogue = load_catalogue(_write_doc(tmp_path, [_integration_route()], [_rule(kind=kind)]))
    rule = catalogue.rule("gitlab")
    assert rule.kind == kind
    assert [entry.path_class for entry in rule.paths] == ["api", "git"]


def test_rule_without_kind_is_refused(tmp_path):
    rule = _rule()
    del rule["kind"]
    assert _rule_errors(rule)
    with pytest.raises(CatalogueError, match="E8 schema"):
        load_catalogue(_write_doc(tmp_path, [_integration_route()], [rule]))


def test_unknown_rule_kind_is_refused():
    assert _rule_errors(_rule(kind="mirror"))
    with pytest.raises(CatalogueError, match="kind"):
        Catalogue([_route_obj()], [Rule("t", "C", (PathEntry("**", "api"),), kind="mirror")])


def test_mirror_route_class_is_refused(tmp_path):
    route = _llm_route(route_id="m", listener="a-int", prefix="/m/", **{"class": "mirror"})
    assert next(validator("e8.schema.json#/$defs/route").iter_errors(route), None) is not None
    with pytest.raises(CatalogueError, match="E8 schema"):
        load_catalogue(_write(tmp_path, [route]))
    with pytest.raises(CatalogueError, match="class"):
        Catalogue([Route.from_json(route)])
