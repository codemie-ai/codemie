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

from unittest.mock import patch

from codemie.workflows.nodes import context_resolution_log
from codemie.workflows.nodes.context_resolution_log import analyze_template


def test_analysis_of_the_same_task_is_parsed_once():
    analyze_template.cache_clear()

    with patch.object(
        context_resolution_log, "extract_context_names", wraps=context_resolution_log.extract_context_names
    ) as extract:
        first = analyze_template("Hello {{ name }}")
        second = analyze_template("Hello {{ name }}")

    assert first == second and first.names == ("name",)
    assert extract.call_count == 1
