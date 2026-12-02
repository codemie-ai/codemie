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

from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult


class LastModelMessageCallback(BaseCallbackHandler):
    """Keeps the last chat message the model returned, so an empty answer can be described (EPMCDME-17344)."""

    def __init__(self) -> None:
        super().__init__()
        self.last_message: BaseMessage | None = None

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:  # noqa: ARG002  # LangChain callback signature
        for generations in reversed(response.generations or []):
            for generation in reversed(generations):
                message = getattr(generation, "message", None)
                if isinstance(message, BaseMessage):
                    self.last_message = message
                    return
