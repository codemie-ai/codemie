# Technical Analysis — Disallow MP4 uploads to File datasources (backend, `codemie/`)

**Date**: 2026-10-09
**Scope**: `codemie/` only. The frontend has its own analysis in `codemie-ui/`.
**Contract**: [contract.md](./contract.md) — the only coupling between the two sides.

---

## Problem

Creating or editing a File datasource accepts an `.mp4` upload and saves successfully. The failure
surfaces only after reindexing starts: "No chunks were imported for datasource '…'. All files were
skipped or failed to process."

### Root cause

1. `IndexKnowledgeBaseFileRequest` (`src/codemie/rest_api/models/index.py:1842`, create) and
   `UpdateKnowledgeBaseFileRequest` (`:1625`, edit) validate **file count and size only**. Neither
   looks at the extension.
2. `FileDatasourceService._process_upload_file` (`src/codemie/service/datasource/file_datasource_service.py:251`)
   stores whatever it receives.
3. At indexing time `extract_documents_from_bytes`
   (`src/codemie/datasource/loader/file_extraction_utils.py:122`) picks a loader with
   `LOADERS.get(file_ext, PlainTextLoader)`. `mp4` is not in `LOADERS`, so the binary is read as
   plain text and produces no chunks.

`IndexKnowledgeBaseFileTypes` (`index.py:1808`) lists the extensions with dedicated loaders; it is not
an allow-list at upload time, and unknown extensions intentionally fall back to plain text. This
change must therefore add a **deny-list**, not tighten an allow-list.

---

## Decision

Extension-based deny-list, expressed as an `Enum` parallel to the existing one. MIME-type validation
is **not** introduced here (follow-up ticket). Python's `mimetypes` module is therefore not used in
this change.

```python
class IndexKnowledgeBaseDisallowedFileTypes(Enum):
    MP4 = 'mp4'

    @classmethod
    def values(cls):
        return [item.value for item in cls]
```

Naming and the `values()` classmethod deliberately mirror `IndexKnowledgeBaseFileTypes`, so adding a
disallowed extension later is a one-line enum member and reads the same as the existing code.

**Why an Enum and not a `config` setting:** the project already models file types as Enums and the
request asked for that shape. A `config` env var can be layered on later without changing the contract.

---

## Change plan

### 1. Enum — `src/codemie/rest_api/models/index.py`

Add `IndexKnowledgeBaseDisallowedFileTypes` directly after `IndexKnowledgeBaseFileTypes`
(after line ~1839), as shown above.

### 2. Shared check — same module

One module-level function used by both request classes. Behaviour:

- Take the list of `UploadFile`.
- For each, `get_file_extension(file.filename or "")` (already imported and used at `index.py:1916`;
  defined at `src/codemie/core/utils.py:795`, lowercases and strips the dot — matches contract C2).
- Collect every file whose extension is in `IndexKnowledgeBaseDisallowedFileTypes.values()`.
- If any: raise one `RequestValidationError` with `loc: ["files"]`, `type: "value_error"` and the
  contract C6 message (all offending names, distinct sorted extensions with a leading dot).
- Otherwise return the files unchanged.

Keep the function the single place that decides "is this file disallowed", so the MIME follow-up adds
its condition there and neither request class changes.

Do not build anything for the MIME follow-up now.

### 3. Wire into both requests

- `IndexKnowledgeBaseFileRequest` (`:1842`): add a `@field_validator("files")` method calling the
  function. Follow the local style — these validators have no `@classmethod`.
- `UpdateKnowledgeBaseFileRequest` (`:1625`): same, but `files` is `Optional[List[UploadFile]]`, so
  treat `None` as nothing to validate. Follow the local style — these use `@classmethod`.
- Order: count → **extension** → sizes. An over-size `.mp4` then reports the unfixable-by-resizing
  problem first. Not contract-critical.

### 4. What does not change

- Router handlers (`routers/index.py:2415` POST, `:1688` PUT): validators run while the request model
  is built via `Depends()`, before the handler body, so nothing is created or stored on rejection.
  This is why contract C4 holds with no router change.
- `_process_upload_file`, loaders, `IndexKnowledgeBaseFileTypes`, `LOADERS`.
- `/v1/files` (chat and generic file upload) is a different endpoint and is untouched.

---

## Verified facts the implementation can rely on

- The 422 envelope is `{"error": {"message", "details": [{loc, msg, type}]}}`; the SDK test harness
  asserts on `details[0]["msg"]` (`codemie-sdk/test-harness/codemie_test_harness/tests/utils/base_utils.py:153`).
  Raising `RequestValidationError` from a field validator is the established pattern in this file
  (count and size checks), so the new error comes out in the same shape.
- No existing test or fixture uploads an `.mp4` to a file datasource. The `.mp4` mentions in
  `test_file_indexing.py` are description strings only; the large-file test data is `large_file.txt`.

---

## Edge cases to cover

| Case | Expected |
|---|---|
| `clip.mp4` | rejected |
| `CLIP.MP4` | rejected (extension lowercased) |
| `a.b.mp4` | rejected (last extension) |
| `.mp4` (dotfile, no extension) | **accepted** by this rule — matches contract C2 |
| `clip.mp4.txt` | accepted (extension is `txt`) |
| `filename=None` / empty | accepted by this rule (extension empty) |
| Several `.mp4` plus a `.pdf` | whole request rejected; message lists only the `.mp4` names |
| Mixed-case duplicates (`a.mp4`, `b.MP4`) | one message, extension listed once as `.mp4` |
| `.mp4` over the size limit | extension error (ordering above) |
| Update request with `files=None` | no error |
| Update that keeps an already-stored `.mp4` in `uploaded_files` | not blocked (contract C3) |
| Enum disjointness | `IndexKnowledgeBaseDisallowedFileTypes.values()` ∩ `IndexKnowledgeBaseFileTypes.values()` is empty — guards against disallowing a supported type |

---

## Tests (written only when requested — repo rule in `AGENTS.md`)

Natural home: `tests/codemie/rest_api/models/test_index_models.py`, which already has
`test_validate_*` cases for both request classes. Add model-level cases for the table above on both
classes, plus the disjointness assertion. One router-level 422 assertion each for POST and PUT is
optional.

The SDK harness (`codemie-sdk/test-harness/.../test_file_indexing.py`) already has the pattern for an
end-to-end negative test (`assert_response(..., 422, "<message>")`) if one is wanted later.

---

## Risks and blast radius

- **Behaviour change for API/SDK callers.** Anything posting `.mp4` to these endpoints now gets 422.
  This is the intended fix; mention it in the MR. `codemie-sdk` `createFileDatasource` goes through
  the same endpoint.
- **Not covered:** `.mp4` inside a ZIP (contract open question 1) and `.mp4` renamed to another
  extension. Both are knowingly out of scope; the latter is what the MIME follow-up addresses.
- **Low:** no schema, DB, config or router change. Two validators and one helper plus an enum.

---

## Open items for the implementer

- Confirm the final C6 string in code matches the contract character for character, including the
  full stop and the leading dot on extensions.
- Quality gates: `.ai-run/guides/quality-gates.md` (ruff etc.). Tests/git only on explicit request.

---

## Hand-off to complexity assessment

Backend surface: one `models/index.py` file (enum, one function, two validators). No new dependency,
no migration, no router change. Run the assessor against this folder
(`codemie/docs/stories/2026-10-09-disallow-mp4-file-datasource/`).
