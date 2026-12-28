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

"""The model of a CodeMinion chat (EPMCDME-19144): what the next turn would use, and when two names are one model.

The chat's own pick is its ``Conversation.llm_model``, written only after a send that named it was delivered. Every
message carries the model (the pick, else the assistant's default as the user may run it in the assistant's project).
The default is never written as the chat's pick.
"""

from __future__ import annotations

from typing import Any

from codemie.service.conversation.turn_senders import ModelReport
from codemie.service.llm.model_availability_service import catalog_base_name


def same_model(a: str | None, b: str | None) -> bool:
    """Whether two model names are one catalog model (by its base or deployment name)."""
    return a == b or (a is not None and b is not None and catalog_base_name(a) == catalog_base_name(b))


def effective_model(
    assistant: Any,
    stored: str | None,
    user: Any,
) -> ModelReport:
    """The model the next turn of the chat would use: the stored pick, else the assistant's default through the user's
    override or the project's policy, or for a cohort-limited user through whichever of override, project list or
    cohort decides. When the default is refused, it is the assistant's own model name."""
    from codemie.service.assistant_service import AssistantService  # noqa: PLC0415  # heavy, lazy

    try:
        return ModelReport(stored or AssistantService.resolve_default_model(assistant, user))
    except Exception:  # noqa: BLE001
        return ModelReport(stored or getattr(assistant, "llm_model_type", None))
