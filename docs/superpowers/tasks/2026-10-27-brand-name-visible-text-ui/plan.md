# Brand product name in visible UI text - Implementation Plan

**Goal:** With a brand set, visible "CodeMie" text shows the brand product name; with no brand, text is unchanged.
**Spec:** `spec.md` (same folder). **Repo:** `codemie-ui`, branch `EPMCDME-15168_white-label-theming`.
Commit per task using the repository's existing convention (`EPMCDME-XXXX: Capital sentence`). Stage files by explicit path.
Tests: Vitest + Testing Library; set the brand with `window._env_.BRAND` (model: `src/utils/__tests__/brand.test.ts`, `usePageTitle.test.tsx`).

## Grep classification (`CodeMie|Codemie` in `src`, non-test)

Change (tasks below): `FirstTimeWelcomeContent.tsx`, `OnboardingModal.tsx` (alt), `AutoPopupManager.tsx`, `HelpPopup.tsx:41`, `constants/helpLinks.ts:25`, `HelpPage.tsx`, `OnboardingToursSection.tsx:41`, `SignInPage.tsx`, `LoginSuccessPage.tsx:31`, `TermsAndConditionsPage.tsx:87,93`, `configs/onboarding/{firstIntegration,firstDataSource,navigationIntroduction,chatInterfaceBasics}`, `IndexTypeSharePoint.tsx:65,67`, `DataSourceDetails.tsx:613`.

Keep (record in the final digest):
- `TermsAndConditionsPage.tsx:38` regex (matches document content); `pageTitles.ts` `APP_TITLE`; `NavigationLogo.tsx:92` (already branded; fallback text); `ErrorActionButtons.tsx:29` mailto; `constants/assistants.ts:117` category value.
- Identifiers: `isCodeMieOAuthEnabled`, `OAUTH_CODEMIE`, feature flag, `handleCodemieSignIn`, `goToCodemie`, `isCodemieAssistant`, `CodemieEntryComponent`, `handleCodemieLogo`.
- Comments: `chatImportSources.ts:68`, `types/analytics.ts:18`. Data: `releaseNotes.json`, `site.webmanifest` (non-goal: release notes).
- Not in spec list, so unchanged: `LogoSection.tsx:124` "Use CodeMie logo" (resets to the default logo, so the literal name is correct); AWS settings pages "Open in Codemie" / "Open Codemie Configuration" (`AwsEntityVersionList.tsx:41`, `AwsGuardrailDetails.tsx:128`, `AwsDataSourcesList.tsx:118`). Mention both in the digest as follow-up candidates.
- `navigationIntroduction.tsx:341` "CodeMie Learning Courses": implementer reads the context (links, step target); if it names a real course, keep and record it; otherwise change.

## Task 1 - Brand name helpers

**Files:** modify `src/utils/brand.ts` (after `getBrand`, ~line 101); test `src/utils/__tests__/brand.test.ts`.
Add two new exports:
```ts
export const getProductName = (): string => getBrand()?.product.name ?? 'CodeMie'
export const getProductNameMarkdown = (): string =>
  getProductName().replace(/[!-/:-@[-`{-~]/g, '\\$&')
```
Test-first: yes - `getProductName` returns "CodeMie" with no/invalid brand and the brand name when set; `getProductNameMarkdown` for `R&D 'Hub'` returns `R\&D \'Hub\'`, and the default name is unchanged ("CodeMie" has no punctuation).

## Task 2 - Welcome, release popup, onboarding modal

**Files:** `components/Onboarding/FirstTimeWelcomeContent.tsx` (2 hits), `OnboardingModal.tsx` (logo alt, 2 hits), `components/appLevel/AutoPopupManager.tsx` (header and JSX body with `<b>` / `&apos;`); test `components/appLevel/__tests__/AutoPopupManager.test.tsx` (asserts ~146-202).
Replace each text hit with `{getProductName()}` (JSX) or a template string (attributes). Keep the existing JSX structure and entities.
Test-first: yes - AutoPopupManager renders the brand name in header and body when `BRAND` is set (failing today); existing default asserts stay green.

## Task 3 - Help popup and Help page

