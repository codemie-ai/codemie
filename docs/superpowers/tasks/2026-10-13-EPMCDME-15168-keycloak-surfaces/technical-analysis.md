# Technical Research

**Task**: keycloak login theme email realm (EPMCDME-15168, story 3: Keycloak surfaces)
**Generated**: 2026-10-13
**Research path**: filesystem

---

## 1. Original Context

Story 3 (Keycloak surfaces: login page and Keycloak emails) of white-label feature EPMCDME-15168. Full requirements are in `/Users/Anton_Katsapau/codemie/jbb/jira/story-3/story-3.md` (acceptance criteria, open questions), plus `story.md`, `ARCHITECTURE.md`, `technical-analysis.md`, `implementation-notes-3.md` in the same folder (earlier analysis: verified here against code, not copied).

Story summary (from story-3.md): a DevOps engineer wants the Keycloak login page and Keycloak emails to reflect the theme package directly, with no dependency on matching or hiding vendor literals. ACs: (1) login page shows package colours, logo, typography, product name, no vendor brand; (2) Keycloak emails carry sender name, subject, body and palette of the package; (3) no dependence on matching a vendor literal; (4) an incomplete package fails or falls back to a documented default, never silently to the vendor brand; (5) `apply-theme` delivers the child theme and switches the realm in one command, only through the Helm releases and the operator-managed KeycloakRealm resource; (6) `apply-theme --render-only` writes the child theme and realm values, and the guide shows the pipeline wiring. Vendor theme `keycloak-theme-codemie.jar` stays installed (child inherits it). Open questions: replacement mechanism (properties to kcContext, else keycloakify environmentVariables); parametrising `spec.themes` and SMTP sender in the realm; default delivery form (ConfigMap dir vs JAR; 1 MiB limit); test strategy.

Key facts from the user: theme and realm settings live in `codemie-ui`; the oauth2-proxy chart was said to be outside the workspace; stories 1 and 2 are on branch `EPMCDME-15168_white-label-theming`.

---

## 2. Codebase Findings

### Existing Implementations (verified)

**Correction to the earlier analysis: the login theme is one artefact in this workspace, not two.** `grep -r keycloak-login-theme` finds it only in `jira/story-*` notes. No CSS overlay, `logo-override.css` or selector-based de-branding exists in `codemie-ui`, `codemie-helm-charts` or `docs`. The overlay (if it exists) lives in a repo not in this workspace. What exists:

- `codemie-ui/src/authentication/keycloak-theme/` is a full keycloakify v11.15.0 React rebuild (themeName `codemie`, `vite.config.ts:44-60`): `keycloakify.tsx` (entry), `kc.gen.tsx` (generated, hash header, "do not edit"), `login/KcPage.tsx` (pageId switch), `login/Template.tsx`, `login/KcContext.ts`, `login/i18n.ts`, nine pages under `login/pages/`.
- `KcContext.ts` already types `properties: Record<string, string | undefined>`, so theme.properties values are typed-available to React. No page reads `kcContext.properties` today.
- `Template.tsx` wraps every page in `@/components/Layouts/StandaloneLayout/StandaloneLayout.tsx`, shared with the main app. It already calls `getBrand()` / `getBrandLogoSrc()` from `src/utils/brand.ts` (story 1).
- `getBrand()` reads `window._env_.BRAND`, which the main app gets from `config.js` (ConfigMap). `keycloakify.tsx` does not load `config.js` and never calls `applyBrandToDocument()`. So on the Keycloak page `getBrand()` returns null and the vendor SVGs render. `brandAssetUrl()` builds `<BASE_URL>brand/<file>`, which resolves against the Keycloak host, not the UI host.
- Vendor literals still in the login build: `pages/Login.tsx:76` "Welcome to CodeMie"; `StandaloneLayout.tsx:67` alt "EPAM AI/Run Codemie logo" (custom-appearance branch); `index-keycloak.html` `<title>EPAM AI/Run CodeMie</title>`; compiled vendor logos `logo-full-{dark,light}.svg`; gradient PNGs `auth-gradients/*`. Realm template IdP `"displayName": "EPAM SSO"` (dev only).
- Styling: the page imports `main.scss` and `vue_components.scss`, driven by CSS variables `--colors-*` under `html.codemieDark|codemieLight` and `--font-family-*`. `themeService.watchSystemTheme()` sets the html class. The story-1 `brand.css` overrides these same variables, so the login page can reuse the same CSS contract if `brand.css` is reachable from the Keycloak origin.
- `environmentVariables` (`vite.config.ts:50-54`) declares only `KC_ENTRA_TENANT_ID|CLIENT_ID|CLIENT_SECRET`. They are surfaced in `kc.gen.tsx` as `KcEnvName`/`kcEnvDefaults`, read as Keycloak env vars at runtime. This is the proven fallback path. Note: the `.keycloakify/realm-kc-26.template.json` uses the same names only as `${KC_ENTRA_*}` placeholders for local dev.
- Build: `multistage.kc-theme.Dockerfile` runs `npm run build:keycloak` (`VITE_ENTRY=keycloakify ... npx keycloakify build`, needs openjdk17 + maven) and copies only `dist_keycloak/keycloak-theme-codemie.jar` into `busybox:/opt/keycloak-theme/`. The jar is the sole output; there is no directory tree of resources in the image.

