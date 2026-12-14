# Technical Research

**Task**: datasource file upload excluded_extensions ui
**Generated**: 2026-10-16
**Research path**: codegraph

---

## 1. Original Context

task_context: Block .mp4 uploads when the user selects datasource type "file". Replace the branch's one-off MP4 blocking (enum IndexKnowledgeBaseDisallowedFileTypes, helper validate_files_not_disallowed and the two @field_validator("files") hooks, all in src/codemie/rest_api/models/index.py) with a YAML-driven list. Approved design: add `excluded_extensions: List[str] = Field(default_factory=list)` to FileConfig in src/codemie/datasource/datasources_config.py; add `excluded_extensions: [.mp4]` under `file_loader` in config/datasources/datasources-config.yaml; the shared validator reads FILE_CONFIG.excluded_extensions at call time (normalise lowercase, no dot; keep whitespace strip, files=None accepted, RequestValidationError loc ["files"] / "Unsupported file type: ..." message). A separate list is needed because code_loader.excluded_extensions.common contains .zip and .mp3, supported File types. OUT OF SCOPE: ZIP contents (expand_zip_file untouched), index-time skipping, SharePoint/Git/SVN. Reference plan: /Users/domas_astrauskas/.claude/plans/as-this-working-branch-compressed-thimble.md. Facts already established by earlier research (verify, do not just trust): index.py already imports CONFLUENCE_CONFIG/STORAGE_CONFIG from codemie.datasource.datasources_config (line ~31) so no import cycle expected; only tests/codemie/rest_api/models/test_index_models.py references the enum (test_disallowed_types_disjoint_from_allowed needs rewriting); no other YAML mirrors datasources-config.yaml.
NEW REQUIREMENT, UI IMPACT: also analyse the sibling frontend repo /Users/domas_astrauskas/ws/codemie-dev/codemie-ui (use filesystem search there if it is not in the codegraph index). Determine: (a) how the create and edit File-datasource forms submit files (POST /index/knowledge_base/file, PUT /index/knowledge_base/file) and how a 422 RequestValidationError for loc ["files"] is surfaced to the user today (toast, inline field error, error envelope parsing: {"error": {"message", "details": [{loc, msg, type}]}}); (b) whether the file picker/dropzone has an `accept` list or client-side extension/size validation that should also exclude .mp4; (c) whether the UI hard-codes supported types or could read the blocked list from the backend (is there an existing config/settings endpoint exposing datasource limits, e.g. FILE_DATASOURCE_MAX_UPLOAD_COUNT, that could carry excluded_extensions); (d) UI tests/e2e that would need updating. Conclude with a recommendation: backend-only, or backend plus UI change, with the minimal UI change if any. Note the earlier contract at docs/superpowers/tasks/2026-10-09-disallow-mp4-file-datasource/ (contract.md, technical-analysis.md) described the old frontend coupling.
feature_area: datasource file upload excluded_extensions ui
run_dir: /Users/domas_astrauskas/ws/codemie-dev/codemie/docs/superpowers/tasks/2026-10-16-file-datasource-common-extension-exclusion

---

## 2. Codebase Findings

### Existing Implementations (backend, `codemie/`)
- `src/codemie/datasource/datasources_config.py` — `FileConfig` (l.82) has `chunk_size, chunk_overlap, enable_multiprocessing, max_subprocesses, processing_timeout`; no `extra="forbid"` on it (ConfluenceConfig and StorageConfig do have it). `FILE_CONFIG = datasources_config.loaders.file_loader` (l.191), loaded once at import via `load_config()` from `config.DATASOURCES_CONFIG_DIR/datasources-config.yaml`. The module imports only `os`, `yaml`, `pydantic`, `codemie.configs`.
- `src/codemie/rest_api/models/index.py` — `IndexKnowledgeBaseDisallowedFileTypes` enum (l.1625, single member `MP4 = 'mp4'`), `validate_files_not_disallowed(files)` (l.1633; strips filename whitespace, uses `get_file_extension`, raises one `RequestValidationError` with `loc ["files"]`, `type "value_error"`, message "Unsupported file type: {names}. Files with extension {exts} cannot be indexed. Remove them and try again."), wired by `UpdateKnowledgeBaseFileRequest.validate_files_extensions` (l.1728, `@classmethod`, `files` is `Optional[List[UploadFile]]`) and `IndexKnowledgeBaseFileRequest.validate_files_extensions` (l.1975, no `@classmethod`, `files: List[UploadFile]`). Other `files` validators: count, sizes (size check also in the same two classes).
- `IndexKnowledgeBaseFileTypes` (l.1850) lists 23 supported extensions incl. `zip` and `mp3` (the reason the shared `common` list cannot be reused).
- `config/datasources/datasources-config.yaml` — the only file by that name in the repo (Glob). `file_loader` block not edited yet.

