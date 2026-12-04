# White-label kit email block Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** `apply-theme` validates an optional `email` block and renders it, with the logo image, into the `codemie-brand` ConfigMap, a second directory mount and an image-aware checksum.

**Architecture:** Kit only. Schema (ajv) checks structure and palette hex. Bash checks in the existing `ERRORS[]` flow check tokens, image name, extension, symlink, existence, magic bytes and size. Render extends `BRAND_YAML`, adds `binaryData` and a second mount on the existing volume.

**Tech Stack:** bash, yq (mikefarah v4), ajv-cli, bats.

**Spec:** `/Users/Anton_Katsapau/codemie/jbb/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-kit-email-block/spec.md`
**Analysis:** `.../technical-analysis.md` (same dir).

Repo: `/Users/Anton_Katsapau/codemie/jbb/docs`, branch `EPMCDME-15168_white-label-theming`. Kit root `WL` = `docs/admin/configuration/white-label` (paths below are relative to the repo root). Run tests from the repo root: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`.

Commit per task using the repository's existing convention. Subjects are conventional and entirely lower-case after the type (commitlint subject-case), e.g. `feat(config): ...`, `docs(config): ...`.

## Global Constraints

- Backend is the authority. Mirror it, do not diverge. Before writing the token check, read `TOKEN_RE` in `/Users/Anton_Katsapau/codemie/jbb/codemie/src/codemie/service/email_brand/models.py` (line 24: `\{(\w+)\}`) and the loader's token validation in the same package. Match exactly which `{...}` strings count as tokens (for example `{a b}` or `{}` are not tokens under that regex). Add a test for one such non-token string and keep it consistent with the backend result.
- Palette roles `primary`, `primaryText`, `text`, `background`, `surface`; `#RRGGBB`, case-insensitive. Defaults `#4F46E5`, `#FFFFFF`, `#333333`, `#F4F4F5`, `#FFFFFF`.
- Image: `email.images.logo` only; file name only (no `/`, `\`, `..`); png, jpg, jpeg, gif (case-insensitive); max 262144 bytes; magic bytes match extension (PNG `89504E470D0A1A0A`, JPEG `FFD8FF`, GIF `GIF87a`/`GIF89a`).
- Magic-byte reading must work on macOS and Linux: use `od -An -tx1 -N8 "$f" | tr -d ' \n'` and `wc -c <"$f" | tr -d ' '`. Do not use `xxd`, `stat -c` or `base64 -w0` without a fallback.
- Tokens: `{productName}` in all text fields incl. `senderName`, `signature`; `{projectName}` only in `subject`/`intro` of `budget_stopped`, `budget_restored`; `{costCenterName}` only in `subject`/`intro` of `budget_stopped`.
- Message ids: `verification`, `password_reset`, `budget_soft_limit` (subject, heading, intro, buttonLabel, footer); `budget_stopped`, `budget_restored` (subject, heading, intro). Subjects, `senderName` non-blank.
- Bash errors name the field in dotted form (`email.palette.primary`). Values are built with `yq -n` and `strenv`, never concatenated.
- No backend, SDK, UI, chart, harness change. No `release-notes.md` entry. No palette derivation, no second volume, no separate backend checksum.

## Review Focus

- Package with no `email` block renders no `email` key and still exits 0.
- Several bad email fields at once: all are listed, exit 1, no output file, no helm/kubectl call.
- Image named in different case (`LOGO.PNG`) passes; PNG bytes in a `.jpg` file fails.
- Slice-1 output (single-file mount only) gains the directory mount; second run is byte-identical.
- A volume or mount named `codemie-brand-assets` is not mistaken for `codemie-brand`.

---

### Task 1: Schema and validation of the email block

**Files:**
- Modify: `WL/kit/theme-package.schema.json` (add optional `email` object beside the other top-level properties; do not touch `required`)
- Modify: `WL/kit/apply-theme` (phase 1b area, after the asset checks, about line 100-130)
- Modify: `WL/kit/tests/apply-theme.bats`; create fixtures under `WL/kit/tests/fixtures/` (images: small valid `logo.png`, `logo.jpg`, `logo.gif`, a `bad-magic.png` with JPEG bytes, an over-limit file of 262145 bytes generated in the test, a symlink created in the test)

**Interfaces:**
- Produces: bash variables `EMAIL_LOGO` (file name or empty) and `EMAIL_LOGO_PATH` (`$ASSETS_DIR/$EMAIL_LOGO`), read via `yq eval '.email.images.logo // ""'`. Tasks 2 and 3 use them.

**Test-first: yes — a package with `email.palette.primary: red` exits 1 and the output contains `palette/primary` (ajv path) before any schema change; an unknown `email.foo` key fails.**

- [ ] Add failing bats tests using the existing `mutate` helper, one per bad case: unknown key at `email`, `email.palette`, `email.images`, `email.messages` and message level; bad hex; blank `senderName`; blank subject; disallowed token per rule (`{projectName}` in `verification.subject`, `{costCenterName}` in `budget_restored.intro`, `{unknown}` anywhere, `{productName}` allowed everywhere); field not allowed for id (`budget_stopped.buttonLabel`); logo name with `/`, `\`, `..`; wrong extension (`.svg`); missing file; symlink; wrong magic bytes; over 262145 bytes. Assert exit 1, the dotted field name in output, `! -e "$OUT/brand.css"`, and empty helm/kubectl call logs. Add an all-errors-together test and a valid case per image type (png, jpg, gif, upper-case extension).
- [ ] Run the suite and confirm the new tests fail.
- [ ] Schema: add `email` with `additionalProperties:false` at every level; `senderName`/subjects `minLength 1` plus a non-blank pattern; palette hex pattern `^#[0-9A-Fa-f]{6}$`; `images.logo` string; per-id message definitions with the field subsets above. Token rules and image content stay in bash.
- [ ] Bash: add token check per id and field (extract tokens as the backend regex does), blank check for `senderName` and subjects, and the image checks (name, extension, symlink, existence, size, magic bytes), each pushing a dotted-name message onto `ERRORS`. Mirror the style of the `assets.$key` checks at `apply-theme:107-116`.
- [ ] Run the full bats file. All 31 existing tests must still pass. Commit (`feat(config): validate email block in white-label kit`).

### Task 2: Render brand.yaml email, binaryData logo and the second mount

**Files:**
- Modify: `WL/kit/apply-theme:215-300` (`BRAND_YAML`, `_append_block`, `NEW_MOUNTS`, ConfigMap object)
- Modify: `WL/kit/tests/apply-theme.bats`

**Interfaces:**
- Consumes: `EMAIL_LOGO`, `EMAIL_LOGO_PATH` from Task 1; `_b64`.
- Produces: `values-codemie.brand.yaml` with `extraVolumeMounts` holding both mounts.

**Test-first: yes — with an email package, `values-codemie.brand.yaml` ConfigMap `data."brand.yaml"` has `email` and `identity.productName`, and `binaryData.<logo>` decodes to the source bytes; fails today.**

- [ ] Write failing tests: (a) valid email package: `brand.yaml` has `identity.productName` equal to `product.name`, `email.*` as in the package, `links` kept, logo decodes byte-equal (`base64 -d` portable: use `yq` to read then `base64 -d`/`-D` fallback); (b) no `email` block: no `email` key, no `binaryData`; (c) `extraVolumeMounts` contains the file mount and `name: codemie-brand`, `mountPath: /etc/codemie/brand-assets`, `readOnly: true`, no `subPath` on it, `extraVolumes` unchanged; (d) feed slice-1-style values (only the subPath mount, via `--codemie-values`) and assert the directory mount is added; (e) re-feed rendered output and `diff` shows identical files; (f) a pre-existing mount or volume named `codemie-brand-assets` does not suppress the `codemie-brand` entries; (g) apply mode with an email package calls `kubectl rollout restart` for the backend deployment (phase 4 already does; test only).
- [ ] Run and confirm failure.
- [ ] Build `BRAND_YAML` with `yq` from `{"identity": {"productName": .product.name}, "links": .links, "email": .email}`; drop `email` when absent. Keep the image file name only in the block. Add `binaryData` (key = logo name, value = `_b64`) to the ConfigMap object only when `EMAIL_LOGO` is set, passed through `strenv`.
- [ ] Replace the substring test in `_append_block` with a check keyed on a per-entry marker: volumes key on an exact line `- name: codemie-brand` (end-anchored, so `codemie-brand-assets` does not match); each mount key on its own exact `mountPath: <path>` line. Call it separately for the file mount and the directory mount.
- [ ] Run the full bats file. Commit (`feat(config): render email brand block and brand-assets mount`).

### Task 3: Checksum covers the email logo

**Files:**
- Modify: `WL/kit/apply-theme:173-180`
- Modify: `WL/kit/tests/apply-theme.bats`

**Test-first: yes — changing the logo bytes under the same file name changes `checksum/brand` in `--render-only`; fails today.**

- [ ] Failing tests: same-name logo bytes change rolls the checksum; email text change and palette change roll it; a no-op re-run keeps it; UI and API annotations stay equal; a package without email keeps the existing checksum behavior.
- [ ] In the `CHECKSUM` group, add `[[ -n "$EMAIL_LOGO" ]] && _sha256 <"$EMAIL_LOGO_PATH"` after the asset loop (guard so `set -e` does not abort when empty). Update the comment at line 171.
- [ ] Run the full bats file. Commit (`feat(config): include email logo in brand checksum`).

### Task 4: Template and acme example

**Files:**
- Modify: `WL/kit/theme-package.yaml` (annotated optional `email` block; comments mark every key optional; the empty template must still fail validation)
- Modify: `WL/kit/examples/acme/theme-package.yaml`; create `WL/kit/examples/acme/assets/email-logo.png` (small valid PNG, well under 256 KiB)

**Test-first: yes — a bats test validates the acme example with `--render-only` and checks the rendered `brand.yaml` against the backend rules (palette hex, tokens, logo decodes with PNG magic); the empty template still exits 1.**

- [ ] Add the failing test, then the example `email` block (palette five roles, a few messages using allowed tokens, `images.logo`) and the template comments.
- [ ] Manual-only note for the implementer: if the backend repo is available, load the rendered `brand.yaml` once with `email_brand/loader.py` (no automated check required). Run the full bats file. Commit (`docs(config): add email block to kit template and acme example`).

### Task 5: Guide pages and api-configuration fix

**Files:**
- Modify: `WL/package-reference.md` (new Email section: tables Path, Type, Required, Description; tokens per id and field; image limits; Complete Example gains the email block)
- Modify: `WL/index.md` (validation rules ~141-153, outputs, the two mounts, shared checksum scope incl. images and the note that an image-only change also restarts UI pods, restart, Troubleshooting rows, "Kit Versions and Releases" row, defaults section, release note)
- Modify: `docs/admin/configuration/codemie/api-configuration.md:522`

**Test-first: no — documentation only, no bats test exists for guide text.**

- [ ] Write the guide. Defaults section: `senderName` `Platform Notifications`, `productName` `Platform`, `signature` `The {productName} Team`, default message copy from `/Users/Anton_Katsapau/codemie/jbb/codemie/src/codemie/templates/email/defaults.yaml`; sender precedence brand `senderName`, then `EMAIL_FROM_NAME`, then default; a package without `email` works. Palette decision: explicit `email.palette`, not derived from `colors`; hand-mapping advice (`primary` from accent, `primaryText` from text on accent, `text`/`background` from light theme, `surface` from card surface); omitted roles use backend defaults.
- [ ] Release note inside the guide (not `release-notes.md`): `EMAIL_FROM_NAME` default changes from `CodeMie` to empty, email wording is neutral; deployments relying on the old default must set `EMAIL_FROM_NAME` or `email.senderName`.
- [ ] `api-configuration.md:522`: default `""`; state that the brand `senderName` takes precedence and empty falls back to `Platform Notifications`.
- [ ] Commit (`docs(config): document white-label email block and defaults`).

## Negative-constraint pass

Constraints from the spec: no chart change (Task 2 reuses volume, no `extraVolumes` change), no `release-notes.md` (Task 5 writes in guide), no palette derivation (Task 4/5 explicit palette), no second volume or `items:` (Task 2), no new env vars (none planned), no extra images (Task 1 schema allows only `logo`), no separate backend checksum (Task 3 shared), no automated backend cross-check (Task 4 manual note only). No task violates them.
