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

"""Saving a CodeMinion checks every setting id it names for the saver in the post-update project (AC2).

Settings live in a sqlite database; the user loader returns the saver as given. An unknown id and a setting the
saver may not use answer the same 422, naming the list and the index, whatever `skip_integration_validation` says.
"""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi.exceptions import RequestValidationError
from sqlalchemy import MetaData

from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import Assistant, AssistantRequest, AssistantType, CodeMinionConfig
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat.assistant_settings import check_assistant_codeminion_settings
from codemie.service.integration_gateway.public_hosts import PublicHostGroups
from codemie.service.user.user_by_id_loader import UserLookup
from codemie_tools.base.models import CredentialTypes
from tests.codemie.sqlite_harness import constrained_sqlite_engine

MGMT = "codemie.rest_api.routers.assistant.management"
SETTINGS = "codemie.service.codeminions.assistant_settings"
REPO = {"url": "https://gitlab.example.com/group/app.git"}
SAVER = User(id="u1", username="u1", name="U One", project_names=["p1"])
RESERVED_URL = "https://gitlab.reserved.example/group"
MINE_CLASH = "Integration settings 'gitlab-a' and 'gitlab-b' share the gateway address 'gitlab.example.com/mine/'"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    table = Settings.__table__.to_metadata(MetaData())
    table.indexes.clear()
    table.create(engine)
    with get_session(engine) as db:
        for setting_id, alias, user_id, setting_type, url in (
            ("mine", "gitlab-a", "u1", SettingType.USER, "https://gitlab.example.com/mine"),
            ("theirs", None, "u2", SettingType.USER, "https://gitlab.example.com/theirs"),
            ("proj", None, "u2", SettingType.PROJECT, "https://gitlab.example.com/proj"),
            ("mine-again", "gitlab-b", "u1", SettingType.USER, "https://GitLab.example.com:443/mine/"),
            ("gh-acme", None, "u1", SettingType.USER, "https://github.com/acme"),
            ("gh-other", "github-other", "u1", SettingType.USER, "https://github.com/other"),
            ("reserved", "reserved-gitlab", "u1", SettingType.USER, RESERVED_URL),
        ):
            db.add(
                Settings(
                    id=setting_id,
                    alias=alias,
                    user_id=user_id,
                    project_name="p1",
                    setting_type=setting_type,
                    credential_type=CredentialTypes.GIT,
                    # Each row holds its token (stored encrypted); the prefix check never reads it.
                    credential_values=[
                        CredentialValues(key="url", value=url),
                        CredentialValues(key="token", value="stored"),
                    ],
                )
            )
        db.commit()
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def wiring(engine, monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(config, "MARKETPLACE_MANAGEMENT_ENABLED", False)
    loads = []

    @contextlib.contextmanager
    def session():
        with get_session(engine) as db:
            yield db

    def load_user(db, user_id):
        loads.append(user_id)
        return UserLookup(SAVER if user_id == SAVER.id else None, has_row=user_id == SAVER.id)

    monkeypatch.setattr("codemie.service.codeminions_chat.assistant_settings.get_session", session)
    monkeypatch.setattr("codemie.service.codeminions.assistant_settings.load_user_by_id", load_user)
    return loads


def _request(integrations=(), setup_integrations=None, skip=True, **fields):
    return AssistantRequest(
        name="Minion",
        description="d",
        llm_model_type="gpt-4o",
        codeminion={
            "repositories": [REPO],
            "integrations": list(integrations),
            "setup_integrations": setup_integrations,
        },
        skip_integration_validation=skip,
        **fields,
    )


@contextlib.contextmanager
def _validation(skip: bool):
    """With validation on, the existing integration check finds nothing missing."""
    if skip:
        yield
        return
    with patch(f"{MGMT}._validate_assistant_integrations", return_value=MagicMock(has_missing_integrations=False)):
        yield


def _create(request):
    from codemie.rest_api.routers.assistant.management import create_assistant

    with (
        patch(f"{MGMT}.project_access_check"),
        patch(
            "codemie.service.llm.model_availability_service.ModelAvailabilityService.validate_model_for_asset_creation"
        ),
        patch(f"{MGMT}.ensure_application_exists"),
        patch(f"{MGMT}._save_new_assistant") as save,
        _validation(request.skip_integration_validation),
    ):
        response = create_assistant(request, user=SAVER)
    return response, save


def _stored(**fields) -> Assistant:
    values = {
        "id": "a1",
        "name": "Minion",
        "description": "d",
        "system_prompt": "",
        "llm_model_type": "gpt-4o",
        "project": "p1",
        "type": AssistantType.CODEMINION,
        "codeminion": CodeMinionConfig(repositories=[REPO]),
        **fields,
    }
    return Assistant(**values)


def _update(request, stored=None):
    from codemie.rest_api.routers.assistant.management import update_assistant

    repo = MagicMock()
    with (
        patch(f"{MGMT}.project_access_check"),
        patch(f"{MGMT}.get_assistant_by_id_or_raise", return_value=stored or _stored()),
        patch(f"{MGMT}.check_user_can_access_assistant"),
        patch(f"{MGMT}.AssistantShareService.ensure_no_personal_integration_if_shared"),
        patch(f"{MGMT}._validate_remote_entities_and_raise"),
        patch(f"{MGMT}.AssistantRepository", return_value=repo),
        patch(f"{MGMT}.category_service"),
        patch(f"{MGMT}._validate_updated_assistant_models"),
        patch(f"{MGMT}._track_assistant_management_metric"),
        patch(f"{MGMT}.GuardrailService.sync_guardrail_assignments_for_entity"),
        _validation(request.skip_integration_validation),
    ):
        response = update_assistant("a1", request, background_tasks=MagicMock(), user=SAVER)
    return response, repo


def _refusal(call) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as exc_info:
        call()
    assert exc_info.value.code == 422
    return exc_info.value


@pytest.mark.parametrize("skip", [True, False])
def test_create_refuses_unknown_and_foreign_ids_with_one_message(skip):
    unknown = _refusal(lambda: _create(_request(["mine", "missing"], skip=skip, project="p1")))
    foreign = _refusal(lambda: _create(_request(["mine", "theirs"], skip=skip, project="p1")))

    assert "codeminion.integrations[1]" in unknown.message
    assert (unknown.message, unknown.details) == (foreign.message, foreign.details)
    assert "missing" not in unknown.message and "theirs" not in foreign.message


def test_create_names_the_setup_integrations_list():
    error = _refusal(lambda: _create(_request(["mine"], setup_integrations=["mine", "proj", "theirs"], project="p1")))

    assert "codeminion.setup_integrations[2]" in error.message


def test_create_with_usable_settings_saves_and_loads_the_user_once(wiring):
    response, save = _create(_request(["mine", "proj"], setup_integrations=["proj"], project="p1"))

    save.assert_called_once()
    assert response.message == "Specified assistant saved"
    assert wiring == ["u1"]


def test_create_refuses_a_project_setting_of_another_project():
    error = _refusal(lambda: _create(_request(["proj"], project="p2")))

    assert "codeminion.integrations[0]" in error.message


@pytest.mark.parametrize("skip", [True, False])
def test_update_refuses_unknown_and_foreign_ids_with_one_message(skip):
    unknown = _refusal(lambda: _update(_request(["missing"], skip=skip)))
    foreign = _refusal(lambda: _update(_request(["theirs"], skip=skip)))

    assert "codeminion.integrations[0]" in unknown.message
    assert (unknown.message, unknown.details) == (foreign.message, foreign.details)


def test_update_without_project_checks_the_stored_project():
    request = _request(["proj"])
    assert "project" not in request.model_fields_set

    response, repo = _update(request)

    repo.update.assert_called_once()
    assert response.message == "Specified assistant updated"


def test_update_checks_the_requested_project():
    _refusal(lambda: _update(_request(["proj"], project="p2")))


def test_update_checks_the_stored_config_when_the_request_omits_it():
    request = AssistantRequest(name="Renamed", skip_integration_validation=True)
    stored = _stored(codeminion=CodeMinionConfig(repositories=[REPO], integrations=["theirs"]))

    error = _refusal(lambda: _update(request, stored))

    assert "codeminion.integrations[0]" in error.message


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("system_prompt", "system_prompt is required when type is Codemie"),
        ("llm_model_type", "llm_model_type is required when type is Codemie"),
    ],
)
def test_update_of_a_codemie_row_losing_a_required_field_answers_422(field, message):
    stored = _stored(type=AssistantType.CODEMIE, codeminion=None, system_prompt="sp")
    request = AssistantRequest(name="Plain", skip_integration_validation=True, **{field: None})

    with pytest.raises(RequestValidationError, match=message):
        _update(request, stored)


