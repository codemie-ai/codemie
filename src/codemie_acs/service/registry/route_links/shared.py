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

from http import HTTPMethod
from typing import Final

from codemie_acs.service.registry.entries import OperationKey, RouteLink
from codemie_acs.service.registry.operations import operation_key
from codemie_acs.vocabulary import ObjectType


def publish(object_type: ObjectType) -> OperationKey:
    return OperationKey("marketplace.publish", object_type)


def links(operations: tuple[str | tuple[str, ObjectType | None], ...], *routes: str) -> tuple[RouteLink, ...]:
    keys = tuple(operation_key(item) if isinstance(item, str) else OperationKey(*item) for item in operations)
    return tuple(
        RouteLink(HTTPMethod(method), path, keys) for method, path in (route.split(" ", 1) for route in routes)
    )


ANALYTICS: Final = ("analytics.read-all", "analytics.read-project", "analytics.read")
SETTING_USE: Final = ("integration.use", "personal-integration.use")
TARGET_DELETE: Final = ("assistant.delete", "workflow.delete", "data-source.delete")
TRIGGER_WRITE: Final = ("trigger-setting.update", "workflow.update.triggers")


def oauth_factory(prefix: str) -> tuple[RouteLink, ...]:
    return (
        *links(("public.sign-in",), f"GET {prefix}/callback", f"GET {prefix}/callback-page.js"),
        *links(("oauth-connection.manage",), f"POST {prefix}/initiate"),
        *links(
            ("oauth-connection.manage", *SETTING_USE),
            f"POST {prefix}/connect",
            f"GET {prefix}/connection",
            f"DELETE {prefix}/connection",
        ),
    )
