# EPMCDME-17976 CLI Self-Update Guidance Implementation Plan

> **For agentic workers:** Steps use checkbox (`- [ ]`) syntax for tracking. Commit per task using the repository's existing convention.

**Goal:** Both HTTP 426 unsupported-CLI-version messages recommend `Run: codemie self-update` instead of `Run: npm install -g @codemieai/code`.

**Architecture:** Suffix-only text change in `_check_cli_version` (`src/codemie/enterprise/litellm/proxy_router.py:483-527`), the sole producer of the 426. The recovery hint moves into one module-level constant used by both raise branches, so the two paths cannot drift.

**Tech Stack:** Python, FastAPI `HTTPException`, pytest.

**Spec:** none (inline requirements); technical analysis at `docs/superpowers/tasks/2026-11-27-epmcdme-17976-cli-self-update-guidance/technical-analysis.md`.

## Acceptance criteria

- [ ] The unsupported-version 426 `detail` ends with `Run: codemie self-update` in both branches (unparseable header, below minimum).
- [ ] The `detail` still states the installed CLI version (raw header or parsed version) and the minimum required version.
- [ ] No 426 `detail` contains `npm install -g @codemieai/code`.

## Global Constraints

- Exact hint text: `Run: codemie self-update`.
- Out of scope: `config/katas/mastering-codemie-code-cli/steps.md` (first-install step, not an unsupported-version message). Log messages, status code, and the first two sentences of `detail` stay unchanged.

## Review Focus

- Invalid-header branch (`"not-a-version"`) must get the new hint too, not only the below-minimum branch; the parametrized test covers both.

---

### Task 1: Replace the npm upgrade hint with `codemie self-update`

**Test-first: yes — a parametrized `TestCheckCliVersion` test over the invalid-header and below-minimum paths fails because `detail` still contains `npm install` and lacks `codemie self-update`.**

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_router.py` (constants block ~`:120-139`; `detail` strings at `:514` and `:525`)
- Test: `tests/enterprise/litellm/test_proxy_router.py` (`TestCheckCliVersion`, `:2893-2981`)

**Interfaces:**
- Produces: module constant `CLI_UPGRADE_HINT = "Run: codemie self-update"` in `proxy_router.py`.

- [ ] **Step 1: Write the failing test** — add to `TestCheckCliVersion`, reusing `_make_request` and the existing `config` patch pattern:

```python
@pytest.mark.parametrize("header", ["not-a-version", "0.9.0"])
def test_rejection_recommends_self_update(self, header):
    """Both 426 paths recommend `codemie self-update`, never npm install."""
    request = self._make_request({HEADER_CODEMIE_CLI: header})
    with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
        mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
        with pytest.raises(HTTPException) as exc_info:
            _check_cli_version(request)
    detail = exc_info.value.detail
    assert detail.endswith("Run: codemie self-update")
    assert "npm install" not in detail
    assert header in detail and "1.0.0" in detail
```

- [ ] **Step 2: Run it, expect FAIL** — `poetry run pytest tests/enterprise/litellm/test_proxy_router.py -k TestCheckCliVersion -v`; both new cases fail on the `endswith` assertion.

- [ ] **Step 3: Implement** — add `CLI_UPGRADE_HINT` next to the other module constants (~`:126`), and replace the third f-string line of each `detail` (`:514`, `:525`) with the constant (e.g. `CLI_UPGRADE_HINT` as the final concatenated part). Nothing else in the function changes.

- [ ] **Step 4: Run it, expect PASS** — same command; all `TestCheckCliVersion` tests pass (existing 10 + 2 new cases).
