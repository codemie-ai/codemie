# Spec: White-label theming kit, theme package contract and UI shell
## EPMCDME-15168

**Size:** L (4–5 days)
**Repos:** `codemie-ui`, `codemie-ai/docs` (kit delivery), `codemie` (backend links overlay)

---

## Overview

Define and ship the white-label theme package contract. A single `theme-package.yaml` file,
filled in by a DevOps engineer, determines colours, typography, logo assets, the product name and
all shell links for a customer-branded deployment. The `apply-theme` bash script validates the
package, renders two Helm values files (`values-codemie-ui.brand.yaml` and
`values-codemie.brand.yaml`), and applies them to the running cluster without changing chart
version or image tag. The application shell consumes the rendered values at deploy time; no source
change and no image rebuild are ever required to switch brands.

Every other slice (`platform-emails`, `keycloak-surfaces`, `brand-gate`) depends on the contract
defined here. The contract must be stable before those slices begin.

---

## Theme Package Contract

The canonical format is `theme-package.yaml`. It is the single source of truth for all
brand-variable values across all renderers.

### Top-level keys

```yaml
version: "1"           # package schema version — must match kit major version
product:
  name: string         # replaces every APP_TITLE / product name occurrence
  shortName: string    # used where space is constrained (browser tab prefix)

colors:
  # Semantic token map — one entry per --colors-* CSS variable to override.
  # Both dark and light values required for every token.
  # Keys match the Tailwind themeTokens path (e.g. surface.default, text.primary).
  <token-path>:
    dark: "#rrggbb"
    light: "#rrggbb"

typography:
  bodyFamily: string           # CSS font-family value for --font-family-body
  bodyProseFamily: string      # CSS font-family value for --font-family-body-prose
  codeFamily: string           # CSS font-family value for --font-family-code-block
  # @font-face declarations (if custom fonts): inline CSS string, no !important
  fontFaceCSS: string | null

assets:
  logoLight: filename.svg       # served from /brand/logoLight.svg
  logoDark: filename.svg        # served from /brand/logoDark.svg
  favicon: filename.ico         # replaces /brand/favicon.ico
  faviconSvg: filename.svg      # replaces /brand/favicon.svg
  manifest: filename.webmanifest

links:
  userGuide:               { name: string, url: string }
  videoPortal:             { name: string, url: string }
  youtubeChannel:          { name: string, url: string }
  learningCourses:         { name: string, url: string }
  customerSupport:         { name: string, url: string }
  userSurvey:              { name: string, url: string }
  workflowDocumentation:   { name: string, url: string }
  workflowYamlDocumentation: { name: string, url: string }
  googleDocsDocumentation: { name: string, url: string }
```

`userGuideOld` has no known consumer; it is excluded from the package contract and left untouched
in `customer-config.yaml` by this slice.

### Schema and validation

`theme-package.schema.json` is the authoritative JSON Schema (draft-07) for the YAML above.
`apply-theme validate` loads the package with a YAML parser, validates every field against the
schema, and — before touching the cluster or rendering any file — exits non-zero with a
structured error listing every missing or malformed field. The validator also cross-checks that
every link present in the running `customer-config.yaml` (for any `enabled: true` entry) has a
corresponding entry in the package; a missing entry for an enabled link is a validation error.

---

## CSS Token Override Layer (`brand.css`)

`apply-theme` renders a `brand.css` file from the `colors` and `typography` sections of the
package. The file is delivered via a ConfigMap key and mounted into the nginx container; nginx
serves it at `/brand.css`. The UI shell loads it after its own compiled sheet via a `<link>` tag
written into `index.html` by the Helm template.

