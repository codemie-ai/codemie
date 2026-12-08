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

"""The registry: config class → ``IntegrationApi`` factory, behind the URL and host rules.

The default registry gets the built-in Apis (``codemie_integrations.apis``) on the first module-level ``api_for``;
``ApiRegistry()`` instances start empty. Choosing the config class from a stored setting is the resolver's job, not
the registry's.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from codemie_integrations.api import IntegrationApi
from codemie_integrations.config import CodeMieToolConfig
from codemie_integrations.values import Refusal, parse_base_url

ApiFactory = Callable[..., IntegrationApi]
"""``factory(config, **options)``: the options are the Api's keyword arguments (``token_name`` for the git Apis)."""


class ApiRegistry:
    """Builds an Api from a config, keyed by the config's class (the nearest registered base class wins)."""

    def __init__(self) -> None:
        self._factories: dict[type[CodeMieToolConfig], ApiFactory] = {}

    def register(self, config_cls: type[CodeMieToolConfig], factory: ApiFactory) -> None:
        """Register the Api factory of a config class; registering it again with the same factory is a no-op."""
        existing = self._factories.get(config_cls)
        if existing is not None and existing is not factory:
            raise ValueError(f"{config_cls.__name__} already has an Api factory")
        self._factories[config_cls] = factory

    def api_for(self, config: CodeMieToolConfig, **options: Any) -> IntegrationApi | Refusal:
        """The Api for the config, or why it is not served: an unregistered class, or a URL or host rule.

        ``options`` go to the factory as keyword arguments: data the Api needs that the config does not hold.
        """
        factory = self._factory_of(type(config))
        if factory is None:
            return Refusal("config type is not a supported integration")
        parsed = parse_base_url(getattr(config, "url", None))
        if isinstance(parsed, Refusal):
            return parsed
        return factory(config, **options)

    def _factory_of(self, config_cls: type) -> ApiFactory | None:
        return next((self._factories[cls] for cls in config_cls.__mro__ if cls in self._factories), None)


REGISTRY: Final = ApiRegistry()


def register(config_cls: type[CodeMieToolConfig], factory: ApiFactory) -> None:
    REGISTRY.register(config_cls, factory)


def api_for(config: CodeMieToolConfig, **options: Any) -> IntegrationApi | Refusal:
    """The Api for the config from the default registry, with the built-in Apis registered; see ``ApiRegistry``."""
    import codemie_integrations.apis  # noqa: F401, PLC0415 - registers the built-in Apis; lazy to avoid a cycle

    return REGISTRY.api_for(config, **options)
