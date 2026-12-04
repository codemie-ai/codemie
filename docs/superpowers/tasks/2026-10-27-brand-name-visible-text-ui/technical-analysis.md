# Technical Research (slice: codemie-ui)

Sliced from the parent `technical-analysis.md`. Story: `child-1-codemie-ui.md`. Rule: default stays "CodeMie"; both thought labels are generic.

## Codebase Findings

- Brand helper: `src/utils/brand.ts` `getBrand()` returns `BrandConfig | null`; never throws. Used in `usePageTitle.ts` (`getBrand()?.product.name ?? APP_TITLE`), `NavigationLogo.tsx`, `Gradient.tsx`, `StandaloneLayout.tsx`, `useMagicBackground.ts`. No hook and no shared product-name helper exist; call sites read `getBrand()` inline. `APP_TITLE = 'EPAM AI/Run CodeMie'` is the default title and must not change.
- Label match: `src/constants/index.ts:61-64` `MARKDOWN_ENABLED_AUTHORS = ['Codemie Thoughts', 'Browser Take Screenshot']`, used only in `components/Thought/ThoughtMessage.tsx:97` via exact `.includes(author_name)`. Existing case mismatch with backend "CodeMie Thoughts": match likely fails today; a fix changes behaviour beyond the story.
- 43 text lines (story says about 25):
  - `components/Onboarding/FirstTimeWelcomeContent.tsx` 2; `OnboardingModal.tsx` 2 (logo alt).
  - `components/appLevel/AutoPopupManager.tsx` 2 (header; JSX body with `<b>` and `&apos;`).
  - `components/HelpLauncher/HelpPopup.tsx:41`; `constants/helpLinks.ts:25`.
  - `pages/help/HelpPage.tsx` 3; `pages/help/components/OnboardingToursSection.tsx:41`.
  - `authentication/local/SignInPage.tsx` 2.
  - `configs/onboarding/firstIntegration.ts` 4; `firstDataSource.ts` 3; `navigationIntroduction.tsx` about 19; `chatInterfaceBasics.ts` 1 (prompt sent to chat). Static module-level objects with markdown template literals: brand read must be lazy.
  - `constants/assistants.ts:117` 'CodeMie admin' is a category value, likely out of scope.
  - `pages/dataSources/.../IndexTypeSharePoint.tsx` 65, 67; `DataSourceDetails.tsx:613` repeats the label.
  - Not in story list: `pages/login-success/LoginSuccessPage.tsx:31`, `pages/terms/TermsAndConditionsPage.tsx` (87, 93; line 38 regex on the terms heading must stay).
  - Not text: support mailto `AskCodeMie@epam.com`, theme keys, identifiers.
- Rendering: plain JSX text is escaped by React. Risk only in strings fed to a markdown renderer (onboarding descriptions) or `dangerouslySetInnerHTML`. Brand rules forbid `<`, `>`, `"`, `\`; allow `&` and `'`.

## Testing

Vitest + Testing Library; brand set via `window._env_.BRAND`. Tests to update: `AutoPopupManager.test.tsx` (5 asserts, lines 146-202), `HelpPage.test.tsx:283`, `SignInPage.integration.test.tsx:71`, `TermsAndConditionsPage.test.tsx` (check). Models: `utils/__tests__/brand.test.ts`, `usePageTitle.test.tsx`, `NavigationLogo.test.tsx`. No tests for onboarding configs, FirstTimeWelcomeContent, IndexTypeSharePoint, HelpPopup.

## Risk Indicators

- Wide mechanical change (about 15-20 files, 43 lines), lazy evaluation in static configs, markdown escaping.
- Harness (`codemie-sdk`) page objects hard-code default texts ("New CodeMie Release", "CodeMie Helper"); default runs stay green. No e2e dir in codemie-ui.
- "CodeMie Learning Courses" at `navigationIntroduction.tsx:341` may be a real course name.

## Summary

About 15-20 source files, 3-5 tests to update, a new small shared helper, lazy config reads. Suggested size M.
