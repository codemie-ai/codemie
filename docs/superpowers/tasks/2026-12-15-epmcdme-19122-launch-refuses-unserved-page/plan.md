# EPMCDME-19122 Launch Refuses an Unserved Page - Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Prove with tests that `HostedApplicationLaunchService.issue` rejects a launch path the version does not serve (INVALID_LAUNCH, 422) and still opens served pages and `/`.

**Architecture:** The production change (`_require_served` in `src/codemie/service/hosted_applications/launch.py:280-295`, called at line 219) is already in the working tree and matches the ticket. Do not rewrite it. This plan adds tests, fixes two existing tests whose fixture archive does not contain `/deck.html`, and closes one small defect.

**Tech Stack:** Python, pytest-asyncio, SQLModel, the hosted-apps fixtures (`launch`, `identity`, `queued`).

**Spec:** Requirements inline (ticket EPMCDME-19122); research in `technical-analysis.md` in this directory.

Commit per task using the repository's existing convention. Stage only the files each task names. Leave `customer_config.py`, `customer-config.yaml`, `.codemie/*`, `.ai-run/sdlc-factory/doctor.json` and `.hosted-apps-storage/` untouched.

Tests cannot run on the Windows host (fixtures import `fcntl`). They run on Linux or CI. Do not report them as run unless they ran there.

## Acceptance criteria

- [ ] A launch path naming a page the version does not serve raises `HostedApplicationError` with code `INVALID_LAUNCH` and status 422, and issues no ticket.
- [ ] A launch path naming a page the archive contains issues a ticket whose `target_path` is the full path with its query and fragment.
- [ ] In `spa_history` mode an extensionless route that is not a file resolves to the entrypoint and is accepted.
- [ ] Without a path, and with the path `/`, the launch opens `/` with no manifest lookup.
- [ ] Path-shape tests (`test_launch_target.py`) are unchanged.
- [ ] `test_launch_path_travels_from_ticket_to_view_session` and `test_embedded_gateway.py::test_a_launch_with_a_path_opens_that_page` launch a page that the fixture archive contains.

## Global Constraints

- Negative constraints from the requirements: do not rewrite `launch.py`; do not touch unrelated working-tree changes; do not claim tests were run on Windows. No task violates these.
- Out of scope: UI, Share link, access rules.

## Review Focus

- A path with a query or fragment to a missing page is refused (the lookup strips both; Task 2 pins it).
- A path to a missing file with a suffix in `spa_history` mode is refused, since only extensionless routes fall back (Task 2).
- `version.accepted_attempt_id` is None gives INVALID_LAUNCH, not a driver error (Task 1).

---

### Task 1: Guard a missing accepted attempt

**Files:**
- Modify: `src/codemie/service/hosted_applications/launch.py:285-287`
- Test: `tests/codemie/service/hosted_applications/test_launch.py`

`Attempt` is already imported as `HostedApplicationStorageAttempts` (line 45), so no import work is needed. `session.get(Attempt, None)` is the unverified case.

Test-first: yes - a unit test calls `_require_served` with `SimpleNamespace(accepted_attempt_id=None)` and a `tx` whose `session.get` raises `AssertionError`. It expects `HostedApplicationError` with code `INVALID_LAUNCH`. Before the guard, `session.get` is reached and the test fails.

- [ ] Write `test_require_served_refuses_a_version_without_an_accepted_attempt` in `test_launch.py` as described. It does not need the DB fixture.
- [ ] In `_require_served`, raise `invalid_launch()` when `version.accepted_attempt_id is None`, before `session.get`. Change nothing else in the method.
- [ ] Run on Linux/CI: `pytest tests/codemie/service/hosted_applications/test_launch.py -k require_served -v`. Expected: PASS.

### Task 2: Missing page, existing page and SPA route tests

**Files:**
- Test: `tests/codemie/service/hosted_applications/test_launch.py`