### Emails today (question 2)
- No email theme anywhere. `accountThemeImplementation: 'none'`; no `email/` dir, no FTL, no `messages_*.properties` in `codemie-ui`. keycloakify v11 can generate an email theme (`emailThemeImplementation` option) but it is not configured, so the jar contains no `email/` type.
- Realm template (dev only, `.keycloakify/realm-kc-26.template.json`, 89 KB): `"loginTheme": "codemie"` (l.1616), `"emailTheme": ""` (l.1619), `"smtpServer": {}` (l.1615), `internationalizationEnabled: true`, `supportedLocales: [en, fr, es]` (l.1844). That is the local-dev realm `myrealm`; it is NOT the production realm. Production realm is the operator resource below.
- Without an `emailTheme`, Keycloak uses its built-in `base`/`keycloak` email templates, which carry the realm display name, not a vendor logo. Verify on a stand what "vendor brand" the emails show today (the realm `displayName`/`displayNameHtml` is the likely source). Not determinable from files.

### Production realm (question 4) - helm-charts IS in the workspace
`/Users/Anton_Katsapau/codemie/jbb/codemie-helm-charts` exists (branch `main`), contrary to the task note.
- `oauth2-proxy/templates/keycloakrealm.yaml` (13 lines): `apiVersion: v1.edp.epam.com/v1`, `kind: KeycloakRealm`, name/realmName `codemie-prod`, `spec.themes.loginTheme: codemie` hard-coded. No `emailTheme`, no SMTP, no values reference. The chart has no `values.yaml` (only `values-{aws,azure,gcp}.yaml`).
- Operator: `keycloak-operator-helm` depends on EPAM `keycloak-operator` 1.34.0 (edp-helm-charts). CRD is not vendored in the repo, so whether `KeycloakRealm` v1 carries SMTP settings cannot be verified from files. No `smtp` string exists in any chart in the repo. Speculative: check the CRD of the installed operator (`kubectl explain keycloakrealm.spec`) before design.
- Keycloak chart: `keycloak-helm` wraps `codecentric keycloakx` 7.1.9, appVersion 26.5.6. All values nest under `keycloakx:`. `values-aws.yaml:60-82` shows the vendor theme path: `extraInitContainers` (image `codemie/codemie-keycloak-theme:2.50.0`, `cp -R /opt/keycloak-theme/* /keycloak-theme`), `extraVolumes` `emptyDir`, `extraVolumeMounts` at `/opt/keycloak/providers/`. These three are multi-line strings (`|`), so `--reuse-values` replaces them wholesale (same constraint the kit already handles for `extraVolumes` of the API chart).
- Public doc `docs/docs/admin/update/3rd-party-components/keycloak/keycloak-theme-setup.md` documents the same init-container flow (note: path is `3rd-party-components/keycloak/`, not `admin/update/keycloak/` as the old analysis said; it cites image tag 2.15.2).

