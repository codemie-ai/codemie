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

"""LastModelMessageCallback keeps the last chat message the model returned (EPMCDME-17344)."""

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, Generation, LLMResult

from codemie.agents.callbacks.last_model_message_callback import LastModelMessageCallback


def test_keeps_nothing_before_any_model_call():
    assert LastModelMessageCallback().last_message is None


def test_keeps_the_last_message_of_the_last_model_call():
    callback = LastModelMessageCallback()
    first = AIMessage(content="first")
    last = AIMessage(content="last")

    callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=first)]]))
    callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=first), ChatGeneration(message=last)]]))

    assert callback.last_message is last


def test_text_completion_without_a_message_keeps_the_earlier_message():
    callback = LastModelMessageCallback()
    kept = AIMessage(content="kept")
    callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=kept)]]))

    callback.on_llm_end(LLMResult(generations=[[Generation(text="plain completion")]]))

    assert callback.last_message is kept


def test_empty_result_is_ignored():
    callback = LastModelMessageCallback()

    callback.on_llm_end(LLMResult(generations=[]))

    assert callback.last_message is None
