# Fix pack — 2026-10-14-disallow-mp4-origin-base

Snapshot at reviewed_head: re-read each file before editing. Ids and scope come from
code-review-final.json; this file never overrides it.

## CR-001 · code · major — Disallowed-file-type logic appended to oversized models file
Location: `src/codemie/rest_api/models/index.py:1625`
Recommendation: Move IndexKnowledgeBaseDisallowedFileTypes and validate_files_not_disallowed into a new module next to the code that uses it (e.g. a file-type validation module), import it in index.py, and move the tests alongside.
Window read (`src/codemie/rest_api/models/index.py` lines 1625–1658):
```py
class IndexKnowledgeBaseDisallowedFileTypes(Enum):
    MP4 = 'mp4'

    @classmethod
    def values(cls):
        return [item.value for item in cls]


def validate_files_not_disallowed(files):
    """Reject the whole request when any new file has a disallowed extension."""
    ... (uses get_file_extension, raises RequestValidationError with loc ["files"])
    return files
```
Also checked: `src/codemie/core/utils.py:795` — get_file_extension is a simple splitext/lower/lstrip helper.
Tests: `tests/codemie/rest_api/models/test_index_models.py`
