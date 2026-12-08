# EPMCDME-16172: missing S3 file returns 404, quiet cache probes, warn on altered file links

One branch, one MR, three commits in order: 17503, 17505, 17504. Backend only (`codemie`).

## Problem

On S3, a stored file that does not exist ends as HTTP 500 instead of 404, and every cache probe for a missing file logs an ERROR. A model that alters a file link by a character can lead to that 500, and the user gets no hint. The 5xx-body leak and the altered-owner link are already fixed on main (72803b33aa) and are not work here.

Today: `AWSFileRepository.read_file` logs every `ClientError` at ERROR and re-raises (`aws_file_repository.py:48-60`); the files router maps only `FileNotFoundError` to 404 (`files.py:292`), everything else to a static 500 (`files.py:295-301`).

## Task 1 (EPMCDME-17503): missing S3 key is 404

The repository maps a confirmed miss to `FileNotFoundError`; the router already turns that into the shared 404 and adds the WARNING.

- One predicate `is_missing_object_error(ClientError)` in a neutral module (`src/codemie/repository/s3_errors.py`), with the code set `MISSING_CODES = {NoSuchKey, 404, NotFound}` moved there. Missing means: error code in that set, or HTTP status 404 with a code other than NoSuchBucket. A wrong or deleted bucket is therefore a real failure, never "file not found". `AWSFileRepository.read_file` uses it. `hosted_applications/s3_backend.py:58` imports the constant only; its call sites (:214, :259, :271) are left untouched, and converging them on the predicate is a follow-up.
- A confirmed miss is logged at DEBUG in the repository. Other failures (AccessDenied, NoSuchBucket, throttling, 5xx) keep the ERROR log with the bucket name (server-side only) and re-raise unchanged, so the router returns the static 500.
- The router logs a confirmed miss at WARNING with the decoded owner and file name formatted with `!r`, and no bucket name or raw storage error text. This replaces the raw-token logging at `files.py:295` for this case.
- The base `read_file` docstring states the contract: "raises FileNotFoundError when the file does not exist". GCP and Azure do not honour it yet (follow-up, owner to be named when the ticket exists).

Acceptance criteria
- AC1. A missing S3 key returns 404 "File not found"; an existing file is unchanged.
- AC2. AccessDenied, NoSuchBucket, throttling and server errors stay non-404 server errors with an ERROR log naming the bucket; neither AccessDenied nor NoSuchBucket is ever treated as missing.
- AC3. The 5xx body never contains bucket name, role ARN or raw error text (regression test).
- AC4. A confirmed miss is logged at WARNING from the router with decoded owner and file name, without bucket name or raw error text; a caplog test with a newline in the file name shows it cannot forge a second log line.
- AC5. Unchanged: 400 for a malformed token, the same 404 body for denied and missing, the filesystem backend on the files endpoint.
- AC6. Repository tests: NoSuchKey, S3 404, AccessDenied, NoSuchBucket (with status 404) and throttling as real failures. Router tests: missing file, and a storage error on the S3 path.
- AC7. Registering generated files (the `register_generated_files` path, `agent_workspace_service.py:319-366`): a file reference whose blob is missing is skipped, not registered, and a WARNING with owner and name (`!r`) is logged; the remaining references are still registered. Today an S3 miss raises and aborts the loop (the caller logs a warning, `agent.py:145`), so the outcome "no ghost row" is kept and one bad link no longer blocks the others. `sync_uploaded_files` (`:238`) keeps its existing None branch (`:808-809`). This also applies to the filesystem backend. Tests: a missing blob is skipped with the WARNING; a good link next to it is still registered.

Accepted consequences: the no-catch readers (`get_file_content`, `download_file`, `generated_files_reader`, `skill_service`, `file_loader`) raise `FileNotFoundError` instead of `ClientError` on a miss; about six readers lose their repository ERROR line for a miss (the DEBUG line remains).

## Task 2 (EPMCDME-17505): probes stay quiet on a miss

