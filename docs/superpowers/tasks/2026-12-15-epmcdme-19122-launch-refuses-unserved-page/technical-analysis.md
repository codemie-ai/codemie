# Technical Research

**Task**: hosted-applications launch manifest (EPMCDME-19122 verification)
**Generated**: 2026-12-15
**Research path**: filesystem

## 1. Original Context

verify BE changes according to EPMCDME-19122: "Hosted apps: launch refuses a page the version does not serve". `HostedApplicationLaunchService.issue` given a path other than `/` must resolve it against the version manifest (decode_content_path + resolve_asset(html_navigation=True), manifest from shared ImmutableContentCache) and raise INVALID_LAUNCH (422) when not served. Tests: missing page, existing page, SPA route; test_launch_path_travels_from_ticket_to_view_session must use a page the fixture archive contains. Out of scope: UI, Share link, access rules.

## 2. Codebase Findings

### Existing Implementations
- Gateway lookup: `src/codemie/hosted_apps_gateway/content.py:302-317` — `decode_content_path(raw_path)`, then `self.cache.manifest(version, attempt)` (cache = `ImmutableContentCache.shared(storage)`, line 89), then `resolve_asset(manifest, path, html_navigation=navigation(request))`.
- Thumbnail service: `service/hosted_applications/thumbnails.py:111,144-147` — `ImmutableContentCache.shared(self.storage)`; `version.model_dump(), attempt.model_dump()` passed to `cache.manifest`.
- `core/hosted_applications/manifest.py:153-173` `resolve_asset`: empty path -> entrypoint; trailing `/` -> index.html; exact file; else, if routing_mode == spa_history and html_navigation and no suffix -> entrypoint; otherwise FILE_NOT_FOUND 404.
- `core/hosted_applications/paths.py:68` `decode_content_path(bytes)` requires leading `/`, returns the path without the leading slash, raises FILE_NOT_FOUND.
- `launch.py:68` `launch_target` is the path-shape validation (unchanged by the diff); `invalid_launch()` at line 64 is INVALID_LAUNCH (default status 422 assumed from the ticket; not re-verified).

### Diff of `src/codemie/service/hosted_applications/launch.py` (uncommitted)
```
+from codemie.core.hosted_applications.manifest import resolve_asset
+from codemie.core.hosted_applications.paths import decode_content_path, local_target   (local_target already imported)
+from codemie.hosted_apps_gateway.cache import ImmutableContentCache
 ... in issue(), after _eligible_version / VERSION_NOT_ACCEPTED check, inside the tx with the quota row locked:
+            if target_path != "/":
+                await self._require_served(tx, version, target_path)
+    async def _require_served(self, tx, version, target_path):
+        attempt = await tx.session.get(Attempt, version.accepted_attempt_id)
+        if attempt is None:
+            raise invalid_launch()
+        manifest = await ImmutableContentCache.shared(self.catalog.storage).manifest(
+            version.model_dump(), attempt.model_dump())
+        raw = target_path.partition("#")[0].partition("?")[0].encode("ascii")
+        try:
+            resolve_asset(manifest, decode_content_path(raw), html_navigation=True)
+        except HostedApplicationError as exc:
+            raise invalid_launch() from exc
```
`Attempt` is presumably already imported in launch.py (not verified by grep; the module imports `aliased` and models). Check it compiles.

### Other touched code (unrelated to the ticket)
`rest_api/routers/customer_config.py` (adds hosted apps to GET /applications, now requires authenticate), `config/customer/customer-config.yaml`, `.codemie/codemie-cli.config.json`, `.ai-run/sdlc-factory/doctor.json`, untracked `.hosted-apps-storage/`. These are not part of EPMCDME-19122 and should be excluded from the MR.

### Decisions Already in the Code
Gateway and thumbnails share one ImmutableContentCache per storage, so the launch reuses the cached manifest. Query and fragment are stripped before lookup, which matches the gateway, which resolves path only.

### Task Statements Checked Against the Code
- "same lookup as the gateway": holds (decode_content_path + resolve_asset(html_navigation=True)). The gateway also rejects reserved `_platform` prefix; `local_target` in launch_target already covers it per its docstring.
- "no path still opens /": holds (`target_path != "/"` guard; None -> "/"). An explicit path "/" also skips the check, which is fine since the entrypoint is always served.
- "path-shape validation unchanged": holds; `launch_target` is not in the diff.
- "manifest read inside the tx while the quota row is locked": holds (call is within `async with ...transaction`, after `lock_quota`).

### Consumers of Changed Contracts
`issue()` callers: launch handoff (tests `test_launch.py`, `test_embedded_gateway.py:135` uses `/deck.html?presenter=1#/3` — check whether it goes through `issue` against a real fixture), the router for launch. Not exhaustively traced.

## 3. Documentation Findings
No guide read beyond AGENTS.md index; `.ai-run/guides/` not exhaustively reviewed.

## 4. Testing Landscape
- **No test changes exist in the working tree** (git status shows no modified test files). The AC demands tests for missing page, existing page, and SPA route, and the update to the existing test: all missing.
- `tests/codemie/service/hosted_applications/test_launch.py:45-57` `test_launch_path_travels_from_ticket_to_view_session` still issues `path="/deck.html?presenter=1#/3"`. `queued()` (`test_worker.py:40`) uploads `b"<html>Safe visual</html>"` as a single HTML file with a `static` routing_mode manifest (`test_worker.py:289`), so `/deck.html` is most likely NOT in the manifest. This test would now fail with INVALID_LAUNCH (inference; not run, since fixtures import fcntl and need Linux).
- `test_launch_target.py` covers path shape only, with launch_target patched. `test_embedded_gateway.py:135` uses the same `/deck.html` target, probably with a stub and not through `issue`.

## 5. Configuration and Environment
None relevant.

## 6. Risk Indicators
- Speculative: the existing travel test fails until its path or fixture is changed (the filename that `queued` gives the archive decides this; check `begin_version` filename arg).
- Required tests absent (missing page, existing page, SPA route with spa_history manifest).
- Non-ticket changes in the tree (customer_config router, yaml, CLI config, doctor.json, .hosted-apps-storage) must not ship in this MR.
- `_require_served` does a manifest read under the quota row lock; the first read per version hits storage (ticket accepts this).
- `version.accepted_attempt_id` None would make `session.get` raise or return None; the code maps a missing attempt to INVALID_LAUNCH, but None id was not checked.
- Non-ASCII target would raise UnicodeEncodeError at `.encode("ascii")`, but launch_target already guarantees printable ASCII.
- Tests were not run (Windows host, fcntl).

## 7. Summary for Complexity Assessment
Small change: one service file, about 20 lines, reusing the existing resolve_asset, decode_content_path and ImmutableContentCache.shared, the same pattern as the gateway and thumbnails. The implementation matches the ticket's behavioural AC (non-root path resolved with html_navigation=True, errors mapped to INVALID_LAUNCH, root and no-path unchanged, the lookup inside the transaction).

The test side is incomplete: no test files are modified, new tests are missing, and the existing travel test likely breaks.

## 8. External References
Jira EPMCDME-19122 was not fetched; the ticket body in task_context was used.
