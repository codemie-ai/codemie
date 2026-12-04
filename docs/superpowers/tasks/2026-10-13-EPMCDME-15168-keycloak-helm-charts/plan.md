# Keycloak Helm Charts (slice 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Parametrize the `KeycloakRealm` CR in `oauth2-proxy` and deliver a ConfigMap-based child login+email theme in `keycloak-helm`, default-off, with first helm-unittest suites.

**Architecture:** Realm values come from a new top-level `realm:` block read with `default`/`hasKey` (no chart `values.yaml`). The child theme is a map block `keycloakx.childTheme` consumed by a parent-chart ConfigMap template; the vendor `extraVolumes`/`extraVolumeMounts` strings each get one `tpl` hook line that includes a named helper. ConfigMap name carries a content hash, so a change rolls the StatefulSet.

**Tech Stack:** Helm 4.x, helm-unittest 1.2.0, keycloakx 7.1.9, keycloak-operator CRD 1.34.0.

**Spec:** `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-helm-charts/spec.md` (VALUES CONTRACT section is binding; slice 3 consumes it. No value name may deviate.)

## Global Constraints

- Repo `/Users/Anton_Katsapau/codemie/jbb/codemie-helm-charts`, branch `EPMCDME-15168_white-label-theming`. All paths below are relative to it.
- Commit per task using the repository's existing convention: subject `EPMCDME-15168: Description`. Never `--no-verify`. Stage by explicit path. Hooks: pre-commit-hooks, shellcheck, gitleaks (Docker).
- No chart version or image tag change. Do not touch `helm-charts.sh`, `codemie-ui/`, `codemie/`, `keycloak-operator-helm/`, other CRs.
- Keep the three `values-<cloud>.yaml` of each chart in step (azure keeps its own `relativePath`/host).
- Defaults neutral: no internal registry or host names. Empty string means unset. Never render empty `emailTheme`/`displayName`/`smtp`.
- Byte-identity baseline lives outside the repo: `/tmp/helm-baseline/<chart>-<cloud>.yaml` (Task 1).
- `helm dependency build` needs network (works here).

## Review Focus

- `--reuse-values` with `childTheme` absent: every template must tolerate a missing block (use `default dict`). Tested in Tasks 2, 4.
- Child name `codemie`, `base`, `keycloak`, uppercase, or empty while enabled: must `fail`. Task 4.
- Key present in both `data` and `binaryData`; unknown key; `img.` file with `/` or `..`: must `fail`. Task 4.
- Partial smtp (host only), literal password, half authentication: `fail` with clear message. Task 3.
- ConfigMap mounted on `themes/` would hide built-in themes: assert mount path is exactly `/opt/keycloak/themes/<name>`. Task 5.

---

### Task 1: Baseline capture and subchart unittest feasibility

**Files:**
- Create: `keycloak-helm/tests/vendor_theme_test.yaml`; fallback only: `keycloak-helm/tests/render-check.sh`
- Out of repo: `/tmp/helm-baseline/*.yaml`

**Interfaces:**
- Produces: six baseline renders (oauth2-proxy and keycloak-helm x aws/azure/gcp) from unmodified templates; a decision recorded in the commit body: "unittest works on keycloakx templates" or "fallback to render-check.sh".

**Test-first: yes — `vendor_theme_test.yaml` asserts the rendered StatefulSet (`templates/statefulset.yaml` of keycloakx) has volume `theme` (emptyDir) and a mount at `/opt/keycloak/providers/`; it must run and pass on unmodified `main` code, proving unittest can see subchart templates. If the plugin cannot see subchart templates, the failing/absent result triggers the fallback.**

- [ ] **Step 1:** `helm dependency build` in `oauth2-proxy/` and `keycloak-helm/`. For each chart and cloud run `helm template <rel> <chart> -f <chart>/values-<cloud>.yaml [--set keycloakx.database.hostname=db]` (same flags as `helm-charts.sh:911-1000`) into `/tmp/helm-baseline/<chart>-<cloud>.yaml`. Use release names `keycloak` and `oauth2-proxy`; reuse the exact same command in every later byte-identity check.
- [ ] **Step 2:** Write `vendor_theme_test.yaml` (`templates: [charts/keycloakx/templates/statefulset.yaml]`, `values: [../values-aws.yaml]`) and run `helm unittest keycloak-helm`.
- [ ] **Step 3:** If it cannot load subchart templates, drop that suite and create `keycloak-helm/tests/render-check.sh` (bash, shellcheck-clean, takes cloud and extra `--set` args, renders and greps for expected volume/mount/ConfigMap lines; exit non-zero on mismatch). Tasks 4-5 then use this script in place of subchart unittest assertions; parent-chart templates (`templates/*.yaml`) are still tested with unittest.
- [ ] **Step 4:** Commit: `EPMCDME-15168: Add helm-unittest bootstrap for keycloak-helm`.

### Task 2: Realm template: displayName and themes

**Files:**
- Modify: `oauth2-proxy/templates/keycloakrealm.yaml` (whole file, 12 lines)
- Create: `oauth2-proxy/tests/keycloakrealm_test.yaml`

