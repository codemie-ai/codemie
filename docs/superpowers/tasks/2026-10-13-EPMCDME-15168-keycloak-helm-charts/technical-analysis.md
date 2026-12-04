# Technical Research

**Task**: keycloak realm theme helm
**Generated**: 2026-10-13
**Research path**: filesystem

---

## 1. Original Context

Story 3 SLICE 2 of 3 (realm themes and theme delivery in the Helm charts) of white-label feature EPMCDME-15168. Code repo: /Users/Anton_Katsapau/codemie/jbb/codemie-helm-charts (branch EPMCDME-15168_white-label-theming, from main). READ first: the slice-1 CONTRACT in /Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-surfaces/spec.md (exact brand.* theme.properties keys, the child theme file tree and flat unique filenames, the email theme, the realm fields slices 2/3 must set) and the earlier research /Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-surfaces/technical-analysis.md (verify its helm-charts claims against the real files, do not copy), plus requirements /Users/Anton_Katsapau/codemie/jbb/jira/story-3/story-3.md (AC5 apply-theme delivers the child theme and switches the realm in one command through the Helm releases and the operator-managed KeycloakRealm so a later reconcile does not revert it; AC6 --render-only). Research questions for THIS repo: (1) oauth2-proxy/templates/keycloakrealm.yaml: exact current content, how spec.themes is set (hard-coded loginTheme: codemie), whether emailTheme and SMTP/sender can be expressed - check keycloak-operator-helm in this repo for a vendored CRD/version (EPAM keycloak-operator 1.34.0 claimed) or any other evidence of the CRD schema (spec.smtp? spec.themes.emailTheme?); say clearly what is verified vs unverified; (2) oauth2-proxy values-aws/azure/gcp.yaml structure and where a themes: block would go with vendor defaults unchanged; (3) keycloak-helm: Chart.yaml, values-*.yaml, templates (shared-db-init-job.yaml), the keycloakx dependency (version, values nested under keycloakx:), how the vendor theme jar is delivered today (extraInitContainers, extraVolumes emptyDir, mount at /opt/keycloak/providers), exactly which values are multi-line strings and what --reuse-values does to them; (4) options to deliver the child theme: ConfigMap directory mounted under /opt/keycloak/themes/<name> (nested dirs need items path mapping or several ConfigMaps; 1 MiB cap; binaryData for PNG/logo; restart via checksum annotation) vs a customer-built JAR in a registry image copied by an init container (as the vendor theme does); recommend one as default and justify, check the keycloakx chart's support for extraVolumes/extraVolumeMounts/podAnnotations; (5) how the UI/API charts in this repo already take the brand values (codemie-ui and codemie-api folders, what the apply-theme kit renders today: values-codemie-ui.brand.yaml / values-codemie.brand.yaml and the checksum/brand annotation) so the Keycloak values can follow the same idempotent, --reuse-values-safe pattern; (6) tooling: helm lint/template work offline? is the keycloakx dependency vendored or does helm dependency build need network; helm unittest is installed; shellcheck/pre-commit hooks; per-cloud values must be kept in step; (7) risks incl. the public docs repo (nothing internal in the kit later) and the release order (parent jar before child).

---

## 2. Codebase Findings

### Existing Implementations

`/Users/Anton_Katsapau/codemie/jbb/codemie-helm-charts` (git, branch EPMCDME-15168_white-label-theming, clean). Top level: one folder per chart, `helm-charts.sh` (deploy driver), `Makefile`, `.pre-commit-config.yaml`, `.ai-run/sdlc-factory/doctor.json` only. No AGENTS.md, no chart tests dir.

**oauth2-proxy** (`Chart.yaml` v10.6.1, depends on `oauth2-proxy` 10.6.1 from oauth2-proxy.github.io). `templates/` holds `keycloak.yaml`, `keycloakclient*.yaml`, `keycloakclientscope*.yaml`, `keycloakrealm.yaml`, two `keycloakrealmrole-*.yaml`. The realm resource, full and exact (VERIFIED, no Go templating at all):

```yaml
apiVersion: v1.edp.epam.com/v1
kind: KeycloakRealm
metadata:
  name: codemie-prod
  annotations:
    edp.epam.com/preserve-resources-on-deletion: "true"
spec:
  keycloakRef: {kind: Keycloak, name: keycloak}
  realmName: codemie-prod
  themes:
    loginTheme: codemie
```

So `spec.themes.loginTheme` is hard-coded. No `displayName`, `emailTheme`, or `smtp` today. `grep -ri "smtp\|emailTheme"` over the repo: no hit.