### Delivery form (question 3)
- ConfigMap directory: mounting at `/opt/keycloak/themes/<name>/` is separate from `providers/` (which holds jars), so it does not collide with the emptyDir. Constraints: a ConfigMap key cannot contain `/`, so a nested tree (`login/theme.properties`, `email/html/*.ftl`, `login/resources/img/*`) needs either one ConfigMap per directory, or `items[].path` mapping of flat keys to nested paths in the volume (supported by `configMap.items`). Binary files need `binaryData`. Total limit 1 MiB per ConfigMap (the kit already caps assets at 1 MiB base64 for the UI ConfigMap, so a second one for Keycloak is separate). Keycloak caches themes in production mode; a pod restart is needed after change.
- Inheritance: `theme.properties` `parent=codemie` resolves against installed themes, so the vendor jar in `providers/` must stay. Child theme types are per directory (`login/`, `email/`); the child needs no `account/`.
- A properties-driven child can only supply values and static resources. Login layout comes from the parent React bundle.

### Brand values reaching the React page (question 1)
- Mechanism A, theme properties: child `login/theme.properties` sets keys; the Keycloak FTL shell passes `properties` into `kcContext`. `KcContext.ts` already types it. The parent bundle would need new code reading `kcContext.properties.*` (logo URLs, product name, colours). Logo URLs via `kcContext.url.resourcesPath` + `/img/...` (served by Keycloak from the child theme, so no cross-origin or UI-host dependency). Whether child `properties` override parent keys and reach `kcContext` for a keycloakify v11 `login` theme is expected but not tested here. Speculative: confirm on a stand.
- Mechanism B, `environmentVariables`: adds env names to `vite.config.ts` and regenerates `kc.gen.tsx`; values come from Keycloak pod env (`keycloakx.extraEnv`), logos would need to be absolute URLs. Works today for Entra but needs a jar rebuild to add names and puts brand in pod env, not in the theme.
- Mechanism C, reuse story-1 contract: serve `brand.css` and `/brand/*` from the UI host and link them in `index-keycloak.html`. Needs the UI host URL on the Keycloak page (cross-origin/CSP concern) and would couple Keycloak to the UI ingress. Not recommended by the notes; listed for completeness.
- Documented-default rule (AC4): `StandaloneLayout` already falls back to vendor SVGs when `getBrand()` is null. That is exactly the "silent vendor revert" the AC forbids, so the fallback needs a defined behaviour (generic neutral default or hard fail in `apply-theme` validation).

### Architecture and Layers Affected
- UI build (keycloakify React theme): `Template`, `StandaloneLayout`, `Login.tsx` and other pages, `index-keycloak.html`.
- Packaging: `multistage.kc-theme.Dockerfile`, vite keycloakify config.
- Deploy: `apply-theme` bash (kit), Keycloak helm values (`keycloakx.*`), `KeycloakRealm` (oauth2-proxy chart).
- Docs: `index.md` and `package-reference.md` in `docs/docs/admin/configuration/white-label/`.

### Integration Points
- Kit (`docs/docs/admin/configuration/white-label/kit`): `apply-theme` (422 lines; yq/ajv/helm/kubectl) has phases validate, render (`brand.css`, `values-codemie-ui.brand.yaml`, `values-codemie.brand.yaml`), `helm upgrade --reuse-values` with pinned chart version, `kubectl rollout restart`. Flags: `--render-only --namespace --release-ui --release-codemie --chart-ui --chart-codemie --customer-config --codemie-values --output-dir`. There is zero Keycloak handling; no `keycloak`, `kubectl patch`, `KeycloakRealm`, or third release. `grep -i keycloak` on `index.md` and `package-reference.md` returns nothing.
- Release model gap: apply-theme upgrades two releases (`codemie-ui`, `codemie`). Story 3 needs a third (Keycloak, namespace likely `security`, release `keycloak`) and a fourth object (oauth2-proxy release, or `kubectl patch` of the CR). A `kubectl patch` on a Helm-rendered CR is reverted by the next oauth2-proxy `helm upgrade`, which contradicts AC5 ("so a later reconcile does not revert it"). Only parametrising `spec.themes` in the chart avoids this.
- Existing helper `_has_item` / `_append_block` merges string-typed `extraVolumes`/`extraVolumeMounts` by name or mountPath; reusable for the Keycloak release (keys under `keycloakx.`).

