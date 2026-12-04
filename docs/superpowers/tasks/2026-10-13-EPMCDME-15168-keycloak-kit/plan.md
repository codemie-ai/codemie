# Keycloak Kit (slice 3 of 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** One `apply-theme` run validates, renders and applies the Keycloak child login+email theme and the realm switch; `--render-only` writes the same values.

**Architecture:** Opt-in by a top-level `keycloak` package block. Reuse existing fields and helpers (`_sha256`, `_b64`, `_has_item`, `_upgrade`, yq `strenv`). New phase-1 checks, two new rendered value files, two new ordered Helm releases after UI and API.

**Tech Stack:** Bash, yq 4, ajv-cli 5, helm, kubectl, bats-core, Docusaurus Markdown.

**Spec:** `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-kit/spec.md` (analysis: `technical-analysis.md` in the same folder).

## Global Constraints

- Repo `/Users/Anton_Katsapau/codemie/jbb/docs` (PUBLIC), branch `EPMCDME-15168_white-label-theming`. Kit root K = `docs/admin/configuration/white-label/kit/`. Guides: `K/../index.md`, `K/../package-reference.md`.
- Test command, from the repo root: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`. The 63 existing tests stay unchanged and green.
- No `keycloak` block means output and helm calls equal today's, byte for byte.
- Public text (kit, fixtures, guides, commit messages): no internal URLs, no ticket ids (`EPMCDME-...`), no customer names, no vendor-internal host or registry names. Use Acme and `*.example`.
- Commit per task with the repository's existing convention: conventional, all lower case after the type (commitlint subject-case), e.g. `feat(config): ...` / `docs(config): ...`. Hooks need Docker running. Never `--no-verify`. Stage files by explicit path.
- Never create run artifacts inside the docs repo.
- Contract values (copy exactly): marker `keycloak-child-theme`; cap `400000`; ConfigMap keys `login.theme.properties`, `login.brand.css`, `email.theme.properties`, `img.<file>`; `brand.version=1`; values paths `keycloakx.childTheme.{enabled,name,data,binaryData}`, `realm.{displayName,themes.loginTheme,themes.emailTheme,smtp.*}`.

## Review Focus

- Product name or signature containing `${`: error naming the field (UI would silently fall back to neutral). Test in T4.
- Re-applying a package with fewer images: removed `img.*` keys nulled. Test in T6.
- Package with a literal SMTP password or username: error, no output written. Test in T4.
- Keycloak not yet deployed with the hook: abort before any upgrade. Test in T6.
- Signature with a newline and non-ASCII text: `\n` in the properties file, valid UTF-8, YAML encoded by `strenv`. Test in T5.

---

### Task 1: Contract-key drift test

**Files:**
- Create: `K/tests/fixtures/contract/ui-brand-keys.txt`, `K/tests/fixtures/contract/chart-values-keys.txt`
- Modify: `K/tests/apply-theme.bats` (append a section "contract drift")

**Interfaces:**
- Produces: bats helper `contract_keys <file>` (prints non-comment lines). Later tests (T5, T6) call it to assert rendered keys.

- [ ] Fixture 1 lists the brand keys the UI theme reads: `brand.version`, `brand.product.name`, `brand.product.shortName`, `brand.logo.light`, `brand.logo.dark`, `brand.favicon`, `brand.faviconSvg`, `brand.email.logo`, `brand.email.color.{primary,primaryText,text,background,surface}`, `brand.email.signature`. Copy them from the UI theme sources (`brand.ts`, email `template.ftl`); do not name internal paths in the fixture. Header comment: "Copied from the login theme contract. Update together with the theme."
- [ ] Fixture 2 lists chart names: the values paths, ConfigMap keys, marker `keycloak-child-theme`, cap `400000`, realm paths (see Global Constraints). Copy from the chart helpers and values.
- [ ] Failing test: `contract: fixture keys are listed in apply-theme` greps each fixture entry in the `apply-theme` script. It fails until T5 and T6 add the keys. Mark with `skip "enabled in T5"` only if the 63 tests would go red; otherwise add the assertions in T5/T6.
- [ ] Run the bats command; commit `test(config): add keycloak contract drift fixtures`.

Test-first: yes — `contract: fixture keys are listed in apply-theme` fails because the script has none of the keys.

### Task 2: Schema, template, acme example

**Files:**
- Modify: `K/theme-package.schema.json` (root `properties`, `definitions`, `email.images`), `K/theme-package.yaml` (commented block), `K/examples/acme/theme-package.yaml`, `K/tests/fixtures/valid.yaml` (leave unchanged), create `K/tests/fixtures/keycloak.yaml` (valid + block)

**Interfaces:**
- Produces: package fields `keycloak.themeName` (string, `^[a-z0-9-]{3,40}$`), `keycloak.smtp.{host,port,from,ssl,starttls,auth.username.secretKeyRef,auth.password.secretKeyRef}` (`secretKeyRef {name,key}`, no literal fields), `email.images.logoUrl` (`^https://[^\s${}<>"\\]{1,2000}$` style pattern). All objects `additionalProperties:false`; `keycloak` optional.

- [ ] Failing tests: `schema: keycloak block accepted`, `schema: literal smtp password rejected`, `schema: logoUrl http rejected`, `schema: unknown keycloak key rejected`.
- [ ] Implement schema and template/example changes (example uses `acme-brand`, `smtp.acme.example`, `https://static.acme.example/logo.png`). Existing example test must stay green.
- [ ] Run bats; commit `feat(config): add keycloak block to theme package schema`.

Test-first: yes — `schema: keycloak block accepted` fails with an additionalProperties error.

### Task 3: Stub extension

**Files:**
- Modify: `K/tests/stubs/helm`, `K/tests/stubs/kubectl` (only if needed)

**Interfaces:**
- Produces: `helm get values <rel> ... [-o json]` answers from `$HELM_STUB_DIR/<rel>.yaml`, as JSON when `-o json` is present; falls back to the old `HELM_STUB_VALUES` behaviour when `HELM_STUB_DIR` is unset. `HELM_STUB_FAIL_RELEASE=<rel>` makes `upgrade <rel>` exit 1. Every call is still logged to `$BATS_TMPDIR/helm-calls`.

- [ ] Failing tests: `stub: per-release values with -o json`, `stub: upgrade fail switch`.
- [ ] Implement; the 63 old tests must still pass.
- [ ] Commit `test(config): extend helm stub for per-release values`.

Test-first: yes — the two stub tests fail before the stub change.

### Task 4: Phase-1 validation

**Files:**
- Modify: `K/apply-theme` (after the email checks, before l.241 render; extend `ERRORS`/`WARNINGS`), `K/tests/apply-theme.bats`

**Interfaces:**
- Consumes: T2 fields. Produces: `KC_ACTIVE` (1 when the block is present and `--no-keycloak` is not set), `_check_prop <path> <value> [allow_newline]`, `_kc_size` (bytes of the four Keycloak assets base64-expanded plus `brand.css`).

- [ ] Failing tests, each asserting the dotted field name in the error and that nothing is written: `${` in `product.name`; `<>"\` and control chars; leading or trailing whitespace; theme name reserved (`codemie`, `base`, `keycloak`); `logoLight` missing; SVG email logo; empty `brand.css`; smtp host without from; literal password; size above 400000 (error names the JAR alternative) and exactly 400000 (passes); above 300000 (warning); `email.senderName` set without smtp (warning); `email.images.logo` set without `logoUrl` (warning).
- [ ] Implement checks per spec decisions 4, 6, 7 and validation list. Collect all errors together as today.
- [ ] Run bats; commit `feat(config): validate keycloak theme inputs`.

Test-first: yes — `validate: dollar-brace in product.name rejected` fails because the schema pattern allows it.

### Task 5: Render value files

**Files:**
- Modify: `K/apply-theme` (render phase, after `values-codemie.brand.yaml`, l.~397), `K/tests/apply-theme.bats`

**Interfaces:**
- Produces in `$WORK_DIR`: `values-keycloak.theme.yaml`, `values-oauth2-proxy.realm.yaml` (shape in spec Output section). Function `_render_keycloak` using yq `-n` with `strenv`.

- [ ] Failing tests (parse the output with yq): all contract keys present via `contract_keys`; `parent=codemie`; `login.brand.css` equals `brand.css` byte for byte; `img.<file>` keys in `binaryData`, text in `data`; no `extraVolumes`/`extraVolumeMounts`; signature has `{productName}` substituted and newline as `\n`; non-ASCII kept; optional keys absent when unset; realm has `displayName`, both themes, smtp keys, unset smtp sub-keys `null`; no `smtp` and no `fromDisplayName` without a block; secret refs only; no output without a block (file list equals today's); `--render-only` makes no helm or kubectl call.
- [ ] Implement. Also finish the T1 grep test for the keys the script now contains.
- [ ] Run bats; commit `feat(config): render keycloak child theme and realm values`.

Test-first: yes — `render: login.theme.properties has contract keys` fails because the file is not written.

### Task 6: Flags, preflight, ordered apply

**Files:**
- Modify: `K/apply-theme` (flag loop l.44-59, `usage()`, phase 3 `_upgrade` l.404-412, phase 4), `K/tests/apply-theme.bats`

**Interfaces:**
- Flags: `--chart-keycloak`, `--chart-proxy` (required in apply mode when active), `--release-keycloak` (`keycloak`), `--release-proxy` (`oauth2-proxy`), `--namespace-keycloak` (`security`), `--namespace-proxy` (`oauth2-proxy`), `--keycloak-timeout` (`10m`), `--no-keycloak`.
- Produces: `values-keycloak.stale.yaml` (apply mode only), `_preflight_keycloak`.

- [ ] Failing tests: opt-in unchanged (calls equal today's); call order UI, API, keycloak (`--reuse-values -f theme -f stale --wait --timeout 10m`, pinned `--version`), proxy (`--reuse-values -f realm`); each in its own release and namespace; `--namespace` does not leak into Keycloak releases; no `kubectl rollout` for Keycloak; preflight failure (marker missing in `extraVolumes` or `extraVolumeMounts`, using `helm get values <kc> --all -o json`) stops before any upgrade and names the normal chart deploy; stale `img.*` keys written as `null`, rendered theme file has no nulls; missing chart flags error before any helm call; `--no-keycloak` skips; failed Keycloak upgrade skips the proxy upgrade; no `--set`, no image or chart version change.
- [ ] Implement.
- [ ] Run bats; commit `feat(config): apply keycloak and proxy releases in order`.

Test-first: yes — `apply: keycloak upgrade runs before proxy with wait` fails because no such call exists.

### Task 7: Guide `index.md`

**Files:**
- Modify: `docs/admin/configuration/white-label/index.md`

The implementer follows the tech-writer skill `/Users/Anton_Katsapau/codemie/jbb/docs/.claude/skills/tech-writer/SKILL.md`: impersonal voice, never "you/your", relative `.md` links, a language on every code block, angle brackets and braces in backticks. The public text has no internal URLs, ticket ids (EPMCDME-...), customer names or vendor-internal host/registry names (use Acme and `*.example`).

- [ ] Add a Keycloak section: what is delivered, new flags table, ordered steps, check after apply (realm reconcile is async), render-only wiring with a `helm upgrade` example, how to null removed keys in a custom pipeline.
- [ ] Warnings (`:::warning`): a full `helm-charts.sh` redeploy resets the brand; release order (parent theme image, then charts, then apply-theme); sender name only with a full SMTP block; the vendor parent theme stays installed; the 400000 limit and the JAR alternative.
- [ ] Fix now-wrong statements: "three files" table, options table, "both releases", "never changes the chart version", Kit Versions row, Troubleshooting rows (hook missing, size, `${`).
- [ ] Run `npm run check` and `npm run build` in the docs repo; both pass. Commit `docs(config): document keycloak branding in white-label guide`.

Test-first: no — pure documentation; `npm run check` and `npm run build` are the checks.

### Task 8: Guide `package-reference.md`

**Files:**
- Modify: `docs/admin/configuration/white-label/package-reference.md`

Same rules as Task 7: the implementer follows the tech-writer skill `/Users/Anton_Katsapau/codemie/jbb/docs/.claude/skills/tech-writer/SKILL.md` (impersonal voice, never "you/your", relative `.md` links, code block languages); no internal URLs, ticket ids (EPMCDME-...), customer names or vendor-internal host/registry names (Acme and `*.example` only).

- [ ] Add a Keycloak H2 (`themeName` rules, `smtp` fields, secret refs only, both-or-none host and from) and an `email.images.logoUrl` subsection (https, PNG/JPG/GIF, unset shows product name text). Add the value policy (rejected characters, whitespace) and extend the Complete Example with the Acme block.
- [ ] Run `npm run check` and `npm run build`; both pass. Commit `docs(config): document keycloak fields in package reference`.

Test-first: no — pure documentation; docs checks are the verification.

---

**Negative-constraint pass:**
- "No keycloak block = byte-identical": T4, T5, T6 tests.
- No literal SMTP credentials / no creating secrets: T2, T4.
- No `extraVolumes`/`extraVolumeMounts`, no chart version or image tag change: T5, T6 tests.
- No `email.messages_en.properties`, no change to `brand.css` shape, `assets.manifest` or workflow: no task touches them.
- No data URI for the email logo: T2 pattern requires https, T4 warns.
- No `kubectl rollout` for Keycloak: T6 test.
- No chart, UI, `helm-charts.sh` changes (slices 1, 2): none in this plan.
- No internal text in public files, no run artifacts in the docs repo: Global Constraints, T7, T8.
- Pending stand check of slice 1 is not in guide text; finalize T7 only after it passes.
