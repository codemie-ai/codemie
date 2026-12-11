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

"""Typed errors of the sandbox port."""

from __future__ import annotations


class SandboxError(Exception):
    """Base of every sandbox port error."""


class NotFound(SandboxError):
    """The named actor or snapshot does not exist."""


class AlreadyExists(SandboxError):
    """The name is already taken."""


class InvalidState(SandboxError):
    """The operation is not valid in the actor's current state."""


class SnapshotNotUsable(SandboxError):
    """The snapshot cannot be used to create an actor."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class OutcomeUnknown(SandboxError):
    """The call may or may not have taken effect; reconcile by name."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class ProviderUnavailable(SandboxError):
    """The provider could not be reached or is not ready."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ProviderAuth(SandboxError):
    """The provider rejected our credentials."""


class ProviderError(SandboxError):
    """Any other provider failure."""