def _codemie_row(**fields) -> Assistant:
    return _stored(type=AssistantType.CODEMIE, codeminion=None, system_prompt="sp", **fields)


def _becomes_codeminion() -> AssistantRequest:
    return _request(project="p1")


@pytest.mark.parametrize(
    "listed",
    [
        {"is_global": True},
        {"marketplace_status": "PENDING_REVIEW"},
        {"marketplace_status": "APPROVED"},
    ],
    ids=["public", "pending-review", "approved"],
)
def test_update_of_a_listed_assistant_into_a_codeminion_is_refused_and_saves_nothing(listed):
    stored = _codemie_row(**listed)

    with patch.object(Assistant, "update") as row_update:
        with pytest.raises(ExtendedHTTPException) as exc_info:
            _update(_becomes_codeminion(), stored)

    assert exc_info.value.code == 400
    assert exc_info.value.details == {"reason": "codeminion_not_publishable", "assistant_id": "a1"}
    row_update.assert_not_called()


def test_update_of_a_listed_assistant_into_a_codeminion_does_not_persist_through_the_repository():
    repo = MagicMock()
    with patch(f"{MGMT}.AssistantRepository", return_value=repo):
        with pytest.raises(ExtendedHTTPException):
            _update(_becomes_codeminion(), _codemie_row(is_global=True))

    repo.update.assert_not_called()


