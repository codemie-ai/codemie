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
"""Update-request fields the IaC datasource export deliberately does not carry, shared by both guard test files."""

EMBEDDING_MODEL_NOT_EXPORTED = {"embedding_model"}
# codemie-sdk-python and the codemie-cdk specs have no `embedding_model` for these datasource types yet, so the envelope
# schema rejects it. Drop a type once they carry it and the exporter exports the field (tracked in a follow-up ticket).
# Xray and Git FAQ already export it.
EMBEDDING_MODEL_NOT_EXPORTED_TYPES = {
    "confluence",
    "jira",
    "azure_devops_wiki",
    "azure_devops_work_item",
    "xwiki",
    "google",
}