### Patterns and Conventions
- Kit renders values with `yq` encoding, never string concatenation; secrets-free values; checksum pod annotation to force rollout; Apache headers in codemie-ui sources; ASD-STE for prose.
- Chart tests in codemie-ui use helm-unittest (`deploy-templates/tests/*_test.yaml` with snapshots).
- Brand ConfigMap in codemie-ui: `binaryData` for assets, `brand-css-volume` / `brand-assets-volume` mounts; same shape could be copied for a Keycloak theme ConfigMap.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `codemie-ui/.ai-run/guides/`: not checked in depth; the task named none. Conventions derived from code.
- `codemie-ui/README.md:299-330` "Keycloak Theme Development": Java 17+, Maven 3.8+, `npm run start:keycloak` (local Keycloak 26.4.5 on port 8888 with `realm-kc-26.json` generated from the template, Entra secrets from `.env`). Useful for manual verification of the child theme.
- Public guide for vendor theme: `keycloak-theme-setup.md` (see above). White-label guide pages do not mention Keycloak.

### Architectural Decisions
- Story artefacts (`jira/story-3/implementation-notes-3.md`) state: `parent=codemie`, ConfigMap directory default, never kcadm, vendor-owned FTL. These are plans, not code. Two claims in them do not match the repo: (a) "`StandaloneLayout.tsx` under `codemie-ui/src/authentication/keycloakify/login/`" does not exist; the real path is `src/components/Layouts/StandaloneLayout/StandaloneLayout.tsx`, shared with the main app. (b) "`keycloak-theme/` build config" and "`keycloak-login-theme` / `logo-override.css`" are not in this repo. (c) Notes mention `values-keycloak.theme.yaml`, `keycloak.loginBackground`, and `keycloak.*` package keys: none exist in the schema.

### Derived Conventions
- Login page is a single React bundle; brand follows CSS variables, not markup selectors. This is the lever for AC3.

---

## 4. Testing Landscape

### Existing Coverage
- No test under `src/authentication/` (confirmed: grep for `keycloak|kcContext` in tests only hits `settings.test.ts`, `UsersManagementPage.createUserButton.test.tsx`, `appInfo.test.ts`, which are unrelated app code). No Storybook (`.storybook` absent; no storybook dep in `package.json`).
- Partial: `src/components/Layouts/StandaloneLayout/__tests__/StandaloneLayout.test.tsx` covers the shared layout with `getBrand` mocked (brand logo vs vendor SVG fallback). It indirectly covers the login logo logic.
- Helm: `deploy-templates/tests/` (helm-unittest) covers brand ConfigMaps for the UI chart.
- Kit: `kit/tests/apply-theme.bats` (63 `@test`s, bats with `stubs/helm` and `stubs/kubectl`, fixtures for assets/email-assets). No Keycloak cases.

### Testing Framework and Patterns
- Vitest 1.6.1 (projects `unit` and `integration`, `setupFiles: src/setupTests`), React Testing Library, `vi.hoisted` + `vi.mock` for hooks and assets. `npm run test:unit`.
- bats with PATH stubs for `helm`/`kubectl` for the kit; helm-unittest for charts.

