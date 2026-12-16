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

# Local multi-pod stack only (docker-compose.multipod.yml).
# Adds codemie-enterprise from the gitbud pin in poetry.lock on top of the OSS image
# (repo Dockerfile built with INSTALL_ENTERPRISE=false, tagged codemie-mp-base:local).
# The gitbud token comes in as a BuildKit secret. It reaches git only through
# GIT_CONFIG_* env vars of this one RUN, so it is not stored in a layer or in git config.

ARG BASE_IMAGE=codemie-mp-base:local
FROM ${BASE_IMAGE}

WORKDIR /app

# Poetry clones git dependencies with dulwich by default, which ignores GIT_CONFIG_*.
# POETRY_EXPERIMENTAL_SYSTEM_GIT_CLIENT=true makes it use the git binary, which reads them.
RUN --mount=type=secret,id=gitbud_token,required=true,uid=1001 \
    TOKEN="$(cat /run/secrets/gitbud_token)"; \
    if [ -z "$TOKEN" ]; then echo "gitbud_token secret is empty" >&2; exit 1; fi; \
    GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0="url.https://oauth2:${TOKEN}@gitbud.epam.com/.insteadOf" \
    GIT_CONFIG_VALUE_0="https://gitbud.epam.com/" \
    GIT_TERMINAL_PROMPT=0 \
    POETRY_EXPERIMENTAL_SYSTEM_GIT_CLIENT=true \
    POETRY_CACHE_DIR=/tmp/pc \
    poetry install --only main -E enterprise --no-root; \
    status=$?; \
    rm -rf /tmp/pc; \
    exit $status
