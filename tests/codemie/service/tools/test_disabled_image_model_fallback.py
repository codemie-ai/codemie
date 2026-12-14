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

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from codemie.configs.llm_config import LLMModel, ModelStatus
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.tools import toolkit_settings_service as settings


@pytest.fixture
def image_models():
    models = {
        name: LLMModel(
            base_name=f"{name}-image",
            deployment_name=f"dep-{name}-image",
            enabled=True,
            supports_image_generation=True,
        )
        for name in ("request", "assistant", "global")
    }
    assistant = SimpleNamespace(image_generation_model="assistant-image")
    request = SimpleNamespace(image_generation_model="request-image", conversation_id="conversation-1")
    config = SimpleNamespace(
        IMAGE_GENERATION_MODEL="global-image",
        LLM_PROXY_ENABLED=True,
        LLM_PROXY_MODE="lite_llm",
        LITE_LLM_URL="https://proxy.example.test",
        LITE_LLM_APP_KEY="test-key",
        OPENAI_API_VERSION="test-version",
        LLM_PROXY_TIMEOUT=20,
        AZURE_OPENAI_URL="https://azure.example.test",
        AZURE_OPENAI_API_KEY="test-key",
    )
    with (
        patch.object(settings, "config", config),
        patch.object(llm_service, "get_all_llm_model_info", return_value=list(models.values())) as catalog,
    ):
        yield SimpleNamespace(models=models, assistant=assistant, request=request, config=config, catalog=catalog)


@pytest.mark.parametrize(
    "disabled,expected",
    [
        ((), "request-image"),
        (("request",), "assistant-image"),
        (("request", "assistant"), "global-image"),
        (("request", "assistant", "global"), None),
    ],
)
@pytest.mark.parametrize("request_name", ["request-image", "dep-request-image", " dep-request-image "])
def test_disabled_candidates_are_skipped_in_priority_order(image_models, disabled, expected, request_name):
    image_models.request.image_generation_model = request_name
    for name in disabled:
        image_models.models[name].status = ModelStatus.DISABLED

    result = settings.ToolkitSettingService._resolve_image_generation_model(
        image_models.assistant, image_models.request
    )

    assert result == (request_name if not disabled else expected)
    image_models.catalog.assert_called_once()


@pytest.mark.parametrize("source", ["request", "assistant", "global"])
@pytest.mark.parametrize("model_status", [ModelStatus.ENABLED, ModelStatus.DEPRECATED])
def test_existing_enabled_and_deprecated_selections_are_retained(image_models, source, model_status):
    image_models.models[source].status = model_status
    if source != "request":
        image_models.request.image_generation_model = None
    if source == "global":
        image_models.assistant.image_generation_model = None

    result = settings.ToolkitSettingService._resolve_image_generation_model(
        image_models.assistant, image_models.request
    )

    assert result == image_models.models[source].base_name


def test_disabled_assistant_alias_is_skipped(image_models):
    image_models.request.image_generation_model = None
    image_models.assistant.image_generation_model = " dep-assistant-image "
    image_models.models["assistant"].status = ModelStatus.DISABLED

    assert (
        settings.ToolkitSettingService._resolve_image_generation_model(image_models.assistant, image_models.request)
        == "global-image"
    )


def test_disabled_global_alias_is_not_used_as_last_resort(image_models):
    image_models.request.image_generation_model = None
    image_models.assistant.image_generation_model = None
    image_models.config.IMAGE_GENERATION_MODEL = "dep-global-image"
    image_models.models["global"].status = ModelStatus.DISABLED

    assert (
        settings.ToolkitSettingService._resolve_image_generation_model(image_models.assistant, image_models.request)
        is None
    )


def test_repeated_disabled_model_does_not_stop_fallback(image_models):
    image_models.models["request"].status = ModelStatus.DISABLED
    image_models.assistant.image_generation_model = "dep-request-image"

    assert (
        settings.ToolkitSettingService._resolve_image_generation_model(image_models.assistant, image_models.request)
        == "global-image"
    )


def test_legacy_model_outside_catalog_keeps_working(image_models):
    image_models.config.IMAGE_GENERATION_MODEL = "legacy-image-deployment"

    assert settings.ToolkitSettingService._resolve_image_generation_model() == "legacy-image-deployment"


def test_no_candidate_does_not_load_catalog(image_models):
    image_models.config.IMAGE_GENERATION_MODEL = " "

    assert settings.ToolkitSettingService._resolve_image_generation_model() is None
    image_models.catalog.assert_not_called()


