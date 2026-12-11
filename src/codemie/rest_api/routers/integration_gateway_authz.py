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

"""Internal authorization endpoint of the integration gateway: edge wire -> core decide -> render -> wire.

The edge's wire rules live in the `WireAdapter` the wiring passes in (AR-7); this router only reads the request, its
method (the edge calls with the method the upstream runs, so every method is routed) and the body prefix up to its
cap. A body this router cut at its cap is partial whatever the adapter mapped (AR-18): an approval of what the admin
saw never covers a tail nobody saw. No auth dependency: the listener's mTLS is the caller
check. One core call per request; nothing is cached.
"""

from __future__ import annotations

from dataclasses import replace

from fastapi import APIRouter, Request, Response

from codemie.service.integration_gateway.decide import Decider
from codemie.service.integration_gateway.render import render
from codemie.service.integration_gateway.seams import WireAdapter

# The edge forwards an 8 KiB prefix; anything past this cap is never buffered and counts as a partial body.
MAX_BODY_BYTES = 64 * 1024
# The edge's HTTP extAuth calls with the original request method, so the route answers every method it may carry.
AUTHZ_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


async def _body_prefix(request: Request) -> tuple[bytes, bool]:
    """The body up to MAX_BODY_BYTES, and whether it was cut there."""
    buffer = bytearray()
    async for chunk in request.stream():
        buffer += chunk
        if len(buffer) > MAX_BODY_BYTES:
            return bytes(buffer[:MAX_BODY_BYTES]), True
    return bytes(buffer), False


def make_authz_router(decider: Decider, adapter: WireAdapter) -> APIRouter:
    router = APIRouter(tags=["integration-gateway"])

    @router.api_route("/v1/integration-gateway/authz", methods=AUTHZ_METHODS, include_in_schema=False)
    async def authz(request: Request) -> Response:
        # latin-1 maps every byte, so decoding never raises; the adapter only splits strings.
        headers = [(name.decode("latin-1"), value.decode("latin-1")) for name, value in request.headers.raw]
        body, cut = await _body_prefix(request)
        e5 = adapter.to_e5(headers, body, cut, request.method)
        if cut:
            e5 = replace(e5, body_complete=False)
        decision, _ = await decider.decide(e5)
        answer = adapter.to_wire(render(decision, e5.raw_path))
        response = Response(status_code=answer.status, content=answer.body, media_type=answer.content_type)
        for name, value in answer.headers:
            response.headers[name] = value
        return response

    return router
