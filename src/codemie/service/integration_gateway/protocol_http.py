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


"""The HTTP protocol handler: reads by method or by a read override on a complete body, eager body bindings."""

from __future__ import annotations

from typing import Any

from codemie.service.integration_gateway.approvals import BodyBinding, PartialBodyBinding
from codemie.service.integration_gateway.protocol import (
    READ_METHODS,
    Classification,
    HandlerDefaults,
    ProtocolRequest,
    classified,
    generic_preview,
    override_read,
    write_binding,
)


class HttpHandler(HandlerDefaults):
    """A method in `READ_METHODS` is a read; an override read with a complete body is a read; anything else a write.

    The binding is eager, so `gate` sees a partial body before it checks the write mode.
    """

    def classify(self, request: ProtocolRequest) -> Classification:
        operation = classified(request)
        if operation is not None:
            return operation
        return "read" if request.method in READ_METHODS or override_read(request) else "write"

    def binding(self, request: ProtocolRequest, classification: Classification) -> BodyBinding | PartialBodyBinding:
        return write_binding(request, classification)

    # Protocol signature
    def preview(self, request: ProtocolRequest, classification: Classification | None) -> dict[str, Any]:  # noqa: ARG002  # NOSONAR(S1172)
        return generic_preview(request)


HTTP = HttpHandler()
