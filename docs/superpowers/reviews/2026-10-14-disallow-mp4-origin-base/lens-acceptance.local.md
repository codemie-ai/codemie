```json
[
  {"kind": "spec", "item": "C1: backend Enum of disallowed extensions (mp4, lowercase no dot), parallel to IndexKnowledgeBaseFileTypes", "status": "pass", "notes": "IndexKnowledgeBaseDisallowedFileTypes in src/codemie/rest_api/models/index.py with MP4='mp4' and values(); disjointness test added"},
  {"kind": "spec", "item": "C2: extension extraction via get_file_extension semantics (last dot, lowercased, .mp4 has none)", "status": "pass", "notes": "validate_files_not_disallowed uses get_file_extension (imported at index.py:32); tests cover CLIP.MP4, a.b.mp4, .mp4, clip.mp4.txt"},
  {"kind": "spec", "item": "C3: check applies to files on POST and PUT; uploaded_files not re-checked", "status": "pass", "notes": "field_validator added on IndexKnowledgeBaseFileRequest and UpdateKnowledgeBaseFileRequest; validates only files; test_uploaded_files_not_checked"},
  {"kind": "spec", "item": "C4: 422 for whole request, no partial acceptance, one error naming every offending file", "status": "pass", "notes": "single RequestValidationError listing all offenders; mixed-list test; 422 mapping relies on existing handler like File too large errors"},
  {"kind": "spec", "item": "C5: error envelope loc [files], type value_error, msg carries message", "status": "pass", "notes": "error dict has loc ['files'], msg, type 'value_error' raised as RequestValidationError same as existing size errors"},
  {"kind": "spec", "item": "C6: message template, names in upload order, distinct sorted extensions with leading dot", "status": "pass", "notes": "message string matches template; names in order; sorted set of extensions; tests assert exact string"},
  {"kind": "spec", "item": "C7: backend ships independently of UI", "status": "pass", "notes": "diff is backend-only and self-contained"},
  {"kind": "spec", "item": "Non-goals: no ZIP-content or MIME validation in v1", "status": "pass", "notes": "no ZIP or MIME checks added"}
]
```

- No fail or partial criteria found.
