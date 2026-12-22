# EPMCDME-16343: Reject ZIP uploads with unsupported entries - Spec

**Ticket**: EPMCDME-16343 (Bug) · **Size**: M (16/36) · **Inputs**: story.md (approved), technical-analysis.md, ticket comments

## Problem

`POST` and `PUT /v1/index/knowledge_base/file` check only the names of top-level multipart files against `file_loader.excluded_extensions` (`index.py:1920`, `:1955`, `:2169`). A `.zip` passes, `expand_zip_file` (`zip_utils.py:88`) unpacks it, and entries such as `a/clip.mp4` are written as datasource files with no check. The user sees success and learns of the problem only at reindexing ("No chunks were imported...").

## Behavior

- Every ZIP in a request has its entry names checked against the existing policy (`excluded_filenames`, `index.py:1899`: same list, same lower-case normalisation, no second list) before any entry content is read and before any file of the request is written. The extension test runs on the flat name the worker would store (basename after `\` is read as `/`), so the check sees exactly what indexing would see: `subdir\clip.mp4` is tested as `clip.mp4`, and `a\.mp4`, stored today as `.mp4` with no extension, is not an offender.
- Entries checked are those left after only the structural skips: directories, empty/`.`/`..` names, `._*` Apple Double files, nested `.zip`. The duplicate-basename skip does not apply to the check.
- An offender is a pair (archive, path): archive is the upload file name as sent (`UploadFile.filename`), path is the raw in-archive path (`info.filename`, backslashes as stored; both are shown escaped, see Rendering). Each ZIP of the request is its own archive by position, so two uploads with the same file name stay separate. Within one archive the same path repeated is one offender; `a/clip.mp4` and `b/clip.mp4` in one archive are two; the same path in two archives is two. Order: ZIPs in request order, entries in archive order.
- One offender or more: reject with `ZipExtractionError`, which both routers already map to 422 (`kb_files.py:55`, `:82`). `details` holds one plain string: the `excluded_extensions_message` sentence over the offenders written `<archive>: <path>`, for example `videos.zip: a/clip.mp4, other.zip: a/clip.mp4`. `message` states that the archive contains unsupported files; `help` is advisory only. The upload screen reads `details` and never `help` (frontend `f5086eef5`, no frontend change).
- Cap: the string lists at most `MAX_LISTED_UNSUPPORTED_ENTRIES = 10` offenders of the combined ordered list, then `, ... and N more` when more exist (N = offenders not listed), as in `skill_bundle_seed_policy.py:136-143`; exactly 10 has no suffix. The cap shortens the text only: the check reads every entry of every ZIP, counts every offender (N and the extension list in the sentence cover all of them) and rejects on any. Nothing else is capped. Source check: `details` has no length limit, the 422 handler returns it verbatim and logs it at WARNING (`main.py:1978-1982`), the UI toast does not truncate (`handleMultipartError.ts:45-53`), and ZIP entry names have no length cap in code.
- Rendering: the archive name and the path are each escaped before they enter the string and are never truncated, so the full text stays and cannot break the one-line WARNING log (`main.py:1978-1979`), forge a log line or garble the toast. Escaped: C0 controls U+0000-U+001F (newline, carriage return, tab, ESC and NUL included), DEL U+007F, C1 controls U+0080-U+009F, line and paragraph separators U+2028 and U+2029, and the Unicode bidi controls U+061C, U+200E, U+200F, U+202A-U+202E, U+2066-U+2069, which can make a name read as another one. Form: `\xNN` up to U+00FF, `\uNNNN` above it, lower-case hex; a literal backslash becomes `\\`, so the output decodes one way (`subdir\clip.mp4` shows as `subdir\\clip.mp4`). Other characters stay as they are: non-ASCII printable text and the other format characters (zero-width joiner, BOM). Escaping touches the display text only: the de-duplication and the pairs use the raw values (only the extension test uses the flat name, see above), and the separators `, `, `: ` and the `... and N more` suffix are literal, so the result is still one string and the cap still counts offenders, not characters. The single error constructor does it, so the 422 body, the log and the toast carry the same text; any log line the new code writes about a name uses the escaped form.
- Failure order inside one archive is unchanged: invalid ZIP and entry-count guard first, then the name check, then file-count and size guards. An archive with no offender gets exactly the errors it gets today.
- The batch pre-pass raises only the unsupported-entries error. An invalid or over-cap archive yields no offenders there and is left to the existing worker path, which raises its usual error. Across files of one request precedence changes: a corrupt ZIP A before an offender ZIP B used to fail with A's error and now fails with B's.
- `expand_zip_file` also applies the name check, so no path that expands a ZIP can skip it. Both use one name-check function in `zip_utils.py` that returns offending paths and never raises, one constructor for the error, and one `is_zip_filename` that replaces the worker's inline test (`file_datasource_service.py:293`) and serves the pre-pass. `expand_zip_file` takes the archive name as an optional argument and lists bare paths without it. The structural-skip decision becomes one predicate shared by the name-check function and the main loop; first-wins dedup and the file-count guard stay in the main loop.
- Skip behaviour of accepted archives is unchanged. Directories, empty/`.`/`..` names, `._*` entries, nested `.zip` and the first-wins duplicate-basename skip behave exactly as today, and the stored files and names are identical. `.DS_Store` and non-`._` `__MACOSX/*` entries are not newly skipped. The name check is a separate read-only pass; it sees repeated basenames before the dedup, which changes reporting and never what is stored. Any refactor is behaviour-preserving, pinned by the existing `expand_zip_file` tests staying green unedited.
- Outcome required of the pre-pass: the entry names of every ZIP in the request are known before any file is written, and each upload stream is still readable by the worker afterwards (`file_datasource_service.py:289` reads from the current position), so it is rewound or not consumed, also when the pre-pass fails. The spec does not fix how: reading only the ZIP central directory, reading the bytes once and passing them on, or a spooled temp file are all open; Stage 4 chooses in the plan, by measurement. The spec does not require re-reading the whole ZIP.
- A rejected create stores no datasource (the processor is built after the batch, `kb_files.py:79-90`). A rejected update leaves record and file list untouched (writes happen only in `init_index`, `file_datasource_update_processor.py:84-117`).

## Acceptance criteria

- AC1: Create with a ZIP `videos.zip` holding `a/clip.mp4` (mp4 excluded) returns 422, saves no datasource and no files, and `details` contains `videos.zip: a/clip.mp4`. (story AC1)
- AC2: Update with the same ZIP returns 422 and the datasource keeps exactly its files and record. (story AC2)
- AC3: A ZIP with several offenders returns them in one `details` string, not a list and not in `help`. With more than 10 offenders across the request the string lists the first 10 and ends `, ... and N more`; with exactly 10 it has no suffix.
- AC4: A request of a valid file plus a rejecting ZIP stores nothing. (story AC4)
- AC5: `details` carries the listed offenders so the existing upload screen shows them. It relies on codemie-ui `handleMultipartError` (`f5086eef5`) being deployed with this change; without it AC5 is not met. Story D1 is met in this tree. (story AC5)
- AC6: An extension in capital letters inside a ZIP (`CLIP.MP4`) is rejected the same way. (story AC6)
- AC7: A ZIP of supported files is accepted on create and update as today. (story AC7)
- AC8: Directories, empty/`.`/`..` names, `._*` entries and nested ZIPs never cause a rejection and are not reported; the first-wins duplicate-basename skip still decides what is stored (the check sees repeated basenames, AC9). For accepted archives what is stored is identical to today. `.DS_Store` and non-`._` `__MACOSX/*` entries are not newly skipped; they are rejected only if their extension is excluded.
- AC9: Offenders are named per archive. `a/clip.mp4` and `b/clip.mp4` in one ZIP are both listed although the second would be skipped as a duplicate; `a/clip.mp4` twice in one ZIP is listed once; the same path in `videos.zip` and `other.zip` is listed twice, each with its archive; two uploads both named `videos.zip` are separate archives and are not merged; the cap orders and counts the combined list.
- AC10: Tests cover: create and update routes with an mp4 ZIP, several offenders, repeated basename, capital letters, backslash path (shown with `\\`), mixed batch, valid ZIP, 422 body with the listed paths in `details`, rejected update leaving record and files unchanged, failure order (entry-count error wins over offender; unrelated errors unchanged), cap at 10 with `... and N more`, exactly 10 offenders (no suffix), 11 offenders (`... and 1 more`), same path in two archives, same archive name twice, offenders across several ZIPs, validate-all (offenders past the 10th are counted in N and the rejection precedes every write), skip behaviour unchanged (existing `expand_zip_file` tests green unedited), and the upload readable by the worker after the pre-pass, after success and after an error (`file.file.tell() == 0`, real `BytesIO` uploads), whatever mechanism the plan picks.
- AC11: Control characters in the archive name and the path are escaped and nothing is truncated. Tests cover: newline, carriage return, tab, ESC, NUL, DEL, a C1 control, U+2028, a bidi control, a literal backslash (`\\`) and a non-ASCII printable name left intact; escaping applied to both archive name and path; `details` still one string with no raw control character and the log line a single line; 11 offenders with escaped names still cap by count (`... and 1 more`); one very long name listed in full.

## Non-goals

- NG1: Changing the extension list or the check of directly uploaded and retained files. (story NG1)
- NG2: Zip-bomb and size limits. (story NG2)
- NG3: Reindexing messages and datasources that already hold unsupported files. (story NG3)
- NG4: Frontend changes.
- NG5: Opening nested ZIPs, or skipping `.DS_Store` and `__MACOSX/*`; the ticket asks for rejection, not for changing what is stored. No follow-up planned.
- NG6: Cleaning up files written by other failure kinds in a batch (invalid JSON, bad ZIP, storage errors). No follow-up planned.
- NG7: Truncating a path or an archive name in the message, and capping anything other than the number of listed offenders. Escaping control characters is in scope (Rendering).

## Decisions

- D3: Names are checked before content is read, and the message uses the full in-archive path - user
- D6: The names of every ZIP in the request are checked before any file of that request is written; other batch failures keep today's behaviour - user
- Duplicate basenames are checked and reported (reported list grows, verdict unchanged) over reporting only entries that would be stored - user
- Listed offenders are capped at 10 (`MAX_LISTED_UNSUPPORTED_ENTRIES`) with `, ... and N more` over listing all - user, answers AR-1
- The check reads every entry of every ZIP and counts every offender over stopping at the cap; only the text is capped - user, answers AR-1
- Control characters in the archive name and path are escaped, with no truncation, over truncating or leaving them raw - user, answers AR-1
- Escape form is `\xNN` / `\uNNNN` over `\n`-style short escapes, one rule for every character
- A literal backslash is doubled over left as is, so `\x0a` typed in a name cannot pass for an escaped newline; Windows-style paths show `\\`
- Escaped set is C0, DEL, C1, U+2028/U+2029 and the bidi controls over C0, DEL and C1 only; other format characters (zero-width joiner, BOM) stay, since real names use them
- The pre-pass mechanism (central directory only, bytes read once and passed on, or spooled temp file) is left to the Stage 4 plan over being fixed here; the spec states only the outcome - user
- Offenders are named with their archive, the upload file name, over the path alone - user
- The same in-archive path repeated within one archive is listed once over once per occurrence - user
- Two uploads with the same file name are separate archives by position over one merged archive
- Skip behaviour of accepted archives stays as today, the name check being a separate read-only pass, over changing the loop's skips - user
- D2: The same list and normalisation as direct uploads, no second list (story D2)
- Reuse `excluded_filenames` and `excluded_extensions_message` over a new message builder, so the text matches direct-upload rejections
- Report through `ZipExtractionError` and the existing 422 mapping over `RequestValidationError`, since the UI contract and handler are proven for it
- Pre-pass lives in `process_files_batch`, the shared entry of both routes, over router-level or use-case-level checks
- Offenders aggregate across all ZIPs of the request in one error over failing on the first archive
- Pre-pass returns no offenders for an invalid or over-cap archive over raising early; a later ZIP's offender error can precede an earlier file's other error
- One `is_zip_filename` serves worker and pre-pass over two inline tests
- The name-check function returns offending paths and never raises over raising inside it
- One constructor builds the unsupported-entries error for both callers over a message per caller
- AC8 narrowed to the skips the code makes today over the story's "hidden system entries"; `.DS_Store` stays stored

## Open risks

- Each listed path and archive name is untruncated (entry names reach 65535 bytes) and escaping can grow a name up to six times: the text is bounded by the cap on offenders, not by length.
- Open for Stage 4: the pre-pass mechanism is not chosen and its memory and time cost on large uploads is not measured; the plan picks by measurement and keeps the rewind outcome and its test.
- The offender count is exact only if the pre-pass keeps a set of paths per archive; entry counts bound it at 10000 per archive.
- AC5 depends on codemie-ui `f5086eef5` being deployed with or before this backend; the checkout read is behind origin/main. Release owner to confirm.
- Error precedence across files of one request changes (see Behavior).
- Files of other workers can stay in storage if a non-name failure occurs mid-batch (NG6), as today.
- The recorded non-goal "ZIP contents untouched" in `2026-10-16-file-datasource-common-extension-exclusion/plan.md:23` is superseded by this ticket.
- Existing test comments such as "Unknown extensions pass through" (`test_file_datasource_service.py:515`, `:535`) become inaccurate; their assertions stay true.
