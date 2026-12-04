# Technical Research (slice: docs)

Sliced from the parent `technical-analysis.md`. Story: `child-3-docs.md`.

## Codebase Findings (documentation)

White-label docs in `docs/docs/admin/configuration/white-label/`:
- `index.md` (line 91 says `product` is "shown in the browser tab and UI headers").
- `package-reference.md` (line 33 `product.name` row: same wording, 1-100 chars, no `<>"\` or control chars; email tokens table at about line 220 lists `{productName}`).
- `docs/docs/user-guide/api/index.md:67` shows a sample `"author_name": "Codemie Thoughts"` (default, can stay).
- Must follow `docs/.claude/skills/tech-writer/SKILL.md`. Do not edit cspell, prettier or markdownlint config. White labelling is not an Enterprise feature.

## Content to add

Places where the product name appears (UI texts, chat label, emails, Keycloak) and what the brand does not change (pre-built assistants, katas, documents, release notes, user-created assistants). Brand change needs an API restart (email brand cached).

## Risk Indicators

Low. Two pages. Lint, spelling and build must pass. Depends on children 1 and 2 for exact wording.

## Summary

Two page edits, no code. Suggested size XS.
