# Keycloak surfaces, slice 1 (codemie-ui) Implementation Plan

**Goal:** Make the keycloakify bundle brand-aware from child-theme `kcContext.properties`. Remove vendor literals and the silent vendor fallback. Add a native Keycloak email theme. Add first login-theme tests.

**Repo:** `/Users/Anton_Katsapau/codemie/jbb/codemie-ui`, branch `EPMCDME-15168_white-label-theming`. Spec: `spec.md` in this folder (CONTRACT section is the input format).

**Conventions:** Commit per task using the repository's existing convention. Subject: `EPMCDME-15168: Capital sentence` (no final period). New `.ts/.tsx` files need the Apache header (copy from `login/Template.tsx:1-14`); `.ftl` and `.properties` are not checked. Run tests with `npx vitest run <path>`. Run `npx tsc --noEmit` and `npm run lint` before each commit hook.

**Verified in `node_modules/keycloakify` (v11.15.0):**
- Native email theme works without a vite config change. If `src/authentication/keycloak-theme/email/theme.properties` exists, the build copies the whole `email/` dir (except `messages/`) to `theme/codemie/email/` in the jar and appends the `KC_ENTRA_*` env lines to its `theme.properties`. Keycloakify does not write `parent=`, so our file must set `parent=base`. No post-build jar step is needed.
- `kcContext.properties` is filtered only for keys starting with `kc` and `locales|import|meta|accountResourceProvider` (`kcContextDeclarationTemplate.ftl:350`). `brand.*` keys pass. Child-over-parent merge is a Keycloak runtime fact: the stand check stays the merge gate (note it in the MR, not a task).
- Files under `email/` ship in the jar. Keep tests out of `email/`.

## File map
- Create `src/authentication/keycloak-theme/login/brand.ts`: pure resolver + head applier.
- Modify `Template.tsx`, `pages/Login.tsx:72-81`, `keycloakify.tsx:31-35`, `StandaloneLayout.tsx`, `index-keycloak.html`, `.keycloakify/realm-kc-26.template.json:1630`, `README.md:299-330`.
- Create `keycloak-theme/email/theme.properties`, `keycloak-theme/email/html/template.ftl`.
- Create tests in `keycloak-theme/login/__tests__/`: `brand.test.ts`, `Login.test.tsx`, `Template.test.tsx`, `email.test.ts`, `literals.test.ts`. Extend `StandaloneLayout/__tests__/StandaloneLayout.test.tsx`.

---

### Task 1: Brand resolver and head applier
**Test-first:** yes: `brand.test.ts` fails because `resolveBrand` does not exist. Cases: valid keys give `branded`; no `brand.*` key gives `unbranded`; wrong `brand.version`, missing required key, value with `${` or `<`, bad logo filename each give `incomplete` with `console.error` naming the missing keys; `applyBrandToHead` sets `document.title`, links `resourcesPath/css/brand.css`, adds icon links only for present favicon keys, and unbranded sets title to `realm.displayName` or `Sign in` with no links.

**Files:** create `login/brand.ts`, `login/__tests__/brand.test.ts`.

- [ ] Write the tests, see them fail.
- [ ] Implement per spec decisions 2, 3, 6 and the CONTRACT table (required: `brand.version`=`1`, `brand.product.name` up to 100 chars, `brand.logo.light`, `brand.logo.dark`; filename regex `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$`). Use DOM properties only (`document.title`, `link.href`), never `innerHTML`. Do not import `@/utils/brand`.
- [ ] Commit, e.g. `EPMCDME-15168: Add Keycloak brand resolver`.

New symbols (signatures only):
```ts
export type KcBrand =
  | { state: 'branded'; productName: string; logoLight: string; logoDark: string;
      favicon?: string; faviconSvg?: string }
  | { state: 'incomplete' | 'unbranded' }
export function resolveBrand(properties: Record<string, string | undefined>): KcBrand
export function applyBrandToHead(doc: Document, brand: KcBrand, resourcesPath: string, fallbackTitle: string): void
```

### Task 2: StandaloneLayout `logoNode` and `showGradients`
**Test-first:** yes: new cases in `StandaloneLayout.test.tsx` fail: `logoNode={null}` renders no logo and no vendor SVG; `logoNode={<img data-testid="x"/>}` renders it; `showGradients={false}` hides the three gradient images. Existing cases stay unchanged and pass.

**Files:** modify `StandaloneLayout.tsx:29-75`, its test.

- [ ] Add optional props `logoNode?: ReactNode | null` and `showGradients?: boolean`. When `logoNode !== undefined` it replaces `renderLogo()` (`null` means no logo, and `getBrand()` is not called). `showGradients` overrides line 46 only when defined. Change alt at line 67 to `"Logo"`. Main-app behaviour without the props must not change.
- [ ] Commit, e.g. `EPMCDME-15168: Add logo and gradient overrides to StandaloneLayout`.