**Files:** `components/HelpLauncher/HelpPopup.tsx:41`, `constants/helpLinks.ts:25` (default title, read lazily: use a getter or compute at render, not at module load), `pages/help/HelpPage.tsx` (3 hits), `pages/help/components/OnboardingToursSection.tsx:41`; test `pages/help/__tests__/HelpPage.test.tsx` (~line 283).
Test-first: yes - HelpPage shows the brand name in its heading and body texts when `BRAND` is set.

## Task 4 - Sign-in, login-success, terms pages

**Files:** `authentication/local/SignInPage.tsx` (2 hits), `pages/login-success/LoginSuccessPage.tsx:31`, `pages/terms/TermsAndConditionsPage.tsx:87,93` (line 38 regex stays); tests `authentication/local/__tests__/SignInPage.integration.test.tsx:71`, `pages/terms/__tests__/TermsAndConditionsPage.test.tsx`; add a small `LoginSuccessPage` test if none exists.
Test-first: yes - SignInPage, LoginSuccessPage and Terms page show the brand name when set, and the terms heading regex still strips the "CodeMie SaaS Terms and Conditions" heading with a brand set.

## Task 5 - Onboarding configs

**Files:** `configs/onboarding/firstIntegration.ts` (4), `firstDataSource.ts` (3), `navigationIntroduction.tsx` (16 hits, lines 28-577), `chatInterfaceBasics.ts` (1, chat prompt: `getProductName()`); new test `configs/onboarding/__tests__/brandName.test.ts`.
The flows are module-level consts imported by `store/onboarding.ts` and `configs/onboarding/index.ts`. Keep the export names and shape. Make every changed string lazy with an object getter (`get description() { return \`...${getProductNameMarkdown()}...\` }`). Markdown fields use `getProductNameMarkdown()`. Before editing, check in `store/onboarding.ts` that flows are read when a tour starts, not copied at import; if they are copied at import, switch that flow to a builder function and update the store import and the tests that mock it.
Test-first: yes - with `BRAND` set to `R&D 'Hub'`, a `firstIntegrationFlow` step description contains `R\&D \'Hub\'` and no "CodeMie"; with no brand it equals the current text; `chatInterfaceBasicsFlow` prompt contains the plain name.

## Task 6 - SharePoint labels

**Files:** `pages/dataSources/components/DataSourceForm/IndexTypeField/IndexTypeSharePoint.tsx:65,67`, `pages/dataSources/components/DataSourceDetails.tsx:613`.
Both places must show the same label. Define the label once in `IndexTypeSharePoint.tsx` (a function that reads the brand at render, exported) and reuse it in `DataSourceDetails.tsx`. Move the static option into render or a function so the read is lazy. Keep "(… Project)" structure: `Sign in with Microsoft (${name} Project)`.
Test-first: yes - new `IndexTypeSharePoint` test: the OAuth option label and description contain the brand name when set, and the default text when not.

## Task 7 - Thought label

**Files:** `components/Thought/ThoughtMessage.tsx:97`; test `components/Thought/__tests__/ThoughtMessage.test.tsx`. `constants/index.ts` `MARKDOWN_ENABLED_AUTHORS` stays unchanged.
Change the check to `MARKDOWN_ENABLED_AUTHORS.includes(author_name) || (getBrand() && author_name === \`${getProductName()} Thoughts\`)`. No case-insensitive match.
Test-first: yes - with `BRAND` name "Acme", a thought with author "Acme Thoughts" renders as markdown; with no brand, "Acme Thoughts" and the existing "Codemie Thoughts" behave as today.

## Negative-constraint pass

- Default text unchanged: each task keeps default asserts; helper default is "CodeMie" (T1, T2-T7 tests).
- Not `dangerouslySetInnerHTML`: JSX uses `getProductName()` only (T2-T4, T6).
- Terms regex unchanged (T4). `APP_TITLE`, mailto, `'CodeMie admin'` unchanged (classification list).
- No case-insensitive thought match, `MARKDOWN_ENABLED_AUTHORS` unchanged (T7).
- No hook or context for the brand (helpers only, T1).
- Backend, docs, harness, SDK, releaseNotes, katas, assistant templates: no task touches them.
