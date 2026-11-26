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


from codemie.core.models import AssistantChatRequest


def test_context_override_defaults_to_none():
    assert AssistantChatRequest(text="x").context_override is None


def test_context_override_snake_case_name():
    request = AssistantChatRequest(text="x", context_override=["a"])
    assert request.context_override == ["a"]


def test_context_override_camel_case_alias():
    request = AssistantChatRequest.model_validate({"text": "x", "contextOverride": ["a"]})
    assert request.context_override == ["a"]


def test_context_override_empty_list_is_kept():
    request = AssistantChatRequest(text="x", context_override=[])
    assert request.context_override == []
