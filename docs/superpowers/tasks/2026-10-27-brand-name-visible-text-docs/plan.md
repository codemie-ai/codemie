# Brand Name in Visible Text - Docs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The white-label guide lists which texts follow `product.name` and which do not.

**Architecture:** Two page edits in the docs repo. `index.md` gets one new section with the full list. `package-reference.md` gets a corrected `product.name` row and a link to that section. No new pages, no sidebar change.

**Tech Stack:** Docusaurus Markdown, markdownlint, prettier, cspell (existing config, unchanged).

**Spec:** `/Users/Anton_Katsapau/codemie/jbb/jira/stories/brand-name-in-visible-text/child-3-docs.md`

Repo: `/Users/Anton_Katsapau/codemie/jbb/docs`, branch `EPMCDME-15168_white-label-theming`. Commit per task using the repository's existing convention (`docs(config): lowercase description`, commitlint). Do not push.

## Global Constraints

- Follow `/Users/Anton_Katsapau/codemie/jbb/docs/.claude/skills/tech-writer/SKILL.md`: impersonal voice (no "you"/"your"), relative links with `.md`, language on code blocks, angle brackets in backticks.
- No Enterprise marker (no `<EnterpriseFeature />`, no sparkle prefix, no catalog row).
- Do not edit cspell, prettier or markdownlint config. Use existing front matter, heading style and table style.
- Run artifacts stay outside the docs repo.
- Leave out the AWS settings texts and the "Use CodeMie logo" button (no natural place in the guide).

## Review Focus

- A name with `&` or `'` (for example `R&D's Hub`): the guide states it shows as plain text.
- A brand file that is absent, invalid, or has a blank name: the guide states the thought label stays "CodeMie Thoughts" and UI texts keep "CodeMie".
- Product name exactly `Platform`: the guide states the thought label is "CodeMie Thoughts".
- Brand change on a running platform: the guide states an API restart is needed.
- Old chats: the guide states stored labels are kept and not re-labelled.

## Task 1: Correct the `product.name` row in the reference

**Files:**
- Modify: `/Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/package-reference.md:29-35`

**Test-first:** yes - failing check: `grep -c "browser tab and UI headers" package-reference.md` returns 1 (old wording present); after the edit it returns 0 and `grep -c "where-the-product-name-appears" package-reference.md` returns at least 1.

- [ ] **Step 1: Run the failing check** (grep above). Expected: old wording found, link absent.
- [ ] **Step 2: Edit the `product.name` row (line 33).** Replace "shown in the browser tab and UI headers" with a short statement that the name is shown across the UI, chat, emails and Keycloak pages, with a link to `./index.md#where-the-product-name-appears`. Keep the character rules text unchanged. Keep the `product.shortName` row as is.
- [ ] **Step 3: Add one sentence under the table (impersonal)** that the API reads the brand file once, so a brand change needs an API restart. Run `npx prettier --write` on the file to realign the table.
- [ ] **Step 4: Re-run the grep check.** Expected: old wording absent, link present.
- [ ] **Step 5: Commit** `package-reference.md` by explicit path.

## Task 2: Add the "Where the Product Name Appears" section to the guide

**Files:**
- Modify: `/Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/index.md:91` (the `product` bullet) and a new `##` section inserted before `## Use in a Pipeline` (about line 208).

**Test-first:** yes - failing check: `grep -c "## Where the Product Name Appears" index.md` returns 0; after the edit it returns 1 and the old phrase "shown in the browser tab and UI headers" is gone.

- [ ] **Step 1: Run the failing check.** Expected: 0 matches for the heading.
- [ ] **Step 2: Reword the `product` bullet (line 91)** to say the product name and short name are used in the browser tab, UI texts, chat, emails and Keycloak, linking to the new section (`#where-the-product-name-appears`).
- [ ] **Step 3: Insert `## Where the Product Name Appears`** with three parts, using bullets and one table where it reads best:
  - **Follows the brand:** first-time welcome, release popup, Help page and Help popup title, onboarding tours, sign-in page, login-success and terms pages, SharePoint sign-in labels, the chat thought label ("{product name} Thoughts", written in backticks or plain text without raw angle brackets), the five platform emails, Keycloak login title and heading. State that names with `&` and `'` show as plain text.
  - **Does not change:** pre-built assistant templates, katas, onboarding documents, release notes, user-created assistants, the support address `AskCodeMie@epam.com`, the default browser tab title (EPAM AI/Run CodeMie when no brand). Old chats keep their stored "CodeMie Thoughts" label (shown correctly); a chat stored under one brand is not re-labelled when the brand changes.
  - **Fallbacks and restart:** with no brand file, or a blank name, the thought label stays "CodeMie Thoughts" and UI texts keep "CodeMie". An invalid brand file makes the label fall back to "CodeMie Thoughts" without an error in chats. A product name of exactly `Platform` (the packaged email default) also gives "CodeMie Thoughts". The API reads the brand file once, so a brand change needs an API restart.
- [ ] **Step 4: Update the step "5. Verify in the browser" sentence (about line 206)** only if it contradicts the new section; otherwise leave it.
- [ ] **Step 5: Run `npx prettier --write` on the file, then the grep check.** Expected: heading count 1, old phrase absent.
- [ ] **Step 6: Commit** `index.md` by explicit path.

## Task 3: Verify the two changed pages

**Files:** none changed (fixes go back into the two pages).

**Test-first:** no - verification only; the checks are the test.

- [ ] Run from `/Users/Anton_Katsapau/codemie/jbb/docs`, on both pages, and fix findings in place (never in config): `npx markdownlint-cli2 <page>` (or the repo's markdownlint script), `npx prettier --check <page>`, `npx cspell <page>`. Expected: all exit 0. Spelling findings are fixed by rewording, not by editing the word list. Then run `git status --short` and confirm only the two pages changed and nothing was staged outside them.
