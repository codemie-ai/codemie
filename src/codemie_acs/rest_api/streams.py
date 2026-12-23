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

from __future__ import annotations

from typing import TYPE_CHECKING

from codemie.configs.logger import logger

if TYPE_CHECKING:
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import APIRoute, APIWebSocketRoute

_STREAMS_ATTRIBUTE = "_acs_streams"


class AcsForm:
    stream: bool = False


def _dependant_streams(dependant: Dependant) -> bool:
    return any(
        (isinstance(dependency.call, AcsForm) and dependency.call.stream) or _dependant_streams(dependency)
        for dependency in dependant.dependencies
    )


def route_streams(route: APIRoute | APIWebSocketRoute | None) -> bool:
    if route is None:
        return False
    try:
        cached = getattr(route, _STREAMS_ATTRIBUTE, None)
        if cached is not None:
            return cached is True
        streams = _dependant_streams(route.dependant)
        setattr(route, _STREAMS_ATTRIBUTE, streams)
        return streams
    except Exception:
        logger.error(f"acs_stream_scan_failed: route={getattr(route, 'path', None)}, domain=acs", exc_info=True)
        return False