The Mermaid probe (`files.py:406`) and the markdown-cache probe (`markdown_cache_service.py:61-66`) keep catching every error. They go quiet because the repository stops logging a miss at ERROR.

- AC8. A test through the real `AWSFileRepository` with a patched boto3 client raising `ClientError` NoSuchKey: the Mermaid route returns 200 and no ERROR or WARNING record is logged (mocked `FileNotFoundError` tests are already quiet and do not count).
- AC9. The probe still ignores every error (a non-miss failure on the probe read still ends in a generated diagram). The same real-repository quietness test for the markdown cache is added if cheap.

## Task 3 (EPMCDME-17504): warn when a file link looks altered

Warn only. The model's text and its links are never rewritten.

- A leaf module `src/codemie/service/file_service/link_check.py` holds the marker constant, the near-match check and the append. It is called once in `LangGraphAgent`, where `stream()` and `generate()` get the final answer string (`langgraph_agent.py:932`, `:848`), so the appended line is in the final `generated`, saved in chat history, and survives the end-of-stream swap in the UI.
- The line is `Warning (link check): a file link in this answer differs by one or two characters from a file link produced by a tool in this conversation; it may not open.` It is appended after a blank line, is neutral and non-imperative, and contains no `sandbox:` link. The fixed marker `Warning (link check):` allows stripping it later.
- Tool tokens come from a new `collect_tool_tokens` beside `collect_message_file_tokens` (`sandbox_links.py:40`): sandbox links in tool messages of this run (`_run_messages`, `langgraph_agent.py:1475`) and of the replayed history. Earlier-turn coverage exists only when replayed history carries tool messages (rich replay); otherwise only this run's links are checked.

### Trigger rule (confirmed by the user)

Warn for each `sandbox:/v1/files/<token>` link in the final answer (`SANDBOX_FILE_RE`, `sandbox_links.py:31`) that (1) is not identical to any tool-produced token and (2) has a Levenshtein distance of 1 or 2 from at least one tool-produced token, over the whole raw encoded token. Reason: a changed base64 character can break decoding, and one distance covers owner, type, path and name. Accepted false positive: a link to a sibling file such as `report2.json` when only `report1.json` was produced.

Coverage (checked by reasoning, to be pinned by tests): a one-character substitution anywhere, e.g. `report.json` to `reportx.json` or `rep0rt.json`, changes one or two base64 characters and IS covered. An insertion or deletion, e.g. `report.json` to `reports.json`, shifts the base64 alignment of everything after it and changes the length prefix (`54~` to `55~`), so the distance is usually above 2 and the link is NOT warned. This is a stated limit of the confirmed rule; a decoded-name comparison would be a separate extension.

Must NOT trigger: an unrelated sandbox link (distance above 2 from every tool token); `data:` URIs; a link identical to a tool link; an answer with no tool link; a non-text answer.

Safety (warn-only must not hurt the run): the check never raises (any error returns the answer unchanged with a DEBUG log); it applies only to string answers; it skips token pairs whose lengths differ by more than 2; it uses a small stdlib bounded edit distance (rapidfuzz is only a transitive entry in `poetry.lock`, not declared in `pyproject.toml`, so no new dependency); it checks at most 50 answer links against at most 200 tool tokens and skips tokens longer than 2048 characters.

- AC10. When the rule fires, exactly one warning line is appended and the answer text before it is byte-identical; the saved `generated` contains it.
- AC11. No warning when every link in the answer is identical to a tool link, when no link is within distance 2 of a tool link, or when the answer has no tool link.
- AC12. Tests use the real sample: token built from `16~application/json`, `46~workspace-7c2d0c4b-4ab7-41c7-850a-154a1b88ef8f`, `54~artifacts/03eec3baa68846c39c0e1536395bf4a6/report.json`. One-character substitutions in each of the three segments warn; the unchanged link does not; no tool link does not; each must-not-trigger case; an insertion and a deletion in the file name are pinned at their observed result (expected: no warning) so the limit is documented; the check returns the answer unchanged when it is made to raise.
- Legacy agent: `AIToolsAgent` (`assistant_agent.py:154`, built when `ENABLE_LANGGRAPH_AITOOLS_AGENT` is off or for react assistants, `assistant_service.py:700, 944`) does not get the warning in this MR. It keeps no run message log to take tool links from. It shares the history replay function (`agent_runtime_utils.py:54-70`), so a warning stored by a LangGraph turn replays into a legacy turn the same way.

