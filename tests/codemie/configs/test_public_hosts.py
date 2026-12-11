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

"""Public host groups of the customer config: parsing, validation, loading and the re-read without a restart."""

from __future__ import annotations

import logging
import os
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError

from codemie.configs.customer_config import CustomerConfig
from codemie.configs import component_resolution
from codemie.configs import public_hosts as public_hosts_module
from codemie.configs.public_hosts import (
    PUBLIC_HOST_GROUPS_COMPONENT_ID,
    PUBLIC_HOST_GROUPS_FIELD,
    REFRESH_SECONDS,
    PublicHostGroup,
    PublicHostGroupsReader,
    check_host,
    override_groups,
    parse_public_host_groups,
    parse_public_host_groups_text,
)

COMPONENTS = [{"id": "c1", "settings": {"enabled": True}}]


def _load(document: dict) -> CustomerConfig:
    with patch("codemie.configs.customer_config.Path.read_text", return_value=yaml.dump(document)):
        return CustomerConfig()


def test_groups_parse_with_ids_labels_and_hosts():
    groups = parse_public_host_groups(
        [
            {"id": "npm", "label": "npm", "hosts": ["registry.npmjs.org"]},
            {"id": "pip", "label": "Python packages (pip)", "hosts": ["pypi.org", "files.pythonhosted.org"]},
        ]
    )
    assert groups == [
        PublicHostGroup(id="npm", label="npm", hosts=("registry.npmjs.org",)),
        PublicHostGroup(id="pip", label="Python packages (pip)", hosts=("pypi.org", "files.pythonhosted.org")),
    ]


@pytest.mark.parametrize("data", [None, []])
def test_no_groups_by_default(data):
    assert parse_public_host_groups(data) == []


def test_a_host_may_be_in_two_groups():
    groups = parse_public_host_groups(
        [{"id": "a", "label": "A", "hosts": ["x.example"]}, {"id": "b", "label": "B", "hosts": ["x.example"]}]
    )
    assert [g.hosts for g in groups] == [("x.example",), ("x.example",)]


def test_two_groups_with_one_id_are_refused():
    with pytest.raises(ValueError, match="'npm' is defined twice"):
        parse_public_host_groups(
            [{"id": "npm", "label": "a", "hosts": ["a.example"]}, {"id": "npm", "label": "b", "hosts": ["b.example"]}]
        )


@pytest.mark.parametrize("host", ["registry.npmjs.org", "a.b", "x-y.example:8443", "h.example:1"])
def test_good_hosts_pass(host):
    assert check_host(host) == host


@pytest.mark.parametrize(
    "host",
    [
        "Registry.npmjs.org",  # upper case
        "https://registry.npmjs.org",  # scheme
        "registry.npmjs.org/path",  # path
        "user@registry.npmjs.org",  # userinfo
        "registry.npmjs.org:",  # empty port
        "registry.npmjs.org:0",
        "registry.npmjs.org:65536",
        "registry.npmjs.org:08",
        "registry.npmjs.org:x",
        "10.0.0.1",  # an IP literal
        "[::1]",
        "-bad.example",
        "bad-.example",
        "a..b",
        "",
        "*.example",
        "a_b.example",
        "localhost",  # internal names
        "localhost:8080",
        "x.local",
        "x.local:8080",
        "x.internal",
        "x.internal:443",
        "x.svc.cluster.local",
        "x.svc.cluster.local:8080",
    ],
)
def test_bad_hosts_are_refused(host):
    with pytest.raises(ValueError):
        check_host(host)


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "Npm", "label": "npm", "hosts": ["a.example"]},  # id not lower case
        {"id": "", "label": "npm", "hosts": ["a.example"]},
        {"id": "npm", "label": "", "hosts": ["a.example"]},
        {"id": "npm", "label": "npm", "hosts": []},
        {"id": "npm", "label": "npm"},
        {"id": "npm", "label": "npm", "hosts": ["a.example"], "extra": 1},
        {"id": "npm", "label": "npm", "hosts": ["https://a.example"]},
    ],
)
def test_a_bad_group_is_refused(entry):
    with pytest.raises(ValidationError):
        parse_public_host_groups([entry])


def test_a_non_list_entry_is_refused():
    with pytest.raises(ValueError, match="must be a list"):
        parse_public_host_groups({"id": "npm"})


def test_customer_config_loads_the_groups():
    config = _load(
        {
            "components": COMPONENTS,
            "public_host_groups": [{"id": "npm", "label": "npm", "hosts": ["registry.npmjs.org"]}],
        }
    )
    assert config.public_host_groups == [PublicHostGroup(id="npm", label="npm", hosts=("registry.npmjs.org",))]


def test_customer_config_without_the_entry_has_no_groups():
    assert _load({"components": COMPONENTS}).public_host_groups == []


