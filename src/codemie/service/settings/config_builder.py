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

"""Apply customer tool defaults to config models that declare them as data.

A config model names its customer-default keys in two class variables, so the model itself
never reads the customer config:

- ``CUSTOMER_DEFAULTS``: field name -> ``tool_defaults`` key, used as the field's value;
- ``CUSTOMER_PLACEHOLDERS``: field name -> ``tool_defaults`` key, shown as the UI placeholder.

``build_config`` builds instances and ``schema_with_defaults`` builds the UI schema; every site
that needs customer defaults goes through one of them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from codemie.configs.customer_config import customer_config

DEFAULTS_DECLARATIONS = frozenset({"CUSTOMER_DEFAULTS", "CUSTOMER_PLACEHOLDERS"})
"""Class-variable names that declare defaults; they are not config fields."""


def _customer_values(config_class: type, declaration: str) -> dict[str, Any]:
    """Field name -> customer value for one declaration, skipping keys the customer did not set."""
    tool_name = getattr(config_class, "TOOL_NAME", None)
    keys = getattr(config_class, declaration, None)
    if not isinstance(tool_name, str) or not isinstance(keys, Mapping) or not keys:
        return {}
    values = {}
    for field_name, key in keys.items():
        value = customer_config.get_tool_default(tool_name, key)
        if value:
            values[field_name] = value
    return values


def build_config[T](config_class: type[T], values: Mapping[str, Any] | None = None) -> T:
    """Build ``config_class`` from ``values``, filling keys they lack from the customer defaults."""
    merged = {**_customer_values(config_class, "CUSTOMER_DEFAULTS"), **(values or {})}
    return config_class(**merged)


def schema_with_defaults(config_class: type) -> dict[str, Any]:
    """``model_json_schema()`` with the customer defaults and placeholders patched into its properties."""
    schema = config_class.model_json_schema()
    properties = schema.get("properties", {})
    for attr, declaration in (("default", "CUSTOMER_DEFAULTS"), ("placeholder", "CUSTOMER_PLACEHOLDERS")):
        for field_name, value in _customer_values(config_class, declaration).items():
            if field_name in properties:
                properties[field_name][attr] = value
    return schema
