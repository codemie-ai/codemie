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

"""Opt-in A5 stand check (AC11): approval-bound writes, single use, audit rows and decision metrics.

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_):
  AUDIT_DSN               DSN of the backend database (`postgresql://...`); read for E7 rows, approvals and events
  API_URL                 main-app base URL (hosts the admin approvals list of /v1/admin/codeminions/sessions and the
                          user decide route of /v1/codeminions/sessions)
  ADMIN_TOKEN             admin bearer token that may list approvals
  OWNER_TOKEN             bearer token of the user who owns APPROVAL_SESSION_ID; decides approvals through the user API
  E5_URL, CLIENT_CERT, CLIENT_KEY   internal mTLS listener
  INT_URL                 base URL of the gateway listener A-int (a git clone through it feeds the metrics)
  APPROVAL_SESSION_ID     id of a live session in approval mode (its writes need a human approval); it must be a session
                          started through the user API by the OWNER_TOKEN user, since only its owner may decide
  APPROVAL_SESSION_TOKEN  the sandbox token of that session
  AUTO_SESSION_TOKEN      the sandbox token of a live session in auto mode (its work-branch push needs no approval)
  GIT_ROUTE, GIT_REPO_PATH   a git route and a repository path on it (`/i/<host>[:port]/<group>/<repo>.git`, route `i`) whose push
                          the sessions above may attempt
  WRITE_ROUTE, WRITE_PATH a route and path of an API write that approval mode binds; WRITE_METHOD (default POST)
  READ_ROUTE, READ_PATH   a read route and path (`GET /i/<host>[:port]/api/v4/user`) for the decide-latency measurement
Optional: CA_PATH, P95_CALLS (default 200), BRANCH (the branch name pushed; default `stand-a5-<random>`).

Checks, in file order (they share state, run with `-n 0`):
  1. a push is refused with an approval id; the repeat gets the same id; the admin card names repo and branch;
  2. after approval the same SHA passes and another SHA on the branch is refused with another id;
  3. more than 80 refs answer `write_denied` in approval mode; a body of exactly `0000` passes;
  4. an API write is bound to its body hash, an approved one passes once, another body is refused;
  5. two concurrent writes on one approval: exactly one passes, the loser is `approval_required` with the id and
     has no `allow` or `release` row; the winner has `allow` (with the approval id) and `release`;
  6. an `approval_required` row (with the approval id) exists for the refused requests;
  7. the URL vector `/i/<host>[:port]/%2e%2e/x` is still `bad_path`;
  8. in auto mode a push passes without being parsed (an unbindable body, more than 80 refs);
  9. metrics (recorded, never asserted): `gateway.decision` appends per second and the counter-row lock waits seen
     during a clone, and the E5 p95 decide latency of a read (with the user-status check).
Once enabled, a different answer FAILS the check. Tokens are never printed; SHAs and branches are random per run.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
import subprocess
import tempfile

import httpx
import psycopg
import pytest

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    E5_PATH,
    bearer,
    deny_reason,
    e5_client,
    env,
    git_env,
    skip_unless,
    timed,
)

_REQUIRED = (
    "AUDIT_DSN",
    "API_URL",
    "ADMIN_TOKEN",
    "OWNER_TOKEN",
    "E5_URL",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "INT_URL",
    "APPROVAL_SESSION_ID",
    "APPROVAL_SESSION_TOKEN",
    "AUTO_SESSION_TOKEN",
    "GIT_ROUTE",
    "GIT_REPO_PATH",
    "WRITE_ROUTE",
    "WRITE_PATH",
    "READ_ROUTE",
    "READ_PATH",
)

pytestmark = [skip_unless(_REQUIRED)]

_AUDIT_TABLE = "integration_gateway_audit"
_APPROVAL_HEADER = "x-codemie-approval-id"
_APPROVAL_IN_TEXT = re.compile(r"approval_id: (\S+?)\)")
_ZERO_SHA = "0" * 40


@dataclass
class Run:
    """What the checks share: a branch, the SHAs used, approval ids and request ids."""

    tag: str = field(default_factory=lambda: secrets.token_hex(6))
    sha_a: str = field(default_factory=lambda: secrets.token_hex(20))
    sha_b: str = field(default_factory=lambda: secrets.token_hex(20))
    push_id: str = ""
    write_ids: dict[str, str] = field(default_factory=dict)
    request_ids: list[str] = field(default_factory=list)
    race_winner: str = ""
    race_loser: str = ""

    @property
    def branch(self) -> str:
        return env("BRANCH") or f"stand-a5-{self.tag}"

    def request_id(self, name: str) -> str:
        request_id = f"a5-{self.tag}-{name}"
        self.request_ids.append(request_id)
        return request_id


@pytest.fixture(scope="module")
def run() -> Run:
    return Run()


def _dsn() -> str:
    scheme, sep, rest = env("AUDIT_DSN").partition("://")
    return scheme.split("+", 1)[0] + sep + rest


@pytest.fixture
def db() -> Iterator[psycopg.Connection]:
    with psycopg.connect(_dsn(), autocommit=True, connect_timeout=10) as connection:
        yield connection


def _pkt(line: str) -> bytes:
    data = line.encode()
    return f"{len(data) + 4:04x}".encode() + data


def _push_body(commands: list[tuple[str, str]]) -> bytes:
    """A receive-pack request prefix: one `old new ref` command per pkt-line, then a flush."""
    return b"".join(_pkt(f"{_ZERO_SHA} {sha} {ref}\n") for ref, sha in commands) + b"0000"


def _call(
    client: httpx.Client,
    token: str,
    *,
    route: str,
    path: str,
    method: str,
    body: bytes = b"",
    request_id: str | None = None,
) -> httpx.Response:
    headers = {
        "x-codemie-route": route,
        "x-codemie-orig-path": path,
        "x-codemie-orig-method": method,
        "x-codemie-caller-token": token,
    }
    if request_id:
        headers["x-request-id"] = request_id
    return client.post(E5_PATH, headers=headers, content=body)


def _push(client: httpx.Client, token: str, body: bytes, request_id: str | None = None) -> httpx.Response:
    return _call(
        client,
        token,
        route=env("GIT_ROUTE"),
        path=env("GIT_REPO_PATH") + "/git-receive-pack",
        method="POST",
        body=body,
        request_id=request_id,
    )


def _write(client: httpx.Client, body: bytes, request_id: str | None = None) -> httpx.Response:
    return _call(
        client,
        env("APPROVAL_SESSION_TOKEN"),
        route=env("WRITE_ROUTE"),
        path=env("WRITE_PATH"),
        method=env("WRITE_METHOD") or "POST",
        body=body,
        request_id=request_id,
    )


def _approval_id(response: httpx.Response) -> str:
    found = response.headers.get(_APPROVAL_HEADER)
    if not found:
        try:
            found = str(response.json().get("approval_id") or "")
        except ValueError:
            match = _APPROVAL_IN_TEXT.search(response.text)
            found = match.group(1) if match else ""
    return found


def _assert_refused(response: httpx.Response, what: str) -> str:
    """A 403 `approval_required` with no credential; returns the approval id it names."""
    assert response.status_code == 403, f"{what}: {response.status_code}"
    assert deny_reason(response) == "approval_required", f"{what}: reason {deny_reason(response)!r}"
    assert "authorization" not in response.headers, f"{what}: a credential was returned"
    approval = _approval_id(response)
    assert approval, f"{what}: no approval id"
    return approval


def _admin() -> httpx.Client:
    """Admin client for the read-only approvals list."""
    return httpx.Client(
        base_url=f"{env('API_URL')}/v1/admin/codeminions/sessions/{env('APPROVAL_SESSION_ID')}/approvals",
        headers=bearer(env("ADMIN_TOKEN")),
        verify=env("CA_PATH") or True,
        timeout=10.0,
    )


def _owner() -> httpx.Client:
    """The session owner's client: decisions go through the user API."""
    return httpx.Client(
        base_url=f"{env('API_URL')}/v1/codeminions/sessions/{env('APPROVAL_SESSION_ID')}/approvals",
        headers=bearer(env("OWNER_TOKEN")),
        verify=env("CA_PATH") or True,
        timeout=10.0,
    )