Rules:
- Light and dark are coupled: every colour token has both a `dark` and a `light` value, both are
  required, and both are emitted. `--colors-*` dark values are under `html.codemieDark` and light
  values under `html.codemieLight` (same selectors as the built-in stylesheet, so the brand follows
  the user's theme switch). Decided 2026-10-09; this replaces the earlier `:root`-only rule.
- No `!important` anywhere in the generated file.
- Font-family assignments set `--font-family-body`, `--font-family-body-prose`, and
  `--font-family-code-block` stay at `:root` (fonts do not depend on the theme).
- If `typography.fontFaceCSS` is present, it is appended verbatim before the variable assignments.
- The per-user `customAppearance` layer (which applies inline styles to the document element) still
  wins over `brand.css` declarations by cascade specificity — no change to `customAppearance/`.

Coverage target: brand.css reassigns every `--colors-*` variable emitted by Tailwind for the
token paths listed in `colors`, covering surfaces that the per-user ~60-var allow-list does not
reach (charts, diff-viewer, node/editor colours, etc.). Only tokens present in the package are
emitted; absent tokens fall through to the Tailwind-compiled defaults.

---

## Asset Replacement

When `BRAND.assets` is present in the `window._env_` BRAND object, `NavigationLogo.tsx` and
`index.html` resolve logo, favicon, and manifest from `/brand/<filename>` instead of from the
compiled bundle paths.

- `NavigationLogo.tsx`: when `BRAND.assets` is set, renders `<img src="/brand/<logoDark|logoLight>"
  alt="{BRAND.product.name} logo">` instead of the inline SVG components. Switches between
  logoDark and logoLight based on the active Tailwind theme class on `<html>`.
- `index.html`: the Helm `configmap.yaml` template substitutes favicon and manifest hrefs with
  `/brand/<filename>` when `brand.assets.*` values are set.
- Asset files are delivered in ConfigMap `codemie-ui-brand-assets` (binary data, base64-encoded)
  and mounted at `/usr/share/nginx/html/brand/`. Font binary files are out of scope for ConfigMap
  delivery due to the 1 MiB cap; fonts must be referenced by URL in `fontFaceCSS`.

`BRAND.assets` is an object; its presence (non-null) in the rendered config.js BRAND value is the
gate. Individual missing keys within `assets` are validation errors caught before rendering.

---

## Product Name and Page Title

`src/constants/pageTitles.ts` exports `APP_TITLE`. When `BRAND.product.name` is set in
`window._env_`, `usePageTitle.ts` uses it instead of the compiled constant. `index.html` sets
`<title>` to the same value via a Helm template substitution (not a MutationObserver hack).

`src/utils/brand.ts` (new) exports `getBrand(): BrandConfig | null` — reads `window._env_.BRAND`,
validates its shape at runtime, and returns null if absent or malformed. All brand consumers in
the shell import from this single utility.

---

## Helm Chart Changes — `codemie-ui`

`codemie-ui/deploy-templates/values.yaml` gains a `brand:` block:

```yaml
brand:
  enabled: false
  product:
    name: ""
    shortName: ""
  assets: {}          # keys: logoLight, logoDark, favicon, faviconSvg, manifest (filenames)
  brandCssContent: "" # inline brand.css text rendered by apply-theme
  podAnnotations:
    checksum/brand: "" # SHA-256 of brand package — triggers pod roll on change
```

`deploy-templates/templates/configmap.yaml` is extended:
- Adds a `BRAND` key to config.js (JSON-serialized from `brand.*` values) when `brand.enabled`.
- Adds a `brand.css` key to the same ConfigMap when `brand.enabled`.
- Adds an `index.html` override key with substituted favicon/manifest hrefs when `brand.assets.*`
  is set.

A new ConfigMap template `templates/configmap-brand-assets.yaml` creates
`codemie-ui-brand-assets` from `brand.assets.*` binaryData when `brand.enabled`. A corresponding
volume + volumeMount in `templates/deployment.yaml` mounts it at
`/usr/share/nginx/html/brand/`.

`codemie` chart: no change. Brand.yaml delivered through existing `extraObjects`/`extraVolumes`/
`extraVolumeMounts`/`podAnnotations` pattern (same as `customer-config.yaml`).

---

## Backend Links Overlay — `codemie`

`codemie/src/codemie/api/customer_config.py` — the handler for `GET /v1/config`:
- If a brand ConfigMap/file is mounted (path: same volume pattern as customer-config), load
  `brand.yaml` links section.
- For each config item in the response, if a matching `links.<id>` entry exists in brand.yaml,
  overwrite its `name` and `url` fields before serializing. `enabled` and `availableForExternal`
  are unchanged.
- If brand.yaml is absent: serve existing behaviour (vendor defaults).
- UI code (`HelpPage.tsx`, `useCustomerSupport.ts`, etc.) is unchanged.

`brand.yaml` delivered to `codemie` pod via `values-codemie.brand.yaml`, which uses
`extraObjects` to create a ConfigMap and `extraVolumes`/`extraVolumeMounts` to mount it. No chart
template change.

---

## `apply-theme` Script

Location: `docs/admin/configuration/white-label/kit/apply-theme` (bash, executable).

```
apply-theme [--render-only] [--namespace <ns>] [--release-ui <name>] [--release-codemie <name>]
            <theme-package.yaml> <assets-dir>
```

Phases (default mode):

1. **Validate**: parse package YAML; JSON Schema validation; cross-check enabled links; exit
   non-zero with all errors if any found — no partial output.
2. **Render**: write `values-codemie-ui.brand.yaml` and `values-codemie.brand.yaml` to a temp
   directory (or `--output-dir` if specified). Both files include
   `podAnnotations.checksum/brand: <sha256-of-package>`.
3. **Upgrade (default mode only)**:
   - `helm upgrade <release-ui> <chart> --reuse-values -f values-codemie-ui.brand.yaml`
   - `helm upgrade <release-codemie> <chart> --reuse-values -f values-codemie.brand.yaml`
   - Chart version and image tag come from `--reuse-values`; the script never sets them.
4. **Restart (default mode only)**: `kubectl rollout restart deployment/<release-ui>` and
   `deployment/<release-codemie>` to ensure ConfigMap changes take effect.

`--render-only` stops after phase 2. The customer's own pipeline consumes the rendered files.

Validation errors are collected in full before any file is written or any cluster command is
issued. The script uses `yq` for YAML parsing and `ajv-cli` (or equivalent) for schema
validation; both are declared as prerequisites in the guide.

---

## Kit Deliverables (docs repository)

All files under `docs/admin/configuration/white-label/`.

| Path | Description |
|---|---|
| `index.md` | Guide: prerequisites, quick-start, step-by-step walkthrough, `--render-only` path, warnings |
| `package-reference.md` | Full package contract reference with field descriptions and constraints |
| `kit/theme-package.yaml` | Annotated template — every field present, all values as `# REQUIRED` comments |
| `kit/theme-package.schema.json` | JSON Schema (draft-07) — machine-readable contract |
| `kit/apply-theme` | The script (bash, executable) |
| `kit/examples/acme/theme-package.yaml` | Complete fictional example (brand: "Acme Corp") |
| `kit/examples/acme/assets/` | Example SVG logos, favicon (fictional, public-clean) |
| `kit/.github/workflows/apply-theme.yml` | Example GHA workflow: validate → render → upgrade → restart → smoke-check |

**Public-clean requirement**: all content in the kit — guide, template, examples, script and
pipeline — must contain no internal URLs, ticket IDs, customer names, vendor-internal hostnames,
or references to EPAM-internal infrastructure.

The guide must include a prominent warning: "A subsequent `helm upgrade` run without `--reuse-values`
will drop the brand theme; always pass `--reuse-values` or re-apply the theme package after
upgrades."

**Versioning**: the guide's frontmatter carries a `kitVersion` field. The versioning guide page
states which kit version pairs with which CodeMie release.

---

## Testing Requirements

- `src/hooks/appLevel/__tests__/usePageTitle.test.tsx`: update the 6 brand-string assertions to
  use BRAND.product.name when set, and APP_TITLE fallback when BRAND is absent.
- New unit tests for `src/utils/brand.ts`: getBrand() returns null on absent/malformed BRAND,
  returns parsed value on valid shape.
- New unit tests for `NavigationLogo.tsx`: asset path when BRAND.assets set; compiled SVG when
  not set; alt text uses BRAND.product.name.
- Helm chart tests: `deploy-templates/tests/configmap_test.yaml` extended to assert BRAND key
  present in config.js output when `brand.enabled: true`; brand.css key present; asset ConfigMap
  created; volume and mount present.
- `apply-theme` script: BATS (Bash Automated Testing System) test file at
  `kit/tests/apply-theme.bats` covering: valid package passes, missing required field exits
  non-zero naming the field, missing enabled link exits non-zero, `--render-only` writes files
  without calling helm, rendered files contain checksum annotation, chart version is not changed.

---

## Non-goals

- Authoring any specific customer brand package.
- Email template theming and Keycloak surface theming (sibling slices consume this contract but
  are not implemented here).
- Module or feature hiding via the package.
- Runtime, database-backed, or per-tenant brand switching.
- Token-consistency automated testing (sibling story 4-brand-gate).
- Renaming `codemieDark`/`codemieLight` Tailwind theme class names (breaking change deferred).
- Binary font file delivery via ConfigMap (font URLs in fontFaceCSS only; binary files exceed
  ConfigMap size limits).
- Theming of auth-page gradient PNGs and `ai-avatar.png` (Vite-hashed, out of scope for this
  slice).
- Removing `userGuideOld` from `customer-config.yaml` (no consumer; safe to defer).
- Any change to `customAppearance/` apply.ts allow-list (per-user layer is not touched).

---

## Acceptance Criteria

1. Vendor-defaults deployment and example-package deployment differ in colours, typography, icons,
   logo and product name, with no source change and no image rebuild.
2. With example package applied: authenticated screen, browser tab, favicon and manifest show no
   original vendor brand text or assets.
3. All themed surfaces — including those outside the per-user ~60-var allow-list — reflect the
   package's palette.
4. Incomplete or malformed package: `apply-theme` exits non-zero naming every missing or malformed
   field, having written no output and touched no cluster resource.
5. Sibling surface (email, Keycloak) can add its own renderer to `apply-theme` consuming the same
   `theme-package.yaml` without a second incompatible format.
6. A DevOps engineer following only the guide can apply the package (or use `--render-only`)
   without reading application source.
7. Example GHA workflow runs end-to-end against a test cluster without manual steps.
8. `apply-theme` run leaves chart version and image tag unchanged.
9. Brand-change-only re-apply restarts the pod (default mode); `--render-only` output carries
   checksum for customer pipeline to trigger restart only on change.
10. All link names and URLs come from the package; `enabled` stays in customer config.
11. An enabled link missing from the package causes `apply-theme` to fail naming that link.
12. Published kit contains no internal URLs, ticket IDs, customer names, or vendor-internal
    hostnames.
13. ~~Kit version is published alongside each CodeMie release; guide states the version pairing.~~
    **Descoped 2026-10-09:** no Release Notes entry and no release pairing are published. The guide
    names the kit version it describes and lists compatible platform releases generically (commit
    a9ce899). Decision by the task owner during code review (CR-022).