### Task 3: Wire resolver into Template, Login and entry
**Test-first:** yes: `Template.test.tsx` and `Login.test.tsx` (fake `kcContext`, `useTheme` mocked, `@/utils/brand` mocked with `getBrand` spy) fail because Template still shows the vendor logo and Login prints the vendor heading. Cases per state:
- branded: heading and logo `alt` use the product name; `src` is `<resourcesPath>/img/<file>` and follows `isDark`.
- unbranded and incomplete: heading `Welcome`, text `Please, sign in to continue.`, no `img` logo, no gradients.
- all three states: `getBrand` is never called; text content plus `src|alt|href|title` attribute values and `document.title` have no match for `/codemie|epam|ai\/run/i`. Do not scan class names.

**Files:** modify `login/Template.tsx`, `login/pages/Login.tsx:75-80`, `keycloakify.tsx:31-35`; create both test files.

- [ ] Template: call `resolveBrand(kcContext.properties)` and pass `logoNode` (an `img` when branded, else `null`) and `showGradients={brand.state === 'branded'}`. Login: heading `Welcome` when not branded, else the product name per spec requirement 1. Only `Welcome to <name>` is fine; keep one form and test it.
- [ ] `keycloakify.tsx`: before `createRoot`, call `applyBrandToHead(document, resolveBrand(kcContext.properties), kcContext.url.resourcesPath, kcContext.realm.displayName ?? 'Sign in')`. Do not load `config.js` and do not call `applyBrandToDocument`.
- [ ] Commit, e.g. `EPMCDME-15168: Read Keycloak brand from theme properties`.

### Task 4: Remove vendor literals and add the source guard
**Test-first:** yes: `literals.test.ts` fails on today's `index-keycloak.html` (title, manifest, theme-color). It scans `src/authentication/keycloak-theme/**` (skip `__tests__`, skip generated `kc.gen.tsx`, strip `//` and `/* */` and `<!-- -->` comments) and `index-keycloak.html` for `/codemie|epam|ai\/run/i`. Allow-list exactly the technical theme id `'codemie'` in `login/i18n.ts`; the test names this exception.

**Files:** modify `index-keycloak.html`, `.keycloakify/realm-kc-26.template.json:1630`; create `literals.test.ts`.

- [ ] `index-keycloak.html`: title `Sign in`; drop the two default favicon links, the manifest link and the `theme-color` meta. Replace the stale "keep in sync with index.html" comment. Template JSON: `EPAM SSO` becomes `SSO` (JSON is outside the guard; edit only).
- [ ] Commit, e.g. `EPMCDME-15168: Remove vendor literals from Keycloak entry`.

### Task 5: Native email theme
**Test-first:** yes: `email.test.ts` fails because the files do not exist. It reads the sources and asserts: `email/theme.properties` has `parent=base`; `html/template.ftl` reads only `properties['brand.*']` keys from the CONTRACT email table; every property read is HTML-escaped (`?html`); the logo branch falls back to the product name as text; each palette read has a neutral default (`#374151 #FFFFFF #111827 #F3F4F6 #FFFFFF`) and a `?matches('#[0-9A-Fa-f]{6}')` guard; the file has no vendor literal (same regex, comments stripped).

**Files:** create `keycloak-theme/email/theme.properties`, `keycloak-theme/email/html/template.ftl`, `login/__tests__/email.test.ts`.

- [ ] Write `template.ftl` as a copy of the layout wrapper of Keycloak's `base` email theme (`<#macro emailLayout>`), styled from the palette. Product name from `brand.product.name`, else `realm.displayName`. Logo only for `https://` or `data:image/png|jpeg|gif` values (never SVG). Signature: split `brand.email.signature` on literal `\n`.
- [ ] Do not touch `vite.config.ts` or `multistage.kc-theme.Dockerfile`.
- [ ] If JDK 17 and Maven are present, run `npm run build:keycloak` and check `unzip -l dist_keycloak/keycloak-theme-codemie.jar` lists `theme/codemie/email/html/template.ftl` and `email/theme.properties`. If not, record that in the commit body for the MR note.
- [ ] Commit, e.g. `EPMCDME-15168: Add Keycloak email theme`.

### Task 6: README section
**Test-first:** no: docs only. Add a short subsection after `README.md:330` ("Keycloak Theme Development"): the three states (`branded`, `incomplete`, `unbranded`), the neutral default, the child-theme `brand.*` keys pointer to the spec CONTRACT, and the stand check (child `theme.properties` values reach `kcContext.properties`; one real email render). Use ASD-STE style. No internal URLs or Jira ids. Commit, e.g. `EPMCDME-15168: Document Keycloak brand states`.

---

## Self-review
- Spec AC1, 3, 4: tasks 1 and 3. AC2: task 3 (DOM scan, three states). AC5: task 5 (jar listing needs JDK; real FTL render is the stand gate in the MR). AC6: task 4. AC7: task 2.
- negative-constraints: honored as follows. No `getBrand`/`window._env_`/`brandAssetUrl` on Keycloak: task 3 asserts the spy. No vendor value in fallback: tasks 1, 3, 4. No `environmentVariables` change: no task edits `vite.config.ts`. No Dockerfile change, no chart/Helm/`apply-theme`/kit/docs pages: no task touches them. Main-app brand flow unchanged: task 2 keeps old tests green and adds no `getBrand` change. Vendor SVG and gradient assets not removed: no task deletes them. No SVG in email: task 5.
