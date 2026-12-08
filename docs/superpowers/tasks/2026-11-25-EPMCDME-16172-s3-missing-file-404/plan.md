# EPMCDME-16172 Implementation Plan

**Goal:** a missing S3 file is 404 (not 500), cache probes stay quiet on a miss, and altered file links get a warn-only note. Spec: `spec.md` (AC1-AC12). Backend only; do not touch `codemie-ui` or `transform_history`.

**Commits:** one commit per task using the repository's existing convention (`.ai-run/guides/standards/git-workflow.md`). Ticket key per task: T1 and T2 use EPMCDME-17503, T3 uses EPMCDME-17505, T4 uses EPMCDME-17504 (the T1/T2 pair is one commit if the executor prefers one commit per ticket; the order 17503, 17505, 17504 is fixed).

**Tests:** written inside each task. Whole-suite gates and manual/UI verification are owned by later stages.

Negative-constraint pass: no rewrite of model links (T4 appends only); no change to GCP, Azure, `s3_backend` call sites (:214, :259, :271), `codemie-ui`, `transform_history`; no new dependency (own bounded edit distance, not rapidfuzz); no confirm-before-publish or client retry; no `data:` link handling; no legacy `AIToolsAgent` warning; 5xx body stays static; AccessDenied and NoSuchBucket never read as missing. Each is honored by the task named in its line below.

---

## Group 1 - EPMCDME-17503: missing S3 key is 404

### Task 1: Missing-object predicate and repository mapping
**Files:** create `src/codemie/repository/s3_errors.py`; modify `src/codemie/repository/aws_file_repository.py:48-60`, `src/codemie/repository/hosted_applications/s3_backend.py:58`, `src/codemie/repository/base_file_repository.py:57-68`; tests `tests/codemie/repository/test_aws_file_repository.py`.

- New module defines `MISSING_CODES = frozenset({"NoSuchKey","404","NotFound"})` and `is_missing_object_error(error: ClientError) -> bool`: true when code is in `MISSING_CODES`, or HTTP status is 404 and code is not `NoSuchBucket`. AccessDenied is never missing.
- `s3_backend.py:58` imports the constant (delete the local definition); leave its call sites alone.
- `AWSFileRepository.read_file`: on `ClientError` that satisfies the predicate, log DEBUG (no bucket, no raw error) and `raise FileNotFoundError(file_name)`; all other `BotoCoreError`/`ClientError` keep the ERROR log with bucket at :58 and re-raise unchanged.
- Base `read_file` docstring: add "Raises FileNotFoundError when the file does not exist." (GCP/Azure do not honour it yet; follow-up, MR note).

Test-first: yes — repository tests with patched `boto3.client` raising `ClientError`: NoSuchKey and S3 404 raise `FileNotFoundError` and log no ERROR; AccessDenied, NoSuchBucket (status 404), throttling (`SlowDown`) and 500 re-raise `ClientError` and log ERROR naming the bucket. Fails today because every error re-raises `ClientError`.

### Task 2: Router 404 with sanitized WARNING and static 5xx
**Files:** modify `src/codemie/rest_api/routers/files.py:273-301`; tests `tests/codemie/rest_api/routers/test_files.py` (near :158, :2118).

- In the storage `except FileNotFoundError` branch (:292) log `logger.warning` with the decoded owner and file name formatted with `!r`, no bucket, no raw error, then `_raise_file_not_found()`. Decode from the already-parsed `FileObject`. Keep authorization outside the try.
- The generic 500 branch (:295) stays static text; stop logging the raw token only where the miss is concerned.

Test-first: yes — router tests using the real `AWSFileRepository` with a patched client: missing key returns 404 "File not found" with the same body as the denied case; `AccessDenied` returns 500 whose body contains no bucket name, role ARN or raw error text; `caplog` shows one WARNING with owner and name `!r` and no bucket, and a file name containing a newline yields a single log record with the newline escaped. Fails today (500 on a missing key).

### Task 3: Registering generated files skips a missing blob (AC7)
**Files:** modify `src/codemie/service/agent_workspace_service.py` (`register_generated_files` :319-366, `_upsert_workspace_file_reference` :794-812); tests in `tests/codemie/service/test_agent_workspace_service_missing_blobs.py`.

