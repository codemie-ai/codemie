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

"""Stale signatures are accepted only while upstream publishes nothing newer, within a hard ceiling."""

from datetime import datetime, timedelta, timezone

import pytest

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.hosted_apps_validator import scanner as scanner_module
from codemie.hosted_apps_validator.scanner import (
    MAXIMUM_FALLBACK_AGE_SECONDS,
    ClamAvScanner,
    StaleSignatures,
    UpstreamSignatures,
    parse_scanner_version,
    parse_upstream_record,
)

NOW = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)
RECORD = "1.4.7:63:28194:1795777200:1:90:49192:339"


def clamd_version(signature=28194, age=timedelta(hours=55)):
    stamp = (NOW - age).strftime("%a %b %d %H:%M:%S %Y")
    return f"ClamAV 1.5.4/{signature}/{stamp}"


def stale_reason(value, **kwargs):
    with pytest.raises(HostedApplicationError) as error:
        parse_scanner_version(value, now=NOW, **kwargs)
    assert error.value.code == "VALIDATION_UNAVAILABLE"
    assert isinstance(error.value.__cause__, StaleSignatures)
    return str(error.value.__cause__)


def test_fresh_signatures_need_no_upstream_version():
    result = parse_scanner_version(clamd_version(age=timedelta(hours=47)), now=NOW)
    assert result["signature_version"] == "28194"
    assert "upstream_signature_version" not in result


@pytest.mark.parametrize("upstream", [28194, 28190])
def test_stale_signatures_pass_while_upstream_publishes_nothing_newer(upstream):
    result = parse_scanner_version(clamd_version(), now=NOW, upstream_version=upstream)
    assert result["upstream_signature_version"] == str(upstream)


def test_stale_signatures_fail_when_upstream_publishes_a_newer_version():
    assert "upstream publishes 28195" in stale_reason(clamd_version(), upstream_version=28195)


def test_stale_signatures_fail_without_an_upstream_version():
    assert "upstream version unknown" in stale_reason(clamd_version())


def test_no_upstream_version_keeps_signatures_alive_past_the_ceiling():
    beyond = timedelta(seconds=MAXIMUM_FALLBACK_AGE_SECONDS + 60)
    assert "exceed" in stale_reason(clamd_version(age=beyond), upstream_version=28194)
    within = timedelta(seconds=MAXIMUM_FALLBACK_AGE_SECONDS - 60)
    assert parse_scanner_version(clamd_version(age=within), now=NOW, upstream_version=28194)


def test_signatures_dated_in_the_future_fail_even_with_an_upstream_version():
    with pytest.raises(HostedApplicationError):
        parse_scanner_version(clamd_version(age=-timedelta(hours=1)), now=NOW, upstream_version=28194)


def test_upstream_record_gives_the_daily_version():
    assert parse_upstream_record([RECORD]) == 28194
    assert parse_upstream_record(["v=spf1 -all", RECORD]) == 28194


@pytest.mark.parametrize("values", [[], ["garbage"], ["1.4.7:63"], ["1.4.7:63:latest:1795777200"]])
def test_unparseable_upstream_record_is_refused(values):
    with pytest.raises(ValueError):
        parse_upstream_record(values)


@pytest.fixture
def validator_log():
    """Messages of the validator's logger, which does not propagate to the root logger that caplog reads."""
    import logging

    from codemie.hosted_apps_validator.logging_config import LOGGER_NAME

    class Collect(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    handler, validator_logger = Collect(), logging.getLogger(LOGGER_NAME)
    level = validator_logger.level
    validator_logger.addHandler(handler)
    validator_logger.setLevel(logging.DEBUG)
    yield handler.messages
    validator_logger.removeHandler(handler)
    validator_logger.setLevel(level)


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(scanner_module.time, "monotonic", clock)
    return clock


def counting_resolver(*answers):
    calls = []

    async def resolve(record):
        calls.append(record)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return resolve, calls


@pytest.mark.asyncio
async def test_upstream_version_is_cached_for_its_ttl(clock):
    resolve, calls = counting_resolver([RECORD], ["1.4.7:63:28195:1795777200"])
    upstream = UpstreamSignatures("mirror.example", ttl=900, resolve=resolve)
    assert await upstream.daily_version() == 28194
    clock.value += 899
    assert await upstream.daily_version() == 28194
    assert calls == ["mirror.example"]
    clock.value += 2
    assert await upstream.daily_version() == 28195
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError("no route"), ["garbage"]])
async def test_failed_lookup_is_cached_briefly_then_retried(clock, failure):
    resolve, calls = counting_resolver(failure, [RECORD])
    upstream = UpstreamSignatures("mirror.example", failure_ttl=60, resolve=resolve)
    for _ in range(2):
        with pytest.raises(ValueError):
            await upstream.daily_version()
    assert len(calls) == 1, "A failed lookup is not repeated on every health check"
    clock.value += 61
    assert await upstream.daily_version() == 28194


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_lookup():
    import asyncio

    calls = []

    async def resolve(record):
        calls.append(record)
        await asyncio.sleep(0)
        return [RECORD]

    upstream = UpstreamSignatures("mirror.example", resolve=resolve)
    assert await asyncio.gather(*(upstream.daily_version() for _ in range(5))) == [28194] * 5
    assert len(calls) == 1


class StubUpstream:
    def __init__(self, version=None):
        self.version, self.calls = version, 0

    async def daily_version(self):
        self.calls += 1
        if self.version is None:
            raise ValueError("lookup failed")
        return self.version


def clamd(answer, upstream):
    scanner = ClamAvScanner("clamd", 3310, upstream=upstream)

    async def command(value):
        return "PONG" if value == b"zPING\x00" else answer

    scanner._command = command
    return scanner


@pytest.fixture
def frozen_now(monkeypatch):
    real = scanner_module.parse_scanner_version
    monkeypatch.setattr(scanner_module, "parse_scanner_version", lambda value, **kwargs: real(value, now=NOW, **kwargs))


@pytest.mark.asyncio
@pytest.mark.usefixtures("frozen_now")
async def test_health_asks_upstream_only_for_stale_signatures():
    upstream = StubUpstream(28194)
    fresh = await clamd(clamd_version(age=timedelta(hours=1)), upstream).health()
    assert "upstream_signature_version" not in fresh and upstream.calls == 0
    stale = await clamd(clamd_version(), upstream).health()
    assert stale["upstream_signature_version"] == "28194" and upstream.calls == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("frozen_now")
@pytest.mark.parametrize("upstream", [StubUpstream(28195), StubUpstream(None), None])
async def test_health_fails_closed_for_unexcused_stale_signatures(upstream, validator_log):
    with pytest.raises(HostedApplicationError) as error:
        await clamd(clamd_version(), upstream).health()
    assert error.value.status == 503
    assert any(message.startswith("ClamAV scanner is unhealthy") for message in validator_log)


@pytest.mark.asyncio
@pytest.mark.usefixtures("frozen_now")
async def test_health_logs_only_a_change_of_state(validator_log):
    scanner = clamd(clamd_version(), StubUpstream(28194))
    for _ in range(3):
        await scanner.health()
    assert sum("accepted: upstream publishes daily version 28194" in message for message in validator_log) == 1
