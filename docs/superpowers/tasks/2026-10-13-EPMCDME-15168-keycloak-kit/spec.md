# Spec: Keycloak surfaces, slice 3 of 3 (docs kit)

Repo `docs` (public), kit root `docs/admin/configuration/white-label/kit/` (K), guides `../index.md` and `../package-reference.md`. Consumes the slice 1 CONTRACT (child tree, `brand.*` keys) and the slice 2 VALUES CONTRACT (`keycloakx.childTheme`, `realm`, hook marker `keycloak-child-theme`, cap 400000). Story AC5, AC6.

## Goal

One `apply-theme` run validates the package, renders the Keycloak child login+email theme and the realm values, applies the Keycloak and proxy Helm releases in order, and switches the realm. `--render-only` writes the same values for the customer's own pipeline. Opt-in: no `keycloak` block means today's behaviour, byte for byte.

## Decisions

1. **Opt-in by package block.** A top-level optional `keycloak` block enables the phases. New flag `--no-keycloak` skips them for one run. No block, no new output, no new helm call. The 63 existing bats tests stay unchanged and green.
2. **Reuse first.** From the package: `product.name`, `product.shortName`, `assets.logoLight/logoDark/favicon/faviconSvg`, rendered `brand.css`, `email.palette.*`, `email.signature`, `email.senderName`. New fields only: `keycloak.themeName`, `keycloak.smtp`, `email.images.logoUrl`. Package `version` stays 1 (additive).
3. **Email logo = optional `email.images.logoUrl`** (absolute `https://` URL to PNG/JPG/GIF; no `${ < > " \`, no whitespace, max 2000 chars). Rejected: data URI from `email.images.logo` (about 350k base64 chars for 256 KiB, near the cap; web mail clients block data URIs). Unset: no `brand.email.logo`, the email shows the product name as text. If `email.images.logo` is set and `logoUrl` is not, warn that Keycloak mails do not use it.
4. **Size.** Count bytes of every `data` and `binaryData` value like the chart (confirm the chart counts bytes) . Above 400000: error naming the JAR alternative. Above 300000: warning about the 1 MiB release Secret (values and manifest both store the content). Only the four Keycloak assets and `brand.css` are counted; images all go to `binaryData`, text to `data`.
5. **Flags (all optional).** `--chart-keycloak`, `--chart-proxy` (required in apply mode when the block is active, like `--chart-ui`); `--release-keycloak` (`keycloak`), `--release-proxy` (`oauth2-proxy`); `--namespace-keycloak` (`security`), `--namespace-proxy` (`oauth2-proxy`); `--keycloak-timeout` (`10m`, passed to `--wait --timeout`). Defaults follow the standard deploy script. They do not inherit `--namespace`, whose default `default` is wrong for them. `--namespace` keeps serving the UI and API releases.
6. **SMTP source.** Only `keycloak.smtp` in the package; the password and username only as `secretKeyRef {name, key}`. A literal password or username value is a validation error. Host and from both or none. No block: no `smtp` and no `fromDisplayName` in the realm file, and a warning when `email.senderName` is set ("sender name needs a full SMTP block").
7. **Properties policy.** Reject (error naming the field): `${`, `<`, `>`, `"`, `\`, control characters (newline allowed only in `email.signature`), leading or trailing whitespace. Signature: `{productName}` substituted, newline written as `\n`. Output UTF-8, one key per line, values never concatenated unescaped into YAML (use `yq` `strenv`, as today).
8. **Stale keys.** Preflight reads `helm get values <kc> --all -o json` once (`--all` also covers hook lines set by chart defaults; the chart `fail` is the backstop). Keys in the stored `childTheme.data/binaryData` that are not in the new set go to a second file `values-keycloak.stale.yaml` (`key: null`), passed as a later `-f`. The rendered `values-keycloak.theme.yaml` never has nulls, so render-only output is cluster-free; the guide says how to null removed keys in a custom pipeline. Realm file: unset optional `smtp` sub-keys are written as `null`, so no cluster read is needed.
9. **Order and safety.** Validate everything, then render, then preflight (read-only), then apply: UI, API, `keycloak` (`--reuse-values -f theme -f stale --wait --timeout`, pinned `--version` from `helm get metadata`, as `_upgrade` does), then proxy (`--reuse-values -f realm`). Preflight failure (marker `keycloak-child-theme` missing in `extraVolumes` or `extraVolumeMounts`) aborts before any upgrade and says: run the normal chart deploy once. No `kubectl rollout` for Keycloak (StatefulSet). Realm reconcile is async; the guide says how to check.
10. **Email surface.** `email/theme.properties` gets the shared `brand.version`, `brand.product.name`, plus palette, signature, logo keys. No `email.messages_en.properties` (speculative).

## Output (new files in `--output-dir`, only when active)

- `values-keycloak.theme.yaml`: `keycloakx.childTheme` with `enabled: true`, `name`, `data` (`login.theme.properties`, `login.brand.css`, `email.theme.properties`), `binaryData` (`img.<file>` per asset). `login.theme.properties` has `parent=codemie`, `brand.version=1`, `brand.product.name`, `brand.product.shortName`, `brand.logo.light/dark`, `brand.favicon`, `brand.faviconSvg` (last three when set). `login.brand.css` equals `brand.css` byte for byte. Email file: `parent=codemie` plus the email keys of the contract.
- `values-oauth2-proxy.realm.yaml`: `realm.displayName`, `realm.themes.loginTheme` and `emailTheme` (both the theme name), `realm.smtp.*` per the slice 2 table.
- `values-keycloak.stale.yaml`: apply mode only.
- The kit never sets `extraVolumes` or `extraVolumeMounts`. Chart versions and image tags stay untouched.

## Validation (phase 1, errors collected, nothing written on failure)

Schema (`keycloak`, `smtp`, `logoUrl`); theme name `[a-z0-9-]+`, 3-40 chars, not `codemie`, `base`, `keycloak`; the policy of decision 7 on every value that reaches a properties file; the four asset files exist, names match the file regex, `logoLight` and `logoDark` present; email logo must not be SVG; rendered `brand.css` non-empty; size rule of decision 4; smtp rules of decision 6; apply mode chart flags.

## Tests (bats, `tests/apply-theme.bats`; extended stubs)

Stubs: `helm get values` answers per release from a file in `$HELM_STUB_DIR` and respects `-o json`; old behaviour when unset. A fail switch for `upgrade` of one release. New fixtures: package with `keycloak` block, ICO/PNG assets. Cases: opt-in unchanged; each validation error names its field; `${` in name; 400000 boundary (pass and fail) and 300000 warning; properties escaping and signature `\n`; css equals `brand.css`; call order (UI, API, keycloak with `--wait`, proxy) and namespaces per release; no `extraVolumes` in output; preflight failure stops before any upgrade; stale keys nulled; realm without smtp and the sender-name warning; secret-ref-only auth; `--render-only` makes no helm call; `--no-keycloak`. **Contract-key list:** one list in the test file holds every key, path, marker and the cap from both contracts; tests assert the rendered output has exactly these, so drift in any repo fails here.

## Guide (tech-writer skill: impersonal voice, no "you/your", relative `.md` links, language on code blocks, `npm run check` and `npm run build` pass)

`index.md`: Keycloak section (what is delivered, new flags, ordered steps, check after apply), render-only wiring for a custom pipeline with a `helm upgrade` example, edits of statements now wrong (files written, options table, "both releases", Kit Versions row, Troubleshooting rows). `package-reference.md`: Keycloak and `logoUrl` sections. Warnings: a full `helm-charts.sh` redeploy resets the brand; release order (parent theme image first, then charts, then apply-theme); sender name only with a full SMTP block; the vendor parent theme must stay installed; the 400000 limit and JAR alternative. Pending stand check noted in the plan, not in the guide text.

## Non-goals

- Chart, UI bundle, `helm-charts.sh`, operator work (slices 1, 2).
- Building or publishing a theme image or JAR; a Dockerfile in the kit.
- Account theme, locales, `email.messages_en.properties`, per-mail copy.
- Creating secrets; literal SMTP credentials; managing SMTP without a connection.
- Changing `brand.css` shape, `assets.manifest`, or platform emails.
- Changes to the example GitHub workflow (the guide shows pipeline wiring instead).
- Public text with internal URLs, ticket ids, customer or vendor-internal host names: only Acme and `*.example`.
- Commit subjects: conventional, lower case.

## Acceptance criteria

1. Without a `keycloak` block, output and helm calls equal today's; all 63 tests pass unchanged.
2. Active block, render-only: the three value files' content matches both contracts, with no helm or kubectl call.
3. Apply: preflight, then UI, API, Keycloak (`--wait`), proxy, each in its own namespace and release; nothing else touched.
4. Every invalid input is reported with its field name before any file or cluster action.
5. Stale keys are nulled; missing hook aborts before any change.
6. Contract-key test fails if a key, path, marker or cap differs.
7. Guide pages updated per the list above and pass the docs checks; no forbidden text in the kit or guides.

## Open risks

- Stand check of slice 1 may reissue the contract; the guide is not final before it passes.
- Free-form `fontFaceCSS` URLs must be reachable from the Keycloak origin; `html.codemieDark/Light` selectors in `brand.css` unverified on Keycloak.
- Full-cap releases may still hit the 1 MiB release Secret.
- Realm switch is confirmed only as a Helm success, not as an operator reconcile.
