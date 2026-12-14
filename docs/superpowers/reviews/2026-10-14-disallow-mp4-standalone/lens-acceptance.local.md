```json
[
  {"kind": "spec", "item": "C1: disallowed extension list v1 members = mp4, lowercase, no leading dot", "status": "pass", "notes": "IndexKnowledgeBaseDisallowedFileTypes.MP4 = 'mp4' in src/codemie/rest_api/models/index.py (diff hunk @@ -1622)"},
  {"kind": "spec", "item": "C1: backend source of truth is an Enum parallel to IndexKnowledgeBaseFileTypes", "status": "pass", "notes": "Enum with values() classmethod added in index.py; test_disallowed_types_disjoint_from_allowed asserts disjointness from IndexKnowledgeBaseFileTypes"},
  {"kind": "spec", "item": "C2: extension = text after last dot, lowercased, empty for no dot or leading-dot-only name", "status": "pass", "notes": "validate_files_not_disallowed uses get_file_extension (src/codemie/core/utils.py:795, os.path.splitext(name)[1].lower().lstrip('.')); tests cover .mp4, a.b.mp4, CLIP.MP4, clip.mp4.txt, None"},
  {"kind": "spec", "item": "C3: POST /v1/index/knowledge_base/file (multipart files) rejects disallowed extensions", "status": "pass", "notes": "field_validator('files') added to IndexKnowledgeBaseFileRequest (diff hunk @@ -1930)"},
  {"kind": "spec", "item": "C3: PUT /v1/index/knowledge_base/file checks new files only; uploaded_files not re-checked", "status": "pass", "notes": "validate_files_extensions added to UpdateKnowledgeBaseFileRequest on files only; test_uploaded_files_not_checked covers uploaded_files='[\"old.mp4\"]'"},
  {"kind": "spec", "item": "C4: whole request rejected with 422, no partial acceptance", "status": "pass", "notes": "raises RequestValidationError for the whole files list, same mechanism as existing 'File too large' errors in index.py; no partial filtering path in diff"},
  {"kind": "spec", "item": "C4: one error entry names every offending file in the request", "status": "pass", "notes": "single RequestValidationError entry with names joined by ', ' (index.py diff lines 27-41); test_mixed_lists_only_mp4_names"},
  {"kind": "spec", "item": "C5: error envelope details[0] = loc ['files'], msg, type value_error", "status": "pass", "notes": "index.py diff lines 30-40 emit loc ['files'] and type 'value_error'"},
  {"kind": "spec", "item": "C6: message template 'Unsupported file type: <names>. Files with extension <.exts>. Remove them and try again.'", "status": "pass", "notes": "f-string at index.py diff lines 34-36 matches template; names in upload order; test _msg helper asserts exact string"},
  {"kind": "spec", "item": "C6: extensions distinct, sorted ascending, with leading dot", "status": "pass", "notes": "extensions = ', '.join(f'.{ext}' for ext in sorted({...})) at index.py diff line 29; test_distinct_extensions_listed_once"},
  {"kind": "spec", "item": "Summary: rejection occurs before the datasource is saved", "status": "pass", "notes": "check runs in model field validation at request construction, before any save path in the diff; no storage call is reached on failure"},
  {"kind": "spec", "item": "C7: backend enforces the rule independently of the UI mirror", "status": "pass", "notes": "backend validator does not depend on any UI-supplied list or flag"},
  {"kind": "spec", "item": "C1/C2/C6 UI mirror constant, UI extension semantics and UI wording in codemie-ui", "status": "na", "notes": "frontend obligation in codemie-ui; no codemie-ui files in this diff"},
  {"kind": "spec", "item": "Open question 1: ZIP-contained .mp4 extraction is out of v1 scope", "status": "na", "notes": "contract places ZIP contents out of v1; no implementation required"},
  {"kind": "spec", "item": "Open question 2: MIME-type validation is deferred", "status": "na", "notes": "contract states MIME validation is not part of this contract"}
]
```