GENERATOR_PATHS = [
    ("_build_image_generator", "proxy"),
    ("_build_image_generator", "azure"),
    ("_build_image_generator", "chat"),
    ("_build_workspace_image_generator", "proxy"),
    ("_build_workspace_image_generator", "azure"),
]


@pytest.fixture
def generator_factories():
    with (
        patch("codemie_tools.data_management.file_system.image_generator.LiteLLMImageGenerator") as image,
        patch("codemie_tools.data_management.file_system.image_generator.ChatModelImageGenerator") as chat,
        patch.object(settings, "get_llm_by_credentials", return_value=Mock()) as llm,
    ):
        yield image, chat, llm


def configure_provider(config, provider):
    config.LLM_PROXY_ENABLED = provider == "proxy"
    if provider == "chat":
        config.AZURE_OPENAI_URL = None
        config.AZURE_OPENAI_API_KEY = None


@pytest.mark.parametrize("builder,provider", GENERATOR_PATHS)
def test_every_generator_receives_image_fallback(image_models, generator_factories, builder, provider):
    image, chat, llm = generator_factories
    configure_provider(image_models.config, provider)
    image_models.models["request"].status = ModelStatus.DISABLED

    result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)

    if provider == "chat":
        assert result is chat.return_value
        assert chat.call_args.kwargs["model_id"] == "assistant-image"
        llm.assert_called_once_with(llm_model="assistant-image", request_id=None)
        image.assert_not_called()
    else:
        assert result is image.return_value
        assert image.call_args.args[0].model_id == "assistant-image"
        llm.assert_not_called()
        chat.assert_not_called()


@pytest.mark.parametrize("builder,provider", GENERATOR_PATHS)
def test_no_generator_or_provider_call_when_every_candidate_disabled(
    image_models,
    generator_factories,
    builder,
    provider,
):
    configure_provider(image_models.config, provider)
    for model in image_models.models.values():
        model.status = ModelStatus.DISABLED

    assert getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request) is None
    for factory in generator_factories:
        factory.assert_not_called()


def test_workspace_image_tool_not_created_without_usable_candidate(image_models, generator_factories):
    for model in image_models.models.values():
        model.status = ModelStatus.DISABLED

    result = settings.ToolkitSettingService.get_workspace_image_generation_tool(
        image_models.assistant, Mock(), image_models.request
    )

    assert result is None
    for factory in generator_factories:
        factory.assert_not_called()


def test_disabling_model_affects_next_generator_construction(image_models, generator_factories):
    image, _, _ = generator_factories
    settings.ToolkitSettingService._build_workspace_image_generator(image_models.assistant, image_models.request)
    assert image.call_args.args[0].model_id == "request-image"

    image_models.models["request"].status = ModelStatus.DISABLED
    settings.ToolkitSettingService._build_workspace_image_generator(image_models.assistant, image_models.request)

    assert image.call_args.args[0].model_id == "assistant-image"


def test_retired_image_model_is_skipped(image_models):
    image_models.models["request"].status = ModelStatus.RETIRED

    result = settings.ToolkitSettingService._resolve_image_generation_model(
        image_models.assistant, image_models.request
    )

    assert result == "assistant-image"


IMAGE_BUILDERS = ["_build_image_generator", "_build_workspace_image_generator"]


@pytest.fixture
def strict_proxy():
    from codemie.configs import config as real_config

    with (
        patch.object(real_config, "LLM_PROXY_STRICT", True),
        patch.object(real_config, "LLM_PROXY_ENABLED", True),
        patch.object(real_config, "LLM_PROXY_MODE", "lite_llm"),
        patch.object(real_config, "LITE_LLM_URL", "https://litellm.example.test"),
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True),
    ):
        yield


@pytest.fixture
def azure_client():
    with patch("codemie_tools.data_management.file_system.image_generator.AzureOpenAI") as client:
        yield client


def _user_route_params():
    from codemie.enterprise.litellm.image_client import LiteLLMImageParams

    return LiteLLMImageParams(
        api_base="https://litellm.example.test", api_key="user-key", headers={"x-litellm-customer-id": "jdoe"}
    )