def test_customer_config_with_a_bad_group_fails_to_load():
    with pytest.raises(ValueError, match="Error processing configuration"):
        _load({"components": COMPONENTS, "public_host_groups": [{"id": "npm", "label": "npm", "hosts": ["A.B"]}]})


def test_the_shipped_config_has_no_groups():
    from tests.codemie.configs.test_customer_config import SHIPPED_CUSTOMER_CONFIG

    assert yaml.safe_load(SHIPPED_CUSTOMER_CONFIG.read_text())["public_host_groups"] == []


# --- The groups are re-read without a restart: a removed group closes within REFRESH_SECONDS ------------------------

NPM = {"id": "npm", "label": "npm", "hosts": ["registry.npmjs.org"]}
PIP = {"id": "pip", "label": "pip", "hosts": ["pypi.org"]}


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Logs(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def logs():
    handler = _Logs()
    old_level = public_hosts_module.logger.level
    public_hosts_module.logger.addHandler(handler)
    public_hosts_module.logger.setLevel(logging.DEBUG)
    yield handler
    public_hosts_module.logger.removeHandler(handler)
    public_hosts_module.logger.setLevel(old_level)


def _write(path, groups, *, mtime: int) -> None:
    path.write_text(yaml.dump({"components": COMPONENTS, "public_host_groups": groups}))
    os.utime(path, ns=(mtime, mtime))  # a distinct mtime even on a coarse file system clock


def _reader(tmp_path, groups=(NPM, PIP)):
    path = tmp_path / "customer-config.yaml"
    _write(path, list(groups), mtime=1)
    clock = _Clock()
    initial = parse_public_host_groups(list(groups))
    return path, clock, PublicHostGroupsReader(path, initial, clock=clock)


def _ids(reader) -> list[str]:
    return [group.id for group in reader.current()]


def test_a_removed_group_is_gone_after_the_refresh_bound_and_not_before(tmp_path):
    path, clock, reader = _reader(tmp_path)
    _write(path, [PIP], mtime=2)
    clock.now += REFRESH_SECONDS - 1
    assert _ids(reader) == ["npm", "pip"]
    clock.now += 1
    assert _ids(reader) == ["pip"]


def test_an_unchanged_file_is_not_read_again(tmp_path):
    path, clock, reader = _reader(tmp_path)
    clock.now += REFRESH_SECONDS
    with patch.object(type(path), "read_text", side_effect=AssertionError("read")):
        assert _ids(reader) == ["npm", "pip"]


@pytest.mark.parametrize(
    "text",
    [
        "public_host_groups: [unclosed",
        "- a list root",
        yaml.dump({"public_host_groups": [{"id": "npm", "label": "npm", "hosts": ["A.B"]}]}),
        yaml.dump({"public_host_groups": [NPM, NPM]}),
    ],
    ids=["bad-yaml", "bad-root", "bad-host", "duplicate-id"],
)
def test_a_broken_edit_keeps_the_last_good_groups_and_is_logged_once(tmp_path, logs, text):
    path, clock, reader = _reader(tmp_path)
    path.write_text(text)
    os.utime(path, ns=(2, 2))
    clock.now += REFRESH_SECONDS
    assert _ids(reader) == ["npm", "pip"]
    clock.now += REFRESH_SECONDS
    assert _ids(reader) == ["npm", "pip"]
    warnings = [r for r in logs.records if "edit not applied, keeping the last good groups" in r.getMessage()]
    assert len(warnings) == 1
    _write(path, [PIP], mtime=3)  # the next good edit applies
    clock.now += REFRESH_SECONDS
    assert _ids(reader) == ["pip"]


def test_a_missing_file_keeps_the_last_good_groups_until_it_comes_back(tmp_path, logs):
    path, clock, reader = _reader(tmp_path)
    path.unlink()
    clock.now += REFRESH_SECONDS
    assert _ids(reader) == ["npm", "pip"]
    assert any("not readable, keeping the last good groups" in r.getMessage() for r in logs.records)
    _write(path, [NPM], mtime=1)
    clock.now += REFRESH_SECONDS
    assert _ids(reader) == ["npm"]


def test_a_refresh_another_thread_runs_is_not_waited_for(tmp_path):
    path, clock, reader = _reader(tmp_path)
    _write(path, [PIP], mtime=2)
    clock.now += REFRESH_SECONDS
    with reader._lock:  # another thread is refreshing
        assert _ids(reader) == ["npm", "pip"]
    assert _ids(reader) == ["pip"]


def test_the_customer_config_reader_starts_from_the_loaded_groups():
    from codemie.configs.customer_config import customer_config, public_host_groups_reader

    assert public_host_groups_reader.current() == customer_config.public_host_groups


@pytest.mark.parametrize("host", ["localhost", "x.local:80", "x.internal", "x.svc.cluster.local"])
def test_a_list_with_an_internal_host_is_refused(host):
    with pytest.raises(ValueError):
        parse_public_host_groups([{"id": "a", "label": "A", "hosts": [host]}])


def test_a_public_host_still_passes_the_group_parse():
    groups = parse_public_host_groups([{"id": "a", "label": "A", "hosts": ["registry.npmjs.org"]}])
    assert groups[0].hosts == ("registry.npmjs.org",)


def test_text_lines_give_groups_and_blank_lines_are_ignored():
    text = "npm | NPM registry | registry.npmjs.org, x.example:8443\n\n   \npypi|PyPI|pypi.org\n"
    groups = parse_public_host_groups_text(text)
    assert [(g.id, g.label, g.hosts) for g in groups] == [
        ("npm", "NPM registry", ("registry.npmjs.org", "x.example:8443")),
        ("pypi", "PyPI", ("pypi.org",)),
    ]


@pytest.mark.parametrize("text", ["", "\n  \n"])
def test_blank_text_gives_no_groups(text):
    assert parse_public_host_groups_text(text) == []


@pytest.mark.parametrize(
    "text",
    ["npm | only two", "Bad Id | L | a.example", "npm | L | Bad_Host", "npm | a | b | c.example", "npm | L | "],
)
def test_a_bad_line_names_its_line(text):
    with pytest.raises(ValueError, match="line 2"):
        parse_public_host_groups_text("ok | OK | ok.example\n" + text)


def test_a_duplicate_id_is_refused_without_a_line():
    with pytest.raises(ValueError, match="a duplicate id") as err:
        parse_public_host_groups_text("npm | A | a.example\nnpm | B | b.example")
    assert "line" not in str(err.value)


def _snap(value):
    return {PUBLIC_HOST_GROUPS_COMPONENT_ID: {PUBLIC_HOST_GROUPS_FIELD: value}}


def test_override_groups_ids_match_the_declaration_names():
    assert PUBLIC_HOST_GROUPS_COMPONENT_ID == "features:codeminions"
    assert PUBLIC_HOST_GROUPS_FIELD == "groups"


@pytest.mark.parametrize("snapshot", [{}, _snap(""), _snap("  \n "), _snap("not a valid line"), _snap(None), _snap(5)])
def test_override_groups_is_none_without_a_usable_value(snapshot):
    assert override_groups(snapshot) is None


def test_override_groups_returns_the_groups_of_a_valid_value():
    groups = override_groups(_snap("npm | NPM | registry.npmjs.org"))
    assert [g.id for g in groups] == ["npm"]


@pytest.fixture
def snapshot():
    component_resolution.clear_snapshot()
    yield component_resolution.publish_snapshot
    component_resolution.clear_snapshot()


def _publish(snapshot, value):
    snapshot(_snap(value))


def test_the_default_gives_no_groups(tmp_path, snapshot):
    path = tmp_path / "customer-config.yaml"
    _write(path, [], mtime=1)
    reader = PublicHostGroupsReader(path, [], clock=_Clock())
    assert reader.current() == []


def test_a_published_override_replaces_the_whole_file_list(tmp_path, snapshot):
    _, _, reader = _reader(tmp_path)
    _publish(snapshot, "only | Only | only.example")
    assert _ids(reader) == ["only"]


def test_a_reset_returns_the_file_groups(tmp_path, snapshot):
    _, _, reader = _reader(tmp_path)
    _publish(snapshot, "only | Only | only.example")
    assert _ids(reader) == ["only"]
    snapshot({})
    assert _ids(reader) == ["npm", "pip"]


@pytest.mark.parametrize("value", ["", "  \n ", "\n"])
def test_a_blank_override_falls_back_to_the_file(tmp_path, snapshot, value):
    _, _, reader = _reader(tmp_path)
    _publish(snapshot, value)
    assert _ids(reader) == ["npm", "pip"]


def test_an_unparsable_override_falls_back_is_parsed_once_and_logged_once_per_text(tmp_path, snapshot, logs):
    _, _, reader = _reader(tmp_path)
    _publish(snapshot, "broken line")
    with patch.object(
        public_hosts_module, "parse_public_host_groups_text", wraps=public_hosts_module.parse_public_host_groups_text
    ) as parse:
        for _ in range(5):
            assert _ids(reader) == ["npm", "pip"]
        assert parse.call_count == 1
    _publish(snapshot, "other broken line")
    for _ in range(3):
        assert _ids(reader) == ["npm", "pip"]
    warnings = [r for r in logs.records if "setting not applied" in r.getMessage()]
    assert len(warnings) == 2


def test_a_valid_override_is_parsed_once_across_calls(tmp_path, snapshot):
    _, _, reader = _reader(tmp_path)
    _publish(snapshot, "only | Only | only.example")
    with patch.object(
        public_hosts_module, "parse_public_host_groups_text", wraps=public_hosts_module.parse_public_host_groups_text
    ) as parse:
        for _ in range(5):
            assert _ids(reader) == ["only"]
        assert parse.call_count == 1