### Architecture and Layers Affected
- REST request-model validation layer (`rest_api/models/index.py`, Pydantic field validators run during `Depends()` model build, before router body) and datasource config layer (`datasource/datasources_config.py` + YAML). Routers, `FileDatasourceService`, loaders untouched.
- Frontend (`codemie-ui`): form validation (Yup), dropzone component, API wrapper, store error handling. See Section 2b.

### Integration Points
- Import cycle check VERIFIED: `index.py:31` already has `from codemie.datasource.datasources_config import CONFLUENCE_CONFIG, STORAGE_CONFIG`. Correction to the reference plan: it says "around lines 139-140"; actual line is 31. Adding `FILE_CONFIG` to that import adds no new module edge.
- `FILE_CONFIG` currently has 2 callers, both in `src/codemie/datasource/file/file_datasource_processor.py`.

### Patterns and Conventions
- Validators raise `RequestValidationError([{loc, msg, type}])` directly (not `ValueError`), giving the `{"error": {message, details:[{loc,msg,type}]}}` envelope.
- Config sections are Pydantic models with defaults for optional keys (`Field(default_factory=...)`, e.g. `ConfluenceConfig.retry_transient_status_codes`).

### 2b. Frontend findings (`/Users/domas_astrauskas/ws/codemie-dev/codemie-ui`, indexed by codegraph)
**The UI already blocks .mp4 with a hard-coded list (the "old frontend coupling").**
- `src/components/form/FilesDropzone/constants.ts` — `DISALLOWED_FILE_EXTENSIONS = ['mp4']`, `getFileExtension` (lowercase, no dot; `index <= 0` returns `''`, so dotfile `.mp4` accepted), `isDisallowedFile`, `unsupportedFileTypeMessage` (produces the same string as the backend: "Unsupported file type: {names}. Files with extension {.exts} cannot be indexed. Remove them and try again.", extensions sorted with `localeCompare`). Also `MAX_FILES = 10`, `MAX_FILE_SIZE_MB = 100`.
- `src/components/form/FilesDropzone/components/FileDropArea.tsx` — `addFiles` (used by both input change and drop) filters `isDisallowedFile` files out, shows one `toaster.error(unsupportedFileTypeMessage(...))`, then applies the 100MB size check and `maxFiles` cap. `<input type="file" multiple>` has NO `accept` attribute. No client-side allow-list of supported types exists; only the mp4 deny-list, size and count.
- `src/pages/dataSources/components/DataSourceForm/hooks/useEditPopupForm.ts` — `fileTypeValidator` (Yup test `file-type`, uses `isDisallowedFile`/`unsupportedFileTypeMessage`) is applied to `files` in both `makeBaseValidationSchema` (create) and `makeEditingSchema` (edit). Max file count comes from `appInfoStore.fileDatasourceMaxUploadCount` via `getFileDatasourceMaxUploadCount` (default 10).
- Submit path: `DataSourceForm.onSubmit` -> `useCreateIndex.createIndex` -> health check -> `confirmIndex` -> `createOrUpdateFilesIndex` (`useCreateIndex.ts:251`) -> `dataSourceStore.createKBIndexFiles` (create) / `updateKBIndexFiles` (edit). Both use `api.postMultipart`/`putMultipart` (`utils/api.ts:198,202`), so they hit POST/PUT `/index/knowledge_base/file` as multipart.
- 422 handling today: `api.fetchMultipart` (`utils/api.ts:169`) on `!response.ok` builds `HttpError` with `parsedError = (await parseErrorBody(clone)).error`, rejects. `src/utils/handleMultipartError.ts` then toasts: `data.detail` (string or each `detail[i].msg`) if present, else `parsedError.details[0].msg` (array), or string `details`, else `parsedError.message`, else fallback. It returns `{ error: message }`, which `confirmIndex` treats as failure (form stays open, `onClose` not called). So a backend 422 for `loc ["files"]` is shown as a TOAST only; there is no inline field error mapping (`setError` is only used for health-check `field_error`). Only `details[0].msg` is shown; the backend raises one error carrying all names, so nothing is lost.
- Blocked list source: hard-coded in UI. Existing backend-driven datasource limit: `appInfoStore.loadAppInfo()` (`store/appInfo.ts:262`) reads `GET v1/info` and sets `fileDatasourceMaxUploadCount` from `data.fileDatasourceMaxUploadCount`. `GET v1/config` (`fetchCustomerConfig`) returns customer-config components (id + settings.value). I did NOT find the backend producer of `v1/info` in the codegraph index (searches for `fileDatasourceMaxUploadCount` in `codemie/` returned no router/model); that is unresolved.