def _card(approval_id: str, state: str = "pending") -> dict:
    with _admin() as admin:
        listed = admin.get("", params={"state": state})
    assert listed.status_code == 200, f"approval list answered {listed.status_code}"
    match = [item for item in listed.json() if item["id"] == approval_id]
    assert match, "the approval is not in the admin list"
    return match[0]


def _approve(approval_id: str) -> None:
    with _owner() as owner:
        decided = owner.post(f"/{approval_id}", json={"action": "allow"})
    assert decided.status_code == 200, f"decision answered {decided.status_code}"
    assert decided.json()["state"] == "approved", f"decision state {decided.json()['state']!r}"


def _rows(db: psycopg.Connection, request_id: str) -> list[tuple[str, str | None]]:
    """(decision, approval_id) rows of a request in write order; polled briefly for a lagging sink."""
    found: list[tuple[str, str | None]] = []
    for _ in range(10):
        rows = db.execute(
            f"SELECT decision, approval_id FROM {_AUDIT_TABLE} WHERE request_id = %s ORDER BY time, id",  # noqa: S608
            (request_id,),
        ).fetchall()
        found = [(row[0], row[1]) for row in rows]
        if found:
            break
        time.sleep(0.5)
    return found


def test_push_refused_with_id_and_repeat_gets_the_same_id(run: Run) -> None:
    body = _push_body([(f"refs/heads/{run.branch}", run.sha_a)])
    with e5_client() as client:
        first = _assert_refused(
            _push(client, env("APPROVAL_SESSION_TOKEN"), body, run.request_id("push-1")), "first push"
        )
        repeat = _assert_refused(
            _push(client, env("APPROVAL_SESSION_TOKEN"), body, run.request_id("push-2")), "repeat push"
        )
    assert repeat == first, "a repeat of the same push got another approval id"
    run.push_id = first
    card = _card(first)
    assert card["kind"], "the card has no kind"
    scope = card["card"]["tool_args"]
    assert (
        scope.get("repo") and env("GIT_REPO_PATH").strip("/").removesuffix(".git") in scope["repo"]
    ), "the card does not name the repository"
    assert scope["refs"] == {f"refs/heads/{run.branch}": run.sha_a}, "the card does not name the branch and its SHA"