**Interfaces:**
- Consumes: `.Values.realm` (may be absent), keys `displayName`, `themes.loginTheme`, `themes.emailTheme`.
- Produces: helper variable `$realm := .Values.realm | default dict` used again in Task 3.

**Test-first: yes — suite fails on: (a) no `realm` set renders loginTheme `codemie` and no `displayName`/`emailTheme`/`smtp` keys (`notExists`); (b) `realm.displayName: Acme` renders `spec.displayName: Acme`; (c) `realm.themes.emailTheme: acme` renders it; (d) `realm.themes.loginTheme: acme` overrides. Also the byte-identical check: `helm template` with each `values-<cloud>.yaml` diffed against `/tmp/helm-baseline/oauth2-proxy-<cloud>.yaml` must be empty.**

- [ ] **Step 1:** Write the suite (cases a-d) and run `helm unittest oauth2-proxy`; confirm (b)-(d) fail.
- [ ] **Step 2:** Edit the template: each optional field wrapped in `{{- with }}`/`if`; `loginTheme` is `default "codemie"`. Keep `name`, annotation, `keycloakRef`, `realmName` literal. Keep non-templated output text identical to the old file.
- [ ] **Step 3:** Run unittest (pass) and the three baseline diffs (empty).
- [ ] **Step 4:** Commit: `EPMCDME-15168: Parametrize KeycloakRealm displayName and themes`.

### Task 3: Realm template: optional smtp

**Files:**
- Modify: `oauth2-proxy/templates/keycloakrealm.yaml` (append smtp block after `themes`)
- Modify: `oauth2-proxy/tests/keycloakrealm_test.yaml`

**Interfaces:**
- Consumes: `$realm.smtp` per the VALUES CONTRACT table (`host`, `from`, `port`, `enableSSL`, `enableStartTLS`, `fromDisplayName`, `envelopeFrom`, `replyTo`, `replyToDisplayName`, `authentication.{username,password}`).
- Produces: `spec.smtp.connection.{host,port,enableSSL,enableStartTLS,authentication}` and `spec.smtp.template.{from,fromDisplayName,envelopeFrom,replyTo,replyToDisplayName}`.

**Test-first: yes — new cases fail until implemented: host+from render exact nesting; `enableSSL: false` still renders (use `hasKey`, not truthiness); port omitted when unset; host only -> `failedTemplate` with message containing "realm.smtp.host and realm.smtp.from"; `authentication.password.value` -> `failedTemplate` ("secretKeyRef or configMapKeyRef"); username without password -> `failedTemplate`; secretKeyRef password renders under `connection.authentication`; no smtp keys -> output equals Task 2 case (a).**

- [ ] **Step 1:** Add cases, run, confirm fail.
- [ ] **Step 2:** Implement with `fail` calls; `username` passed through via `toYaml`; password allowed shapes: `secretKeyRef` or `configMapKeyRef` only.
- [ ] **Step 3:** Run unittest and the three baseline diffs (still empty).
- [ ] **Step 4:** Commit: `EPMCDME-15168: Add optional SMTP block to KeycloakRealm`.

### Task 4: Child theme ConfigMap, helper and validation

**Files:**
- Create: `keycloak-helm/templates/_helpers.tpl`, `keycloak-helm/templates/child-theme-configmap.yaml`
- Create: `keycloak-helm/tests/child_theme_configmap_test.yaml`

**Interfaces:**
- Produces named templates (global across subcharts, so the keycloakx `tpl` can call them):
  - `keycloak-child-theme.cmName` takes `dict "ct" <childTheme map> "rel" <release name>`, returns `<rel>-child-theme-<first 8 hex of sha256 of toJson(name,data,binaryData)>`.
  - `keycloak-child-theme.items` takes `ct`, returns the `items:` list (`key`/`path`) from the key table; `fail` on unknown key, bad `img.` filename (regex `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$`), key in both maps.
  - `keycloak-child-theme.validate` fails on name not matching `^[a-z0-9-]+$` or in `codemie`/`base`/`keycloak`, empty name, and size over 400000 characters (sum of data and binaryData value lengths).
- ConfigMap renders only when `(.Values.keycloakx.childTheme | default dict).enabled`. It also `fail`s when `.Values.keycloakx.extraVolumes` or `.extraVolumeMounts` lacks the marker `keycloak-child-theme` (hook check).

**Test-first: yes — suite fails first: absent block and `enabled: false` -> `hasDocuments: count: 0`; enabled with one `data` and one `binaryData` key -> ConfigMap with those keys, name matches `-child-theme-[0-9a-f]{8}$`; changing a value or the name changes `metadata.name`; invalid names (`codemie`, `Acme`, empty), unknown key, duplicate key, bad img name, oversize (generated string of 400001 chars via `--set`), missing hook -> `failedTemplate` each. Values for passing cases include the hook marker via a test-local `extraVolumes`/`extraVolumeMounts` string.**