## Decisions
- Map a miss in the repository over mapping in the router: about six readers have no catch and the contract already is `FileNotFoundError` (`files.py:292`).
- One predicate in a neutral module with a NoSuchBucket exclusion over reusing `s3_backend` logic as is: a wrong bucket must not read as a missing file.
- Hosted-apps `s3_backend` call sites untouched (constant shared only) over converging them now: avoids changing another feature's behaviour in this MR.
- Router logs the WARNING and the repository logs a miss at DEBUG over the repository logging WARNING: only the router knows the decoded owner and name.
- Keep the bucket name in server-side ERROR logs only over dropping it — user
- Generated-file registration skips and warns on a missing blob over registering a ghost row or raising: keeps today's "nothing registered" outcome without aborting the other links.
- GCP and Azure out of scope over fixing them now: follow-up ticket pending.
- `s3:ListBucket` as a deployment precondition over handling the 403 case in code.
- Changed link gets a warning only over rewriting it.
- Warning is appended text in the final `generated` over a separate stream message — user
- Task 3 included and last over deferring it — user
- Trigger is distance 1-2 over the whole raw token over decoded name-and-type equality — user
- Warning re-entering the model on later turns is accepted, no change to `transform_history`, over stripping it — user
- Legacy `AIToolsAgent` gets no warning over covering it: no run message log to read tool links from.
- Own bounded edit distance over rapidfuzz: not a declared dependency.

## Non-goals
- No change to `codemie-ui`; a dedicated warning message type is a separate follow-up story.
- No rewriting or removing the model's link; no confirm-before-publish; no client retry.
- No GCP or Azure repository change (follow-up).
- No warning on the legacy `AIToolsAgent`.
- No stripping of the warning from history, and no change to `transform_history`.
- No inline `data:` link handling.
- No convergence of `hosted_applications/s3_backend.py` call sites onto the new predicate.
- No Jira changes.

## Open risks
- Mermaid cause: the customer's Mermaid 500 being the cache probe is unverified (same handler in 2.50.0, no customer logs).
- Without `s3:ListBucket`, S3 answers 403 for a missing key and the user still sees a 500; unverified outside this repo.
- The raw-token rule misses an insertion or deletion in a file name (see Coverage).
- Appended line rendering after the end-of-stream swap is unverified; one manual UI run is needed.
- Behaviour on a real botocore error sample for NoSuchBucket and 403 is reasoned, not run.

## MR description notes
- The leak and the altered-owner issue were already fixed in 72803b33aa (EPMCDME-12708, from 2.55.0); the customer's 2.50.0 predates them.
- The remaining 500 is a missing S3 object, including a changed path or file name in a sandbox link.
- The Mermaid early 500 is explained by the cache-probe ERROR log (same handler in 2.50.0, no customer logs, so unverified).
- The warning is append-only and minimal: files stay reachable through the workspace browser; a dedicated message type and inline `data:` links are out of scope.
- Known trade-off: the warning is stored text, so it is replayed to the model on later turns (`transform_history` builds the assistant message from stored text, `agent_runtime_utils.py:68`). Accepted; the fixed marker lets it be stripped later.
- Known limit: the near-match rule misses an inserted or deleted character in a file name.
- Generated-file registration now skips a missing blob with a WARNING on every backend.
- GCP and Azure are a follow-up.
- Ask a reviewer to post `/sanity` if the MR touches security-relevant code (repo rule).
