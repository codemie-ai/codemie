---
schema_version: 1
id: 2026-12-08-jira-non-image-attachment-retrieval
mode: single
repository: codemie
---
# Retrieve and analyze non-image Jira attachments (Office, PDF, CSV) from assistants — Story

**Date**: 2026-12-08
**Status**: Draft
**Ticket**: EPMCDME-13210

---

## Context

- The Generic Jira Tool already reads an issue with its attachment list (name, id, type, size, download link). For images (PNG, JPEG, GIF, WebP) it also downloads the file with the user's authenticated Jira access and shows it to a multimodal model; copying attachments between issues (optional text recognition) runs on the backend. Both were delivered by EPMCDME-10952.
- Image support was verified in the code on 2026-12-08: PNG, JPEG (`image/jpeg`, `image/jpg`), GIF and WebP are downloaded and shown to the model today, limited to 5 MB per image and 5 images per response. No further image work is needed here.
- Every other attachment type, including `.pptx`, `.docx`, `.xlsx`, `.xlsb`, `.pdf` and `.csv`, stays metadata only: the assistant sees that the file exists but cannot read it. File Analysis already has a reader for each of these six formats, for files attached to the chat.
- Code Executor runs in an isolated environment with no Jira credentials or browser session, so it cannot fetch a protected attachment itself. The OpenAPI Tool with a Bearer token can fetch the bytes, but they cannot be moved through the model's text context into Code Executor.
- The platform already has a close precedent in another integration: the SharePoint tool downloads a file with the user's access, stores it in the conversation's workspace and returns only a path to the model. Jira has no equivalent.
- File consumers differ today. File Analysis and the Code Executor tool only see files attached to the chat request, so a file fetched during a turn has no route to them. Only the workspace script runner reads files stored in the conversation workspace, and it is a flag-gated feature.
- Errors are not told apart today: a failed attachment download returns nothing or a generic failure, with no 401/403/transfer distinction.
- The Jira datasource has no "include attachments" option (the Confluence one does). The investigation comment of 2026-06-29 covers this; per the last comment (Oleksii Dubachynskyi, 2026-12-06) it is a separate indexing gap and is tracked in its own ticket.

---

## Complexity

**Size**: L (24/36) · **Recommended flow**: sdlc-standard

One change-owning repository (`codemie`), so no split. The size comes from the unresolved route that lets File Analysis and Code Executor read a file stored mid-turn, six formats to pass and test through two consumers, the security-sensitive attachment-address check, and a new four-way error set with no Jira precedent.

---

## Story

**As a** CodeMie assistant user, **I want** the assistant to retrieve non-image attachments (PPTX, DOCX, XLSX, XLSB, PDF and CSV) from a Jira issue and pass them to File Analysis or Code Executor, **so that** Jira-based workflows can analyze what is inside the attachment, not only the issue text and attachment names.

---

## Background

Teams keep requirements, test data and estimates in Excel, Word, PowerPoint, PDF and CSV files attached to Jira issues. Today an assistant working on such an issue can see that `plan.xlsx` exists but cannot open it, and the available workarounds fail because the file cannot travel through the model's text. Image attachments were solved in EPMCDME-10952; this story delivers the same for the six document formats above. The ticket title mentions only Excel; the scope is these six formats (decision D10). Access rights must stay exactly as Jira grants them.

---

## Acceptance Criteria