- [ ] **Step 1:** Write the suite and run; confirm all fail.
- [ ] **Step 2:** Implement helpers and ConfigMap template. Key-to-path table is exactly the spec's ConfigMap key naming table.
- [ ] **Step 3:** Run `helm unittest keycloak-helm`.
- [ ] **Step 4:** Commit: `EPMCDME-15168: Add child theme ConfigMap template and helpers`.

### Task 5: Volume and mount hook in the keycloak-helm values files

**Files:**
- Modify: `keycloak-helm/values-aws.yaml`, `values-azure.yaml`, `values-gcp.yaml`: `extraVolumeMounts` (line 76) and `extraVolumes` (line 80) strings, one added line each (`{{ include "keycloak-child-theme.volumeMount" . }}` and `...volume`).
- Modify: `keycloak-helm/templates/_helpers.tpl` (add the two hook helpers)
- Modify: `keycloak-helm/tests/` (new `child_theme_statefulset_test.yaml`, or `render-check.sh` cases if Task 1 chose fallback)

**Interfaces:**
- Consumes: Task 4 helpers. The hooks run in subchart context, so `.Values.childTheme` is the block; the release name comes from `.Release.Name`.
- Produces: `keycloak-child-theme.volume` (emits `- name: child-theme` with `configMap.name` and `items`, readOnly semantic via mount) and `keycloak-child-theme.volumeMount` (`mountPath: /opt/keycloak/themes/<name>`, `readOnly: true`); both emit nothing when disabled or absent. The hook line carries the literal marker `keycloak-child-theme` (the helper name provides it).

**Test-first: yes — fails first: with `enabled: true` the StatefulSet has volume `child-theme` referencing the hashed ConfigMap with `items` mapped, mount only at `/opt/keycloak/themes/<name>` with `readOnly: true`, no mount path `/opt/keycloak/themes` or `/opt/keycloak/themes/`, and vendor `theme` volume and mount still present; changing a data value changes the ConfigMap name in the pod template. Disabled/absent: `helm template` with each of the three values files is byte-identical to `/tmp/helm-baseline/keycloak-helm-<cloud>.yaml` (`diff` empty).**

- [ ] **Step 1:** Write StatefulSet assertions, run, confirm fail.
- [ ] **Step 2:** Add helpers and the hook lines to the three files (same position, same text; check with `diff` that the three files differ only where they differed before).
- [ ] **Step 3:** Run unittest and the three baseline diffs.
- [ ] **Step 4:** Commit: `EPMCDME-15168: Hook child theme volume into Keycloak statefulset`.

### Task 6: Default-off value blocks, comments, lint

**Files:**
- Modify: `oauth2-proxy/values-{aws,azure,gcp}.yaml` (add top-level `realm:` after `codemie:`, before `oauth2-proxy:`, line 7)
- Modify: `keycloak-helm/values-{aws,azure,gcp}.yaml` (add `childTheme:` under `keycloakx:`, near the theme example comment)

**Interfaces:**
- Produces: `realm: {displayName: "", themes: {loginTheme: codemie, emailTheme: ""}, smtp: {}}` and `keycloakx.childTheme: {enabled: false, name: "", data: {}, binaryData: {}}`, exactly as in the VALUES CONTRACT, each key commented (purpose, allowed shapes, the key naming table, password-by-ref only, `null` deletes a key, 400000 limit, SMTP ownership warning).

**Test-first: yes — byte-identical check fails if the new blocks alter output: `helm template` of all six chart/cloud combinations diffed against `/tmp/helm-baseline/*` must be empty; `helm lint` with each of the six values files must pass; per-cloud `diff` of the added blocks across clouds must be empty.**

- [ ] **Step 1:** Add blocks and comments; run the six diffs and six lints; run both unittest suites.
- [ ] **Step 2:** Commit: `EPMCDME-15168: Add default-off realm and child theme values`.

### Task 7: README section

**Files:**
- Modify: `README.md` (new section "White-label Keycloak theme")

**Test-first: no — documentation only; verify by reading that every value path in the section exists in the VALUES CONTRACT.**

- [ ] **Step 1:** Add the section: the contract tables (realm and childTheme), the apply order (Keycloak release first, proxy release second, `--reuse-values`, `key: null` to delete), the hook preflight, the size limit, the redeploy warning (`helm-charts.sh` has no `--reuse-values`; pass brand values again), release order (parent image before this chart), and the JAR/init-container alternative (not built here). Neutral names only. Then commit: `EPMCDME-15168: Document white-label Keycloak theme values`.

## Negative-constraint pass

- No chart version or image tag change: no task edits `Chart.yaml` or image tags (Task 5 touches only the two strings' hook lines).
- Do not override vendor `extraVolumes`/`extraInitContainers` strings: Task 5 only adds one line to two strings; `extraInitContainers` untouched; kit never sets them.
- No literal SMTP password: Task 3 fails on `value`.
- Not mounting on `themes/`: Task 5 asserts exact path.
- Nothing rendered when unset (`emailTheme`, `smtp`, `displayName`): Tasks 2, 3, 6 byte-identity.
- No `helm-charts.sh`, sibling-chart, or CI changes: none planned.
