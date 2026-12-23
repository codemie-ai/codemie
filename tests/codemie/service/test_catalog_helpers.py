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

import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from codemie.service import catalog_helpers

CATALOG = [
    SimpleNamespace(base_name="gpt-4o", deployment_name="gpt-4o-dep"),
    SimpleNamespace(base_name="claude", deployment_name=None),
]


def test_cohort_service_does_not_import_model_availability_service():
    code = (
        "import sys; import codemie.service.cohort.cohort_service; "
        "sys.exit(1 if 'codemie.service.llm.model_availability_service' in sys.modules else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_catalog_entry_matches_base_name_then_deployment_name():
    assert catalog_helpers.catalog_entry("gpt-4o", CATALOG) is CATALOG[0]
    assert catalog_helpers.catalog_entry("gpt-4o-dep", CATALOG) is CATALOG[0]
    assert catalog_helpers.catalog_entry("missing", CATALOG) is None


def test_model_aliases_and_base_name_use_the_catalog():
    with patch.object(
        catalog_helpers, "catalog_entry", side_effect=lambda m, c=None: CATALOG[0] if m == "gpt-4o-dep" else None
    ):
        assert catalog_helpers.model_aliases("gpt-4o-dep") == {"gpt-4o-dep", "gpt-4o"}
        assert catalog_helpers.model_aliases("router") == {"router"}
        assert catalog_helpers.catalog_base_name("gpt-4o-dep") == "gpt-4o"
        assert catalog_helpers.catalog_base_name("router") == "router"
        assert catalog_helpers.catalog_base_name(None) is None


def test_model_in_override():
    assert catalog_helpers.model_in_override(["a"], None, "a")
    assert not catalog_helpers.model_in_override(["a"], "b", None)


def test_model_availability_service_reexports_the_same_helpers():
    from codemie.service.llm import model_availability_service as mas

    assert mas.model_aliases is catalog_helpers.model_aliases
    assert mas.model_in_override is catalog_helpers.model_in_override
    assert mas.catalog_base_name is catalog_helpers.catalog_base_name
    assert mas._catalog_entry is catalog_helpers.catalog_entry