@pytest.fixture
def request_identity():
    from codemie.configs.logger import current_username, logging_user_id
    from codemie.core.dependecies import litellm_context
    from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

    context = LiteLLMContext(credentials=LiteLLMCredentials(api_key="user-key"), current_project="proj")
    tokens = (litellm_context.set(context), current_username.set("jdoe"), logging_user_id.set("u-1"))
    try:
        yield context
    finally:
        litellm_context.reset(tokens[0])
        current_username.reset(tokens[1])
        logging_user_id.reset(tokens[2])


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_generator_uses_user_route(image_models, strict_proxy, azure_client, request_identity, builder):
    from codemie.core.dependecies import litellm_context

    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.rest_api.security.user_context.get_current_user", return_value=None),
        patch("codemie.enterprise.litellm.get_litellm_image_params", return_value=_user_route_params()) as params,
    ):
        result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)

        assert result.model_id == "request-image"
        # Building the toolkit resolves no key, budget or member setup: that waits for an image call.
        params.assert_not_called()
        azure_client.assert_not_called()

        # The image call may run where the request context is gone; it uses the identity read at build time.
        token = litellm_context.set(None)
        try:
            result.generate("a cat")
            result.generate("a dog")
        finally:
            litellm_context.reset(token)

    params.assert_called_once()
    assert params.call_args.args[0] is image_models.models["request"]
    # The request's LiteLLM context, username and user id reach the route: key and budget attribution.
    image_context = params.call_args.args[1]
    assert image_context.credentials == request_identity.credentials
    assert image_context.current_project == request_identity.current_project
    assert params.call_args.args[2:] == ("jdoe", "u-1")
    azure_client.assert_called_once()
    kwargs = azure_client.call_args.kwargs
    assert kwargs["azure_endpoint"] == "https://litellm.example.test"
    assert kwargs["api_key"] == "user-key"
    assert kwargs["default_headers"] == {"x-litellm-customer-id": "jdoe"}
    assert image_models.config.AZURE_OPENAI_API_KEY not in [c.kwargs["api_key"] for c in azure_client.call_args_list]


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_generator_raises_when_litellm_not_configured(image_models, strict_proxy, azure_client, builder):
    from codemie.core.exceptions import DirectProviderDisabledError

    with (
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=False),
        patch("codemie.enterprise.litellm.get_litellm_image_params") as params,
        pytest.raises(DirectProviderDisabledError) as exc_info,
    ):
        getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)

    assert exc_info.value.code == 503
    params.assert_not_called()
    azure_client.assert_not_called()


@pytest.mark.parametrize(
    ("setting", "value", "litellm_enabled", "reason", "fix"),
    [
        ("LLM_PROXY_ENABLED", False, False, "LLM_PROXY_ENABLED is off", "Set LLM_PROXY_ENABLED=true."),
        ("LLM_PROXY_ENABLED", True, False, "no enterprise LiteLLM package", "enterprise LiteLLM package"),
        ("LLM_PROXY_MODE", "internal", True, "LLM_PROXY_MODE is 'internal'", "Set LLM_PROXY_MODE=lite_llm."),
        ("LITE_LLM_URL", "", True, "LITE_LLM_URL is not set", "Set LITE_LLM_URL"),
    ],
)
def test_strict_image_generator_error_names_the_missing_setting(
    image_models, strict_proxy, azure_client, setting, value, litellm_enabled, reason, fix
):
    from codemie.core.exceptions import DirectProviderDisabledError

    with (
        patch.object(image_models.config, setting, value),
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=litellm_enabled),
        pytest.raises(DirectProviderDisabledError) as exc_info,
    ):
        settings.ToolkitSettingService._build_image_generator(image_models.assistant, image_models.request)

    assert reason in exc_info.value.details
    assert fix in exc_info.value.help
    azure_client.assert_not_called()


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_call_fails_alone_when_route_unavailable(image_models, strict_proxy, azure_client, builder):
    from codemie.core.exceptions import DirectProviderDisabledError

    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.enterprise.litellm.get_litellm_image_params", return_value=None),
    ):
        result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)
        with pytest.raises(DirectProviderDisabledError) as exc_info:
            result.generate("a cat")

    assert exc_info.value.code == 503
    azure_client.assert_not_called()


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_setup_error_stays_in_image_call(image_models, strict_proxy, azure_client, builder):
    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.enterprise.litellm.get_litellm_image_params", side_effect=TimeoutError("member setup")),
    ):
        result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)
        with pytest.raises(TimeoutError):
            result.generate("a cat")

    azure_client.assert_not_called()


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_model_not_in_catalog(image_models, strict_proxy, azure_client, builder):
    from codemie.core.exceptions import ModelNotAllowedException

    image_models.request.image_generation_model = "legacy-image-deployment"
    with (
        patch.object(
            llm_service,
            "get_model_details",
            side_effect=ModelNotAllowedException("legacy-image-deployment", details="not in catalog"),
        ),
        patch("codemie.enterprise.litellm.get_litellm_image_params", return_value=_user_route_params()) as params,
    ):
        result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)
        result.generate("a cat")

    assert result.model_id == "legacy-image-deployment"
    details = params.call_args.args[0]
    assert isinstance(details, LLMModel)
    assert details.base_name == "legacy-image-deployment"
    assert details.deployment_name == "legacy-image-deployment"


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_azure_image_branch_warns_when_not_strict(image_models, azure_client, caplog, builder):
    import logging

    configure_provider(image_models.config, "azure")
    codemie_logger = logging.getLogger("codemie")
    codemie_logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING)
    try:
        getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)
    finally:
        codemie_logger.removeHandler(caplog.handler)

    records = [r for r in caplog.records if getattr(r, "purpose", None) == "image_generation"]
    assert len(records) == 1
    assert records[0].provider == "azure_openai"
    assert records[0].model == "request-image"


