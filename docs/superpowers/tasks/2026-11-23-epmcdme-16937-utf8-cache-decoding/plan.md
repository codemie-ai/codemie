# EPMCDME-16937 Plan: read the UTF-8 Markdown cache as bytes and decode it once (Plan B)

**Goal:** The cache read decodes CodeMie's own UTF-8 cache as strict UTF-8, with no chardet guess, on every backend. It does this by reading the cache as bytes, so no repository needs an `encoding` argument.
**Spec:** `spec.md` in this directory (updated for Plan B). **Research:** `technical-analysis.md`. **Review:** `docs/superpowers/reviews/2026-11-23-arch-epmcdme-16937-utf8-cache/arch-review-brief.local.md` (finding AR-1, Plan B).
Commit per task, subject `EPMCDME-16937: <Description>`. Tests use pytest, `MagicMock` and `patch`, as in the existing test files.
Do not edit `FileObject.to_string_content` or `string_content` (NG1, NG2).
Do not run the whole test suite; run only the files named in each task.

---

### Task 1: Remove the `encoding` argument from the file repositories

**Files:**
- Restore to the state before this branch: `src/codemie/repository/` and `tests/codemie/repository/`. Command: `git checkout f97c9a6dc -- src/codemie/repository tests/codemie/repository`. That commit is the base of this branch. It removes the `encoding` parameter from `base_file_repository.py`, `file_system_repository.py`, `aws_file_repository.py`, `azure_file_repository.py` and `gcp_file_repository.py`, and removes the `newline=''` setting and the tests of the argument.
- Check with `git diff f97c9a6dc --stat -- src/codemie/repository tests/codemie/repository`: it must print nothing.
- Do not touch `markdown_cache_service.py` in this task. It still passes `encoding="utf-8"` until Task 2, so its tests fail between the two commits. Make Task 1 and Task 2 one commit if the reviewer needs a green history; otherwise keep two commits.

**Test-first: no — this task only removes code added earlier on this branch. Proof: `poetry run pytest tests/codemie/repository -p no:cacheprovider` passes, and the diff against `f97c9a6dc` for these two folders is empty.**

Steps:
- [ ] Run the checkout command, then the diff check, then the repository tests.
- [ ] Commit: `EPMCDME-16937: Remove the encoding argument from file repositories`.

### Task 2: Read the cache as bytes and decode it once in `MarkdownCacheService`

**Files:**
- Modify: `src/codemie/service/file_service/markdown_cache_service.py`
  - Add `_CACHE_ENCODING = "utf-8"` and `_CACHE_READ_MIME_TYPE = "application/octet-stream"` next to `_CACHE_MIME_TYPE`. Add a comment on the read constant: the read uses a non-text mime type so that every backend returns bytes (filesystem opens `'rb'`, GCP decodes only for `text/*`), and the service decodes once; the write keeps `text/markdown`.
  - Change the read call to `repo.read_file(file_name=..., owner=..., mime_type=_CACHE_READ_MIME_TYPE)`. Remove the `encoding` argument.
  - On a hit, take `cached.content`. Return it unchanged if it is `str`. If it is `bytes`, return `content.decode(_CACHE_ENCODING)` (strict). Keep the hit rule `cached and cached.content`. Keep the decode inside the existing `try`, so `UnicodeDecodeError` becomes a miss. Do not call `string_content()`.
  - Use `_CACHE_ENCODING` at the write site too, where the markdown is encoded to bytes.
- Test: `tests/codemie/service/file_service/test_markdown_cache_service.py`. Update the tests that assert `encoding="utf-8"` in the read call so they assert `mime_type="application/octet-stream"` and no `encoding` argument.
- Test (backend checks, same file or a new `test_markdown_cache_backends.py` next to it): see steps.

**Test-first: yes — a cache hit read with `mime_type="application/octet-stream"` is asserted (AC9); today the service reads with `text/markdown` and `encoding="utf-8"`, so the test fails. A GCP test with a damaged cache object must end in a miss; today GCP decodes with `backslashreplace`, so it ends in a hit and the test fails.**

Steps:
- [ ] Write these tests first and see them fail:
  - AC9: `read_file` is called with `mime_type="application/octet-stream"` and without `encoding`.
  - AC1: `bytes` content `"ASCII log line\n" * 10_000 + "café\r\n"` returns the direct UTF-8 text; `chardet.detect` patched to raise.
  - AC2: `str` content is returned unchanged.
  - AC5: invalid UTF-8 bytes (`b"\xff\xfe..."`) call `convert_file_to_markdown` once and `write_file` once with `text/markdown`.
  - Empty content is still a miss.
  - AC4 and AC8 on the filesystem: use a real `FileSystemRepository` on `tmp_path` (patch `config.FILES_STORAGE_DIR`, pattern at `tests/codemie/repository/test_file_system_repository.py:149-160`). Write a cache file with `"café\r\n"` as UTF-8 bytes and read through `get_or_convert`: the text comes back with the CR kept. Then write invalid UTF-8 bytes: the result is a miss with a re-write.
  - AC8 on GCP: use a real `GCPFileRepository` with a patched storage client (pattern in `tests/codemie/repository/test_gcp_file_repository.py`). A valid object returns the exact text. A damaged object is a miss with a re-write.
  - Keep `test_get_preconverted_twice_returns_equal_dicts` (finding AR-3 is not part of this plan).
- [ ] Implement. Run `poetry run pytest tests/codemie/service/file_service/test_markdown_cache_service.py tests/codemie/repository -p no:cacheprovider`, then `make ruff`.
- [ ] Commit: `EPMCDME-16937: Read the markdown cache as bytes and decode it once`.

---

## Negative-constraint pass

- NG1, NG2, AC7 (no change to original-upload decoding or `FileObject`): no task edits `file_object.py` or its callers.
- NG3 (no memoisation): Task 2 changes only the read mime type and the decode step; each build still reads the cache.
- NG4 (no change to cache format, name, write mime type, `invalidate()`): the write keeps `text/markdown`; only the read mime type changes.
- NG5 (GCP decode as before): `gcp_file_repository.py` is restored to the base state; the cache read simply no longer uses its text path.
- NG6 (keep `chardet`): no dependency change.
- Spec rule "no `string_content()` / `to_string_content()` in the cache read": honored by Task 2.
- No file under `src/codemie/repository` differs from `f97c9a6dc` after Task 1. Review finding AR-1 (Plan B) is the reason; findings AR-3 and AR-4 are not part of this plan.
