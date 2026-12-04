# Brand-aware generic thought label (EPMCDME-16332, backend) Implementation Plan

**Goal:** The generic chat thought label is "{productName} Thoughts" only when a brand file is configured and loaded. With no brand file, or on any error, it is "CodeMie Thoughts". History projection still accepts the old label.

**Architecture:** One new failure-safe function in a new module `src/codemie/service/brand_label.py`. It first checks that a brand file exists, using the shared resolver `brand_config_path()` (`email_brand/loader.py:195`, already reused by `customer_config_service.py:41`). Only then does it read `get_email_brand()` (`loader.py:262`). It does this because `get_email_brand()` returns the packaged default (`templates/email/defaults.yaml`, productName "Platform") when no file exists. The whole function is wrapped in `except Exception`, like `_load_brand_links` (`customer_config_service.py:238`). It lives outside `email_brand/` because the label is not email-specific. It adds no field to the brand package or loader, and does not copy the path logic.

Commit per task using the repository's existing convention (subject `EPMCDME-15168: Capital sentence`).

---

### Task 1 — Failure-safe label source

**Files:** create `src/codemie/service/brand_label.py`; test `tests/codemie/service/test_brand_label.py`.

- Test-first: yes — use real files with `BRAND_CONFIG_PATH`/`tmp_path` and `reset_email_brand_cache()` (setup and teardown). Cases: (a) no brand file (`BRAND_CONFIG_PATH` unset, `brand_config_path` patched to a missing path) returns "CodeMie Thoughts", not "Platform Thoughts"; (b) valid file with `identity.productName: Acme` returns "Acme Thoughts"; (c) invalid file (bad YAML or unknown key) returns "CodeMie Thoughts" and does not raise; (d) `get_email_brand` patched to raise a plain `Exception` returns "CodeMie Thoughts"; (e) valid file with no `identity.productName` (for example only `links`) returns "CodeMie Thoughts".
- New symbols (full code, nothing else):

```python
LEGACY_GENERIC_THOUGHTS_LABEL = "CodeMie Thoughts"

def generic_thoughts_label() -> str:
    """Return "{productName} Thoughts" when a brand file names the product; else "CodeMie Thoughts". Never raises."""
```

- Logic: `if not brand_config_path().is_file()` return the legacy label. Otherwise take `get_email_brand().product_name`. Fall back to legacy when it is blank, or when it equals the packaged default productName (read once from `DEFAULTS_PATH` in `loader.py:39` with `yaml.safe_load`). That second check covers a brand file that sets no `identity.productName`. Log a warning on failure. Import `brand_config_path`, `get_email_brand`, `DEFAULTS_PATH` from `codemie.service.email_brand.loader`. Import the module in the test to confirm no import cycle.

### Task 2 — Callbacks and langgraph agent use the source

**Files:** modify `src/codemie/agents/callbacks/agent_streaming_callback.py:107` (uses ~156, 196, 282), `agent_invoke_callback.py:51` (uses ~227, 235, 264); `src/codemie/agents/langgraph_agent.py:1605`; tests under `tests/codemie/agents/callbacks/` (add `test_generic_thought_label.py`).

- Test-first: yes — with `generic_thoughts_label` patched to "Acme Thoughts", a streaming callback and an invoke callback emit a generic thought named "Acme Thoughts"; unpatched with no brand file they emit "CodeMie Thoughts".
- Keep `GENERIC_TOOL_NAME` on both classes (needed by `tests/codemie/agents/test_langgraph_multi_assistant_supervisor.py:866`). Set it so it gives the current label (class attribute assigned from `generic_thoughts_label()` at import is acceptable, since a brand change needs a restart; if a test must patch it per case, read it through the instance instead). Point `langgraph_agent.py:1605` at the same value. Existing tests must pass without edits.

### Task 3 — History projection accepts old and current label

**Files:** modify `src/codemie/service/conversation/history_projection_service.py:42-43, 223, 232`; test `tests/codemie/service/conversation/test_history_projection_service.py`.

- Test-first: yes — a Tool thought named "CodeMie Thoughts" is not replayable with brand "Acme" and with no brand; a thought named "Acme Thoughts" is not replayable when brand "Acme" is set (it fails today because neither set holds it).
- Keep module constants `GENERIC_THOUGHT_NAMES` (holds at least "CodeMie Thoughts") and `NORMALIZED_GENERIC_THOUGHT_NAMES`. In `_is_replayable_tool`, test the name against the union of the constant and `generic_thoughts_label()`, and the normalized name (`_normalize_tool_name`) against the union of the normalized constant and the normalized current label. Do not cache the label at import in this module, so tests can patch it.

### Task 4 — Export docstring

**Files:** modify `src/codemie/service/conversation/export_utils.py:198` (docstring only).

- Test-first: no — Docstring says the match is case-insensitive on "thoughts", so any brand label is covered. No logic change.

---

## Negative-constraint pass

- Label must not use the packaged default "Platform" when no brand file exists: Task 1 checks `brand_config_path().is_file()` first and tests case (a) and (e).
- Do not duplicate the path resolver: Task 1 imports `brand_config_path`.
- No new config key, package field, or env var: Task 1 only wraps the existing loader. Honored.
- Startup validation in `rest_api/main.py` stays the only failure path: Task 1 catches all errors at run time. Honored.
- No loader change, no export logic change, no UI/SDK/harness change, no stored-history rewrite, no run-time reload: no task touches them.
- Old label stays accepted: Task 3.
- `GENERIC_TOOL_NAME` symbol stays: Task 2.
