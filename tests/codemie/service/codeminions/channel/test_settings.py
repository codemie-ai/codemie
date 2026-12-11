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

from __future__ import annotations

import pytest

from codemie.service.codeminions.channel import errors
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateEnv
from codemie.service.codeminions.sandbox.substrate.transport import (
    BASE_URL_SETTING,
    BUNDLE_SETTING,
    CA_SETTING,
    ROUTE_TIMEOUT_S,
    TLS_SERVER_NAME_SETTING,
    RouterSettings,
)


def _cfg(**kw):
    return SubstrateEnv.model_construct(**kw)


def test_router_settings_defaults_and_bad_values():
    s = RouterSettings.from_env(
        _cfg(
            CODEMINIONS_ROUTER_CA_PATH="  /ca.pem ",
            CODEMINIONS_ROUTER_BUNDLE_PATH=" /b.pem",
            CODEMINIONS_ROUTER_TLS_SERVER_NAME=" router.tls ",
            CODEMINIONS_ROUTER_WAIT_MARGIN_S=7,
            CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S=3.5,
            CODEMINIONS_ROUTER_POOL_SIZE=50,
            CODEMINIONS_ROUTER_POOL_TIMEOUT_S=2,
        )
    )
    assert (s.ca_path, s.bundle_path, s.tls_server_name) == ("/ca.pem", "/b.pem", "router.tls")
    assert (s.wait_margin_s, s.request_timeout_s, s.pool_size, s.pool_timeout_s) == (7, 3.5, 50, 2)
    assert s.wait_max_s == 25
    assert BASE_URL_SETTING == "CODEMINIONS_ROUTER_BASE_URL"
    assert (CA_SETTING, BUNDLE_SETTING, TLS_SERVER_NAME_SETTING) == (
        "CODEMINIONS_ROUTER_CA_PATH",
        "CODEMINIONS_ROUTER_BUNDLE_PATH",
        "CODEMINIONS_ROUTER_TLS_SERVER_NAME",
    )

    for bad in (0, -1, float("nan"), float("inf"), True, "x", None):
        d = RouterSettings.from_env(
            _cfg(
                CODEMINIONS_ROUTER_WAIT_MARGIN_S=bad,
                CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S=bad,
                CODEMINIONS_ROUTER_POOL_SIZE=bad,
                CODEMINIONS_ROUTER_POOL_TIMEOUT_S=bad,
            )
        )
        assert (d.wait_margin_s, d.request_timeout_s, d.pool_size, d.pool_timeout_s) == (10, 10, 200, 5)
        assert isinstance(d.pool_size, int)
    assert RouterSettings.from_env(_cfg()).ca_path == ""
    assert RouterSettings.from_env(_cfg(CODEMINIONS_ROUTER_POOL_SIZE=2.7)).pool_size == 200


def test_wait_margin_is_clamped_below_route_timeout():
    s = RouterSettings.from_env(_cfg(CODEMINIONS_ROUTER_WAIT_MARGIN_S=1000))
    assert s.wait_max_s + s.wait_margin_s < ROUTE_TIMEOUT_S == 300


def test_error_attributes_and_retryable_flags():
    gap = errors.SeqGap(3, 9)
    assert (gap.oldest_seq, gap.latest_seq) == (3, 9)
    ahead = errors.SeqAhead(5, "s1", 2)
    assert (ahead.latest_seq, ahead.stream, ahead.epoch) == (5, "s1", 2)
    assert errors.SeqAhead(5, "s1").epoch is None
    mm = errors.StreamMismatch("s2", 4)
    assert (mm.stream, mm.latest_seq) == ("s2", 4)
    assert errors.ContractUnsupported([1, 2]).versions == [1, 2]
    assert errors.InvalidRequest("bad").detail == "bad"
    cfg = errors.RouterConfigError("CODEMINIONS_ROUTER_CA_PATH")
    assert cfg.setting == "CODEMINIONS_ROUTER_CA_PATH" and cfg.retryable
    cause = errors.Fenced()
    moved = errors.HostMoved("s", 1, cause, {"a": 1})
    assert (moved.stream, moved.latest_seq, moved.cause, moved.answer) == ("s", 1, cause, {"a": 1})
    bare = errors.HostMoved(None, None)
    assert bare.cause is None and bare.answer is None
    assert not errors.ChannelError.retryable
    for retryable in (errors.HostUnavailable, errors.ChannelProtocolError):
        assert retryable.retryable
    for kind in (errors.Fenced, errors.MessageTooLarge, errors.ChannelUnauthorized):
        assert issubclass(kind, errors.ChannelError) and not kind.retryable
    with pytest.raises(errors.ChannelError):
        raise errors.Fenced
