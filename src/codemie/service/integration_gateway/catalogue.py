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

"""The E8 route catalogue as a value: every producer goes through the `Catalogue` constructor and its checks.

There is no module-level catalogue; the caller builds one (`load_catalogue`) and passes it to core functions.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema.protocols import Validator

from codemie.service.integration_gateway import patterns
from codemie.service.integration_gateway.contract.loader import contract_path, validator

_PACK_SEGMENTS = ("git-upload-pack", "git-receive-pack")
_PACK_TARGETS = (*_PACK_SEGMENTS, *(f"{segment}/" for segment in _PACK_SEGMENTS))
_GIT_PATH_CLASS = "git"
_ROUTE_CLASSES = ("integration", "llm")
_UPSTREAM_CLASSES = ("llm",)
CREDENTIAL_KIND = "credential"
APPROVAL_KIND = "approval"
_RULE_KINDS = (CREDENTIAL_KIND, APPROVAL_KIND)


class CatalogueError(ValueError):
    """The catalogue is invalid: schema violation or a refused route set."""


@dataclass(frozen=True)
class NameList:
    """Names a caller may not send (C133): header names and parameter or body field names, lower-case.

    The catalogue owns the one such list, the type-neutral `method_overrides`; the backend refuses a request carrying
    any of the names, for every integration type. Caller credentials follow one rule (§5.8) with no list: the caller's
    `Authorization` is never forwarded, for every type.
    """

    headers: frozenset[str] = frozenset()
    params: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", frozenset(name.casefold() for name in self.headers))
        object.__setattr__(self, "params", frozenset(name.casefold() for name in self.params))

    @classmethod
    def from_json(cls, entry: Mapping[str, Any] | None) -> NameList:
        if entry is None:
            return cls()
        return cls(frozenset(entry["headers"]), frozenset(entry["params"]))


@dataclass(frozen=True)
class Override:
    method: str
    path_pattern: str
    classification: str


@dataclass(frozen=True)
class Route:
    """One E8 route. `route_class` is the E8 `class`.

    An `integration` route (`/i/`) names no upstream: the selected integration setting does, and its core Api gives the
    path class, the classification and the credential. Only an `llm` route has an `upstream_base`.
    """

    route_id: str
    listener: str
    prefix: str
    route_class: str
    upstream_base: str | None = None

    @classmethod
    def from_json(cls, entry: Mapping[str, Any]) -> Route:
        return cls(
            route_id=entry["route_id"],
            listener=entry["listener"],
            prefix=entry["prefix"],
            route_class=entry["class"],
            upstream_base=entry.get("upstream_base"),
        )


@dataclass(frozen=True)
class PathEntry:
    """One ordered path of a rule: the remainder glob and its path class. No entry names a credential format: an
    integration's credential is its core Api's plan."""

    glob: str
    path_class: str


@dataclass(frozen=True)
class Rule:
    """One named E8 rule: ordered paths (first match wins) and read overrides. `integration_type` is the rule's name;
    no packaged rule is named after an integration type (an integration is served by its core Api, not a rule).

    `kind` is `credential` or `approval`. No rule names a host: public hosts are the customer config's
    `public_host_groups` (`public_hosts`).
    """

    integration_type: str
    credential_class: str
    paths: tuple[PathEntry, ...]
    classification_overrides: tuple[Override, ...] = field(default=())
    kind: str = CREDENTIAL_KIND

    def __post_init__(self) -> None:
        object.__setattr__(self, "paths", tuple(self.paths))
        object.__setattr__(self, "classification_overrides", tuple(self.classification_overrides))

    @classmethod
    def from_json(cls, entry: Mapping[str, Any]) -> Rule:
        return cls(
            integration_type=entry["integration_type"],
            credential_class=entry["credential_class"],
            paths=tuple(PathEntry(p["glob"], p["class"]) for p in entry["paths"]),
            classification_overrides=_overrides(entry),
            kind=entry["kind"],
        )

    def path_entry(self, rest: str, *, serves: Callable[[str], bool] | None = None) -> PathEntry | None:
        """The first path whose glob matches the whole remainder, else None; with `serves`, only among the entries
        whose glob it accepts, so an entry the caller cannot use never shadows a later one."""
        return next(
            (
                entry
                for entry in self.paths
                if (serves is None or serves(entry.glob)) and patterns.match(entry.glob, rest)
            ),
            None,
        )


def _overrides(entry: Mapping[str, Any]) -> tuple[Override, ...]:
    return tuple(Override(**o) for o in entry.get("classification_overrides", ()))


def _check_ids(routes: tuple[Route, ...]) -> None:
    seen: set[str] = set()
    for route in routes:
        if route.route_id in seen:
            raise CatalogueError(f"duplicate route_id {route.route_id!r}")
        seen.add(route.route_id)


def _check_prefixes(routes: tuple[Route, ...]) -> None:
    for a, b in itertools.combinations(routes, 2):
        if a.listener == b.listener and (a.prefix.startswith(b.prefix) or b.prefix.startswith(a.prefix)):
            raise CatalogueError(f"overlapping prefix on listener {a.listener}: {a.route_id!r} and {b.route_id!r}")


def _check_prefix(route: Route) -> None:
    if route.route_class not in _ROUTE_CLASSES:
        raise CatalogueError(f"class {route.route_class!r} of {route.route_id!r} is not a route class")
    if not (route.prefix.startswith("/") and route.prefix.endswith("/")):
        raise CatalogueError(f"prefix of {route.route_id!r} must start and end with '/'")


def _check_upstream_base(route: Route) -> None:
    if route.upstream_base is None:
        if route.route_class in _UPSTREAM_CLASSES:
            raise CatalogueError(f"upstream_base of {route.route_id!r} is required")
        return
    if route.route_class not in _UPSTREAM_CLASSES:
        raise CatalogueError(f"upstream_base of {route.route_id!r} is not allowed: the integration setting names it")
    parts = urlsplit(route.upstream_base)
    if not parts.path.endswith("/") or parts.query or parts.fragment or "?" in route.upstream_base:
        raise CatalogueError(f"upstream_base of {route.route_id!r} must end with '/' and carry no query or fragment")


def _check_pack_overrides(owner: str, overrides: Iterable[Override]) -> None:
    for override in overrides:
        # A trailing "/" after the pack segment still reaches the pack endpoint on a tolerant upstream.
        if any(patterns.can_match_final(override.path_pattern, s) for s in _PACK_TARGETS):
            raise CatalogueError(f"override {override.path_pattern!r} on git {owner} can match a pack endpoint")


def _check_rule_ids(rules: tuple[Rule, ...]) -> None:
    seen: set[str] = set()
    for rule in rules:
        if rule.integration_type in seen:
            raise CatalogueError(f"duplicate rule for integration type {rule.integration_type!r}")
        seen.add(rule.integration_type)


def _check_shadowing(rule: Rule) -> None:
    """Refuse a path that an earlier path of the same rule fully covers: with first match wins it is unreachable."""
    for k, entry in enumerate(rule.paths):
        for earlier in rule.paths[:k]:
            if patterns.contains(earlier.glob, entry.glob):
                raise CatalogueError(
                    f"path {entry.glob!r} of rule {rule.integration_type!r} is shadowed by {earlier.glob!r}"
                )


def _check_rule_overrides(rule: Rule) -> None:
    if any(entry.path_class == _GIT_PATH_CLASS for entry in rule.paths):
        _check_pack_overrides(f"rule {rule.integration_type!r}", rule.classification_overrides)


def _check_kind(rule: Rule) -> None:
    if rule.kind not in _RULE_KINDS:
        raise CatalogueError(f"kind {rule.kind!r} of rule {rule.integration_type!r} is not a rule kind")


class Catalogue:
    """A checked set of routes and rules: answers a route by id, a rule by name, the path entry for a remainder and
    the method-override names no caller may send."""

    def __init__(
        self, routes: Iterable[Route], rules: Iterable[Rule] = (), method_overrides: NameList | None = None
    ) -> None:
        self._routes = tuple(routes)
        self._rules = tuple(rules)
        self._method_overrides = method_overrides or NameList()
        _check_ids(self._routes)
        for route in self._routes:
            _check_prefix(route)
        _check_prefixes(self._routes)
        for route in self._routes:
            _check_upstream_base(route)
        _check_rule_ids(self._rules)
        for rule in self._rules:
            _check_kind(rule)
            _check_shadowing(rule)
            _check_rule_overrides(rule)
        self._by_id = {route.route_id: route for route in self._routes}
        self._by_type = {rule.integration_type: rule for rule in self._rules}

    @property
    def routes(self) -> tuple[Route, ...]:
        return self._routes

    def __iter__(self) -> Iterator[Route]:
        return iter(self._routes)

    @property
    def rules(self) -> tuple[Rule, ...]:
        return self._rules

    @property
    def method_overrides(self) -> NameList:
        """Type-neutral (C133): refused for every integration, before any credential is read."""
        return self._method_overrides

    def route(self, route_id: str) -> Route | None:
        return self._by_id.get(route_id)

    def rule(self, name: str) -> Rule | None:
        return self._by_type.get(name)

    def path_entry(self, name: str, rest: str) -> PathEntry | None:
        """The first path entry of the named rule matching the remainder; None for an unknown rule or no match."""
        rule = self.rule(name)
        return rule.path_entry(rest) if rule is not None else None


def load_catalogue(path: Path | None = None, *, path_classes: Collection[str] | None = None) -> Catalogue:
    """Read, schema-validate and build the catalogue (default: the packaged `catalogue.json`).

    With `path_classes` (the classes that have a protocol handler), a rule path of any other class is refused.
    """
    path = path or contract_path("catalogue.json")
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise CatalogueError(f"catalogue unreadable: {path}: {e}") from e
    _validate(validator("e8.schema.json"), document)
    catalogue = Catalogue(
        (Route.from_json(entry) for entry in document["routes"]),
        (Rule.from_json(entry) for entry in document.get("rules", ())),
        NameList.from_json(document.get("method_overrides")),
    )
    if path_classes is not None:
        _check_path_classes(catalogue, path_classes)
    return catalogue


def _check_path_classes(catalogue: Catalogue, path_classes: Collection[str]) -> None:
    unhandled = sorted(
        {entry.path_class for rule in catalogue.rules for entry in rule.paths if entry.path_class not in path_classes}
    )
    if unhandled:
        raise CatalogueError(f"catalogue path classes with no handler: {unhandled}")


def _validate(schema_validator: Validator, instance: object) -> None:
    error = next(schema_validator.iter_errors(instance), None)
    if error is not None:
        where = "/".join(str(part) for part in error.absolute_path) or "<root>"
        raise CatalogueError(f"catalogue does not match the E8 schema at {where}: {error.message}")
