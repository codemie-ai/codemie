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


"""C73 classifier entry, kept for the tests and the C73 vectors until F25, and the shared smart-HTTP lookup.

`classify` delegates to the default registry's handler of the path class (`protocol_registry.PROTOCOLS`); a class with
no handler, None included, raises `KeyError`. The decider never calls it: it dispatches through its own registry.
`git_verdict` applies the git smart-HTTP rule shared with the datasource loader
(`codemie.service.git_http.smart_http_operation`) for the git smart-HTTP handler: a POST whose raw final segment has no
percent-escape and whose final segment is exactly `git-upload-pack` is a read, and exactly `git-receive-pack` a push.

`classify` works on the normalized remainder. Normalization decodes unreserved escapes (`%6B` becomes `k`), so the
caller passes `RawFacts(raw_had_escape=True)` when the raw final segment held an escape (`raw_final_escaped`).
"""

from __future__ import annotations

from codemie.service.git_http import smart_http_operation
from codemie.service.integration_gateway.catalogue import Override
from codemie.service.integration_gateway.protocol import READ_METHODS as _READ_METHODS
from codemie.service.integration_gateway.protocol import (
    Classification,
    ProtocolRequest,
    RawFacts,
    raw_final_escaped,
)

__all__ = ["_READ_METHODS", "Classification", "RawFacts", "classify", "git_verdict", "raw_final_escaped"]


def git_verdict(method: str, remainder: str, raw_had_escape: bool) -> Classification | None:
    """The shared smart-HTTP verdict (read or push), or None when it does not decide (an escape, another endpoint)."""
    if raw_had_escape:
        return None
    operation = smart_http_operation(method, remainder)
    return "push" if operation == "write" else operation


_NOTHING_HIDDEN = RawFacts()


def classify(
    method: str,
    remainder: str,
    path_class: str | None,
    overrides: tuple[Override, ...] = (),
    raw: RawFacts = _NOTHING_HIDDEN,
) -> Classification:
    """Classification of `method` on the normalized `remainder` (the path its path class was matched on)."""
    # kept for the existing tests; remove in F25
    from codemie.service.integration_gateway.protocol_registry import PROTOCOLS

    return PROTOCOLS.handlers[path_class].classify(ProtocolRequest(method, remainder, overrides=overrides, raw=raw))
