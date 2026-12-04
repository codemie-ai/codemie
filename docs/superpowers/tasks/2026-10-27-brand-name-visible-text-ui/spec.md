# Spec: brand product name in visible UI text (EPMCDME-16332, UI child 1)

Repo: `codemie-ui`, branch `EPMCDME-15168_white-label-theming` (MR !2081). Size M (17/36).
Inputs: `technical-analysis.md`, `complexity-assessment.json`, `child-1-codemie-ui.md`.

## Goal

When a brand is set, user-visible text that says "CodeMie" shows the brand product name. With no brand, every text stays word for word the same.

## Design

1. **Helpers** in `src/utils/brand.ts`:
   - `getProductName(): string` returns `getBrand()?.product.name ?? 'CodeMie'`. It never throws and is read at call time.
   - `getProductNameMarkdown(): string` returns the same name with a backslash before each ASCII punctuation character (CommonMark escape). Use it only in strings that go through the markdown renderer. `&` and `'` then show as plain text, and `&amp;`-like input is not turned into an entity.
2. **Plain JSX text**: use `getProductName()`. React escapes it. Do not use `dangerouslySetInnerHTML` for the name.
3. **Onboarding configs** (`configs/onboarding/*`): descriptions and titles are markdown, so they use `getProductNameMarkdown()`. The `chatInterfaceBasics.ts` prompt is sent to chat as plain text and uses `getProductName()`. The brand is read lazily (when the tour is built or opened, not at module load). Keep the exported shape that current consumers use.
4. **Text list**: replace only the places the analysis lists (welcome, `OnboardingModal` logo alt, `AutoPopupManager`, `HelpPopup` and `constants/helpLinks.ts` default title, `HelpPage`, `OnboardingToursSection`, `SignInPage`, onboarding configs, `IndexTypeSharePoint`, `DataSourceDetails`, `LoginSuccessPage`, `TermsAndConditionsPage`). The plan must re-run a grep for `CodeMie` in `src` and classify each hit.
5. **"CodeMie Learning Courses"** (`navigationIntroduction.tsx:~341`): if it names a real course or external product, it stays. Implementer checks the context and records the result.
6. **Terms page**: the regex on the terms document heading (~line 38) matches the document content, not the brand. It stays unchanged. Only the page's own text uses the brand name.
7. **Thought label**: `MARKDOWN_ENABLED_AUTHORS` keeps its current entries (including `'Codemie Thoughts'`). `ThoughtMessage.tsx:97` also accepts the exact label `` `${getProductName()} Thoughts` `` when a brand is set. With no brand, behavior is identical to today. No case-insensitive matching is added, so the existing case mismatch with the backend "CodeMie Thoughts" is not changed.

## Acceptance criteria

- AC1: With a brand, the welcome, release popup, Help page and Help popup title, onboarding tours, sign-in page, SharePoint label (both places), login-success and terms page text show the brand name.
- AC2: With no brand, all those texts are identical to today.
- AC3: With a brand, a thought with author `"{name} Thoughts"` is handled as the generic label (markdown-enabled), and `ThoughtMessage` behavior with no brand is unchanged.
- AC4: A brand name such as `A&B's <Co>`-like input without forbidden characters (for example `R&D 'Hub'`) shows as plain text in JSX and in onboarding markdown.
- AC5: Texts without a product name are unchanged when a brand is set.
- AC6: Unit tests: helpers (default, brand, escaping); updated asserts in `AutoPopupManager`, `HelpPage`, `SignInPage` integration, `TermsAndConditionsPage` tests; new tests for one onboarding config and for the thought label.
- AC7: Lint, type check and the existing UI tests pass.

## Non-goals

- Backend, docs, `codemie-sdk` test-harness, SDK enums.
- Katas, categories, leaderboard, onboarding documents, release notes, translations.
- Assistant templates (D5).
- Support address `AskCodeMie@epam.com` (D6), `APP_TITLE`, the `'CodeMie admin'` category value, identifiers, theme keys.
- Logo images and tab title (done).
- Changing the markdown behavior of the old label "CodeMie Thoughts" (pre-existing mismatch).
- A React hook or a context for the brand.

## Risks

- The harness page objects hard-code default texts. Default runs stay green; a branded run is not covered.
