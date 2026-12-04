# Technical Research (sliced)

**Slice**: Theming kit, theme package contract and UI shell theming — components `codemie-ui` and the public
docs repository `codemie-ai/docs`
**Sliced from**: `../../technical-analysis.md` (generated 2026-09-11, filesystem research path)

---

## 1. Original Context

Parent story: "White-label: theme, brand elements, emails" (MAIA REQ-0.7). This slice is the
foundation: define the package contract, ship the white-label kit (guide, package template,
examples, `apply-theme` script, example GitHub Action) as a section of the public docs repository, and
make the application shell consume the values `apply-theme` applies through its Helm release at deploy
time, with no vendor brand left in the built shell. Every other slice (`platform-emails`,
`keycloak-surfaces`, `brand-gate`) depends on the contract defined here.

---

## 2. Codebase Findings

### Existing Implementations

**Design-token layer (build time) — codemie-ui**
- `codemie-ui/tailwind.config.ts` (~700 lines): palette const `c` (hex literals) + `themeTokens`
  tree of semantic names (`surface.*`, `border.*`, `text.*`, `icon.*`, `backgroundImage.*`), leaves
  are `[darkValue, lightValue]` pairs or a single shared value.
- `codemie-ui/src/utils/themeHelpers.ts` — `generateThemes()` splits the tree into `dark`/`light`
  objects, validating each array token has exactly 2 elements (dark/light parity enforced
  structurally — any new token must supply both).
- Registered with the Tailwind multi-theme plugin as themes `codemieDark` (default) /
  `codemieLight`; emits CSS custom properties `--colors-<path>` / `--backgroundImage-<name>`, keyed
  on `<html>` class (`html.codemieDark` / `html.codemieLight`). **The theme names themselves leak
  into the `<html>` class and thus into every downstream override contract.**
- Typography: `--font-family-body`, `--font-family-body-prose`, `--font-family-code-block`; shipped
  faces Geist/GeistMono under `src/assets/fonts` (alias `~fonts`).

**Runtime appearance engine (per-user, already exists) — codemie-ui**
- `src/utils/customAppearance/` (1358 LOC): `schema.ts` (`AppearanceInputs`), `apply.ts`
  (`CUSTOM_COLOR_VARIABLES` — explicit allow-list of ~60 `--colors-*`/`--font-family-*`/
  `--backgroundImage-*` vars it may overwrite on the document element), `rules.ts`, `colorUtils.ts`,
  `presets.ts`, `storage.ts` (persists selection in **localStorage**), `engine.ts`.
- Consumed via `useCustomAppearance.ts`/`useTheme()`; UI under
  `src/pages/settings/components/CustomAppearance/`.
- `src/components/Navigation/NavigationLogo.tsx` branches on `appearance.logoMode === 'custom'`
  (renders `<img>`) else compiled SVGs `logo-full-{dark,light}.svg?react`. Its `alt`/`aria-label`/
  tooltip strings are literals `"EPAM AI/Run Codemie logo"` / `"EPAM AI/Run"`.
- **This is a personal preference layer (localStorage only), not a deployment-level brand** —
  no server-side persistence path. Relevant precedent for the contract's shape (schema + apply
  allow-list pattern) but not the mechanism itself.

**Brand assets (compiled into the bundle)**
- `src/assets/images/`: `logo-{,full-}{dark,light}.svg`, `ai-avatar.png`, `auth-gradients/*`.
- `src/assets/images/favicons/`: `favicon.ico`, `favicon.svg`, `site.webmanifest`.
- `index.html` / `index-keycloak.html` hardcode `<title>EPAM AI/Run CodeMie</title>` and
  favicon/manifest links (`index-keycloak.html` has a comment to keep these in sync).
- `src/constants/pageTitles.ts` → `APP_TITLE`, used by `src/hooks/appLevel/usePageTitle.ts`
  (`document.title = "${APP_TITLE} - ${pageTitle}"`).

