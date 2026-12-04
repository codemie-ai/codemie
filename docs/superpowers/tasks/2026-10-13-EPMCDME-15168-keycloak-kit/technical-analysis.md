# Technical Research

**Task**: white-label kit apply-theme keycloak schema (slice 3 of 3, repo `docs`)
**Generated**: 2026-10-13
**Research path**: filesystem

---

## 1. Original Context

Story 3 SLICE 3 of 3 (apply-theme Keycloak phases, schema and guide in the docs kit) of white-label feature EPMCDME-15168. Code repo: /Users/Anton_Katsapau/codemie/jbb/docs (PUBLIC repo; branch EPMCDME-15168_white-label-theming). Run folder: /Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-kit (write technical-analysis.md there; do NOT write anything into the docs repo). READ first the two CONTRACTS this slice must produce exactly: (1) slice 1 (codemie-ui) spec CONTRACT section and the real code in codemie-ui/src/authentication/keycloak-theme/ (login/brand.ts, email/); (2) slice 2 (codemie-helm-charts) spec section 'VALUES CONTRACT (for slice 3)' and the real charts (keycloak-helm values keycloakx.childTheme, oauth2-proxy realm block, helpers, hook marker 'keycloak-child-theme', 400000-char cap, ConfigMap key naming); plus earlier analyses and requirements jira/story-3/story-3.md (AC5 one apply-theme command delivers the child theme and switches the realm through the Helm releases and the operator-managed KeycloakRealm, nothing manual; AC6 --render-only writes child theme and realm values and the guide shows how to wire them into the customer's pipeline). Research questions for THIS repo's kit (apply-theme bash script with validate/render/apply phases, theme-package.schema.json with additionalProperties false, theme-package.yaml, examples/acme, tests/apply-theme.bats and fixtures incl. helm/kubectl stubs; guide pages index.md and package-reference.md): (1) how apply-theme is structured today; (2) which package fields already feed the Keycloak child theme and which need NEW schema fields (prefer reuse); (3) exactly what files/values the kit must render (values-keycloak.theme.yaml, oauth2-proxy realm values, sizes, validation); (4) third/fourth Helm release in apply mode, --reuse-values safety, preflight via helm get values, pinned chart versions, restart, new CLI flags, opt-in; (5) bats approach; (6) guide changes (tech-writer skill) incl. warnings: helm-charts.sh redeploy resets brand, release order, sender name only with full SMTP, vendor theme stays installed; (7) risks incl. public repo and contract drift.

---

## 2. Codebase Findings

Kit root: `/Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/kit/` (K below). Files: `apply-theme` (422 lines), `theme-package.schema.json`, `theme-package.yaml`, `examples/acme/{theme-package.yaml,assets/}`, `tests/apply-theme.bats` (689 lines, ~60 tests), `tests/fixtures/`, `tests/stubs/{helm,kubectl}`, `.github/workflows/apply-theme.yml`. Guides: `../index.md` (22 KB), `../package-reference.md` (15 KB). Neither the kit nor guide mentions Keycloak today. The tree is clean on branch `EPMCDME-15168_white-label-theming`.

### apply-theme today (K/apply-theme)
- Bash, `set -euo pipefail`. Tools: yq 4, ajv-cli 5 (draft7, `--all-errors`), helm >=3.9, kubectl.
- Flags (while/case loop, l.44-59): `--render-only`, `--namespace` (default `default`), `--release-ui` (`codemie-ui`), `--release-codemie` (`codemie`), `--chart-ui`, `--chart-codemie`, `--output-dir`, `--customer-config`, `--codemie-values`, `-h`. Positionals: `<package> <assets-dir>`. `usage()` text lists them (must be extended).
- Phase 1 validate (l.78-239): arrays `ERRORS`/`WARNINGS`; ajv schema -> one error per line; asset checks (exists, no symlink, unique, regex `ASSET_FILE_RE`, `MAX_ASSET_BYTES` 1 MiB incl. base64 x4/3); email checks (`_check_tokens`, `_check_email_field`, logo magic bytes, `MAX_EMAIL_LOGO_BYTES` 262144); enabled-link cross-check; 1d requires `--chart-*` unless render-only. All errors are printed together, exit 1, no output written.
- Phase 2 render (l.241-397): `WORK_DIR` = `--output-dir` or mktemp. `CHECKSUM` = sha256 over package + asset hashes + email logo. Writes `brand.css` (fontFaceCSS first, `:root` fonts, then `html.codemieDark{...}` and `html.codemieLight{...}` with `--colors-<token>: r g b`). Writes `values-codemie-ui.brand.yaml` (yq `-n` + `strenv`, so values are encoded not concatenated) and `values-codemie.brand.yaml` (ConfigMap `codemie-brand` in `extraObjects`; `extraVolumes`/`extraVolumeMounts` are multi-line strings merged via `_has_item` / `_append_block` against current release values from `--codemie-values` or `helm get values --all -o yaml`).
- Phase 3 `_upgrade <release> <chart> <values>` (l.404-412): `helm get metadata` -> pin `--version` (skipped for a local path), `helm upgrade ... --reuse-values -f ... -n $NAMESPACE`. Phase 4: `kubectl rollout restart` + `rollout status --timeout=120s` for the two deployments.
- Helpers to reuse: `_sha256`, `_b64` (no-wrap base64), `_hex_to_rgb`, `_has_item`, `_email_str`, `_check_tokens`.

### Package fields vs. Keycloak contract (verified against schema and slice 1 `login/brand.ts`)
| Contract key | Package source | Status |
|---|---|---|
| `brand.version` | none | literal `1` |
| `brand.product.name` | `product.name` (<=100, pattern forbids `<>"\` and control chars) | reuse; pattern does NOT forbid `${`, which `brand.ts` `UNSAFE_VALUE` rejects -> new kit check |
| `brand.product.shortName` | `product.shortName` (<=50, same pattern) | reuse; same `${` gap |
| `brand.logo.light/dark` | `assets.logoLight/logoDark` | reuse; file copied to `img.<file>` |
| `brand.favicon`, `brand.faviconSvg` | `assets.favicon/faviconSvg` | reuse |
| `login.brand.css` | rendered `brand.css` (colors, typography, fontFaceCSS) | reuse, byte-identical to `$WORK_DIR/brand.css` |
| `brand.email.color.*` | `email.palette.*` (`#RRGGBB`, schema-checked) | reuse |
| `brand.email.signature` | `email.signature` (free string, `{productName}` token allowed) | reuse, but needs: token substitution, newline -> `\n`, and a check for `<>"\`, `${` (schema has no pattern on signature) |
| `brand.email.logo` | `email.images.logo` is a PNG/JPG/GIF **file name** (<=262144 bytes) | contract wants an https URL or `data:image/png;base64,...`; SVG forbidden. Reuse = data URI built from the file (see Section 6) |
| realm `displayName` | `product.name` | reuse |
| realm `smtp.template.fromDisplayName` | `email.senderName` | reuse; effective only with a full SMTP block |
| realm `smtp.connection.*`, `smtp.template.from`, auth secret refs | none | NEW (package has no SMTP data) |
| child theme `name` | none | NEW (a name `[a-z0-9-]+`, not `codemie`/`base`/`keycloak`) |
| `assets.manifest` | | unused on Keycloak (contract); stays required by schema; not delivered |
| `email.messages.*` | | not used by contract (`email.messages_en.properties` optional, "subject/body overrides"); Speculative: skip |

Schema facts (K/theme-package.schema.json): draft-07, root `additionalProperties:false`, properties `version, product, colors, typography, assets, links, email`; required all but `email`; `definitions`: `link, emailMessageFull, emailMessageShort, email`; every object has `additionalProperties:false`. Any new field (e.g. `keycloak`) must be added to the schema, `theme-package.yaml` template (commented), `package-reference.md`, and acme example.

### Contract checks against real code (no drift found, two gaps)
- Slice 1 `login/brand.ts` matches the spec table: marker `brand.version == '1'`, name <=100 and no `${`/`<`/`>`/`"`, file regex identical to the kit's `ASSET_FILE_RE`. `email/theme.properties` in codemie-ui is `parent=base` and `email/html/template.ftl` reads `properties['brand.*']`, all HTML-escaped (`?html`).
- Slice 2 charts match the VALUES CONTRACT: `keycloak-helm/templates/_helpers.tpl` (`validate`: name regex, reserved names, 400000 cap on summed `len` of data+binaryData values; `items`: static keys + `img.<file>`; `cmName`: `<release>-child-theme-<8hex>`), `child-theme-configmap.yaml` (fails when the strings lack `keycloak-child-theme`), `oauth2-proxy/templates/keycloakrealm.yaml` (`realm.displayName`, `realm.themes.{loginTheme,emailTheme}`, `realm.smtp.*`; `fail` on host-without-from, literal password, half auth).
- **Gap 1 (namespaces/release names).** `helm-charts.sh` deploys release `keycloak` in namespace `security` (l.~932) and release `oauth2-proxy` in namespace `oauth2-proxy` (l.957, 994). The kit's single `--namespace` cannot serve all four releases. New per-release namespace flags are needed.
- **Gap 2 (brand.css selectors).** The kit's `brand.css` targets `html.codemieDark` / `html.codemieLight`. Keycloak surfaces use `useTheme().isDark` (Template.tsx l.27). The kit cannot verify that the Keycloak bundle sets those classes on `<html>`. Slice 1 states the child "ships the kit's brand.css as a static file", so the kit must not change the CSS shape; flag for the stand check.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `K/../index.md` (front matter `id: white-label-overview`, `kitVersion: '1'`): sections Prerequisites (tool table), Quick Start, Step-by-Step (render outputs table "three files", option table, apply steps), Use in a Pipeline (describes `.github/workflows/apply-theme.yml`), Email Branding and Defaults, Limits, Troubleshooting table, Kit Versions table (row per feature), Related Topics. An existing `:::warning` says a `helm upgrade` without `--reuse-values` drops the brand.
- `K/../package-reference.md`: H2 per top-level field (Product, Colors, Typography, Assets, Links, Email with Palette/Tokens/Logo subsections, Complete Example).
- `/Users/Anton_Katsapau/codemie/jbb/docs/.claude/skills/tech-writer/SKILL.md` rules seen: front matter required; relative `.md` links only; language on every code block; Docusaurus `:::` admonitions; angle brackets and `{...}` in prose must be in backticks (MDX); Enterprise-feature marker check; no `✨` on child pages. CLAUDE.md requires this skill for every docs change, and the docs repo is public (no run artifacts there).
- Slice 2 root `codemie-helm-charts/README.md` (l.~95-175) already documents apply order, hook preflight, size limit, redeploy warning, release order, JAR alternative. The guide can link/mirror its facts, not copy internal paths.

### Architectural Decisions
Slice 1 decision 1: child `theme.properties` through `kcContext.properties`, with a stand-check gate (if it fails, contract is reissued with `environmentVariables`). Slice 2 decisions 3, 4, 7, 8 (SMTP both-or-none, secrets by ref, hook not override, content-hash ConfigMap name). Contract says the kit validates `brand.css` presence (parent cannot detect it) and chooses the email logo URL.

### Derived Conventions
Bats tests use `mutate '<yq expr>'` on `valid.yaml`, `$(apply_args)`, `env PATH="$STUBS:$PATH"`, and assert on `$BATS_TMPDIR/helm-calls`. Errors use the dotted path prefix (`assets.logoDark: ...`). Kit uses ASCII STE-style short messages. Fictional brand "Acme" and `*.example` domains in all samples.

---

## 4. Testing Landscape

### Existing Coverage
`tests/apply-theme.bats` covers: schema/validation (missing fields, all-errors, link cross-check, asset traversal/dup/size, CSS injection), render outputs and checksum, values merge idempotency (`_has_item` key order/quoting), apply mode (two `helm upgrade --reuse-values`, `--version 1.2.3` pin, no `--set`/image, `helm get values --all`, rollout restart/status, chart ref required, validation stops before helm), email block, acme example, empty template fails.

### Testing Framework and Patterns
bats-core >=1.10, yq, ajv. Stubs: `stubs/helm` logs every call to `$BATS_TMPDIR/helm-calls`, answers `get metadata` (version `1.2.3`) and `get values` (cat of `$HELM_STUB_VALUES` or `{}`); every other call (incl. `upgrade`, `--wait`) just returns 0. `stubs/kubectl` logs and returns 0. Fixtures: `valid.yaml`, `missing-*.yaml`, `customer-config.yaml`, `assets/`, `email-assets/`.

### Coverage Gaps
Nothing for Keycloak. Extensions needed: (a) `helm get values <kc> -o json` stub answer for the preflight (today `HELM_STUB_VALUES` returns the same content to every `get values` call and ignores `-o json`; per-release stub files or a case on `$3` are needed); (b) a `helm upgrade --wait` ordering assertion (grep line order in `helm-calls`); (c) fixtures with an ICO and PNG for `binaryData`, a package with `keycloak` block, a package with `${` in name; (d) tests that parse rendered `login.theme.properties` and assert all contract keys; (e) a size boundary test around 400000; (f) golden-file or yq assertions that rendered `login.brand.css` equals `brand.css` byte for byte; (g) a drift test that parses the contract key list (a single checked list in the test) so a rename in the other repos fails loudly. The helm stub has no way to simulate a missing hook except via `HELM_STUB_VALUES`.

---

## 5. Configuration and Environment

### Environment Variables
Kit reads only `CUSTOMER_CONFIG_PATH`, `TMPDIR`. No new variable is needed.

### Configuration Files
`K/.github/workflows/apply-theme.yml` calls `./kit/apply-theme` with `--chart-ui`, `--chart-codemie`, `--customer-config`, `--output-dir` (l.~116) and a smoke check; it has no Keycloak inputs. Real charts (read-only here): `codemie-helm-charts/keycloak-helm/values-*.yaml` (`keycloakx.childTheme` default-off), `oauth2-proxy/values-*.yaml` (`realm:` block with SMTP examples using `secretKeyRef`).

### Feature Flags and Deployment Concerns
- Opt-in is natural: Keycloak phases run only when the user asks (flag or package block). Today's runs must stay byte-identical (existing tests must stay green unchanged).
- `helm-charts.sh` calls `helm upgrade --install` for `keycloak` (ns `security`) and `oauth2-proxy` (ns `oauth2-proxy`) without `--reuse-values`, so a routine full deploy resets child theme and realm values.
- Keycloak release rolls its single replica on content change (ConfigMap name hash), the realm change restarts nothing. The apply step for the proxy release must come after the Keycloak rollout.
- No secrets are handled by the kit: SMTP password only by secret reference.

---

## 6. Risk Indicators

- Public repo leakage: acme/fixture/guide text must not carry internal hosts, registry names, ticket ids (`EPMCDME-*`), or customer names. Existing kit uses `*.example`; slice-2 README lines used as source contain none, but re-check. The tracked run folder lives in `codemie/`, not in `docs/`.
- Contract drift across three repos: key names are duplicated in the UI (`brand.ts`), the chart (`items` static map, regexes, 400000) and the kit. No shared source. Speculative: pin the contract in one table in the kit test and in the guide.
- `${` hole: schema pattern for `product.name`/`shortName` allows `${`; UI marks the whole brand `incomplete` and silently falls back to neutral. Also `email.signature` and `senderName` have no pattern on `<>"\`. Needs new validation errors (not escaping), or a branded login silently shows neutral text.
- Java properties escaping: signature newlines must become literal `\n`; values with leading `#`/`!`, `:`/`=`, trailing spaces, or non-ASCII need a decided policy (the contract says UTF-8 files, one key per line). Speculative: reject leading/trailing whitespace and control chars.
- Email logo: contract needs an https URL or PNG/JPG/GIF data URI; the package holds a file name only. A data URI up to 262144 bytes is about 350,000 base64 characters, which alone is near the 400000 chart cap (login assets and CSS add to it), and many mail clients (notably web clients) block data URIs. Open decision for spec: (a) reuse `email.images.logo` as a data URI with a size budget check; (b) add optional `email.images.logoUrl` (https); (c) skip the email logo on Keycloak and show the product name (the template already falls back to text). Prefer (c) or (b) with explanation; (a) is reuse but fragile.
- Size cap: the kit must sum string lengths of `data` plus `binaryData` exactly as the chart does (`len` of each value, base64 inflates x4/3) before rendering, fail with a clear message, and name the JAR alternative. Release Secret also holds values + manifest (1 MiB), so a full-cap run may still fail at `helm upgrade`; the plan may lower the kit limit (spec said it may be lowered).
- Namespaces: four releases, three possible namespaces (UI/API `codemie`-like, `security`, `oauth2-proxy`). Existing `--namespace` is one value; new flags and defaults must not break the current ones. Release defaults to propose: `keycloak`, `oauth2-proxy` (from `helm-charts.sh`).
- `--reuse-values` and map merge: removed keys stay unless sent as `key: null`. Re-applying a package with fewer images leaves stale keys; the kit needs to read the current `keycloakx.childTheme` (from `helm get values -o json`) and null-out keys not in the new set. Without this a stale `img.old.png` stays mounted. Stub work needed (JSON output).
- Preflight must read `extraVolumes` and `extraVolumeMounts` under `keycloakx` in `helm get values -o json` (they are strings; check `contains "keycloak-child-theme"`); note `helm get values` without `--all` shows only user-supplied values, so a chart-default hook would not appear (slice 2 says the hook is in the per-cloud values files, so it appears only if the deployed values included them; confirm whether `--all` is needed).
- Rollout wait: `helm upgrade --wait` on the Keycloak release waits for the single replica; the existing `kubectl rollout status deployment/...` pattern does not fit (Keycloak is a StatefulSet). Use `--wait` (slice 2 contract) plus an optional `--timeout`.
- Never-run realm switch: the operator reconciles the CR asynchronously; the kit can only confirm the Helm release succeeded, not that Keycloak applied it. Document how to check.
- Vendor theme must stay installed: if the `codemie` parent is gone, a child with `parent=codemie` fails. Document; the kit can only warn.
- Order and failure modes: a failed second release leaves the child theme delivered but the realm on the old theme (harmless); reverse order would point the realm to a missing theme. Re-run is idempotent.
- Existing guide statements become wrong/misleading: "script writes three files", options table, "upgrades both releases", "never changes the chart version", the Kit Versions table, the workflow description. All need edits. Workflow example needs optional Keycloak inputs (Speculative).
- Stand-check gate (slice 1): if child properties do not reach `kcContext`, the contract changes and the kit's output with it. Do not finalize the guide before this passes.
- Test-harness coupling (CLAUDE.md): docs repo kit is not in the harness catalogs; no harness change expected.

---

## 7. Summary for Complexity Assessment

Layers touched: one Bash script (`apply-theme`, 422 lines, new validate checks, render of ~3 new files, 2 new Helm release upgrades with order, preflight and null-delete logic), one JSON Schema (new optional block, tighter checks), one YAML template, one example package plus assets, the bats suite and its stubs, and two Markdown guide pages (plus the workflow example). Change surface: roughly 8-10 files, the script likely grows by 150-250 lines and bats by 25-40 tests. No code outside the docs repo is changed, but three repos define one contract.

Novelty is moderate: all building blocks exist in the kit (yq `strenv` encoding, `_has_item` merge, `_upgrade` with pin, stubs), but there is no precedent for a multi-namespace, multi-release ordered apply, for the `key: null` deletion, or for properties-file rendering with escaping. The email logo and the SMTP/name inputs need package-contract decisions (a new optional `keycloak` block is the most likely addition; reuse covers colors, typography, assets, product name, email palette/signature/senderName).

Test posture is strong for existing behaviour (bats with stubs, ~60 tests) and absent for Keycloak. Stubs need a per-release `get values` answer and JSON output. Main risks: contract drift between three repos, public-repo hygiene, `${`/escape handling that makes the UI silently fall back to neutral, the 400000-character cap with a data-URI email logo, namespace plurality, and stale keys under `--reuse-values`.

---

## 8. External References

None named by the task as outside sources beyond the repo-internal specs. All were resolved and read:
- `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-surfaces/spec.md` (resolved). Facts: child tree `login/theme.properties` (parent=codemie + brand.*), `login/resources/css/brand.css` (byte-identical to the kit CSS), `login/resources/img/<files>`, `email/theme.properties`, optional `email/messages/messages_en.properties`; keys `brand.version=1`, `brand.product.name` (<=100, required), `brand.product.shortName`, `brand.logo.light/dark` (required), `brand.favicon`, `brand.faviconSvg`; email keys `brand.email.logo` (https URL or `data:image/png;base64`, no SVG), `brand.email.color.{primary,primaryText,text,background,surface}`, `brand.email.signature`; no value may contain `${`, `<`, `>`, `"`, backslash-newline; neutral email palette `#374151 #FFFFFF #111827 #F3F4F6 #FFFFFF`; realm fields `displayName=product.name`, `smtpServer.fromDisplayName=email.senderName`, `loginTheme`/`emailTheme`=child name; the kit validates `brand.css` presence.
- `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-helm-charts/spec.md` (resolved), cross-checked with the real chart files. Facts: values paths and defaults as in Section 2; ConfigMap keys `login.theme.properties`, `login.brand.css`, `img.<file>`, `email.theme.properties`, `email.messages_en.properties`; text in `data`, images in `binaryData`, one key in both fails; cap 400000 chars; preflight marker `keycloak-child-theme`; order: Keycloak release `--reuse-values -f keycloak.brand.yaml --wait`, then proxy release `--reuse-values -f realm.brand.yaml`; delete via `key: null`; `smtp` only with host+from, password by secret/configMap ref only; chart versions and image tags untouched.
- `/Users/Anton_Katsapau/codemie/jbb/jira/story-3/story-3.md` (resolved, first lines read): the story text; the AC5/AC6 wording came from the task and was not re-verified beyond this file's header.
- Not read in full: `.ai-run/guides` (not present in the docs repo; no AGENTS.md checked), the full tech-writer SKILL (read to the standards section).
