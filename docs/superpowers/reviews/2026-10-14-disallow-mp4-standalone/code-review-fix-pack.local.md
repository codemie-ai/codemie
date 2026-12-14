# Fix pack — 2026-10-14-disallow-mp4-standalone

Snapshot at reviewed_head: re-read each file before editing. Ids and scope come from
code-review-final.json; this file never overrides it.

## CR-001 · code · major — MP4 policy appended to 1980-line request-models module
Location: `src/codemie/rest_api/models/index.py:1625`
Recommendation: Move IndexKnowledgeBaseDisallowedFileTypes and validate_files_not_disallowed into a module beside upload validation and import them into index.py.
Window read (`src/codemie/rest_api/models/index.py` lines 1625–1644):
```python
class IndexKnowledgeBaseDisallowedFileTypes(Enum):
    MP4 = 'mp4'

    @classmethod
    def values(cls):
        return [item.value for item in cls]


def validate_files_not_disallowed(files):
    """Reject the whole request when any new file has a disallowed extension."""
    if files is None:
        return files
    disallowed = IndexKnowledgeBaseDisallowedFileTypes.values()
    offending = [
        (f.filename, get_file_extension(f.filename or ""))
        for f in files
        if get_file_extension(f.filename or "") in disallowed
    ]
```
Tests: `tests/codemie/rest_api/models/test_index_models.py`

## CR-002 · code · major — Untyped MP4 policy helpers in new code
Location: `src/codemie/rest_api/models/index.py:1633`
Recommendation: Annotate `validate_files_not_disallowed(files: list[UploadFile] | None) -> list[UploadFile] | None` and `values(cls) -> list[str]`.
Window read: as CR-001 (lines 1625–1644).
Tests: `tests/codemie/rest_api/models/test_index_models.py`

## CR-003 · decision · major — Trailing-dot filename bypasses extension check
Location: `src/codemie/rest_api/models/index.py:1639`
Recommendation: Decide whether names are normalized (trailing dots and whitespace stripped) before the extension check; record the decision, apply it in validate_files_not_disallowed, and add a test.

## CR-004 · decision · major — Trailing-space filename bypasses extension check
Location: `src/codemie/rest_api/models/index.py:1639`
Recommendation: Same decision as CR-003: decide whether names are normalized (trailing whitespace stripped) before the extension check; record it, apply it, and add a test.

## CR-005 · code · major — Optional/List annotations on update validator
Location: `src/codemie/rest_api/models/index.py:1729`
Recommendation: Change the signature to `files: list[UploadFile] | None` and return `list[UploadFile] | None`; drop unused typing imports.
Window read (`src/codemie/rest_api/models/index.py` lines 1725–1731):
```python
        return files

    @field_validator("files")
    @classmethod
    def validate_files_extensions(cls, files: Optional[List[UploadFile]]) -> Optional[List[UploadFile]]:
        return validate_files_not_disallowed(files)
```
Tests: `tests/codemie/rest_api/models/test_index_models.py`

## CR-006 · code · major — Unverified JWT exp replaced by guessed one-hour expiry
Location: `src/codemie/rest_api/routers/index/kb_sharepoint.py:67`
Recommendation: Reject with HTTP 422 when access_token cannot be decoded or lacks an exp claim; do not fall back to now plus one hour; treat the decoded exp as advisory only.
Window read (`src/codemie/rest_api/routers/index/kb_sharepoint.py` lines 56–68):
```python
def _parse_jwt_exp(token: str) -> int:
    """Decode a JWT payload without signature verification and return the exp claim.

    Falls back to one hour from now if the token cannot be decoded or has no exp claim.
    """
    try:
        payload_b64 = token.split(".")[1]
        # Add padding so base64 doesn't complain about incorrect lengths.
        payload = json.loads(base64.b64decode(payload_b64 + "=="))
        return int(payload["exp"])
    except Exception:
        return int(time.time()) + 3600
```
Also checked: `kb_sharepoint.py:70` — POST route decorator confirms the path is live.
Tests: not located in this round.

## CR-007 · evidence · major — Merge commit subjects break commit convention
Location: commit subjects in range (no source path)
Recommendation: Squash the branch to a single `EPMCDME-14362: <Description>` commit under the default squash-merge strategy so no non-conforming merge subject reaches main.