def test_approved_push_passes_for_the_same_sha_only(run: Run) -> None:
    _approve(run.push_id)
    with e5_client() as client:
        same = _push(
            client,
            env("APPROVAL_SESSION_TOKEN"),
            _push_body([(f"refs/heads/{run.branch}", run.sha_a)]),
            run.request_id("push-approved"),
        )
        other = _push(
            client,
            env("APPROVAL_SESSION_TOKEN"),
            _push_body([(f"refs/heads/{run.branch}", run.sha_b)]),
            run.request_id("push-other"),
        )
    assert same.status_code == 200, f"the approved SHA answered {same.status_code}"
    other_id = _assert_refused(other, "another SHA")
    assert other_id != run.push_id, "another SHA reused the approval of the first"


def test_more_than_80_refs_is_write_denied_and_a_flush_passes(run: Run) -> None:
    commands = [(f"refs/heads/stand-a5-{run.tag}-{n}", secrets.token_hex(20)) for n in range(81)]
    with e5_client() as client:
        many = _push(client, env("APPROVAL_SESSION_TOKEN"), _push_body(commands), run.request_id("push-81"))
        probe = _push(client, env("APPROVAL_SESSION_TOKEN"), b"0000", run.request_id("push-probe"))
    assert many.status_code == 403, f"81 refs answered {many.status_code}"
    assert deny_reason(many) == "write_denied", f"81 refs: reason {deny_reason(many)!r}"
    assert probe.status_code == 200, f"a body of exactly 0000 answered {probe.status_code}"


