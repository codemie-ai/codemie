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


from codemie.service.codeminions.integration_names import integration_name


def test_integration_name_prefers_alias_then_setting_id():
    assert integration_name({"integration": "s1"}, {"s1": "GitHub work"}) == "GitHub work"
    assert integration_name({"integration": "s1"}, {"s1": None}) == "s1"
    assert integration_name({"integration": "s1"}, {}) == "s1"
    assert integration_name({}, {"s1": "x"}) is None
    assert integration_name({"integration": 5}, {}) is None
    assert integration_name({"integration": ""}, {}) is None
