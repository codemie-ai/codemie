# YAML-driven file datasource extension exclusion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reject `.mp4` (and any extension listed in YAML) on file-datasource upload via a YAML-driven list instead of the branch's hard-coded enum.

**Architecture:** `FileConfig` gets `excluded_extensions`; YAML sets `[.mp4]` under `file_loader`. The shared helper in `rest_api/models/index.py` reads `FILE_CONFIG.excluded_extensions` at call time. Commit per task using the repository's existing convention.

**Tech Stack:** Python, Pydantic, FastAPI `RequestValidationError`, pytest.

**Spec:** inline requirements; technical analysis at `technical-analysis.md` in this folder.

## Acceptance criteria

- POST/PUT file datasource with `clip.mp4` or `CLIP.MP4` returns 422, `loc ["files"]`, type `value_error`, message "Files with extension <.ext, ...> are not supported and cannot be indexed: <names>."
- `.pdf`, `.zip`, `.mp3`, `.mp4` dotfile and `clip.mp4.txt` still accepted; `files=None` accepted on update.
- The blocked list comes from `file_loader.excluded_extensions` in `config/datasources/datasources-config.yaml`; the enum `IndexKnowledgeBaseDisallowedFileTypes` no longer exists.
- Patching `FILE_CONFIG.excluded_extensions` changes validation behaviour.
- No codemie-ui or `v1/info` change.

## Global Constraints

- Backend only; file upload only; ZIP contents (`expand_zip_file`) untouched; no index-time skipping.
- Do not reuse `code_loader.excluded_extensions.common` (contains supported `.zip`, `.mp3`).
- `index.py` already imports from `codemie.datasource.datasources_config` at line 31; extend that import (no cycle).
- Both `validate_files_extensions` hooks (`index.py:~1730`, `~1976`) stay and keep calling `validate_files_not_disallowed`.

## Review Focus

- Mixed-case config entry (`.MP4`) must still block `clip.mp4`.
- Malformed non-list `excluded_extensions` value (e.g. a string, None) must not crash validation.
- Filename with trailing whitespace (`clip.mp4 `) must still be blocked.
- Empty list must block nothing.

---

### Task 1: Config field and YAML entry

**Files:**
- Modify: `src/codemie/datasource/datasources_config.py:82` (`FileConfig`)
- Modify: `config/datasources/datasources-config.yaml:141-143` (`file_loader`)
- Test: `tests/codemie/rest_api/models/test_index_models.py`

**Interfaces:**
- Produces: `FILE_CONFIG.excluded_extensions: List[str]` (dotted, as written in YAML).

Test-first: yes — `test_file_config_excludes_mp4` asserts `".mp4" in FILE_CONFIG.excluded_extensions`; fails with AttributeError before the field exists.

- [ ] **Step 1:** Add `test_file_config_excludes_mp4` to `test_index_models.py` (import `FILE_CONFIG` from `codemie.datasource.datasources_config`). Run `poetry run pytest tests/codemie/rest_api/models/test_index_models.py -k excludes_mp4`; expect FAIL.
- [ ] **Step 2:** Add `excluded_extensions: List[str] = Field(default_factory=list)` to `FileConfig` (import `List`/`Field` if missing); add `excluded_extensions: [.mp4]` under `file_loader` with a one-line comment that it is separate from `code_loader` lists.
- [ ] **Step 3:** Re-run the test; expect PASS.

### Task 2: YAML-driven helper and tests

**Files:**
- Modify: `src/codemie/rest_api/models/index.py:31` (import `FILE_CONFIG`), `:1625-1659` (delete enum, rewrite helper)
- Test: `tests/codemie/rest_api/models/test_index_models.py`

**Interfaces:**
- Consumes: `FILE_CONFIG.excluded_extensions` from Task 1.
- Produces: `validate_files_not_disallowed(files)` with unchanged signature and error contract.

Test-first: yes — `test_patched_excluded_extensions_changes_behaviour` patches `FILE_CONFIG.excluded_extensions` to `[".PDF"]` and expects a `.pdf` upload rejected and `.mp4` accepted; fails while the enum is hard-coded.

- [ ] **Step 1:** In `test_index_models.py`: remove the `IndexKnowledgeBaseDisallowedFileTypes` import; rewrite `test_disallowed_types_disjoint_from_allowed` to assert the normalised `FILE_CONFIG.excluded_extensions` (lowercase, leading dot stripped) is disjoint from `IndexKnowledgeBaseFileTypes.values()`; add the patched-list test (use `monkeypatch.setattr(FILE_CONFIG, "excluded_extensions", [...])`, parametrised over `_REQUESTS` like the existing MP4 cases); add a malformed-value case (`monkeypatch` to `"mp4"` string and `None`: no exception, nothing blocked).
- [ ] **Step 2:** Run the module; expect the patched-list test FAIL, existing MP4 cases PASS.
- [ ] **Step 3:** In `index.py` delete `IndexKnowledgeBaseDisallowedFileTypes`; add `FILE_CONFIG` to the line-31 import; in `validate_files_not_disallowed` read `FILE_CONFIG.excluded_extensions` per call, normalise to a set of lowercase entries without leading dot (non-list value yields empty set), keep the whitespace strip, `files is None` early return, and the single `RequestValidationError` (loc `["files"]`, type `value_error`, same message, distinct sorted extensions with leading dot). Remove `Enum` import only if now unused.
- [ ] **Step 4:** Run `poetry run pytest tests/codemie/rest_api/models/test_index_models.py`; expect all PASS.
- [ ] **Step 5:** Run ruff per `.ai-run/guides/quality-gates.md` (read it for the exact command); expect clean.
