# File datasource: reject ZIP uploads that contain unsupported files — Story

**Date**: 2026-12-07
**Status**: Approved
**Architecture review**: intent, 2026-12-07, 5223ccaf26da
**Ticket**: EPMCDME-16343

---

## Context

- A File datasource checks the names of the files an author uploads directly against the list of unsupported extensions (work of EPMCDME-14362). A ZIP archive passes that check because the archive itself is allowed, and it is then unpacked into separate datasource files whose names are never checked. A video inside a ZIP is saved as a datasource file, the upload is reported as successful, and the problem shows only after reindexing ("No chunks were imported...").
- The same path serves both creating and updating a File datasource.
- The unsupported-extension list, the helpers that read it and the front-end change that makes the 422 error text visible to the user exist only on the unmerged branch of EPMCDME-14362 (another team, in review, due 2026-12-09). They are not on the main branch, and that branch is about 10 commits behind it. The branch does not check ZIP entries either.
- On the main branch the upload screen does not show this kind of error at all, so the visible message depends on the front-end part of EPMCDME-14362 reaching main.
- Files are unpacked and written before any filter runs, and a batch that mixes a valid file with a rejected ZIP can leave the valid file stored, because only the files of the failed ZIP are cleaned up.
- The names currently reported for archive entries are shortened to the file name, so "a/clip.mp4" would be shown as "clip.mp4".
- No branch exists for this ticket. Existing tests assume that every extension passes through a ZIP, and two of them have to change.

---

## Complexity

**Size**: M (17/36) · **Recommended flow**: sdlc-standard

Rejecting a whole upload before any write conflicts with how batches are stored today, and the work depends on the unmerged EPMCDME-14362 branch, which is behind the main branch and may conflict; one repository for the code, the front-end part comes with EPMCDME-14362.

---

## Story

**As a** user who creates or updates a File datasource, **I want** an upload that contains an unsupported file inside a ZIP to be rejected at once with a message that names the file, **so that** I can fix the archive instead of finding out after reindexing.

---

## Background

The unsupported-format rule already stops a video that is uploaded directly. Putting the same video in a ZIP gets around the rule, the datasource is saved with a file that cannot be indexed, and the author learns about it only from a reindexing error. The rule has to apply to what is inside the archive too.

---

## Acceptance Criteria

- [ ] AC1: Given the unsupported-extension list contains a video format and a ZIP that holds a file of that format in a folder, when the author creates a File datasource with it, then the upload is rejected, no datasource and no files are saved, and the message names the file with its path inside the archive (for example "a/clip.mp4").
- [ ] AC2: Given the same ZIP, when the author updates an existing File datasource with it, then the update is rejected, the datasource keeps exactly the files it had before, and the same message is returned.
- [ ] AC3: Given a ZIP with several unsupported files, when it is uploaded, then the message lists all of them, not only the first, and all the names are in the single error text that the upload screen reads (not in a list and not in a separate help text).
- [ ] AC4: Given an upload of one valid file together with a ZIP that contains an unsupported file, when it is sent, then nothing from that upload is stored: the valid file does not stay behind.
- [ ] AC5: Given the author uses the upload screen, when such an upload is rejected, then the message is shown on the screen with the names of the files, not swallowed.
- [ ] AC6: Given an unsupported file whose extension is written in capital letters inside the ZIP, when it is uploaded, then it is rejected the same way.
- [ ] AC7 (negative): Given a ZIP that contains only supported files, when it is uploaded for a new or an existing datasource, then it is accepted and its files are saved as today.
- [ ] AC8 (negative): Given a ZIP that contains folders, hidden system entries added by the archiving tool and another ZIP inside it, when it is uploaded, then those entries are ignored as today and do not cause a rejection.
- [ ] AC9: Given automated tests, when they run, then they cover a ZIP with an unsupported file on both create and update, several offending files, a mixed batch, capital letters, a valid ZIP, the shape of the rejection response (all names in the error text), and that a rejected update leaves the datasource and its files unchanged.

---

## Out of Scope

- NG1: Defining the unsupported-extension list and the check for directly uploaded files: that is EPMCDME-14362, which this story waits for.
- NG2: Limits on the size of an unpacked archive or protection against decompression bombs.
- NG3: Reindexing messages and the handling of datasources that already contain unsupported files.

---

## Decisions

- D1: Dependency on EPMCDME-14362 → work starts only after it is merged to the main branch, and the date is counted from its merge, because the unsupported-extension list and the front-end error display exist only there — user
- D2: The check uses the same extension list and the same normalisation as directly uploaded files, with no second list — proposed by PO: technical analysis
- D3: Entries are checked by their names before their content is read and stored, and the message uses the full path inside the archive. The check applies to the entries that would be stored, that is after the existing skips of folders, hidden system entries and nested ZIPs; the content of a nested ZIP is neither checked nor stored, as today — proposed by PO: technical analysis and architecture review
- D6: For a request that holds several files, the entry names of every ZIP in it are checked before any file of that request is written, so a rejected upload stores nothing (AC4). This covers rejection because of unsupported entries; other failures in a batch keep the behaviour they have today — proposed by PO: architecture review
- D4: Create and update must both reject and leave the stored state unchanged; the update path's behaviour on failure is verified in the work, because it was read only on the branch of EPMCDME-14362 — proposed by PO: technical analysis
- D5: The error text shown to the user comes from the front-end part of EPMCDME-14362, which reads one error text; all offending names therefore go into that text, and a back-end test pins the shape. If the front-end part is not merged with the back-end part, AC5 is not met and the work waits for it — proposed by PO: technical analysis and architecture review

---

## Open Questions

- None
