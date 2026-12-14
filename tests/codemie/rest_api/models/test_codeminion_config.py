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

"""CodeMinionConfig model and the shared repository entry check (S1-2 AC2/AC3)."""

import pytest
from pydantic import ValidationError

from codemie.rest_api.models.assistant import AssistantType, CodeMinionConfig
from codemie.service.codeminions.repository_entry import check_repository_entry

GOOD_URL = "https://git.example.com/org/app.git"


def _config(**overrides):
    data = {"repositories": [{"url": GOOD_URL}]}
    data.update(overrides)
    return CodeMinionConfig(**data)


def _errors(exc_info) -> str:
    return str(exc_info.value)


def test_type_value():
    assert AssistantType.CODEMINION.value == "codeminion"


def test_defaults_and_name_from_url():
    config = _config()
    assert config.agent == "claude-code"
    assert config.integrations == []
    assert config.setup_integrations is None
    assert config.setup_script is None
    assert config.repositories[0].name == "app"


def test_explicit_name_kept():
    config = CodeMinionConfig(repositories=[{"url": GOOD_URL, "name": "mine"}])
    assert config.repositories[0].name == "mine"


def test_setup_integrations_none_stays_none_and_empty_stays_empty():
    assert _config(setup_integrations=None).setup_integrations is None
    assert _config(setup_integrations=[]).setup_integrations == []
    assert _config().model_dump()["setup_integrations"] is None


@pytest.mark.parametrize(
    "url, field",
    [
        ("ftp://host/org/app.git", "url"),
        ("https://user:s3cr3t-tok@host/org/app.git", "url"),
    ],
)
def test_bad_url_names_field_and_index_not_the_url(url, field):
    with pytest.raises(ValidationError) as exc_info:
        _config(repositories=[{"url": GOOD_URL}, {"url": GOOD_URL}, {"url": url}])
    message = _errors(exc_info)
    assert f"codeminion.repositories[2].{field}" in message
    assert "s3cr3t-tok" not in message
    assert "ftp://host" not in message


def test_branch_with_leading_dash_refused():
    with pytest.raises(ValidationError) as exc_info:
        _config(repositories=[{"url": GOOD_URL, "branch": "-x"}])
    assert "codeminion.repositories[0].branch" in _errors(exc_info)


def test_name_with_leading_dash_refused():
    with pytest.raises(ValidationError) as exc_info:
        _config(repositories=[{"url": GOOD_URL, "name": "-x"}])
    assert "codeminion.repositories[0].name" in _errors(exc_info)


def test_repository_count_bounds():
    assert _config(repositories=[]).repositories == []
    assert CodeMinionConfig().repositories == []
    assert len(_config(repositories=[{"url": GOOD_URL}] * 20).repositories) == 20
    with pytest.raises(ValidationError):
        _config(repositories=[{"url": GOOD_URL}] * 21)


GOOD_PLUGIN = {"marketplace": "https://plugins.example.com/org/market", "plugin": "my-plugin"}


def test_plugins_default_empty_and_bounds():
    assert _config().plugins == []
    assert len(_config(plugins=[GOOD_PLUGIN] * 20).plugins) == 20
    with pytest.raises(ValidationError) as exc_info:
        _config(plugins=[GOOD_PLUGIN] * 21)
    assert "plugins" in _errors(exc_info)


def test_plain_http_marketplace_is_accepted_like_a_repository_url():
    plugin = {"marketplace": "http://gitlab.gitlab.svc.cluster.local/alice/s0-marketplace", "plugin": "s0-probe"}

    assert _config(plugins=[plugin]).plugins[0].marketplace == plugin["marketplace"]


@pytest.mark.parametrize(
    "marketplace",
    [
        "ftp://plugins.example.com/org/market",
        "https://user:s3cr3t-tok@plugins.example.com/org/market",
        "-https://plugins.example.com/org/market",
    ],
)
def test_bad_marketplace_names_field_and_index_not_the_value(marketplace):
    with pytest.raises(ValidationError) as exc_info:
        _config(plugins=[GOOD_PLUGIN, {"marketplace": marketplace, "plugin": "p"}])
    message = _errors(exc_info)
    assert "codeminion.plugins[1].marketplace" in message
    assert "s3cr3t-tok" not in message
    assert "plugins.example.com" not in message


@pytest.mark.parametrize("plugin", ["-x", "Upper", "", "a" * 65, "a b"])
def test_bad_plugin_name_names_field_not_the_value(plugin):
    with pytest.raises(ValidationError) as exc_info:
        _config(plugins=[{"marketplace": GOOD_PLUGIN["marketplace"], "plugin": plugin}])
    # pydantic echoes the input in the rendered error; the message itself must not hold the value.
    message = exc_info.value.errors()[0]["msg"]
    assert "codeminion.plugins[0].plugin" in message
    assert not plugin or plugin not in message.removeprefix("Value error, codeminion.plugins[0].plugin")


def test_plugin_unknown_key_refused():
    with pytest.raises(ValidationError):
        _config(plugins=[{**GOOD_PLUGIN, "extra": "x"}])