**Interfaces:**
- Produces: `async def queued_site(service, context, files: dict[str, bytes], routing_mode="static")` in `test_launch.py`. It uploads a zip of `files` as `artifact_kind="zip"` (same upload and complete steps as `queued` in `test_worker.py:40-64`, and the zip build of `test_thumbnail.py:80-84`), and returns `(app, version)`. Task 3 consumes it.
- Read `VersionCreate` in `codemie/rest_api/models/hosted_application_requests.py` to find how a `routing_mode` request reaches `configuration()` (`worker.py:121-141`, `requested.get("routing_mode", "static")`). Pass it through that field. If no request field exists, update the version's stored `routing_mode` through the repository before `worker.run_one()`, using whichever route the worker reads.

Test-first: yes - each test fails without the production check, because the missing-page test would issue a ticket. It fails today only where the fixture is wrong, so run it first to confirm the fixtures work.

- [ ] Add `queued_site` as above.
- [ ] `test_launch_refuses_a_page_the_version_does_not_serve`: site `{"index.html": b"<html>Home</html>"}`, `routing_mode="static"`. Assert `handoff.issue(..., path="/missing.html")` raises `HostedApplicationError` with `.code == "INVALID_LAUNCH"` (check the attribute name in `errors.py`) and status 422. Repeat for `"/missing.html?x=1#/2"`, and assert no credential row was created.
- [ ] `test_launch_opens_a_page_the_version_serves`: site with `index.html` and `deck.html`. `issue(..., path="/deck.html?presenter=1#/3")` succeeds, and `consume` returns target `"/deck.html?presenter=1#/3"`.
- [ ] `test_spa_route_launch_is_accepted_only_in_spa_history_mode`: site with `index.html`, `routing_mode="spa_history"`. `path="/reports/42"` succeeds. `path="/reports/42.json"` raises INVALID_LAUNCH, because a suffix gets no fallback. A second app in `static` mode refuses `/reports/42`.
- [ ] `test_launch_without_a_path_or_with_root_opens_root`: `issue()` with no path and with `path="/"` both yield target `/`. Keep the existing assertions in `test_ticket_is_one_use...` untouched.
- [ ] Run on Linux/CI: `pytest tests/codemie/service/hosted_applications/test_launch.py -v`. Expected: PASS.

### Task 3: Point the two existing path tests at a served page

**Files:**
- Modify: `tests/codemie/service/hosted_applications/test_launch.py:45-57`
- Modify: `tests/codemie/service/hosted_applications/test_embedded_gateway.py:123-161`

Test-first: yes - both tests fail today with INVALID_LAUNCH because `queued()` stores a single `visual.html` file, not `deck.html`. They pass after the change.

- [ ] In `test_launch_path_travels_from_ticket_to_view_session`, replace `queued(service, context)` with `queued_site(service, context, {"index.html": ..., "deck.html": ...})`. Keep every path and assertion as is, `/deck.html?presenter=1#/3` included. Import `queued_site` into `test_embedded_gateway.py` from `test_launch`, or move it to `conftest.py` if the repo prefers shared helpers.
- [ ] In `test_a_launch_with_a_path_opens_that_page`, use the same site helper with `b'<html>Deck</html>'` as the `deck.html` body. Leave the `target` and both assertions (`location` and `location.replace(...)`) unchanged.
- [ ] Confirm `test_launch_target.py` has no diff (`git diff --stat`).
- [ ] Run on Linux/CI: `pytest tests/codemie/service/hosted_applications -k "launch or embedded" -v`. Expected: PASS. Then run `make ruff` per `.ai-run/guides/quality-gates.md` on the touched test files and `launch.py`. Report only commands actually run.

## Self-review notes

- negative-constraints: honored (see Global Constraints). The plan does not rewrite `launch.py` beyond one guard line in Task 1, and it leaves the unrelated files alone.
- Open lookups for the implementer, not guessed here: the `VersionCreate` routing-mode field, and the error code attribute name.