**oauth2-proxy values** (`values-aws|azure|gcp.yaml`): top-level `keycloak:` (secret, url), `codemie:` (url), then the `oauth2-proxy:` subchart block (config, ingress, extraVolumes). No `themes:` or `realm:` key today. The chart's own templates read `.Values.keycloak.*` and `.Values.codemie.*`, so a new top-level block (e.g. `realm:`) sits beside them, outside `oauth2-proxy:`. aws vs gcp differ only in ingress class lines (`diff` checked); azure not diffed in detail.

**keycloak-helm** (`Chart.yaml` v7.1.9, appVersion 26.5.6, one dependency `keycloakx` 7.1.9 from codecentric). `templates/shared-db-init-job.yaml` is a pre-install/pre-upgrade hook Job gated on `.Values.sharedDatabaseInstance.enabled`. Values files nest everything under `keycloakx:` (top-level siblings: `sharedDatabaseInstance`).

Vendor theme delivery today (VERIFIED, `values-aws.yaml`, comment "Example how to add custom theme to Keycloak"): three multi-line `|` string values under `keycloakx:`:
- `extraInitContainers`: container `theme-provider`, image `codemie/codemie-keycloak-theme:2.50.0`, runs `cp -R /opt/keycloak-theme/* /keycloak-theme`, mounts volume `theme`.
- `extraVolumeMounts`: `theme` at `/opt/keycloak/providers/`.
- `extraVolumes`: `theme` as `emptyDir: {}`.
Also multi-line strings: `extraEnv` (KC_HOSTNAME etc., uses `tpl`). All three cloud files carry the same theme block (azure differs by `relativePath: "/keycloak"` and a fixed hostname; gcp by ingress class/TLS comments). `kc.sh start` is used (no `--optimized`), so providers are picked up at startup.

**keycloak-operator-helm**: `Chart.yaml` only wraps `keycloak-operator` 1.34.0 from epam.github.io/edp-helm-charts; `values.yaml` has two keys (`clusterReconciliationEnabled: true`, `enableWebhooks: false`). `helm-charts.sh:816-851` deploys it, then Keycloak (`:911-951`, `helm upgrade --install keycloak keycloak-helm/. --values keycloak-helm/values-<cloud>.yaml --set keycloakx.database.hostname=...`), then oauth2-proxy (`:957-1000`, `--values oauth2-proxy/values-<cloud>.yaml`). All use `--dependency-update`.

**codemie-ui / codemie-api folders**: only `values-aws|azure|gcp.yaml` each. They configure the registry chart (`${helm_chart_registry}/codemie-ui`, `/codemie`). `grep -ri brand` in this repo: NO hit. So the brand support lives in the UI chart in `codemie-ui/deploy-templates/` (see below), not here.

### Architecture and Layers Affected

Helm layer only: oauth2-proxy chart (KeycloakRealm CR, operator-managed), keycloak-helm chart (StatefulSet via keycloakx, theme delivery), per-cloud values. The CR is reconciled by the EPAM operator; the operator writes it to Keycloak. Because the CR is part of the oauth2-proxy Helm release, a value change there survives `helm upgrade` (a `kubectl patch` would not; matches the earlier analysis).

### Integration Points

- Slice 1 CONTRACT (spec.md l.26-61): child name `[a-z0-9-]+`, not `codemie`; realm `loginTheme` and `emailTheme` equal it; tree `login/theme.properties`, `login/resources/css/brand.css`, `login/resources/img/<files>`, `email/theme.properties`, `email/messages/messages_en.properties` (optional); UTF-8; no `${ < > "` in values. Realm fields: `displayName` = `product.name`; `smtpServer.fromDisplayName` = `email.senderName`; `loginTheme`, `emailTheme` = child. Parent `codemie` jar must stay installed. Spec says ConfigMap delivery needs `items` path mapping and stays under 1 MiB.
- Kit (docs repo, public) will later render the values these charts take. Kit files seen: `docs/docs/admin/configuration/white-label/kit/{apply-theme,tests,theme-package.schema.json,...}`.
- Brand pattern in the UI chart (`codemie-ui/deploy-templates/values.yaml:141-160`, `templates/deployment.yaml`): `brand.enabled` (default false), `brand.product`, `brand.assets`, `brand.brandCssContent` (multi-line string), base64 `*Data` fields for ConfigMap `binaryData`, `brand.podAnnotations: {checksum/brand: ""}` merged into pod annotations only when enabled. Tests: helm-unittest in `deploy-templates/tests/` (`deployment_brand_test.yaml`, `configmap_brand_assets_test.yaml`, snapshots). The kit renders `values-codemie-ui.brand.yaml` / `values-codemie.brand.yaml` and applies them with `helm upgrade --reuse-values` (kit not re-read this run; from earlier analysis).

### Patterns and Conventions

- Disabled-by-default value block with an `enabled` flag; checksum annotation drives rollout; binary data as base64 values.
- Per-cloud files repeat shared blocks (theme block duplicated in all three keycloak-helm files); `CLAUDE.md` rule: keep the three in step.
- Values with `%%DOMAIN%%` placeholders replaced by the deploy script; `tpl` is used inside multi-line strings.