def test_update_of_a_private_never_published_assistant_may_become_a_codeminion():
    stored = _codemie_row()

    with patch.object(Assistant, "update"):
        response, _ = _update(_becomes_codeminion(), stored)

    assert response.message == "Specified assistant updated"


def test_update_with_codeminion_and_no_system_prompt_keeps_the_stored_prompt():
    stored = _stored(system_prompt="keep me")
    request = _request(project="p1")
    assert "system_prompt" not in request.model_fields_set

    _update(request, stored)

    assert stored.system_prompt == "keep me"


def _explicit_codeminion(**fields) -> AssistantRequest:
    return AssistantRequest(
        name="Minion",
        description="d",
        llm_model_type="gpt-4o",
        type="codeminion",
        skip_integration_validation=True,
        **fields,
    )


def test_create_with_explicit_codeminion_type_and_no_config_answers_422():
    with pytest.raises(RequestValidationError, match="codeminion is required when type is CodeMinion"):
        _create(_explicit_codeminion(project="p1"))


def test_update_of_a_codemie_row_into_explicit_codeminion_type_without_config_answers_422():
    with patch.object(Assistant, "update") as row_update:
        with pytest.raises(RequestValidationError, match="codeminion is required when type is CodeMinion"):
            _update(_explicit_codeminion(), _codemie_row())

    row_update.assert_not_called()


def test_update_of_a_codeminion_row_with_explicit_type_keeps_the_stored_config():
    stored = _stored()

    response, _ = _update(_explicit_codeminion(), stored)

    assert response.message == "Specified assistant updated"
    assert stored.codeminion == CodeMinionConfig(repositories=[REPO])


_PLUGIN = {"marketplace": "https://example.com/org/market", "plugin": "p1"}


def test_update_that_sends_the_codeminion_object_replaces_plugins_as_a_whole():
    stored = _stored(codeminion=CodeMinionConfig(repositories=[REPO], plugins=[_PLUGIN]))
    request = _request(project="p1")
    assert request.codeminion.plugins == []

    stored._map_assistant_request(request)

    assert stored.codeminion.plugins == []


