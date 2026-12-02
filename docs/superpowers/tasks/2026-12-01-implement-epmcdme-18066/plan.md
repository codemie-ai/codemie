# MCP Sign-in Discovery Without a Challenge Header: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An eligible bare 401 (no `WWW-Authenticate`) from MCP-Connect enters the existing discovered OAuth flow, which already falls back to the RFC 9728 well-known lookup. Any other bare 401 keeps the broker login.

**Architecture:** The client is unchanged and still raises `BrokerAuthRequiredException` `from e`. The toolkit service catches that exception in two places, tool loading and sign-in repair. It extends `_build_discovery_candidate_from_challenge` with a bare-401 branch that emits the existing candidate dict with `www_authenticate_header=None`. Batching, probe, payloads and warnings run unchanged.

**Tech Stack:** Python, httpx, pytest. **Spec:** `docs/superpowers/tasks/2026-12-01-implement-epmcdme-18066/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- This is a codemie-only change. No codemie-enterprise change and no pin bump. No MCP-Connect change and no UI change.
- Client behaviour stays unchanged: `_is_auth_challenge_response`, the list_tools and `invoke_tool` raise paths, and `from e`. Task 1 only adds a pure helper.
- The code must not read `x-amzn-remapped-www-authenticate`, must not look up metadata for a 403, and must not cache failed lookups.
- Enterprise code is imported lazily inside function bodies from `codemie.enterprise.mcp_auth.dependencies`, following the pattern at `toolkit_service.py:90-128`.
- AR-1 (spec gate) is an ops prerequisite, not a task. The prod backend must reach `https://epam.infongen.com/.well-known/oauth-protected-resource/mcp` and `https://mcp.infongen.com/.well-known/oauth-authorization-server/iCL8id78k` with no proxy, because the discovery fetches set `trust_env=False`. Check with `curl --noproxy '*'` from a backend pod.

## Review Focus

1. A gateway HTML body, or a `url` that is empty, blank or not a string, is not eligible. Covered by Task 1.
2. A broker exception with no `HTTPStatusError` cause (token exchange, `toolkit_service.py:1949`) goes to the broker. Covered by Task 2.
3. When catalog resolution returns `None` and the server has `config=None`, the request goes to the broker. Covered by Task 2.
4. A catalog broker server whose placeholder sits only in the catalog headers (AR-2) goes to the broker with no probe. Covered by Task 2.
5. When a bare-401 server and a header-bearing 401 server are in one request, both go into one probe call, in order. Covered by Task 2.

---

### Task 1: MCP-Connect provenance helper

**Files:** Modify `src/codemie/service/mcp/client.py`, next to `_error_message_from_http_status_error` at `:411-416`. Test `tests/codemie/service/mcp/test_client.py`.

**Interfaces:** Produces `MCP_CONNECT_DOWNSTREAM_URL_KEY = "url"` and `is_downstream_server_response(response: httpx.Response) -> bool`.

**Test-first: yes** — a bare downstream 401 raises a broker exception whose `__cause__` is the readable `HTTPStatusError`. The helper is True only for MCP-Connect's passed-through body shape.

- [ ] **Step 1: Write two failing tests.**
  - `test_list_tools_bare_downstream_401_keeps_http_cause` follows the pattern at `:267-285`. The response body is `{"error": "Unauthorized", "url": "https://epam.infongen.com/mcp"}`. It asserts three things:
    - `__cause__` is an `httpx.HTTPStatusError`.
    - `__cause__.response.json()["url"]` is that URL.
    - `is_downstream_server_response(__cause__.response) is True`.
  - `test_is_downstream_server_response` is parametrized over 401 responses:

    | Body | Expected |
    |---|---|
    | `{"error": "x", "url": "https://h/mcp"}` | True |
    | `{"error": "Invalid access token"}` | False |
    | `{"url": ""}` | False |
    | `{"url": "  "}` | False |
    | `{"url": 5}` | False |
    | `[]` | False |
    | `content=b"<html>"` | False |
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/service/mcp/test_client.py -k downstream -v`. Expected: FAIL with an ImportError.
- [ ] **Step 3: Implement the helper.** It returns True only when `response.json()` is a dict whose `url` value is a non-blank `str`. It returns False on `json.JSONDecodeError`, `UnicodeDecodeError` or `ValueError`. The docstring cites:
  - mcpc `utils/errors.py:243-246` (`build_downstream_error_response`) and `main.py:234-235` (flattening the body to the top level).
  - The fact that MCP-Connect's own 401s carry only `error` (`server/middleware.py:48-66`).
- [ ] **Step 4: Run** the same command. Expected: PASS.

### Task 2: Route an eligible bare 401 into discovery

**Files:** Modify `src/codemie/service/mcp/toolkit_service.py`:
- add the wrapper after `:128`
- change the except chain at `:417-436`
- change the builder at `:624-651`
- change the heal path at `:690-695`

Also modify `.ai-run/guides/integration/mcp-integration.md`. Test `tests/codemie/service/mcp/test_toolkit_service_auth_resolver.py`.

**Interfaces:**
- Consumes `is_downstream_server_response` from Task 1.
- Produces a module-level `is_mcp_auth_enabled() -> bool`, a lazy wrapper that tests also patch.
- Produces `_build_discovery_candidate_from_challenge(cls, mcp_server: MCPServerDetails, exc: MCPToolLoadException | BrokerAuthRequiredException) -> dict[str, Any] | None`.

**Test-first: yes** — an eligible bare-401 broker exception becomes a candidate with `www_authenticate_header is None`. Every ineligible case re-raises the same broker exception and never calls the probe.

- [ ] **Step 1: Write the failing tests.** Add a new helper:

```python
def _bare_401_broker_error(body: object = None, *, with_cause: bool = True) -> BrokerAuthRequiredException:
    """Broker exception shaped as client.py:207-212 raises it; default body is MCP-Connect's downstream shape."""
