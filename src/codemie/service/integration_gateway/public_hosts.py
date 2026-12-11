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

"""Public hosts as the gateway reads them: the customer config's named groups, read anew for every request.

A public host is served over https with no credential, GET and HEAD only. Its whole `host[:port]` is reserved: an
integration address under it never takes part in the match (the lane is picked from the address alone, before the
caller is known, and the fast lane never releases a credential). Keys are `host[:port]` in address form: lower case,
the https default port dropped, so `registry.npmjs.org:443` and `registry.npmjs.org` are one host.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from codemie.service.integration_gateway.urls import address_prefix
from codemie_integrations.values import Origin

PUBLIC_HOST_SCHEME = "https"
# The path class every public host request is served with: generic HTTP.
PUBLIC_HOST_PATH_CLASS = "api"


def host_key(host_port: str) -> str:
    """`host[:port]` in address form: lower case, the https default port dropped; a non-numeric port is kept as is."""
    host, sep, port = host_port.rpartition(":")
    if not sep or not port.isdigit():
        return host_port.lower()
    return address_prefix(PUBLIC_HOST_SCHEME, host, int(port), "")[:-1]


def origin_of(key: str) -> Origin:
    """The https origin of a host key (`host` or `host:port`)."""
    host, sep, port = key.rpartition(":")
    if sep and port.isdigit():
        return Origin(PUBLIC_HOST_SCHEME, host, int(port))
    return Origin(PUBLIC_HOST_SCHEME, key, None)


@dataclass(frozen=True)
class PublicHostGroups:
    """Group id -> host keys, as configured at one moment. Unknown ids resolve to nothing."""

    groups: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "groups", MappingProxyType(dict(self.groups)))

    @classmethod
    def of(cls, groups: Iterable[tuple[str, Iterable[str]]]) -> PublicHostGroups:
        """From `(id, hosts)` pairs; the hosts are turned into keys."""
        return cls({group_id: frozenset(host_key(host) for host in hosts) for group_id, hosts in groups})

    def all_hosts(self) -> frozenset[str]:
        """The union of every group's hosts: an address on one of them is a public host request."""
        return frozenset().union(*self.groups.values())

    def hosts_of(self, ids: Iterable[str]) -> frozenset[str]:
        """The union of the named groups' hosts; an id the config no longer holds adds nothing."""
        return frozenset().union(*(self.groups.get(group_id, frozenset()) for group_id in ids))


EMPTY = PublicHostGroups()
PublicHostSource = Callable[[], PublicHostGroups]


def no_public_hosts() -> PublicHostGroups:
    return EMPTY


def customer_public_hosts() -> PublicHostGroups:
    """The customer config's current `public_host_groups`: the file is re-read without a restart, so a removed group
    stops resolving within `REFRESH_SECONDS` (30 s) of the edit (`PublicHostGroupsReader`). A value an admin saved in
    the customer config form replaces the file and follows the snapshot refresh instead
    (`CUSTOMER_CONFIG_CACHE_TTL_SECONDS`, 60 s plus load time, only while the refresh succeeds)."""
    from codemie.configs.customer_config import public_host_groups_reader

    return PublicHostGroups.of((group.id, group.hosts) for group in public_host_groups_reader.current())