def test_update_that_omits_the_codeminion_object_keeps_the_plugins():
    stored = _stored(codeminion=CodeMinionConfig(repositories=[REPO], plugins=[_PLUGIN]))
    request = AssistantRequest(name="Minion", description="d", llm_model_type="gpt-4o", project="p1")
    assert "codeminion" not in request.model_fields_set

    stored._map_assistant_request(request)

    assert [p.model_dump() for p in stored.codeminion.plugins] == [_PLUGIN]


def _public_hosts(host: str = "gitlab.reserved.example") -> PublicHostGroups:
    """Customer-config public host groups with one group holding `host`."""
    return PublicHostGroups.of([("reserved", [host])])


def test_create_refuses_two_integrations_at_one_address_naming_both_by_alias():
    error = _refusal(lambda: _create(_request(["mine", "mine-again"], project="p1")))

    assert error.message == MINE_CLASH


def test_create_refuses_two_integrations_across_the_two_lists_at_one_address():
    error = _refusal(lambda: _create(_request(["mine"], setup_integrations=["mine-again"], project="p1")))

    assert error.message == MINE_CLASH


def test_the_restore_check_gives_the_same_clash_message_as_a_save():
    config = CodeMinionConfig(repositories=[REPO], integrations=["mine", "mine-again"])

    error = _refusal(lambda: check_assistant_codeminion_settings(_stored(codeminion=config), SAVER, "p1"))

    assert error.message == MINE_CLASH


def test_the_clash_log_line_names_the_settings_by_id():
    with patch(f"{SETTINGS}.logger") as log:
        _refusal(lambda: _create(_request(["mine", "mine-again"], project="p1")))

    log.info.assert_called_once_with(
        "Integration gateway address claimed twice: first=mine second=mine-again address=gitlab.example.com/mine/"
    )


def test_the_same_setting_in_both_lists_is_no_clash():
    _, save = _create(_request(["mine"], setup_integrations=["mine"], project="p1"))

    save.assert_called_once()


def test_create_refuses_two_github_organisations_naming_the_shared_api_address():
    error = _refusal(lambda: _create(_request(["gh-acme", "gh-other"], project="p1")))

    # `gh-acme` has no alias, so it is named by id.
    assert error.message == (
        "Integration settings 'gh-acme' and 'github-other' share the gateway address 'api.github.com/'"
    )


def test_create_keeps_an_integration_under_a_public_host_and_logs_it():
    """The public host wins its whole host at the gateway: no 422, the setting is logged as not reached there."""
    with (
        patch(f"{SETTINGS}.customer_public_hosts", return_value=_public_hosts()),
        patch(f"{SETTINGS}.logger") as log,
    ):
        _, save = _create(_request(["reserved"], project="p1"))

    save.assert_called_once()
    [call] = log.warning.call_args_list
    assert "setting=reserved host=gitlab.reserved.example" in call.args[0]


def test_the_public_host_groups_are_read_on_every_check():
    with patch(f"{SETTINGS}.customer_public_hosts", return_value=_public_hosts("elsewhere.example")) as read:
        _create(_request(["mine"], project="p1"))
        _create(_request(["mine"], project="p1"))

    assert read.call_count == 2


def test_update_refuses_two_integrations_at_one_address():
    error = _refusal(lambda: _update(_request(["mine", "mine-again"])))

    assert error.message == MINE_CLASH


def test_plugins_do_not_change_the_setting_id_check():
    request = _request(integrations=["theirs"], project="p1")
    request.codeminion.plugins = [_PLUGIN]

    error = _refusal(lambda: _create(request))

    assert "codeminion.integrations[0]" in error.message


def test_create_keeps_conversation_starters_of_a_codeminion_assistant():
    """EPMCDME-19144: starters saved on a CodeMinion assistant are on the stored assistant a chat reads them from."""
    _, save = _create(_request(project="p1", conversation_starters=["Fix the failing test", "Summarize the diff"]))

    saved = save.call_args.args[0]
    assert saved.type == AssistantType.CODEMINION
    assert saved.conversation_starters == ["Fix the failing test", "Summarize the diff"]
