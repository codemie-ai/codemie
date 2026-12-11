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

"""Provider selection: the value of CODEMINIONS_SANDBOX_PROVIDER names a provider handle.

The empty value means the default provider, so Config never names one.
"""

from __future__ import annotations

from codemie.service.codeminions.sandbox.handle import ProviderHandle
from codemie.service.codeminions.sandbox.identity import SandboxIdentityVerifier
from codemie.service.codeminions.sandbox.substrate.provider import SUBSTRATE

DEFAULT_PROVIDER = "substrate"
_HANDLES: dict[str, ProviderHandle] = {DEFAULT_PROVIDER: SUBSTRATE}


def resolve(name: str) -> ProviderHandle | None:
    """The handle the setting names (empty: the default), or None when it names no known provider.

    Case and surrounding blanks do not matter."""
    return _HANDLES.get(name.strip().lower() or DEFAULT_PROVIDER)


def identity_verifier(name: str) -> SandboxIdentityVerifier | None:
    """The identity verifier of the provider the setting names (as `resolve`), or None if unknown."""
    handle = resolve(name)
    return handle.identity_verifier() if handle is not None else None