- Add a keyword `require_blob: bool = False` to `_upsert_workspace_file_reference`; when true, `FileNotFoundError` is re-raised instead of falling to `repository_file = None`. `sync_uploaded_files` keeps the default (None branch at :808-809 unchanged).
- `register_generated_files` calls it with `require_blob=True`; on `FileNotFoundError` log a WARNING with owner and name (`!r`) and `continue`, so later links still register.

Test-first: yes — with a repo mock raising `FileNotFoundError` for one reference and returning content for another, only the good one is registered, the WARNING is logged, and no ghost row is saved (also with the filesystem-style `FileNotFoundError`). Fails today because the miss aborts the loop or registers a ghost.

---

## Group 2 - EPMCDME-17505: probes stay quiet on a miss

### Task 4: Quiet Mermaid and markdown-cache probes on a real S3 miss
**Files:** tests only, `tests/codemie/rest_api/routers/test_files.py` (mermaid tests near :351) and `tests/codemie/service/file_service/test_markdown_cache_service.py`; touch `files.py:406` / `markdown_cache_service.py:61-66` only if a test shows noise remains. Probes keep catching every error.

Test-first: yes — Mermaid route through the real `AWSFileRepository` with a patched boto3 client raising `ClientError` NoSuchKey returns 200 with no ERROR or WARNING record in `caplog`; a non-miss failure (AccessDenied) on the probe read still ends in a generated diagram; same quietness test for `MarkdownCacheService.get_or_convert` on NoSuchKey. Fails before Group 1 lands.

---

## Group 3 - EPMCDME-17504: warn when a file link looks altered

### Task 5: Link-check leaf module and tool-token collector
**Files:** create `src/codemie/service/file_service/link_check.py`; modify `src/codemie/service/file_service/sandbox_links.py` (add `collect_tool_tokens(messages)` beside `collect_message_file_tokens`, :40); tests `tests/codemie/service/file_service/test_link_check.py`, `test_sandbox_links.py`.

- `collect_tool_tokens`: token tails of `SANDBOX_FILE_RE` matches (:31) found in `ToolMessage` contents only.
- `link_check.py`: constant `WARNING_MARKER = "Warning (link check):"`, the full warning line from the spec (no `sandbox:` link), a stdlib bounded Levenshtein (cutoff 2), and `append_link_warning(answer, tool_tokens) -> answer`. Rule: for each answer link token not identical to any tool token and at distance 1-2 from one, append once `"\n\n" + line`. Never raises (any exception returns the answer unchanged, DEBUG log); only `str` answers; skip pairs whose length differs by more than 2; at most 50 answer links, 200 tool tokens, skip tokens over 2048 chars.

Test-first: yes — using the spec sample token (`16~application/json`, `46~workspace-7c2d0c4b-4ab7-41c7-850a-154a1b88ef8f`, `54~artifacts/03eec3baa68846c39c0e1536395bf4a6/report.json`): one-character substitutions in each of the three segments append exactly one line and leave the prior text byte-identical; identical link, unrelated link, `data:` URI, no tool link and non-str answer return unchanged; insertion and deletion in the file name pinned at their observed result (expected no warning); a patched distance function that raises returns the answer unchanged. Fails because the module does not exist.

### Task 6: Call the check once in LangGraphAgent
**Files:** modify `src/codemie/agents/langgraph_agent.py` at the final-answer points of `stream()` (~:932) and `generate()` (~:848), using `_run_messages` (~:1475) plus replayed history messages for tool tokens; tests next to the existing langgraph agent tests under `tests/codemie/agents/`.

- One call to `append_link_warning` where each path finalizes the answer string, so the appended line is in the saved `generated`; keep it outside failure paths. `AIToolsAgent` is untouched. No stream message type.

Test-first: yes — a stubbed run whose tool message holds a link and whose final answer carries a one-character-altered link yields a final `generated` ending with the warning line (stream and generate); an answer with identical links is unchanged. Fails today because no check is called.