---

## 3. Documentation Findings

### Guides and Architecture Docs
Guides exist in `.ai-run/guides/` (45 files). Relevant: `development/configuration-patterns.md`, `api/rest-api-patterns.md`, `testing/testing-patterns.md`, `quality-gates.md`. Not read in this pass (conventions derived from code).

### Architectural Decisions
- Earlier task `docs/superpowers/tasks/2026-10-09-disallow-mp4-file-datasource/technical-analysis.md` chose an Enum deny-list over config ("A config env var can be layered on later without changing the contract") and states `IndexKnowledgeBaseFileTypes` is not an allow-list (unknown extensions fall back to `PlainTextLoader`). It scoped the frontend out to `codemie-ui/` with `contract.md` as the only coupling; `contract.md` was not present in the Glob listing of that folder, so its content is unverified.
- Reference plan (`~/.claude/plans/as-this-working-branch-compressed-thimble.md`) records scope: out of scope are ZIP contents, index-time skipping, SharePoint/Git/SVN; update flow keeps already-stored files in `uploaded_files`.

### Derived Conventions
- Extension normalisation: backend `get_file_extension` (`core/utils.py:795`) lowercases and strips the dot; UI `getFileExtension` does the same. YAML entries in `code_loader.excluded_extensions` are dotted and case-sensitive, so the new list must be normalised on read.

---

## 4. Testing Landscape

### Existing Coverage
- Backend `tests/codemie/rest_api/models/test_index_models.py`: imports `IndexKnowledgeBaseDisallowedFileTypes` (l.23) and uses it in `test_disallowed_types_disjoint_from_allowed` (l.60-61). Other MP4 cases named in the plan (`test_mp4_rejected`, etc.) are in the same file; helpers `_mk_file`, `_msg`, `_BASE_ATTRS` (l.64-80). Codegraph shows the enum has 1 caller with tests only in this file.
- Frontend (vitest + Testing Library):
  - `src/components/form/FilesDropzone/__tests__/FilesDropzone.test.tsx` — `describe('disallowed file types')` (l.117-165): rejects `clip.mp4`/`CLIP.MP4`/`a.b.mp4` with the exact message, accepts `.mp4` and `clip.mp4.txt`, mixed selection, multi-name single toast, oversized mp4 gets only the type toast. These assert the message string literally.
  - `src/utils/__tests__/handleMultipartError.test.ts` — covers `detail` string, `details[0].msg` from the envelope (uses an mp4 message), string details, message.
  - `src/pages/dataSources/components/DataSourceForm/hooks/__tests__/useEditPopupForm.validation.test.ts` — exists and exercises `makeEditingSchema`; I did not read it, so whether it has mp4 cases is unverified.
- No UI e2e suite found (`**/*{e2e,playwright,cypress}*` yields only `src/utils/customAppearance/__tests__/e2e.persistence.test.ts`). The backend-side e2e is the SDK test harness (`codemie-sdk/test-harness/.../test_file_indexing.py`, per the earlier analysis).

### Testing Framework and Patterns
- Backend: pytest, `MagicMock(spec=UploadFile)` with `.filename`/`.size`, assertions on `RequestValidationError`. Frontend: vitest, `vi.mock('@/utils/toaster')`.

### Coverage Gaps
- No backend test reads the list from `FILE_CONFIG`; no test for a changed list changing behaviour (plan proposes patching `FILE_CONFIG.excluded_extensions`).
- No test links the UI hard-coded list to the backend list.

---

## 5. Configuration and Environment

### Environment Variables
- `config.FILE_DATASOURCE_MAX_UPLOAD_COUNT`, `FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE`, `FILES_STORAGE_MAX_UPLOAD_SIZE`, `IMAGE_INDEXING_MAX_SIZE_BYTES` are used by the same validators. `DATASOURCES_CONFIG_DIR` selects the YAML directory.

### Configuration Files
- `config/datasources/datasources-config.yaml` (`loaders.file_loader`), model `FileConfig`. Loaded once at import; "read at call time" means attribute access on the module-level `FILE_CONFIG` object, so a YAML edit needs a process restart.

### Feature Flags and Deployment Concerns
- `CONFIG_IDS` / runtime components in `configs/customer_config.py` expose only feature booleans and string values (idpProvider, mcpAuthOrigin); no datasource limit or extension list is there.

