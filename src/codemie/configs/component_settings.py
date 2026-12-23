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

"""Shared reads of one component setting: the admin override snapshot and the customer config file."""

from collections.abc import Mapping


def override_setting(snapshot: Mapping[str, Mapping[str, object]], component_id: str, field: str) -> object:
    """The raw value of ``field`` of ``component_id`` in the override ``snapshot``, or None."""
    return snapshot.get(component_id, {}).get(field)


def yaml_setting(component_id: str, field: str) -> object:
    """The raw value of ``field`` in the customer config file's ``component_id``, or None."""
    from codemie.configs.customer_config import customer_config  # noqa: PLC0415  # customer_config imports public_hosts, which imports this module

    for component in customer_config.components:
        if component.id == component_id:
            return getattr(component.settings, field, None)
    return None
