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

"""Enterprise and customer-config seam for workflow checkpoint recovery."""

from codemie.enterprise import loader


def is_workflow_recovery_enabled() -> bool:
    """Recovery is off unless enterprise and the explicit feature are enabled."""
    if not loader.has_enterprise():
        return False

    from codemie.configs.customer_config import customer_config

    return bool(customer_config.is_feature_enabled("workflowRecovery"))