@pytest.mark.parametrize("field", ["integrations", "setup_integrations"])
def test_setting_id_count_bounds(field):
    assert len(_config(**{field: ["a"] * 20}).model_dump()[field]) == 20
    with pytest.raises(ValidationError) as exc_info:
        _config(**{field: ["a"] * 21})
    assert field in _errors(exc_info)


SSH_REFUSAL = "repository 0: ssh is not supported; use the https address of the repository"


def test_strict_check_refuses_other_schemes_and_a_leading_dash_name():
    assert check_repository_entry({"name": "a", "url": GOOD_URL}, 0, strict=True) is None
    assert (
        check_repository_entry({"name": "a", "url": "ftp://h/r"}, 3, strict=True) == "repository 3: url is not allowed"
    )
    assert check_repository_entry({"name": "a", "url": "host:org/r"}, 0, strict=True) == SSH_REFUSAL
    assert (
        check_repository_entry({"name": "-a", "url": GOOD_URL}, 0, strict=True) == "repository 0: name is not allowed"
    )


def test_session_start_check_refuses_scp_urls_and_keeps_a_leading_dash_name():
    assert check_repository_entry({"name": "-a", "url": GOOD_URL}, 0) is None
    assert check_repository_entry({"name": "a", "url": "host:org/r"}, 0) == SSH_REFUSAL
    assert check_repository_entry({"name": "a", "url": "git@host:org/r"}, 0) == SSH_REFUSAL


SSH_URLS = [
    pytest.param("git@host:org/r", id="scp-with-user"),
    pytest.param("host:org/r", id="scp-without-user"),
    pytest.param("ssh://h/r", id="ssh-scheme"),
    pytest.param("ssh://h:22/r", id="ssh-scheme-port"),
    pytest.param("ssh://git@h/r", id="ssh-scheme-user"),
    pytest.param("SSH://h/r", id="ssh-scheme-upper"),
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("url", SSH_URLS)
def test_ssh_urls_get_the_ssh_refusal_without_echoing_the_url(url, strict):
    message = check_repository_entry({"name": "a", "url": url}, 0, strict=strict)
    assert message == SSH_REFUSAL
    assert url not in message


USERINFO_URLS = [
    pytest.param("https://u:" + "t@h/r", id="userinfo"),
    pytest.param("HTTPS://u@h/r", id="upper-scheme-user"),
    pytest.param("https://h?x@y/r", id="at-after-query"),
    pytest.param("https://h#x@y/r", id="at-after-fragment"),
    pytest.param("https://u @h/r", id="space-in-user"),
    pytest.param("https:\\\\u:" + "tok@h/r", id="backslash-userinfo"),
    pytest.param("https://h/r?next=https://u:" + "t@x/", id="nested-query-userinfo"),
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("url", USERINFO_URLS)
def test_url_carrying_userinfo_is_refused(url, strict):
    assert check_repository_entry({"name": "a", "url": url}, 0, strict=strict) == "repository 0: url is not allowed"


@pytest.mark.parametrize("strict", [False, True])
def test_at_in_path_is_accepted(strict):
    assert check_repository_entry({"name": "a", "url": "https://h/r@x"}, 0, strict=strict) is None


def test_marketplace_with_userinfo_is_refused_without_quoting_it():
    marketplace = "https://u:" + "s3cr3t-tok@plugins.example.com/org/market"

    with pytest.raises(ValidationError) as exc_info:
        _config(plugins=[{"marketplace": marketplace, "plugin": "p"}])

    message = _errors(exc_info)
    assert "codeminion.plugins[0].marketplace is not allowed" in message
    assert "s3cr3t-tok" not in exc_info.value.errors()[0]["msg"]


def test_codeminion_without_description_gets_an_empty_one_that_an_update_does_not_send():
    """Live walk B7: a CodeMinion created with no description reached the save with None and answered 500."""
    from codemie.rest_api.models.assistant import Assistant, AssistantRequest

    request = AssistantRequest(name="M", llm_model_type="gpt-4o", codeminion={"repositories": []}, project="p1")

    assert request.description == ""
    assert "description" not in request.model_fields_set
    stored = Assistant(
        name="M", description=request.description, system_prompt="", project="p1", llm_model_type="gpt-4o"
    )
    assert stored.description == ""


def test_public_hosts_default_to_none_checked_in_either_phase():
    assert _config().public_hosts.model_dump() == {"setup": [], "work": []}


def test_public_hosts_keep_ids_as_given_even_ones_no_group_holds():
    config = _config(public_hosts={"setup": ["npm"], "work": ["pip", "gone"]})
    assert (config.public_hosts.setup, config.public_hosts.work) == (["npm"], ["pip", "gone"])
    assert CodeMinionConfig.model_validate(config.model_dump()).public_hosts == config.public_hosts


@pytest.mark.parametrize(
    "public_hosts",
    [
        {"setup": ["NPM"]},
        {"work": [""]},
        {"work": ["a b"]},
        {"other": []},
        {"work": [f"g{i}" for i in range(21)]},
    ],
)
def test_bad_public_hosts_are_refused(public_hosts):
    with pytest.raises(ValidationError):
        _config(public_hosts=public_hosts)