### Coverage Gaps
- `KcPage.tsx`, `Template.tsx`, all nine pages, `Login.tsx` branding: untested. No test checks the page renders without vendor strings.
- Emails: nothing to test yet. FTL rendering needs Keycloak (or Maildev-style stand); keycloakify has `start-keycloak` for a local stand. Unit-level options: properties/messages key-completeness checks in bats, jsdom render of `Login` with a fake `kcContext`.
- Realm patch/values rendering: no kit tests.

---

## 5. Configuration and Environment

### Environment Variables
- `KC_ENTRA_TENANT_ID|CLIENT_ID|CLIENT_SECRET` (keycloakify `environmentVariables`, `.env` for local). `VITE_ENTRY=keycloakify` selects the Keycloak entry. `VITE_SUFFIX` sets base path. Keycloak chart env: `KC_HOSTNAME` etc. in `keycloakx.extraEnv` (relative path `/auth`).
- Kit: `CUSTOMER_CONFIG_PATH`, `BRAND_CONFIG_PATH` default `/etc/codemie/brand.yaml` (backend).

### Configuration Files
- `.keycloakify/realm-kc-26.template.json` (dev realm), `index-keycloak.html`, `vite.config.ts`, `multistage.kc-theme.Dockerfile`, `deploy-templates/values.yaml:141-160` (`brand` block), `codemie-helm-charts/keycloak-helm/values-*.yaml`, `oauth2-proxy/templates/keycloakrealm.yaml`.
- Package contract (`kit/theme-package.schema.json`): top-level keys `version, product, colors, typography, assets, links, email`; required all except `email`; `additionalProperties: false` at the root. There is no `keycloak` section. `colors` is a map of token path to `{dark, light}` hex; `assets` are logoLight/logoDark (SVG), favicon, faviconSvg, manifest (combined under 1 MiB); `email` has `senderName`, `signature`, `palette{primary,primaryText,text,background,surface}`, `images.logo` (png/jpg/gif, up to 256 KiB), `messages` (five platform email ids only).

### Package fields Keycloak surfaces can reuse (question 6)
- Login: `product.name` (title, heading), `assets.logoLight/logoDark`, `colors.*` (dark/light) and `typography.*`, all via the existing `brand.css` variable names. `favicon*`, `manifest` for the page head.
- Email: `email.senderName` (maps to realm sender display name), `email.palette`, `email.images.logo`, `email.signature`, `product.name`. `email.messages` ids are platform-only; Keycloak mail ids (verify-email, reset-password, execute-actions, etc.) are not covered, so subjects/body copy have no package fields yet.
- Not in the package: login background images, email hex palette for Keycloak beyond `email.palette`, locale-specific copy (realm supports en/fr/es in dev), Keycloak realm name and release names. Adding any of them is a schema change (`additionalProperties: false`), plus `package-reference.md`, `theme-package.yaml`, the acme example, and tests.

### Feature Flags and Deployment Concerns
- `brand.enabled` gates the UI chart; no Keycloak flag. Keycloak image tag differs between docs (2.15.2) and chart (2.50.0): the vendor jar version must be read from the cluster, not assumed.
- Theme and realm switch order: theme files and restart first, then realm theme; a realm pointing at a missing theme falls back to Keycloak's default theme silently.

---

## 6. Risk Indicators