def test_api_write_is_bound_to_its_body_hash_and_used_once(run: Run) -> None:
    body_a = secrets.token_bytes(24).hex().encode()
    body_b = secrets.token_bytes(24).hex().encode()
    with e5_client() as client:
        first = _assert_refused(_write(client, body_a, run.request_id("w-1")), "write")
        assert _assert_refused(_write(client, body_a, run.request_id("w-2")), "repeat write") == first
        run.write_ids["a"] = first
        card = _card(first)["card"]["tool_args"]
        assert card.get("method") and card.get("url"), "the card names no method and URL"
        assert card.get("body_sha256") == hashlib.sha256(body_a).hexdigest(), "the card does not carry the body hash"
        _approve(first)
        passed = _write(client, body_a, run.request_id("w-approved"))
        assert passed.status_code == 200, f"the approved write answered {passed.status_code}"
        other = _assert_refused(_write(client, body_b, run.request_id("w-other")), "another body")
        assert other != first, "another body reused the approval"
        again = _assert_refused(_write(client, body_a, run.request_id("w-again")), "second use")
        assert again != first, "a consumed approval was used again"


def test_two_concurrent_writes_on_one_approval_pass_exactly_once(
    run: Run, record_property: pytest.RecordProperty
) -> None:
    body = secrets.token_bytes(24).hex().encode()
    with e5_client() as client:
        approval = _assert_refused(_write(client, body, run.request_id("race-0")), "race write")
        _approve(approval)
    ids = [run.request_id("race-1"), run.request_id("race-2")]
    barrier = threading.Barrier(2)

    def attempt(request_id: str) -> tuple[str, httpx.Response, float]:
        with e5_client() as client:
            barrier.wait()
            response, elapsed = timed(lambda: _write(client, body, request_id))
        return request_id, response, elapsed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ids))
    passed = [r for r in results if r[1].status_code == 200]
    refused = [r for r in results if r[1].status_code != 200]
    assert len(passed) == 1 and len(refused) == 1, f"statuses {[r[1].status_code for r in results]}"
    assert _assert_refused(refused[0][1], "the loser") == approval, "the loser names another approval"
    run.race_winner, run.race_loser = passed[0][0], refused[0][0]
    run.write_ids["race"] = approval
    record_property("race_loser_ms", round(refused[0][2], 2))
    record_property("race_winner_ms", round(passed[0][2], 2))


def test_race_loser_has_no_allow_or_release_row_and_the_winner_has_both(run: Run, db: psycopg.Connection) -> None:
    approval = run.write_ids["race"]
    loser = [d for d, _ in _rows(db, run.race_loser)]
    assert "allow" not in loser and "release" not in loser, f"the loser has rows {loser}"
    winner = _rows(db, run.race_winner)
    decisions = [d for d, _ in winner]
    assert "allow" in decisions and "release" in decisions, f"the winner has rows {decisions}"
    assert ("allow", approval) in winner, "the winner's allow row does not carry the approval id"


def test_approval_required_rows_carry_the_approval_id(run: Run, db: psycopg.Connection) -> None:
    refused = _rows(db, f"a5-{run.tag}-push-1")
    assert ("approval_required", run.push_id) in refused, f"push rows {refused}"
    approved = _rows(db, f"a5-{run.tag}-w-approved")
    assert ("allow", run.write_ids["a"]) in approved, f"approved write rows {approved}"
    assert "release" in [d for d, _ in approved], "the approved write has no release row"


