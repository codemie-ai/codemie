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

"""The one meaning of "CodeMinions off".

The flag is read through customer_config.is_feature_enabled; this is the only place that does it.

* The flag comes from customer config loaded once at import. It is not runtime config, so "off" takes effect at
  process start.
* The admin API answers 404 and the reconciler skips its pass.
* The owner is not started (``_start_codeminions_owner`` in ``rest_api/main.py``): the pod claims, renews and polls
  nothing, and leases held by a previous process expire after one TTL.
* Sandboxes are not touched: they keep running and billing. Cleanup and re-suspension resume when a process starts
  with the flag on.

Callers use ``feature.codeminions_enabled()`` through the module, so one patch flips every reader.
"""

from __future__ import annotations

from codemie.configs.customer_config import customer_config

# Component `features:codeminions`; env FEATURE_CODEMINIONS overrides it.
FEATURE = "codeminions"


def codeminions_enabled() -> bool:
    return customer_config.is_feature_enabled(FEATURE)