```

  The default body is `{"error": "Unauthorized", "url": "https://mcp.example.com/api/mcp"}`. The response is a 401 with no `WWW-Authenticate`. Each test patches three things:
  - `codemie.service.mcp.toolkit_service.is_mcp_auth_enabled`, returning True unless the test says otherwise.
  - The probe, as in `:508-537`.
  - `resolve_catalog_config`, with `side_effect=lambda s: s` as at `:676`, unless the test overrides it.

  The tests:
  - `..._bare_downstream_401_becomes_discovery_candidate` (AC1). The candidate has a `None` header, `mcp_resource_url` equal to the configured URL, and the `mcp_config_id`. The test expects `MCPAuthenticationRequiredException`.
  - `..._catalog_bare_401_uses_resolved_config` (AC3). The server has `config=None`. `resolve_catalog_config` returns a server that has a URL, and the candidate carries that URL.
  - `..._bare_401_ineligible_keeps_broker` (AC6, AC7), parametrized. The cases are:
    - a `{"Authorization": "Bearer {{user.token}}"}` header
    - the body `{"error": "Invalid access token"}`
    - `auth_config` is set
    - no URL
    - `with_cause=False`
    - resolution returns `None` and the server has `config=None`

    Each case asserts that the same broker instance is raised and `mock_probe.assert_not_called()`.
  - `..._catalog_broker_server_bare_401_keeps_broker` (AR-2). The server has `config=None`, and the placeholder is only in the resolved catalog headers. Same assertions as the ineligible cases.
  - `..._bare_401_mcp_auth_disabled_keeps_broker` (AC10). The flag is False. The test expects the broker exception, no probe call, and no call to `resolve_catalog_config`.
  - `..._bare_401_failed_probe_yields_warning` (AC5, AC9). It mirrors `:922-983` and is parametrized over `"timeout"` and the trust-rejection reason from `:986`. The test expects one `discovery_failed` warning naming the reason, and no broker exception.
  - `..._batches_bare_and_challenged_401`. A bare-401 server and a `_wrapped_tool_load_error` server go into one probe call. Only the second candidate has a header.
  - `test_ensure_discovered_snapshot_returns_flow_id_on_bare_downstream_401` (AC11). It mirrors `:2455-2479`. The test expects `"flow-healed-1"`, and the captured candidate header is `None`.
  - `test_ensure_discovered_snapshot_placeholder_bare_401_returns_none`. The test expects `None`, and the probe-runner is not called.
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/service/mcp/test_toolkit_service_auth_resolver.py -k bare -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - **Wrapper.** Add `is_mcp_auth_enabled()` next to the wrappers at `:104-128`.
  - **Builder.** Keep the `:631` guard and add a `BrokerAuthRequiredException` branch. It returns `None` in any of these cases:
    - `cls._legacy_token_resolver.can_handle(server_config)` is True.
    - `cls._find_http_status_error(exc)` is missing, is not a 401, or has a `WWW-Authenticate` header.
    - `is_downstream_server_response(cause.response)` is False.

    Otherwise the branch sets `www_authenticate = None` and logs one info line, "Bare 401 routed to well-known metadata lookup", with `cls._sanitize_url_for_log(server_config.url)`. The header branch at `:634-641` and the dict at `:643-651` stay as they are.
  - **Tool loading.** In `_process_single_server_for_tools`, add `except BrokerAuthRequiredException as exc:`. It calls `raise` when `not is_mcp_auth_enabled()`, before `_with_resolved_catalog_config`. Otherwise it runs the builder on the resolved server, calls `raise` when the result is `None`, and returns `(None, None, candidate)`. Update the docstring at `:398-401`.
  - **Heal path.** In `ensure_discovered_snapshot_for_server`, change the handler to `except (MCPToolLoadException, BrokerAuthRequiredException) as exc:` and keep `MCPAuthenticationRequiredException` mapping to `None`. The heal path needs no flag check, because the initiate route exists only when MCP auth is on (`enterprise/mcp_auth/router.py:522-525`).
  - **Renames.** Rename the test at `:567` to `test_get_mcp_server_tools_does_not_discover_tool_load_error_with_bare_401`. Rename the test at `:2502` to `test_ensure_discovered_snapshot_returns_none_when_tool_load_error_has_bare_401`.
  - **Guide.** Add a `## Bare 401 Routing` section to the guide. A bare tools/list 401 goes to the well-known lookup only when all of these hold:
    - MCP auth is on.
    - The server has a URL.
    - The server has no `auth_config`.
    - The headers have no `{{user.token}}` placeholder.
    - MCP-Connect's body has a top-level `url` (`client.py::is_downstream_server_response`).

    Any other bare 401 goes to the broker.
- [ ] **Step 4: Run** `poetry run pytest tests/codemie/service/mcp/test_toolkit_service_auth_resolver.py tests/codemie/service/mcp/test_client.py -v`. Expected: all tests pass, including the existing bare-401 tests (`test_client.py:267`, `:1072`, and the two renamed tests).
