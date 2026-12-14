# Disallow MP4 uploads to File datasources (EPMCDME-14362) Implementation Plan

> **Superseded:** the hard-coded `IndexKnowledgeBaseDisallowedFileTypes` enum in this plan was replaced by a YAML-driven `file_loader.excluded_extensions` list. See `../2026-10-16-file-datasource-common-extension-exclusion/plan.md`. Behavior and the 422 message are unchanged.

**Goal:** Reject `.mp4` in newly uploaded `files` on create and edit File datasource requests with a 422 using the contract C6 message.

**Architecture:** Deny-list enum plus one shared check function in `src/codemie/rest_api/models/index.py`, wired into a `@field_validator("files")` on each request class. Only that file and `tests/codemie/rest_api/models/test_index_models.py` change.

**Conventions:** Commit per task using the repository's existing convention (`.ai-run/guides/standards/git-workflow.md`, branch EPMCDME-14362-disallow-mp4-extension). Follow `.ai-run/guides/testing/testing-patterns.md`. Run quality gates per `.ai-run/guides/quality-gates.md` (done by the calling flow, not a task).

## Acceptance criteria

- POST and PUT `/v1/index/knowledge_base/file` with any new `.mp4` file (any case, e.g. `CLIP.MP4`, `a.b.mp4`) fail with 422 and nothing is stored.
- `details[0].msg` equals exactly: `Unsupported file type: <names in upload order, comma+space>. Files with extension <distinct sorted .exts, comma+space> cannot be indexed. Remove them and try again.`
- All offending names appear in one error; one disallowed file rejects the whole request.
- `.mp4` (dotfile), `clip.mp4.txt`, and empty/None filename are accepted by this rule.
- `uploaded_files` is never checked; update with `files=None` raises no error.
- Check order is count, then size, then extension: an oversize `.mp4` yields the size error.
- `IndexKnowledgeBaseDisallowedFileTypes.values()` is disjoint from `IndexKnowledgeBaseFileTypes.values()`.

## Task 1 — Enum, shared check, wiring on both requests

**Files:** Modify `src/codemie/rest_api/models/index.py`; test in `tests/codemie/rest_api/models/test_index_models.py`.

Test-first: yes — a request with `files=[clip.mp4]` raises `RequestValidationError` whose message is the C6 string; fails now because no extension check exists.

- [ ] Write the failing tests in Task 2's cases first (at minimum the `clip.mp4` rejection on both classes), then run them and see them fail.
- [ ] After `IndexKnowledgeBaseFileTypes` (`index.py:1808-~1839`), add the new symbols (do not exist yet):

```python
class IndexKnowledgeBaseDisallowedFileTypes(Enum):
    MP4 = 'mp4'

    @classmethod
    def values(cls):
        return [item.value for item in cls]
```

- [ ] Add a module-level `validate_files_not_disallowed(files)` before `UpdateKnowledgeBaseFileRequest` (`index.py:1625`) or next to the enum. It must: skip `None`; compute `get_file_extension(f.filename or "")` per file (already imported, `index.py:1916`); collect files whose extension is in `IndexKnowledgeBaseDisallowedFileTypes.values()`; if any, raise one `RequestValidationError([{"loc": ["files"], "msg": <C6>, "type": "value_error"}])` as in the sibling checks (`index.py:1890-1901`); else return `files` unchanged. Names are original `filename` in upload order joined by `", "`; extensions are distinct, sorted ascending, prefixed with `.`, joined by `", "`. The message must match contract C6 character for character (full stop after the first sentence and after `cannot be indexed`).
- [ ] `UpdateKnowledgeBaseFileRequest`: add `@classmethod @field_validator("files")` method calling the function, defined AFTER `validate_files_sizes` (`index.py:1661-~1700`) so order is count, size, extension. Follow that class's `@classmethod` style.
- [ ] `IndexKnowledgeBaseFileRequest`: add `@field_validator("files")` (no `@classmethod`, per local style) after `validate_files_sizes` (`index.py:1886` onward, including its image-size branch), calling the function.
- [ ] Run the tests; they pass. Commit.

## Task 2 — Model-level tests for both request classes

**Files:** Modify `tests/codemie/rest_api/models/test_index_models.py` (add to `TestIndexKnowledgeBaseFileRequest` at line 60 and `TestUpdateKnowledgeBaseFileRequest` at line 166; reuse their `mock_attrs` fixtures and the `MagicMock(spec=UploadFile)` pattern with `.size` and `.filename`).

Test-first: yes — these assert the edge-case table; written alongside Task 1, each fails before the validators exist.

- [ ] Parametrized rejection on both classes (assert the exact C6 message via `str(exc_info.value)` or `.errors()`): `clip.mp4`, `CLIP.MP4`, `a.b.mp4`.
- [ ] Parametrized acceptance on both classes: `.mp4`, `clip.mp4.txt`, `filename=None`, `''`.
- [ ] Several `.mp4` plus a `.pdf`: rejected; message lists only the `.mp4` names in upload order.
- [ ] `a.mp4`, `b.MP4`: one message, `.mp4` listed once.
- [ ] Oversize `.mp4` (size above `config.FILES_STORAGE_MAX_UPLOAD_SIZE`): error is the size error ("File too large"), not the extension error.
- [ ] Update request: `files=None` raises no error; `uploaded_files` containing `old.mp4` with a valid new `.txt` in `files` is accepted.
- [ ] Add to `TestIndexKnowledgeBaseFileTypes` (line 30) an assertion that `set(IndexKnowledgeBaseDisallowedFileTypes.values())` is disjoint from `set(IndexKnowledgeBaseFileTypes.values())`; add the import.
- [ ] Run `tests/codemie/rest_api/models/test_index_models.py`; all pass. Commit.