**Deploy-time override (existing, out of repo) — `upgrade-package/`**
- Ships a Helm chart copy (`codemie-ui/templates/configmap.yaml`, `values.yaml`) with a `theme.*`
  block: `theme.enabled` injects `/theme-override.css` from a ConfigMap; `branding.tabTitle` sets
  `document.title` via a `MutationObserver`; `branding.faviconFromLogos` rewrites
  `link[rel*=icon]` hrefs; `logos.logosConfigMapName` mounts SVGs at `/usr/share/nginx/html/brand/`;
  `authImages` needs an init container patching built `dist/` (Vite-hashed gradient assets).
- CSS overrides colours as **RGB triplets** on `--colors-*` vars, redirects `Geist` via
  `@font-face src: local(...)`, swaps logos via `a[aria-label*="codemie" i] svg { display:none }` +
  background-image, scoped under `html.codemieLight`/`html.codemieDark`.
- **Divergence**: the theme-aware chart lives only in `upgrade-package`; the in-repo chart
  `codemie-ui/deploy-templates/values.yaml` has **no** `theme` key (grep count 0).
- **Design tension for this slice**: the CSS override de-brands by matching the very
  `aria-label`/text literals this slice is expected to remove from source. Building the contract on
  top of this mechanism (rather than replacing it) reproduces that conflict — see risk note below.

### Integration Points

- UI → backend: `api.get('v1/config')` in `src/store/appInfo.ts:185`, cached per tab,
  `refetchCustomerConfig()` after admin edits.
- UI → deployment: `window._env_` from `config.js` (Helm ConfigMap). The in-repo chart's
  `deploy-templates/templates/configmap.yaml` renders only `VITE_API_URL`, `VITE_ENV`,
  `VITE_APP_VERSION` and a `range` over `.Values.extraConfig` that writes every key as a **quoted
  string** — no structured value, no second file, no binary. Other `window._env_` keys the app reads
  (`VITE_BANNER_MESSAGE`, feature/idp vars) arrive only through `extraConfig` or the beta chart copy.

**Helm charts the rendered values target (verified 2026-09-21)**
- `codemie-ui/deploy-templates/values.yaml`: supports `podAnnotations` (`templates/deployment.yaml:14`)
  and `extraConfig`; has **no** `extraVolumes`, `extraVolumeMounts` or `extraObjects`. `brand.css`, a
  structured `BRAND` object and asset files therefore cannot be delivered through this chart's values
  today — a theme block has to be added to the chart.
- `codemie/deploy-templates/values.yaml`: already exposes `extraObjects` (rendered verbatim by
  `templates/extra-manifests.yaml`, e.g. a ConfigMap), `extraVolumes`, `extraVolumeMounts` and
  `podAnnotations` (`templates/deployment.yaml:17`) — `brand.yaml` (links, email) can be delivered
  with no chart change, the same ConfigMap + volume + mount pattern `customer-config.yaml` uses.
- **Neither chart has a checksum annotation** (`grep checksum` → 0 hits in both `deploy-templates/`).
  A `helm upgrade` that changes only a ConfigMap does not roll the pod, so either `apply-theme`
  restarts the pods after the upgrade (default mode) or, for `--render-only`, the rendered values
  carry their own checksum in `podAnnotations`.

**Docs repository the kit ships in (verified 2026-09-21)**
- `codemie-ai/docs` (local clone `docs/`): public GitHub, Docusaurus 3, published at
  `https://codemie-ai.github.io/docs`, versioned (`versions.json`), Conventional Commits enforced by
  hooks, fork + GitHub PR workflow, `npm run lint` covers Markdown, Prettier and spelling.
- Admin documentation lives under `docs/admin/` (`configuration/`, `deployment/`, `update/`);
  customer configuration is documented in `docs/admin/configuration/codemie/customer-feature-configuration.md`
  (its "How It Works" section shows the ConfigMap + volume + mount pattern).
- No script, template or pipeline file is shipped from the repository today (`static/` holds only
  `CNAME` and images); the kit would be the first executable content, and the repository's CI has no
  step that runs or tests a script.

### Patterns and Conventions

- Semantic-token-only styling: `.ai-run/guides/styling/styling-guide.md` — Tailwind only, no
  custom CSS, no inline styles, no arbitrary values; components must use `bg-surface-*`,
  `text-text-*`, `border-border-*`, never raw palette, never `style={{}}`.
