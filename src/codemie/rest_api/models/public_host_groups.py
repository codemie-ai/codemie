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

"""What the CodeMinion form reads of the public host groups (customer config `public_host_groups`)."""

from __future__ import annotations

from pydantic import BaseModel


class PublicHostGroupView(BaseModel):
    """One public host group. `available` False marks an id a CodeMinion references that the config no longer holds:
    its `label` is the id and it has no hosts."""

    id: str
    label: str
    hosts: list[str]
    available: bool
