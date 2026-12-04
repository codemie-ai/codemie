# Technical Research

**Task**: white-label kit apply-theme schema email (Story 2, slice 2 of 2, EPMCDME-15168)
**Generated**: 2026-10-13
**Research path**: filesystem

---

## 1. Original Context

Story 2 SLICE 2 of 2 (docs kit email block) of white-label feature EPMCDME-15168, repo /Users/Anton_Katsapau/codemie/jbb/docs (branch EPMCDME-15168_white-label-theming). Extend the white-label kit so that apply-theme produces the backend brand.yaml `email` block defined by slice 1. READ: (1) requirements /Users/Anton_Katsapau/codemie/jbb/jira/story-2/story-2.md (kit-side criteria: apply-theme rejects bad email fields naming the field; pod restart in apply mode; checksum roll in --render-only INCLUDING email images; guide documents defaults and the palette mapping UI tokens -> five roles; release note in the guide, NOT in release-notes.md, for the EMAIL_FROM_NAME default change CodeMie -> empty and neutral wording); (2) the CONTRACT: /Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-platform-emails/spec.md section 3 plus the real backend code in /Users/Anton_Katsapau/codemie/jbb/codemie/src/codemie/service/email_brand/ (loader.py, models.py, renderer.py) and src/codemie/templates/email/defaults.yaml for exact field names, allowed placeholders, five palette roles (#RRGGBB), image rules (file name only, png/jpg/jpeg/gif, magic bytes, max 256 KiB), BRAND_ASSETS_DIR default /etc/codemie/brand-assets, BRAND_CONFIG_PATH /etc/codemie/brand.yaml; (3) an earlier whole-story analysis, to verify rather than copy: /Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-platform-emails/technical-analysis.md (its kit parts only). Scope your research to the KIT: docs/admin/configuration/white-label/kit (apply-theme bash script, theme-package.schema.json with additionalProperties false, theme-package.yaml, examples/acme, tests/apply-theme.bats and fixtures, the existing values-codemie.brand.yaml rendering with the codemie-brand ConfigMap single-file subPath mount and the idempotent merge into extraVolumes/extraVolumeMounts, the checksum computation) and the guide pages index.md and package-reference.md. Key question: how to add a SECOND mount of the codemie-brand ConfigMap as a directory at /etc/codemie/brand-assets (binaryData images) without a chart change, and how the checksum must cover email images.

---

## 2. Codebase Findings

Kit root: `/Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/` (abbrev. `WL/`).

### Existing Implementations
- `WL/kit/apply-theme` (327 lines, bash, `set -euo pipefail`). Phases: 1 validate (1a ajv `--all-errors`; 1b asset checks; 1c enabled-link cross-check; 1d chart flags), 2 render, 3 helm upgrade, 4 rollout restart + status.
  - Line ~58 `ASSET_KEYS=(logoLight logoDark favicon faviconSvg manifest)`; `ASSET_FILE_RE`; `MAX_ASSET_BYTES=1048576` (check: `TOTAL_BYTES*4/3 >= 1 MiB`, UI assets only).
  - Constants `BRAND_CONFIGMAP=codemie-brand`, `BRAND_MOUNT_PATH=/etc/codemie/brand.yaml`.
  - `CHECKSUM` = sha256 of (package YAML bytes + sha256 of each of the five UI assets). Email images are NOT included. The package YAML is hashed raw, so any package edit rolls pods already.
  - `values-codemie.brand.yaml` built by `yq -n` with `strenv`: `podAnnotations."checksum/brand"`, `extraVolumes` and `extraVolumeMounts` (multi-line STRINGS, chart takes strings), `extraObjects` (list; stale `codemie-brand` ConfigMap filtered out, then fresh one appended).
  - ConfigMap today: `data."brand.yaml" = yq '{"links": .links}'` (variable `BRAND_YAML`). No `binaryData`, no `identity`, no `email`.
  - `_append_block` idempotence test is a substring check `[[ "$cur" == *"name: $BRAND_CONFIGMAP"* ]]`.
  - Helpers: `_sha256`, `_b64` (portable), `_hex_to_rgb`.
- `WL/kit/theme-package.schema.json` (171 lines, draft-07): top-level `required` = version, product, colors, typography, assets, links; `additionalProperties:false` at every object, so an `email` key is rejected today. Name patterns: product `^[^<>\"\\\u0000-\u001f]+$`; link name forbids `{{`/`}}`.
- `WL/kit/theme-package.yaml`: annotated empty template (REQUIRED/optional comments), intentionally fails validation. No `email`.
- `WL/kit/examples/acme/theme-package.yaml` + `assets/` (svg/ico/webmanifest only; no png). Colors: `surface.base.primary`, `text.primary`, `accent.primary`.
- `WL/kit/tests/apply-theme.bats` (~328 lines, ~35 tests), fixtures `valid.yaml`, `missing-link.yaml`, `missing-product.yaml`, `customer-config.yaml`, `assets/` (five files); stubs `helm`, `kubectl` log to `$BATS_TMPDIR/*-calls`. Helper `mutate '<yq expr>'` edits valid.yaml. Stub `helm get values` can return `HELM_STUB_VALUES` file.
- `WL/kit/.github/workflows/apply-theme.yml`: example pipeline; no email-specific content seen.
- Guide: `WL/index.md` (sections: Prerequisites, Quick Start, Walkthrough 1-5, Use in a Pipeline, Limits and Out-of-Scope Items, Troubleshooting, Kit Versions and Releases, Related Topics) and `WL/package-reference.md` (Top-Level Fields, Product, Colors, Typography, Assets, Links, Complete Example). `index.md` lines ~141-153 describe validation rules, output files, the single-file mount and the `checksum/brand` annotation ("computed from the package").

### Architecture and Layers Affected
Kit only: JSON schema, package template, bash script (validate and render phases; apply phase gains nothing for restart), example package and assets, bats tests and fixtures, two guide pages. No backend, chart, SDK or harness change.

### Integration Points (contract, verified against real backend code)
- `src/codemie/service/email_brand/loader.py`: reads `BRAND_CONFIG_PATH` (default `/etc/codemie/brand.yaml`) and `BRAND_ASSETS_DIR` (default `/etc/codemie/brand-assets`). So the kit needs no env var; both defaults match the kit mounts.
- Allowed `email` keys: `senderName`, `signature`, `palette`, `images`, `messages`. `identity` allows only `productName`. Unknown keys at any of these levels are load errors. Top-level `links` is ignored by the email loader.
- `senderName` and `signature` tokens: `{productName}` only. `senderName`, `productName`, and every message `subject` must be non-blank.
- Palette roles (all `#RRGGBB`, case-insensitive, upper-cased by loader): `primary`, `primaryText`, `text`, `background`, `surface`. Defaults `#4F46E5`, `#FFFFFF`, `#333333`, `#F4F4F5`, `#FFFFFF`.
- Images: only `email.images.logo`. Plain file name (no `/`, `\`, `..`), extension png/jpg/jpeg/gif (case-insensitive), file looked up in assets dir, <= 256 KiB (262144 bytes), magic bytes (PNG `89504E470D0A1A0A`, JPEG `FFD8FF`, GIF `GIF87a`/`GIF89a`) must match the extension.
- Message ids and fields (from `defaults.yaml`): `verification`, `password_reset`, `budget_soft_limit` each have subject, heading, intro, buttonLabel, footer; `budget_stopped` and `budget_restored` have subject, heading, intro only (subset). Unknown field or id is an error. Tokens: `{productName}` everywhere; `{projectName}` in `budget_stopped`/`budget_restored` subject and intro; `{costCenterName}` in `budget_stopped` subject and intro. Any other `{name}` is an error (TOKEN_RE in `models.py`).
- Defaults (documented default, to be shown in guide): senderName `Platform Notifications`, productName `Platform`, signature `The {productName} Team`, plus the message copy in `defaults.yaml`. Sender precedence: brand `senderName` > `EMAIL_FROM_NAME` env > default. `config.py:303` already has `EMAIL_FROM_NAME: str = ""`.
- Verified correction: `WL/../codemie/api-configuration.md:522` still documents `EMAIL_FROM_NAME` default `"CodeMie"` (outside the kit, but contradicts the new default; the release note in the guide should point to it, and fixing that line is a candidate).

### Patterns and Conventions
- Values built with `yq -n` and `strenv`, never concatenated. All errors collected in `ERRORS[]`, printed as a list, exit 1 before any output file is written (bats assert `! -e "$OUT/brand.css"`).
- Asset safety: regex, no symlinks, existence, unique names.
- Idempotent merge: re-feeding rendered output to `--codemie-values` must produce identical files (bats `diff`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
Kit guide pages above. No `.ai-run/guides/` consulted for this repo; conventions derived from code. The docs repo is Docusaurus Markdown; `index.md` has `kitVersion: "1"` metadata and a "Kit Versions and Releases" table ("When the theme package contract changes, this table gains a row").

### Architectural Decisions
Spec D8-D11 (backend): image limits, strict `identity`/`email`, token regex. Story constraint: no chart change; release note in the guide, not in `release-notes.md`.

### Derived Conventions
Guide uses tables per field (Path, Type, Required, Description), a Limits list, and a Troubleshooting table (symptom, cause and fix). Email docs should follow these.

---

## 4. Testing Landscape

### Existing Coverage
bats covers validation (missing field, all-errors-at-once, injection, asset limits), render outputs, checksum (asset-only change), mount at `/etc/codemie/brand.yaml`, merge/idempotence, apply-mode helm/kubectl calls (restart for both deployments, rollout status).

### Testing Framework and Patterns
bats-core >= 1.10, yq (mikefarah) >= 4, ajv-cli >= 5. `mutate` helper, stubs on `PATH`, `--output-dir "$OUT"`.

### Coverage Gaps
No email fixtures, no png/jpg/gif fixture images, no tests for `brand.yaml` content other than `links`, `binaryData`, a second mount, or an email-image checksum. Apply-mode restart already tested (backend restart covered; with a new mount the same call still applies).

---

## 5. Configuration and Environment

### Environment Variables
Kit: `CUSTOMER_CONFIG_PATH` (cross-check), `TMPDIR`, `HELM_STUB_VALUES` (tests). Backend (read, not set by kit): `BRAND_CONFIG_PATH`, `BRAND_ASSETS_DIR`, `EMAIL_FROM_NAME`, `EMAIL_FROM_ADDRESS`.

### Configuration Files
Schema, template, example package. Backend defaults in `src/codemie/templates/email/defaults.yaml`.

### Feature Flags and Deployment Concerns
- Key question, second mount. Findings: the chart takes `extraVolumes` and `extraVolumeMounts` as strings (existing code). Kubernetes allows the same volume to be mounted more than once with different `mountPath`/`subPath` in one container. So the existing volume `codemie-brand` can serve both mounts, and no new volume is needed: add a second `extraVolumeMounts` entry `name: codemie-brand`, `mountPath: /etc/codemie/brand-assets`, `readOnly: true` (no `subPath`). This directory would also contain a `brand.yaml` key (harmless; loader only reads the named logo). Paths do not overlap (`/etc/codemie/brand.yaml` is a file, `brand-assets` a sibling directory). A directory mount of a ConfigMap (unlike subPath) also receives ConfigMap updates, though the backend caches at startup and does not hot reload.
- Alternative (Speculative): a second volume `codemie-brand-assets` on the same ConfigMap with `items:` limited to the image key, to keep `brand.yaml` out of the directory. Costs a second volume entry and changes the idempotence check.
- Idempotence pitfall (verified in code): `_append_block` tests `*"name: codemie-brand"*` on the whole string. It would match `name: codemie-brand-assets` and would treat a block as present when only a prefix-named entry exists; and with two mount entries sharing `name: codemie-brand`, one check on the name cannot tell whether the second mount exists. A release rendered by the slice-1 kit (only subPath mount) must gain the directory mount on re-run; the check should key on `mountPath` of each entry (or `brand-assets`), not on the volume name alone.
- ConfigMap images: `binaryData` takes base64 keyed by file name; keys must match `[-._a-zA-Z0-9]+` (the kit file-name regex `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` is compatible). Email image goes into `extraObjects` ConfigMap as `binaryData.<file>` using `_b64`. Same-file-name collisions between `data.brand.yaml` and the image are impossible unless the image is named `brand.yaml` (extension check blocks it).
- Size: ConfigMap 1 MiB; the 256 KiB image encodes to about 342 KB. The existing `MAX_ASSET_BYTES` check covers only UI assets, which are in the UI release's ConfigMap/values, not in the backend `codemie-brand` ConfigMap. The backend ConfigMap holds brand.yaml plus one image, so it stays well under 1 MiB at the 256 KiB cap. Helm release (Secret) size also counts the values.
- Checksum: must add the content hash of the email logo (and, because brand.yaml content derives from the package, the package YAML already covers email text and palette). Because `CHECKSUM` is computed before render and iterates `ASSET_KEYS` only, add a conditional `_sha256 <"$ASSETS_DIR/$logo"` when `email.images.logo` is set. Beware: the same `CHECKSUM` feeds the UI release annotation, so an email-image-only change would also roll the UI pods (acceptable; or Speculative: compute a separate backend checksum to avoid it; the bats test reads both annotations and asserts equality, "ui = api", which would need to change).
- Pod restart in apply mode: already satisfied by Phase 4 `kubectl rollout restart deployment/$RELEASE_CODEMIE`; needs a test that the email-bearing run still restarts the backend, nothing else.
- Palette mapping (to document): UI `colors` tokens are a free-form map with dark/light pairs (e.g. `surface.base.primary`, `text.primary`, `accent.primary` in acme). The email block needs five roles. Open design point: either the package carries an explicit `email.palette` of five hex values (simplest, validated by schema), or apply-theme derives them from named tokens. No token names are fixed by the kit or backend; the story says the mapping is a rule in apply-theme or the loader. Backend loader does no conversion, so the kit must emit final `#RRGGBB`. Dark vs light: email uses one value per role, so a derivation must pick one side (Speculative: light).

---

## 6. Risk Indicators

- Schema is closed (`additionalProperties:false`): the `email` block, `identity` handling, and any new property must be added exactly or valid packages break. Template comment says empty template must still fail validation.
- Contract drift: the schema and kit validation duplicate backend rules (hex, tokens per message id and field, subset of fields per message id, image name/ext/size/magic). Backend `defaults.yaml` is the authority; a later backend field addition makes the kit schema stale (no shared source). Messages with subsets (`budget_*` lack buttonLabel/footer) need per-id schema definitions.
- Token validation per field in JSON Schema needs a regex negative lookahead over `{...}` tokens; `{projectName}` and `{costCenterName}` are allowed only in specific ids/fields. Easier and clearer to do it in bash/yq (name the field path), but then bats must cover it.
- Error naming: ajv text output names fields as `data/email/palette/primary`-style paths; bash checks should use the dotted style the backend uses (`email.palette.primary`) or follow the existing mixed style (`assets.logoDark` vs `links/userGuide/url`). Pick one and test both.
- Magic bytes and size need bash checks (`head -c`, `wc -c`); `xxd`/`od` portability on macOS and Linux (script already handles `sha256sum` vs `shasum`, `base64 -w0`).
- Idempotent merge: the substring check above can silently skip the directory mount on upgrade from slice 1 output (high-impact, hard to see).
- Checksum shared by both releases: email image change rolls UI pods too; the existing ui == api equality test constrains the choice.
- Defaults change: `EMAIL_FROM_NAME` default CodeMie -> empty, plus neutral wording, affects every deployment not using the kit; `api-configuration.md:522` (outside kit) is stale. Release note belongs in the guide.
- Images only via Helm values: no `--set-file` route; the 256 KiB cap keeps ConfigMap safe. No size/format concern for the UI assets, which stay separate.
- Cross-repo: sibling MR with backend slice 1; kit examples must be loadable by the real backend loader (no automated cross-check in either repo; Speculative: a manual or CI step running the backend loader on the rendered `brand.yaml`).
- Rendered `brand.yaml` must contain `identity.productName` only if the package sets it (spec lets `product.name` feed `identity.productName`; decision for spec).

---

## 7. Summary for Complexity Assessment

Layers: kit only (JSON schema, package template, example package and assets, bash `apply-theme` validation and render, bats and fixtures) plus two guide pages. File surface: about 8-10 files (schema, template, apply-theme, acme example + one png, valid.yaml and assets fixture, bats, index.md, package-reference.md, possibly api-configuration.md). No chart, backend, SDK or harness change.

Technical novelty is low to moderate. The patterns exist (yq/strenv, collected errors, idempotent merge, checksum). The new parts are the `binaryData` ConfigMap key, a second mount of the same volume (needs a mountPath-keyed idempotence check), email-image validation in bash (magic bytes, 256 KiB), per-message-id schema or bash token checks, and the palette mapping decision.

Test posture is good: bats is thorough and easy to extend, but it has no email fixtures or binary-image fixtures. Main risks: contract drift versus the backend loader, the idempotence substring pitfall, checksum shared across both releases, and the stale `EMAIL_FROM_NAME` doc outside the kit.

---

## 8. External References

None named by the task as outside-repo sources beyond those read: all resolved.
- `/Users/Anton_Katsapau/codemie/jbb/jira/story-2/story-2.md` (resolved): kit AC as in the task; open question on images through Helm values (1 MiB limit, cap decision).
- `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-platform-emails/spec.md` section 3 (resolved): contract as quoted in Section 2; slice 2 "example package produces a contract-valid brand.yaml and image files; apply-theme rejects bad email fields naming the field; pod restart in apply mode; checksum roll in --render-only including email images; guide documents defaults and mapping."
- Backend `loader.py`, `defaults.yaml` (resolved): facts in Section 2. `models.py` and `renderer.py` were not read in full (`TOKEN_RE` defined in models.py; not opened).
- Earlier `technical-analysis.md` (resolved, kit parts verified): confirmed single-file subPath mount, links-only ConfigMap, five-asset checksum, closed schema. Its note "a subPath mount exposes only one key" is correct; its "or directory mount" option is confirmed workable by reusing the same volume (see Section 5).
