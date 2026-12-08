# Deferred from code review — 2026-10-15-epmcdme-11724 (2026-10-15)

- **Pointer iter_key or null value bypasses on_empty** — `src/codemie/workflows/workflow.py:797` — a pointer-form `iter_key` whose path is absent raises KeyError, and a null key-form value raises ValueError, so neither reaches `on_empty`. Pre-existing: both failure modes come from `get_iterable_items_by_pointer` / the list type check, which are unchanged by this work, and the new docs promise missing-key-as-empty only for the dictionary-key form.
