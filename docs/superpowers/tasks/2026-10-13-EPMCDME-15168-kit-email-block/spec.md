# Spec: white-label kit emits the backend `email` block (EPMCDME-15168, slice 2 of 2)

Repo: `docs`. Kit root: `docs/admin/configuration/white-label/` (`WL/`). Size M (18).
Contract: slice 1 `codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-platform-emails/spec.md` section 3, `src/codemie/service/email_brand/` and `templates/email/defaults.yaml`. The backend is the authority. The kit mirrors it and must not diverge.

## 1. Goal

`apply-theme` reads an optional `email` block from the theme package. It validates the block, and writes it into the `brand.yaml` of the `codemie-brand` ConfigMap. It ships the email logo image to the backend pod. No chart change.

## 2. Package contract (schema `WL/kit/theme-package.schema.json`, closed)

- `email` is optional. All of its keys are optional. Unknown keys fail at every level.
- `email.senderName` (non-blank), `email.signature`.
- `email.palette`: `primary`, `primaryText`, `text`, `background`, `surface`, each `#RRGGBB`, case-insensitive.
- `email.images.logo`: file name only (no `/`, `\`, `..`), extension png, jpg, jpeg or gif (case-insensitive). The file is read from the package `assets` directory.
- `email.messages.<id>.<field>`. Ids and fields:
  - `verification`, `password_reset`, `budget_soft_limit`: subject, heading, intro, buttonLabel, footer.
  - `budget_stopped`, `budget_restored`: subject, heading, intro.
  - Subjects are non-blank.
- Tokens, any other `{name}` is an error:
  - `{productName}` in all text fields, including `senderName` and `signature`.
  - `{projectName}` only in `subject` and `intro` of `budget_stopped` and `budget_restored`.
  - `{costCenterName}` only in `subject` and `intro` of `budget_stopped`.
- `product.name` is rendered as `identity.productName` (the only `identity` key the backend allows). It is always emitted, because `product` is required.

## 3. Validation (phase 1, before any file or cluster change)

- Structure, unknown keys and palette hex: JSON schema (ajv, `--all-errors`).
- Tokens per id and field, image extension, symlink, existence, magic bytes (PNG, JPEG, GIF87a/GIF89a, matching the extension) and size (max 262144 bytes): bash checks in the existing collected-errors flow.
- All errors are collected and printed together. Exit 1. No output file is written. Neither helm nor kubectl is called.
- Error-name style: bash errors name the field in dotted form as the backend does, for example `email.palette.primary`, `email.messages.budget_stopped.subject`, `email.images.logo`. ajv errors keep the existing ajv path format. Tests assert the field name appears in the output.

## 4. Rendering

- `brand.yaml` (in `data."brand.yaml"` of the `codemie-brand` ConfigMap) gains `identity` and, when present, `email`. `links` stays. When the package has no `email` block, no `email` key is written and the backend uses its neutral defaults.
- The logo goes to `binaryData.<file name>` of the same ConfigMap, base64 (existing `_b64`). The email block in `brand.yaml` keeps the file name only.
- Second mount: `extraVolumeMounts` gains `name: codemie-brand`, `mountPath: /etc/codemie/brand-assets`, `readOnly: true`, with no `subPath`. The existing volume is reused, so `extraVolumes` is unchanged. The mount is always added, so output is the same shape with or without an image. The directory also shows a `brand.yaml` key. This is harmless: the loader reads only the named logo.
- Idempotent merge: `_append_block` must key on `mountPath` for mounts (`/etc/codemie/brand.yaml` and `/etc/codemie/brand-assets` are checked separately) and on volume `name` for volumes. Today's substring check on `name: codemie-brand` also matches `codemie-brand-assets` and cannot see a missing second mount. A values file produced by slice 1 (single-file mount only) must gain the directory mount on re-run. Re-feeding rendered output must give identical files.

## 5. Checksum and restart

- `CHECKSUM` adds the sha256 of the email logo bytes when `email.images.logo` is set. The package YAML is already hashed raw, so email text and palette changes already roll. An unrelated asset or no change gives the same checksum.
- Decision: the checksum stays shared by the UI and API releases. Reasons: the package is already hashed whole, so any edit rolls both today. Splitting adds a second algorithm to explain. The existing "ui equals api" test stays valid. Cost: an image-only change also restarts UI pods. This is cheap and rare, and it is documented.
- Apply mode already runs `kubectl rollout restart` for the backend (and the UI). Add a test with an email package that proves the backend restart.

## 6. Palette decision (documented in the guide)

The package carries an explicit `email.palette` (five hex values). It is not derived from `colors`. Reasons: UI tokens are a free-form map of dark/light pairs with no fixed names in the kit or the backend, so any derivation would invent a naming rule and pick light or dark silently. Email clients also need a deliberate, high-contrast choice. The guide shows how to map by hand: `primary` from the brand accent, `primaryText` from the text on that accent, `text` and `background` from the light theme text and base surface, `surface` from the card surface. Omitted roles use the backend defaults (`#4F46E5`, `#FFFFFF`, `#333333`, `#F4F4F5`, `#FFFFFF`).

## 7. Other deliverables

- `WL/kit/theme-package.yaml` template: annotated optional `email` block. The empty template must still fail validation.
- `WL/kit/examples/acme`: an `email` block with palette, messages and a small valid PNG logo. The rendered `brand.yaml` must satisfy the backend rules.
- Bats fixtures: `valid.yaml` stays valid. Add png, jpg and gif images and bad images (wrong magic, over 256 KiB, symlink). Add the `mutate`-based email cases.
- Guide `WL/package-reference.md`: an Email section (tables Path, Type, Required, Description; tokens; image limits) and the Complete Example. `WL/index.md`: validation rules, outputs, the two mounts, checksum scope including images, restart, Troubleshooting rows, and the "Kit Versions and Releases" row.
- Guide defaults section: senderName `Platform Notifications`, productName `Platform`, signature `The {productName} Team`, default message copy. Sender precedence: brand `senderName`, then `EMAIL_FROM_NAME`, then default. A package without `email` works.
- Release note, in the guide (not in `release-notes.md`): `EMAIL_FROM_NAME` default changes from `CodeMie` to empty, and email wording is neutral (no CodeMie branding). Existing deployments that relied on the old default must set `EMAIL_FROM_NAME` or `email.senderName`.
- `docs/admin/configuration/codemie/api-configuration.md:522`: change the default to `""` and the description to state that the brand `senderName` takes precedence and that empty falls back to `Platform Notifications`.

## 8. Acceptance criteria

1. A bad email field (unknown key, bad hex, blank `senderName` or subject, disallowed token, bad image name, extension, magic bytes, over 256 KiB, missing file, symlink) makes `apply-theme` exit 1 and name the field. No output file is written and no helm or kubectl call is made.
2. A package without `email` renders and applies as before. `brand.yaml` has no `email` key, and the guide documents the defaults.
3. A valid package renders `brand.yaml` with `identity.productName` and `email`, and a `binaryData` logo whose decoded bytes equal the source file.
4. `extraVolumeMounts` holds both the file mount and the `/etc/codemie/brand-assets` directory mount on the `codemie-brand` volume, with no chart change.
5. The merge keys on `mountPath`: slice-1 output gains the directory mount, and a second run is byte-identical.
6. `--render-only` `checksum/brand` changes when the logo bytes (same name), email text or palette change, and is unchanged otherwise. UI and API annotations stay equal.
7. Apply mode restarts the backend deployment for an email package.
8. The guide documents the defaults, the palette decision, the shared checksum and the `EMAIL_FROM_NAME` release note. `api-configuration.md:522` is corrected.
9. The existing 31 bats tests pass and new tests cover each of the above.

## 9. Non-goals

- No backend, SDK, UI, chart or harness change.
- No entry in `release-notes.md`, and no 2.55.0 release pairing.
- No palette derivation from `colors`.
- No second volume, no `items:` filtering, no new env vars (`BRAND_CONFIG_PATH` and `BRAND_ASSETS_DIR` defaults match the mounts).
- No image resizing or conversion, and no images beyond `email.images.logo`.
- No separate backend checksum.
- No automated cross-check against the backend loader (manual check only).