---

## 6. Risk Indicators

- Drift between UI and backend lists: UI `DISALLOWED_FILE_EXTENSIONS` (`FilesDropzone/constants.ts`) and backend YAML will be independent sources. Adding an extension to YAML alone is still enforced by the backend 422, shown as a toast only after submit (and the form stays open with the file still selected).
- Message coupling: UI `unsupportedFileTypeMessage` and the backend message are two copies of one string; `FilesDropzone.test.tsx` and `handleMultipartError.test.ts` assert it literally. Changing the backend wording or extension sort order would not break UI tests but would make the two messages diverge.
- Both sides treat `.mp4` (dotfile, no extension) as accepted and `clip.mp4.txt` as accepted; the YAML-driven validator must keep that (normalised, last-suffix match).
- Backend edit path: a stored `.mp4` already in `uploaded_files` is not re-validated (plan keeps this); UI edit schema only tests new `files`.
- `FileConfig` has no `extra="forbid"`, but a malformed YAML value (e.g. a bare string instead of a list) would fail at import; normalisation of entries (strip, lowercase, strip leading dot) is the validator's job.
- Unresolved: the backend producer of `GET v1/info` (`fileDatasourceMaxUploadCount`) was not found in the codegraph index.
- Speculative: exposing `excluded_extensions` to the UI would need a backend response change plus UI consumption (store field, dropzone, Yup validator) and test updates in three UI test files; this is a design choice, not an existing requirement.
- Speculative: reading the list at call time implies tests must patch `FILE_CONFIG.excluded_extensions` (mutable Pydantic attribute) and restore it.

---

## 7. Summary for Complexity Assessment

Backend change is small and contained: two edits to config (`FileConfig` field, one YAML key), one module (`rest_api/models/index.py`) where the enum is deleted and one helper rewritten to read `FILE_CONFIG.excluded_extensions`, and one test file (`test_index_models.py`) where the enum import and the disjointness test change. The import-cycle concern is cleared: `index.py` already imports from `datasources_config` at line 31. No router, service, schema or migration is touched.

The frontend already carries a hard-coded, mp4-only deny-list with the same message and the same edge cases, applied in the dropzone (`FileDropArea.addFiles`) and in the Yup create and edit schemas, so users are blocked client-side before any request. If a request does reach the backend, a 422 on `files` is surfaced as a toast via `handleMultipartError` (no inline field error). The `<input>` has no `accept`. There is an existing backend-to-UI channel for a datasource limit (`v1/info` -> `fileDatasourceMaxUploadCount`), but nothing carries an extension list today, and I could not locate its backend producer.

Test posture: backend has direct coverage that needs one rewrite; the frontend has literal-message tests that stay valid if UI code is not changed. No UI e2e suite exists. Main risk is list drift between UI constant and backend YAML, mitigated by the backend remaining the enforcing layer.

---

## 8. External References

- `/Users/domas_astrauskas/.claude/plans/as-this-working-branch-compressed-thimble.md` — resolved. Facts used: approach (FileConfig field + YAML `[.mp4]`, validator reads `FILE_CONFIG.excluded_extensions`, normalise lowercase/no dot, keep whitespace strip, `files=None`, `loc ["files"]`, same message); unchanged items (`_process_upload_file`, `expand_zip_file`, loaders, routers, `IndexKnowledgeBaseFileTypes`, `/v1/files`, stored `uploaded_files`); test plan (keep existing cases, rewrite `test_disallowed_types_disjoint_from_allowed` against `FILE_CONFIG.excluded_extensions`, add a patched-list case); verification (POST/PUT with `clip.mp4`/`CLIP.MP4` -> 422, `.pdf`/`.zip`/`.mp3` -> success). Plan error found: import location cited as lines 139-140, actual line 31. Plan notes the earlier research was not run outside plan mode (this document fulfils that).
- `/Users/domas_astrauskas/ws/codemie-dev/codemie/docs/superpowers/tasks/2026-10-09-disallow-mp4-file-datasource/technical-analysis.md` — resolved; Enum rationale and edge-case table (rejects `clip.mp4`, `CLIP.MP4`, `a.b.mp4`; accepts `.mp4` dotfile, `clip.mp4.txt`, empty filename; whole request rejected on any hit; extensions listed once). `contract.md` named in the task: not present in that folder's file listing, unresolved.
- `/Users/domas_astrauskas/ws/codemie-dev/codemie-ui` — resolved (indexed by codegraph); findings in Section 2b.