---

## 3. Documentation Findings

### Guides and Architecture Docs
No guides found (`.ai-run/` holds only `doctor.json`). Conventions derived from code. README lists charts only. Workspace `CLAUDE.md` rules apply: commit subject `EPMCDME-XXXX: Description`, hooks, no chart version or image tag changes unless the task asks, `docs` repo is public.

### Architectural Decisions
None recorded in this repo. Inline comment: image tag 26.5.6 is a CVE remediation "subject to remove on further Chart version upgrades".

### Derived Conventions
Theme parent JAR comes from an init-container image; Keycloak chart values are strings that are `tpl`-rendered.

---

## 4. Testing Landscape

### Existing Coverage
None in this repo (no `tests/` dirs, no CI file seen at top level). The only chart tests in the story are in `codemie-ui/deploy-templates/tests/`.

### Testing Framework and Patterns
`helm unittest` plugin 1.2.0 is installed (Helm v4.1.3). Pre-commit: pre-commit-hooks v6.0.0 (merge conflict, EOF fixer, trailing whitespace except README, BOM, LF line endings, case conflict) and jumanjihouse shellcheck 3.0.0 `--severity=warning`; gitleaks per workspace rule (needs Docker). Shellcheck only matters if `helm-charts.sh` changes.

### Coverage Gaps
Everything this slice adds. `keycloakrealm.yaml` has no test; a `tests/` folder in `oauth2-proxy/` and `keycloak-helm/` would be new.

---

## 5. Configuration and Environment

### Environment Variables
None for theme. `helm-charts.sh` uses `KEYCLOAK_POSTGRES_DATABASE_*` only.

### Configuration Files
`keycloak-helm/values-<cloud>.yaml`, `oauth2-proxy/values-<cloud>.yaml`, `keycloak-operator-helm/values.yaml`.

### Feature Flags and Deployment Concerns

**Tooling (VERIFIED this run):** neither dependency is vendored (`.gitignore` excludes `**/charts/*.tgz` and `Chart.lock`; no `charts/` dir). `helm dependency build` needs network: it worked here (`helm pull keycloakx --version 7.1.9` ok), and `helm lint . -f values-aws.yaml` on a copy passed after the build. `helm template`/`lint`/`unittest` therefore need a one-time dependency build; offline only with a pre-filled cache. Helm repos listed locally do not include codecentric or oauth2-proxy (added on pull via `--repo`).

**keycloakx 7.1.9 (VERIFIED from the pulled chart):** `extraVolumes`, `extraVolumeMounts`, `extraInitContainers` are strings, each emitted with `tpl . $ | nindent` (so they can contain `{{ }}`). `podAnnotations` is a map; values are `tpl`-rendered and quoted, and land in the StatefulSet pod template next to `checksum/config-startup` and `checksum/secrets`. `statefulsetAnnotations` also exists. `volumeClaimTemplates` exists. Nothing in the chart can ship extra ConfigMaps; those must be templates in `keycloak-helm/templates/`.

**--reuse-values:** a string value is replaced as a whole, so a child entry in `extraVolumes`, `extraVolumeMounts` or `extraInitContainers` cannot be merged into the vendor entry; a release-wide `--reuse-values` with a new `extraVolumes` string would drop the vendor `theme` emptyDir and break the parent. Maps (`podAnnotations`, a new `childTheme:` block) merge key by key. Hence the child delivery should be driven by a new map block that the chart's own templates consume, not by overriding those three strings. Also: with `--reuse-values`, new defaults added to `values.yaml` of a chart are not applied to existing releases unless the kit passes them; the block must therefore be safe when absent (guard with `default`/`if`).

**Operator CRD (VERIFIED this run):** I pulled `keycloak-operator` 1.34.0 from epam.github.io/edp-helm-charts/stable into /tmp (repo untouched) and read `crds/v1.edp.epam.com_keycloakrealms.yaml` (kind `KeycloakRealm`, served and storage version v1). Fields found: `spec.displayName` (l.74); `spec.themes` (l.469) with `accountTheme`, `emailTheme` (l.483), `loginTheme` (l.496); `spec.smtp` (l.323, nullable) with `connection` (`host`, `port`, `enableSSL`, `enableStartTLS`, `authentication` incl. `password`) and sender fields `from`, `fromDisplayName` (l.451), `envelopeFrom`, `replyTo`, `replyToDisplayName`. The earlier analysis claim "SMTP unverifiable" is therefore resolved: the CR can express emailTheme, displayName and the sender display name. Not read: the exact nesting of `from`/`fromDisplayName` under `smtp` (assumed under `smtp.connection` siblings; read l.323-470 before templating), which fields are required, and how the operator treats `password` (secret ref vs literal).

