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

# Stand only: arm64 stand-ins for codemie/codemie-base-python:3.12.12-debian-{builder,runtime}, which are published for
# amd64 alone. Same base (python 3.12.12 on Debian 13), paths, user and environment as `docker history` shows for them;
# apt versions unpinned (the stand is not a release). Built as codemie/codemie-base-python:3.12.12-stand-debian-<t>,
# so the backend's Dockerfile builds unchanged with --build-arg PYTHON_VERSION=3.12.12-stand. Built by
# the backend component (component.sh) for the cluster's architecture in the tooling environment.
FROM python:3.12.12-slim-trixie AS common
ENV PYTHONPATH=/app/src POETRY_VERSION=2.3.3 POETRY_HOME=/opt/poetry POETRY_VIRTUALENVS_CREATE=false VIRTUAL_ENV=/venv
ENV PATH=/opt/poetry/bin:/venv/bin:$PATH
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl freetds-bin unixodbc && rm -rf /var/lib/apt/lists/*

FROM common AS builder
RUN apt-get update && apt-get install -y --no-install-recommends libimage-exiftool-perl gcc libc6-dev freetds-dev \
    unixodbc-dev && rm -rf /var/lib/apt/lists/*
RUN python -m venv "$VIRTUAL_ENV"
RUN curl -sSL https://install.python-poetry.org | python - \
    && poetry self add jaraco.context@6.1.0 wheel@0.46.2 certifi@2026.10.19 virtualenv@21.14.13

FROM common AS runtime
ENV PYTHONUNBUFFERED=1 SUFFIX=/ TIKTOKEN_CACHE_DIR=/home/codemie/.cache/tiktoken
RUN groupadd --gid 1001 codemie && useradd --uid 1001 --gid 1001 --shell /bin/bash --create-home codemie \
    && chown codemie:codemie /app
RUN apt-get update && apt-get install -y --no-install-recommends libpango1.0-dev git procps libsqlite3-0 subversion \
    openssl && rm -rf /var/lib/apt/lists/*
COPY --from=builder --chown=codemie:codemie /opt/poetry /opt/poetry
USER codemie
RUN mkdir -p "$TIKTOKEN_CACHE_DIR" && curl -sSfL https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken \
    > "$TIKTOKEN_CACHE_DIR/$(python -c "import hashlib; print(hashlib.sha1('https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken'.encode()).hexdigest())")"