- Token flow documented in `.ai-run/guides/styling/theme-management.md`:
  `tailwind.config.ts → themeTokens → CSS custom properties → Tailwind classes`.
- Runtime overrides are applied only to the explicit `CUSTOM_COLOR_VARIABLES` allow-list — any new
  themable surface must be added to that list explicitly.

---

## 3. Documentation Findings

- `codemie-ui/.ai-run/guides/styling/styling-guide.md`, `styling/theme-management.md` — token
  architecture, `useTheme`, DO/DON'T table.
- `upgrade-package/README.md` + `QUICKSTART.md` + `my-logos/README.md` — most complete existing
  description of the deploy-time white-label path (colour format, logo sizing, section-by-section
  CSS). Useful as a reference for what the kit's guide needs to document, not as the target
  mechanism.
- No branding/theming ADR exists in `codemie-ui`.

---

## 4. Testing Landscape

### Existing Coverage
- `src/utils/customAppearance/__tests__/` — `apply.test.ts`, `rules.test.ts`, `schema.test.ts`,
  `storage.test.ts`, `e2e.persistence.test.ts`.
- `src/hooks/__tests__/useCustomAppearance.test.tsx`.
- `src/hooks/appLevel/__tests__/usePageTitle.test.tsx` — **asserts title strings, 6 brand
  mentions** (will need updating once title is token-driven).

### Coverage Gaps
- No test covers `index.html` / `index-keycloak.html` head metadata (title, favicon, manifest).
- `deploy-templates/tests/configmap_test.yaml` predates any theme block — that block isn't in the
  in-repo chart at all; the new theme block needs its own chart tests.
- No test anywhere covers a script shipped from the docs repository — there is none yet.

---

## 5. Configuration and Environment

- Frontend runtime (`window._env_` via `config.js`): `VITE_API_URL`, `VITE_ENV`,
  `VITE_APP_VERSION`, `VITE_BANNER_MESSAGE`, feature/idp vars.
- `upgrade-package/my-brand.yaml`, `my-brand-logos-only.yaml`, `examples/example-brand.yaml`,
  `upgrade-package/codemie-ui/values.yaml` (chart with the theme block).

### Brand-bearing text values in `customer-config.yaml` — to move into the package's `links` section

Source: `codemie/config/customer/customer-config.yaml`, served by `GET /v1/config`; every consumer in
`codemie-ui` reads them with `getConfigItemSettings(configs, id)`. Only `name`/`url` move into the
package; `enabled` and `availableForExternal` stay in customer configuration.

| Component id | Shipped `name` | Shipped `url` | Read in `codemie-ui` |
|---|---|---|---|
| `userGuide` | Documentation | `https://docs.codemie.ai/` | `src/pages/help/HelpPage.tsx` |
| `userGuideOld` | Documentation | Google Docs link | no consumer found — candidate for removal, not migration |
| `videoPortal` | **EPAM Video Portal** | placeholder URL (disabled) | `HelpPage.tsx` |
| `youtubeChannel` | YouTube Channel | **`https://www.youtube.com/@EPAMAIRunCodeMie`** | `HelpPage.tsx` |
| `learningCourses` | **CodeMie Learning Courses** | **`learn.epam.com` … "EPAM AI/Run CodeMie in Action"** | `HelpPage.tsx` |
| `customerSupport` | Customer Support | **`https://epa.ms/codemie-support`** | `src/components/CustomerSupportMessage/hooks/useCustomerSupport.ts` |
| `userSurvey` | User Survey Form | placeholder URL (disabled) | `HelpPage.tsx` (via `CONFIG_USER_SURVEY_KEY`) |
| `workflowDocumentation` | Documentation | **`docs.codemie.ai`** `/user-guide/workflows/create-workflow` | `src/pages/workflows/editor/EditorActions.tsx` |
| `workflowYamlDocumentation` | Documentation | **`codemie-ai.github.io`** `/docs/…/workflows/configuration/` | `editor/configPanels/YamlPanel.tsx`, `components/WorkflowConfigField.tsx` |
| `googleDocsDocumentation` | Documentation | **`docs.codemie.ai`** `/…/add-google-data-source/` | `src/pages/dataSources/components/DataSourceForm/hooks/useEditPopup.ts` |