---

## 6. Risk Indicators

- SMTP shape: CRD has `spec.smtp` (nullable) but a sender-only block may be rejected if `connection.host`/`port` are required, and the realm may lose current SMTP settings if `smtp` is rendered partially. Speculative: render `smtp` only when the kit sets a sender and the install has no other SMTP config; check required fields in the CRD (l.323-470) first.
- Operator upgrades the live `Keycloak` CR to v1.34.0 behaviour: empty `emailTheme` must not be rendered when the child is unset, else the realm field may be reset to empty. Speculative: render `emailTheme` only when set.
- `--reuse-values` and multi-line strings (above): overriding `extraVolumes`/`extraVolumeMounts`/`extraInitContainers` for the child would delete the vendor parent delivery. Speculative: keep the strings for the parent; add child volumes through a chart template or a `tpl` helper that appends to them.
- ConfigMap delivery: flat keys only, nested tree needs `items` with `path:` per file or one ConfigMap per directory; 1 MiB total for ConfigMap data (base64 `binaryData` counts about 1.33x); Kubernetes updates mounted files without a pod restart, but Keycloak caches themes, so a checksum annotation on the pod is needed. `subPath` mounts do not update. Mounting a ConfigMap at `/opt/keycloak/themes/<name>` is read-only; fine for Keycloak. Mounted over a path under `/opt/keycloak/themes/` the built-in themes stay in place only if the mount is on the child sub-directory, not on `themes/`.
- Release order: parent jar (`codemie-keycloak-theme` image with the slice-1 brand-aware bundle and email theme) must be released and the tag in the three values files must be bumped before a child theme references `parent=codemie`. A child on the old parent would render the vendor look or the old fallback. Image tag change is outside this repo's rule unless the task asks.
- Per-cloud drift: three files each in `keycloak-helm` and `oauth2-proxy`; the Azure file already differs (path `/keycloak`, host).
- Dependency build needs network; CI/offline lint will fail without it. No CI config in repo to check.
- Public docs repo: the kit later renders values for these charts. Nothing internal may be copied in (registry names such as `europe-west3-docker.pkg.dev/or2-msq-...` appear in `codemie-ui/values-*.yaml`; chart defaults must stay neutral).
- Shared DB and the Keycloak StatefulSet: a theme change restarts the single replica (`replicas: 1`): short login outage. Not otherwise risky.
- Cross-repo: no harness or SDK identifier involved (not grepped in sdk/harness this run).

---

## 7. Summary for Complexity Assessment

Slice 2 touches two small Helm charts only: `oauth2-proxy` (one 12-line CR template, three values files) and `keycloak-helm` (one hook template, three values files, a keycloakx 7.1.9 wrapper). Expected surface is small: a parametrised `keycloakrealm.yaml`, one or two new templates in `keycloak-helm/templates/` (child theme ConfigMap(s)), new default-off value blocks in six values files, and new helm-unittest suites (no existing ones in this repo). No application code. The existing pattern to follow is the UI chart's `brand` block: `enabled` flag, base64 data, `checksum/brand`-style pod annotation, safe when absent under `--reuse-values`.

Novelty is moderate. The CRD schema is now verified (emailTheme, displayName, smtp.fromDisplayName exist); the remaining unknown is the required fields of `smtp`. The delivery choice has a clear lean (see recommendation below). keycloakx 7.1.9 was verified: all three extra* values are `tpl`-rendered strings; `podAnnotations` is a map with `tpl`-rendered values; it ships no way to add ConfigMaps. Helm 4.1.3 and the unittest plugin are present, but charts need `helm dependency build` over the network.

Recommendation (design input, not a finding): default delivery is a ConfigMap-based directory, rendered by a template in `keycloak-helm` from a new map block, mounted at `/opt/keycloak/themes/<name>` on the keycloakx container, with a pod annotation `checksum/...` for restart. Reasons: the kit can render it without a registry or image build (the story wants one command, no image); values stay maps so `--reuse-values` is safe; it respects the child-has-no-code design. Limit: 1 MiB and the flat-filename contract; the JAR/init-container route (as the vendor theme) stays as the documented alternative for large assets (backgrounds) because it removes the size cap but needs a customer registry and image build and an `extraInitContainers` string merge.

---

## 8. External References

None named by the task outside the repos. Read as sources: slice-1 `spec.md` (CONTRACT quoted in Section 2), earlier `technical-analysis.md` (helm-charts claims checked against files: realm content, 1.34.0 pin, keycloakx 7.1.9, three multi-line strings, "no smtp in the repo" all confirmed; the claim that `values-aws.yaml:60-82` holds the theme is confirmed in substance), and `jira/story-3/story-3.md` (AC5/AC6 summarised in the earlier analysis). The kit source in the docs repo was not re-read.