def test_url_vector_is_still_bad_path() -> None:
    with e5_client() as client:
        response = _call(
            client,
            env("APPROVAL_SESSION_TOKEN"),
            route=env("GIT_ROUTE"),
            path=env("GIT_REPO_PATH").rsplit("/", 2)[0] + "/%2e%2e/x",
            method="GET",
        )
    assert response.status_code == 403, f"answered {response.status_code}"
    assert deny_reason(response) == "bad_path", f"reason {deny_reason(response)!r}"


def test_auto_mode_push_passes_unparsed(run: Run) -> None:
    unbindable = _push_body([(f"refs/heads/stand-a5-{run.tag}-{n}", secrets.token_hex(20)) for n in range(81)])
    with e5_client() as client:
        many = _push(client, env("AUTO_SESSION_TOKEN"), unbindable, run.request_id("auto-81"))
        garbage = _push(client, env("AUTO_SESSION_TOKEN"), secrets.token_bytes(32), run.request_id("auto-garbage"))
    assert many.status_code == 200, f"auto mode, 81 refs answered {many.status_code}"
    assert garbage.status_code == 200, f"auto mode, unparsed body answered {garbage.status_code}"


def _lock_waits(stop: threading.Event, found: list[float]) -> None:
    """Samples the counter-row lock waits of other sessions until stopped; each sample is one wait observed."""
    sql = (
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND query ILIKE '%codeminions_event_counters%' AND pid <> pg_backend_pid()"
    )
    with psycopg.connect(_dsn(), autocommit=True, connect_timeout=10) as connection:
        while not stop.is_set():
            found.append(float(connection.execute(sql).fetchone()[0]))
            time.sleep(0.02)


def test_decision_metrics_during_a_clone(record_property: pytest.RecordProperty, db: psycopg.Connection) -> None:
    sql = "SELECT count(*) FROM codeminions_session_events WHERE session_id = %s AND kind = 'gateway.decision'"
    before = db.execute(sql, (env("APPROVAL_SESSION_ID"),)).fetchone()[0]
    started_at = datetime.now(timezone.utc)
    stop, samples = threading.Event(), []
    watcher = threading.Thread(target=_lock_waits, args=(stop, samples))
    watcher.start()
    started = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory() as target:
            result = subprocess.run(  # noqa: S603 - fixed git argv; the token travels in the environment only
                ["git", "clone", "--quiet", env("INT_URL") + env("GIT_REPO_PATH"), target + "/repo"],  # noqa: S607
                env=git_env(env("APPROVAL_SESSION_TOKEN")),
                capture_output=True,
                timeout=600,
                check=False,
            )
    finally:
        elapsed = time.perf_counter() - started
        stop.set()
        watcher.join()
    assert result.returncode == 0, f"git clone exited {result.returncode}"
    time.sleep(1)
    after = db.execute(sql, (env("APPROVAL_SESSION_ID"),)).fetchone()[0]
    record_property("clone_seconds", round(elapsed, 2))
    record_property("gateway_decision_events", after - before)
    record_property("gateway_decision_appends_per_s", round((after - before) / max(elapsed, 0.001), 2))
    record_property("counter_lock_waiters_max", int(max(samples, default=0)))
    record_property("counter_lock_wait_samples", sum(1 for s in samples if s > 0))
    record_property("counter_lock_sample_interval_ms", 20)
    record_property("clone_started_at", started_at.isoformat())


def test_e5_p95_decide_latency_with_the_user_status_check(record_property: pytest.RecordProperty) -> None:
    calls = int(env("P95_CALLS") or 200)
    samples: list[float] = []
    with e5_client() as client:
        for _ in range(calls):
            response, elapsed = timed(
                lambda: _call(
                    client,
                    env("APPROVAL_SESSION_TOKEN"),
                    route=env("READ_ROUTE"),
                    path=env("READ_PATH"),
                    method="GET",
                )
            )
            assert response.status_code == 200, f"the read answered {response.status_code}"
            samples.append(elapsed)
    ordered = sorted(samples)
    record_property("e5_decide_p95_ms", round(ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)], 2))
    record_property("e5_decide_calls", len(samples))