- Earlier analysis premise (a hand-written overlay with selector matching) is not backed by any file in the workspace. The only de-branding code found is the React fallback and the shared `getBrand()` path. The planner must locate the real overlay repo or treat the problem as "make the keycloakify bundle brand-aware".
- Silent vendor fallback is built in: `getBrand()` null yields vendor SVGs and "Welcome to CodeMie". AC1/AC4 need that rewritten (neutral default or validation failure), and the hard-coded literals listed in Section 2 removed.
- `getBrand()` and `brandAssetUrl()` cannot work on the Keycloak origin as written (no `window._env_`, wrong host); reuse needs a separate input source (kcContext properties).
- Realm: `spec.themes` is hard-coded in the oauth2-proxy chart; the operator's SMTP support is unverified (CRD not in repo). Without a chart change, AC5 cannot hold (patch is reverted on next helm upgrade). A chart change is in a sibling repo, a sibling MR, and a vendor release train.
- Speculative: the operator CRD may not expose email `from` / sender name at all; the declarative option may then be a second CR or realm import outside the stated constraint.
- Delivery: ConfigMap cannot hold a nested tree directly (flat keys only; use `items` paths or several ConfigMaps); 1 MiB cap vs login backgrounds; multi-line-string Helm values (`extraVolumes`) force merge logic; Keycloak restart needed; theme cache.
- The jar is the only build artefact and the vendor jar must stay; any change to the parent bundle (new `properties` reads, literal removal) requires a new `codemie-keycloak-theme` image and a coordinated chart image tag bump. Order: parent jar release first, then the child theme.
- Emails are greenfield: no FTL, no messages bundle, no email theme config in keycloakify; email clients do not render SVG (PNG logo only; the package `email.images.logo` already forces PNG/JPG/GIF); images must be absolute reachable URLs or inline (closed-perimeter concern in AC text).
- Tests: zero coverage on pages; no Storybook; kit bats stubs would need a `kubectl patch`/`get` stub and a third helm release.
- Cross-repo coupling (workspace rule): changes touch `codemie-ui`, `docs` (public kit), and probably `codemie-helm-charts`; the test-harness in `codemie-sdk` asserts UI pickers/catalogs but does not target login-page text (not checked; grep before landing).
- Public docs repo: kit and guide must not contain internal URLs, Jira ids or `jbb`/internal registry names. Existing kit uses `.example` domains and neutral names; the `jira/story-*` notes contain `EPMCDME-*`, so do not copy them into kit files. The earlier notes' mention of `codemie/codemie-keycloak-theme` is already public in `keycloak-theme-setup.md`.

---

## 7. Summary for Complexity Assessment

Layers touched: keycloakify React theme (login pages, shared StandaloneLayout, `index-keycloak.html`, vite/Dockerfile), the kit `apply-theme` bash script (new Keycloak render and apply phases, third release, realm handling), kit schema and example and tests, public guide pages, and most likely `codemie-helm-charts` (`oauth2-proxy` realm template, plus Keycloak values). That is 3 repos (`codemie-ui`, `docs`, `codemie-helm-charts`), probably 3 sibling MRs, with a release-order dependency (parent theme jar before child theme).

Technical novelty is high: no email theme, no child Keycloak theme, no `kubectl`/CR handling in the kit, no Keycloak-aware tests. Unverified: whether kcContext receives child `properties` as expected, and whether the operator CRD carries SMTP. The earlier analysis's overlay premise is not supported by the repo, which changes the work from "replace selectors" to "make a single React bundle brand-aware with a safe default".

Test posture: nothing on the login pages; one shared layout test; bats and helm-unittest tooling exists and can host Keycloak render tests. Key risks: AC5 (reconcile-safe apply) depends on a chart change outside the kit; ConfigMap tree and 1 MiB constraints; silent vendor fallback in current code; schema has no Keycloak or locale fields.

---

## 8. External References

Resolved (all read):
- `/Users/Anton_Katsapau/codemie/jbb/jira/story-3/story-3.md`, `story.md` (listed, story-3.md read in full), `ARCHITECTURE.md`, `technical-analysis.md`, `implementation-notes-3.md`: read story-3, implementation-notes and the earlier technical-analysis in full. `story.md` and `ARCHITECTURE.md` were not read in full (26 KB and 18 KB); they were treated as planning artefacts. Their file-path claims were verified against code instead (see Section 3: three claims are wrong).
- Kit: `/Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/kit/{apply-theme,theme-package.schema.json,theme-package.yaml,examples/acme,tests/apply-theme.bats}` (bats read by name and test count only).
- Not in the task but found: `/Users/Anton_Katsapau/codemie/jbb/codemie-helm-charts` (oauth2-proxy and keycloak-helm charts) exists in the workspace and was read; `keycloakrealm.yaml` content is quoted in Section 2.