@pytest.fixture
def litellm_unavailable(image_models, strict_proxy):
    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=False),
    ):
        yield


def test_strict_workspace_image_tool_absent_when_litellm_unavailable(image_models, litellm_unavailable, azure_client):
    result = settings.ToolkitSettingService.get_workspace_image_generation_tool(
        image_models.assistant, Mock(), image_models.request
    )

    assert result is None
    azure_client.assert_not_called()


def test_strict_workspace_toolkit_builds_without_image_generator(image_models, litellm_unavailable):
    with patch.object(settings, "AgentWorkspaceToolkit") as toolkit:
        settings.ToolkitSettingService.get_agent_workspace_toolkit(
            image_models.assistant, "proj", Mock(), "gpt-4.1", "req-1", request=image_models.request
        )

    assert toolkit.get_toolkit.call_args.kwargs["image_generator"] is None


def test_strict_file_system_toolkit_builds_without_image_generator(image_models, litellm_unavailable):
    assistant = SimpleNamespace(image_generation_model="assistant-image", context=None, id="a-1", project="proj")
    with (
        patch.object(settings, "FileSystemToolkit") as toolkit,
        patch.object(settings, "get_llm_by_credentials", return_value=Mock()),
        patch.object(settings, "FileRepositoryFactory"),
        patch.object(settings, "ArtifactPublisherService"),
        patch("codemie.service.settings.settings.SettingsService.get_file_system_config", return_value=None),
    ):
        settings.ToolkitSettingService.get_file_system_toolkit(assistant, "proj", Mock(id="u-1"), "gpt-4.1", "req-1")

    assert toolkit.get_toolkit.call_args.kwargs["image_generator"] is None


def test_strict_deferred_edit_forwards_keyword_options(image_models, strict_proxy, azure_client):
    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.enterprise.litellm.get_litellm_image_params", return_value=_user_route_params()),
    ):
        result = settings.ToolkitSettingService._build_workspace_image_generator(
            image_models.assistant, image_models.request
        )
        # The workspace tool passes every edit argument by keyword.
        result.edit(prompt="add a hat", image=b"png", mask=b"mask", size="1024x1024", output_format="png")

    request = azure_client.return_value.images.edit.call_args.kwargs
    assert request["prompt"] == "add a hat"
    assert request["size"] == "1024x1024"
    assert request["output_format"] == "png"
    assert request["mask"][0] == "mask.png"


@pytest.mark.parametrize("builder", IMAGE_BUILDERS)
def test_strict_image_budget_does_not_change_the_chat_context(
    image_models, strict_proxy, azure_client, request_identity, builder
):
    def record_image_payer(_details, context, *_):
        # What the image budget resolver does: record its payer on the context it gets.
        context.current_project = "image-budget-project"
        context.budget_outcome_built = True
        return _user_route_params()

    with (
        patch.object(llm_service, "get_model_details", return_value=image_models.models["request"]),
        patch("codemie.enterprise.litellm.get_litellm_image_params", side_effect=record_image_payer) as params,
    ):
        result = getattr(settings.ToolkitSettingService, builder)(image_models.assistant, image_models.request)
        result.generate("a cat")

    assert params.call_args.args[1] is not request_identity
    assert request_identity.current_project == "proj"
    assert not request_identity.budget_outcome_built