Bold marks the vendor brand. Names without it ("Documentation", "YouTube Channel") still move with
their URL so a package defines each link as a whole.

Brand-adjacent values in the same file that are **not** links and need a decision rather than a
straight move:

- `features:cliAnalytics.deliveryFramework.rules[].label: "CodeMie AI Factory"` — a label for a
  vendor tool, arguably product vocabulary rather than chrome.
- `applications:*` entries (e.g. `applications:aice.description` "…within the EPAM AI/Run platform",
  `icon_url` on `raw.githubusercontent.com`) — per-deployment micro-frontend registrations; they are
  replaced wholesale by whoever registers applications, not branded.
- `preconfigured_assistants` ids (`codemie-onboarding`, `ai-run-chatbot`) and `defaultConversationAssistant.slug`
  — identifiers of platform-created entities, out of scope per the parent story.

---

## 6. Risk Indicators (scoped to this slice)

- Theme names `codemieDark`/`codemieLight` leak into the `<html>` class and thus into every CSS
  override contract — renaming or genericizing them is a breaking change for anything keyed on that
  class name (including the existing `upgrade-package` overlay).
- `apply.ts` overrides only ~60 of the full `themeTokens` set; charts, diff-viewer, node/editor
  colours, avatar palette, inline light-theme gradients are not covered by the allow-list pattern
  and would need explicit extension to be token-driven.
- Non-CSS brand assets have no override path today: auth-page gradient PNGs (Vite-hashed, need an
  init container under the current mechanism), `ai-avatar.png`, favicon.ico, inline SVG icon set.
- `GET /v1/config` is unauthenticated — if the contract exposes brand fields through it, they are
  public by construction (relevant if this slice chooses that transport for package values).
- Binary assets delivered through Helm values go base64 into ConfigMap `binaryData`; a ConfigMap is
  capped at 1 MiB and a Helm release has its own size limit — font files and large auth images are
  the likely overflow.
- The kit is public: the guide, template, examples, script and pipeline must carry no internal URLs,
  ticket ids, customer names or vendor-internal hostnames, and the example brands must be fictional.
- Applying outside Helm does not survive: changes patched onto Helm-managed objects are reset by the
  customer's next regular `helm upgrade`, and objects created with `kubectl` outside the release are
  unmanaged (not updated, not rolled back). The beta sidesteps this only because it applies through its
  own forked chart copy — against the in-repo chart, `apply-theme` has to go through the release.
- The existing deploy-time CSS override (`upgrade-package`) is brittle by design (class-name
  substrings, RGB-triplet vars, `!important`, a `MutationObserver` fighting `usePageTitle`) and
  already diverged from the in-repo chart — treat it as prior art to supersede, not to extend.
- **Central open design decision** (unresolved, needs a decision in planning for this slice):
  which layer is authoritative — the build-time token layer or the deploy-time override layer —
  and what happens to the other.

---

## 7. External References

- `codemie-ui/tailwind.config.ts`, `src/utils/themeHelpers.ts::generateThemes`,
  `src/components/Navigation/NavigationLogo.tsx`, `index.html`, `index-keycloak.html`,
  `src/assets/images/**`, `src/assets/images/favicons/**`, `src/utils/customAppearance/*`,
  `src/store/appInfo.ts`.
- `upgrade-package/` (README, QUICKSTART, apply-theme.sh, my-brand.yaml, my-logos/, chart copy) —
  reference material for package shape and deployment ergonomics only.
- `codemie-ui/deploy-templates/{values.yaml,templates/configmap.yaml,templates/deployment.yaml}`,
  `codemie/deploy-templates/{values.yaml,templates/extra-manifests.yaml,templates/deployment.yaml}`.
- `docs/` (codemie-ai/docs): `docusaurus.config.ts`, `versions.json`, `docs/admin/configuration/`,
  `docs/admin/configuration/codemie/customer-feature-configuration.md`.
