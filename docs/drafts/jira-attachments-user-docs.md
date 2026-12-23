# Analyzing Jira attachments (DRAFT for the published user documentation)

> Status: draft. The published user documentation lives outside this repository and no docs repository is
> configured here (only `origin` = the backend). A person must open the documentation PR and link it from
> MR !5171. Wording of the failures below must be re-checked against `jira/attachment_download.py` before
> publishing, because the messages are produced there.

## What it does

An assistant with the **Jira** tool can fetch a document attached to a Jira issue, keep it in the
conversation workspace, and then read it with **Stored File Analysis** or process it with **Code Executor**.
The file content is never placed in the chat by the retrieval step; it is only stored, and the assistant
gets back its name, workspace path and size.

## Before you start

1. **Jira authentication.** Add a Jira integration (user or project level) with credentials that can open
   the issue and its attachments: a Jira Cloud URL with e-mail and API token, a Jira Server/Data Center URL
   with a personal access token, or Jira OAuth. Attachments are downloaded with the same credentials as any
   other Jira call, and only from the Jira site you configured; a link to any other host or path is refused
   and never receives your credentials.
2. **Assistant tools.** Enable the Jira tool on the assistant. Stored File Analysis is added automatically
   when a conversation exists. To process the file with code, also enable the **Code Executor** (File
   System toolkit).
3. **A conversation.** The workspace belongs to a conversation, so retrieval is not available in places that
   have none.

## Retrieve, then analyze

1. Ask the assistant to analyze the attachment, for example:
   *"Open PROJ-123, take the attached `budget.xlsx` and summarize the totals per region."*
2. The assistant looks the attachment up on the issue (by id or exact file name) and downloads it. Result:
   `{"name": "budget.xlsx", "workspace_path": "attachments/10001/5f0c2a9e8d7b4c61a3e2f1d0c9b8a7e6/budget.xlsx", "size": 48213}`.
   The assistant passes this `workspace_path` back exactly as returned; it does not rebuild the path.
3. It then either
   - calls **Stored File Analysis** with that `workspace_path` (it returns the sheets, headers and values, bounded
     in size; it can read only named sheets or keep only rows with given values; for other selection use the
     Code Executor), or
   - passes the path to **Code Executor** in `stored_file_paths`; the file appears in the working directory
     under its file name, and the code can open it, for example with `pandas.read_excel("budget.xlsx")`.

Only an explicit request to analyze an attachment triggers a download; reading or searching issues never
downloads files. Opening an attachment link with an ordinary Jira GET is refused with a pointer to the
download action, so the file bytes are never read as text by the model.

## Supported formats and limits

| Format | Stored File Analysis returns |
|---|---|
| xlsx, xlsb | sheets, column headers and cell values (use `query` to focus) |
| docx | document text (use `query` for instructions) |
| pptx | slide text |
| pdf | page text |
| csv | the first 50 rows |

Other types (for example xls, images, archives, executables) are refused.

Limits are set by the platform administrator:

| Setting | Default | Meaning |
|---|---|---|
| `JIRA_ATTACHMENT_MAX_BYTES` | 25 MB | largest attachment that is downloaded |
| `JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES` | 100 MB | largest uncompressed size of a zip-based Office file |

Code Executor accepts up to 10 stored files and 100 MB in total per call; file names must be unique within
one call and must not clash with other files given to the sandbox.

Stored attachments are kept in the conversation workspace as protected files: the assistant reads them only
through Stored File Analysis or Code Executor, not as plain text in the chat.

## When something goes wrong

Nothing is stored for any failure below.

| Message (start) | What it means | What to do |
|---|---|---|
| Jira authentication failed: the credentials were rejected or have expired | Jira did not accept the credentials, or redirected to a sign-in page | Update or re-authorize the Jira integration |
| Jira access denied: you are not allowed to open this issue or attachment | Jira refused access (HTTP 403) | Ask for access to the issue, or use another account |
| Unsupported attachment: only pptx, docx, xlsx, xlsb, pdf and csv files can be retrieved | The type is not supported | Convert the file or attach a supported one |
| Attachment too large | Over the size limit, or a compressed Office file that expands beyond the limit | Attach a smaller file, or ask the administrator about the limit |
| Jira could not serve this request: the issue or file was not found, was removed, or Jira is unavailable | HTTP 404 or similar. Jira does not say whether access is the reason | Check the issue key and attachment; check access |
| Attachment retrieval failed: the file could not be fetched completely | The transfer was interrupted, was redirected somewhere not allowed, or the size was not reported | Try again |
| The attachment is empty | A zero-byte file | Nothing to read |
| Jira attachment '<x>' was not found on this issue / matches more than one attachment | The id or name did not match exactly one attachment | Use the attachment id |
| Jira attachment retrieval needs a conversation workspace | No conversation is available | Use a regular chat |
| stored_file_paths cannot be used / Two stored files have the name '<x>' | Code Executor was given paths without a conversation, or two files with the same name | Pass one file per name |