- [ ] AC1: Given a Jira issue with an `.xlsx` attachment and a user who may view that issue and attachment, when the assistant makes an explicit request to retrieve that one named attachment (Excel is the example; AC6 covers the other supported formats), then the Generic Jira Tool retrieves the file using the user's authenticated Jira access, without browser session cookies and without anything being fetched from inside Code Executor.
- [ ] AC1a: Given the assistant only reads or searches issues, including issues that have attachments, when it runs, then no attachment is downloaded or stored, and the tool's description tells the assistant how to request one attachment explicitly.
- [ ] AC1b: Given an attachment is retrieved, when the call is recorded and checked for safety, then it is reported as one that saves a file (with the stored path), not as a read-only call.
- [ ] AC2: Given the attachment was retrieved, when the tool answers, then it returns a secure file reference (the file's name and where it is stored for this conversation) that downstream tools can use, and the file's content is not included in the text the model sees.
- [ ] AC3: Given the file reference from AC2, when the assistant passes the Excel file to File Analysis, then File Analysis can open and read it within the same turn.
- [ ] AC4: Given the file reference from AC2, when the assistant passes the `.xlsx` file to Code Executor, then Code Executor can open and parse it within the same turn.
- [ ] AC5: Given an issue with an Excel attachment, when the user asks the assistant to identify and analyze it, then the assistant identifies the attachment from the issue, retrieves it and gives an analysis of the workbook's content (for example sheets, columns, values), not only its metadata.
- [ ] AC2a: Given a retrieved file, when the assistant or any tool tries to read it through the workspace read tool, then the file's bytes are not returned into the conversation text.
- [ ] AC6: Given an attachment of any supported format (`.pptx`, `.docx`, `.xlsx`, `.xlsb`, `.pdf`, `.csv`), when the assistant retrieves it, then it is stored and returned as a file reference the same way as Excel, and File Analysis can read it within the same turn.
- [ ] AC6a: Given a retrieved `.pptx`, `.docx`, `.xlsx`, `.xlsb`, `.pdf` or `.csv` file, when the assistant passes it to Code Executor, then Code Executor can open the file; where it cannot parse a format, the assistant says so rather than failing silently.
- [ ] AC6b: Given an image attachment (PNG, JPEG, GIF, WebP), when the assistant reads the issue, then it behaves exactly as it does today (no new file reference and no change to size or count limits).
- [ ] AC7: Given Jira rejects the credentials (unauthenticated or expired), when the assistant tries to retrieve an attachment, then the assistant tells the user that authentication failed and nothing is stored.
- [ ] AC8: Given the user is signed in but may not see the issue or attachment, when the assistant tries to retrieve it, then the assistant tells the user that access is denied, and no file is stored or exposed.
- [ ] AC9: Given an attachment of a type outside the six supported formats, or larger than the allowed size, when the assistant tries to retrieve it, then the assistant says that the type is unsupported or the file is too large, and nothing is stored.
- [ ] AC10: Given the attachment or the Jira download endpoint is unavailable, or the download is interrupted or incomplete, when the assistant tries to retrieve it, then the assistant says that retrieval or transfer failed, and no partial file is left available.
- [ ] AC11: Given a retrieved file, when any other user or conversation tries to use its reference, then access is refused; the file is available only to the user and conversation that retrieved it.
- [ ] AC12: Given the assistant reads an issue, searches issues, uploads or copies attachments, or analyzes image attachments, when it runs after this change, then those results are the same as before this change.
- [ ] AC13: Given an attachment link whose address does not belong to the Jira instance the user is connected to, when the assistant tries to retrieve it, then it is refused and nothing is fetched.

---

## Out of Scope

- NG1: Indexing Jira attachments into the Jira datasource (an include-attachments option for indexing); tracked in its own ticket.
- NG2: Changing how image attachments (PNG, JPEG, GIF, WebP) are downloaded and shown to multimodal models, or the attachment copy flow; their support is already delivered. The image download does not check the attachment link's address today (only the copy flow does); fixing that is not part of this story (see Open Questions).
- NG3: Uploading files to Jira or editing attachments.
- NG4: Frontend, SDK or CLI changes; no new screens.
- NG5: Parsing capabilities that File Analysis or Code Executor do not have today; this story passes the file to them and does not add new file formats to them. Where File Analysis reads a format but Code Executor cannot parse it, the story promises only an honest message (AC6a).
- NG6: Making attachments available in runs that have no conversation (see D5).

---

## Decisions

- D1: Is the Jira datasource gap part of this story? → No, tracked in its own ticket — user (comment by Oleksii Dubachynskyi, 2026-12-06).
- D2: Do the acceptance criteria change? → The ticket's 11 criteria and their intent stay as stated (comment, 2026-12-06: "Acceptance criteria stay unchanged"). Added by PO, not in the ticket: AC1a, AC1b, AC2a, AC11, AC13 and the same-turn wording of AC3/AC4; failure cases are split by cause — user (criteria unchanged), additions proposed by PO: architecture review.
- D3: How does the file reach the model's tools without its content passing through the model? → The tool stores the downloaded file for the conversation and returns only a reference — user (comment, "Suggested approach"). The authenticated download is reused from the image and copy flows; the attachment-address check exists only in the copy flow, so the new path applies that check (AC13) — proposed by PO: architecture review AR-4 and technical analysis, Section 2 (the ticket's "origin check of the image and copy flows" is contradicted in part).
- D4: Who must be able to read the stored file? → Both File Analysis and Code Executor (the comment lists "File Analysis and Code Executor accept the input file"; the ticket's AC5 says "and/or") — user. The route that lets them see a file stored mid-turn is not available today (technical analysis, Section 2 Purposes D and E) and is a design matter for the spec, with the owner of the file-tool input contract. The file stays available to later turns of the same conversation — proposed by PO: otherwise the user re-retrieves the file on every turn (architecture review AR-1).
- D5: What happens in runs with no conversation (workflows, triggers)? → The assistant says the file cannot be stored there; no attachment is retrieved — proposed by PO: storage is per conversation, as for the SharePoint download (technical analysis, Section 6).
- D6: Which types are accepted? → A named allow-list of six formats: `.pptx`, `.docx`, `.xlsx`, `.xlsb`, `.pdf`, `.csv`; everything else reports "unsupported type" (AC9). Further types are added later, once checked — user (request of 2026-12-08, adding these six to the scope). The older `.xls` is not in the list and is unsupported.
- D7: May the assistant read the stored file through the existing workspace read tool? → No; that tool returns binary as text and would break AC2. AC2a makes this verifiable — proposed by PO (technical analysis, Section 6; architecture review AR-3).
- D8: Does retrieval ride on reading an issue? → No; the assistant requests one named attachment explicitly, so reading an issue behaves as before (AC1a, AC12) and the call is reported as a write (AC1b) — proposed by PO: architecture review AR-2.
- D9: Is the SharePoint workspace download copied for Jira? → The existing storage writer and error style are reused and generalized (file type by extension, a neutral storage path, not a vendor name); the spec states any reason not to — proposed by PO: architecture review AR-6 (a second copy would give the next integration two designs to choose from).

- D10: Does the story cover only Excel, as the ticket title says? → No: the story covers retrieving the six formats above for chats; the ticket title is not changed here — user (request of 2026-12-08).
- D11: Are image formats already supported? → Yes: PNG, JPEG, GIF and WebP are downloaded and shown to the model today (checked in `jira/tools.py` and `base/image_constants.py`); they are not part of this story's work (NG2, AC6b) — verified against the code at the user's request.

---

## Open Questions

- Q1: Should the image attachment download, which fetches the attachment link without checking that it belongs to the connected Jira instance, get its own follow-up ticket with an owner, or be fixed here? (architecture review AR-4; recommendation: separate follow-up ticket, because NG2 keeps the image flow unchanged.)
- Q2: Who owns the size limit for stored non-image files, and is 25 MB right (decks and PDFs are often larger than spreadsheets)? (architecture review AR-5; recommendation: 25 MB, as the SharePoint download, owned by the team that owns platform file storage.)

---

## Constraints

- Change-owning repository: `codemie` (backend: Jira tool, tool assembly, workspace storage and the File Analysis / Code Executor input path). `codemie-ui`, `codemie-sdk` and `codemie-code` are not affected (technical analysis, Section 2; the UI evidence is limited).
- A write is now possible from a Jira call that is classified as read-only today: the tool's safety and written-file reporting must reflect it, as the SharePoint download does (AC1b).
- Size limit: 25 MB per file as a working default, pending Q2.
- The Jira Cloud sign-in gateway address can differ from the attachment link's address; the address check in AC13 must accept the connected instance in both forms. The shape of a Cloud attachment link has not been checked against a real response; the spec confirms it against a recorded sample before AC13 is final (technical analysis, Section 6; architecture review AR-4).
- Landing order and owner approvals: not found (no workspace catalogue at the root).

---

## Sources

- Jira EPMCDME-13210 · ticket (description, 11 acceptance criteria, two comments, one screenshot attachment not available to this analysis)
