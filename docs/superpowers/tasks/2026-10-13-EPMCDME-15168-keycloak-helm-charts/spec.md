# Spec: Keycloak surfaces, slice 2 of 3 (codemie-helm-charts)

Repo `codemie-helm-charts`, branch `EPMCDME-15168_white-label-theming`. Slice 1 CONTRACT (child theme tree, `brand.*` keys): `codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-keycloak-surfaces/spec.md`. Slice 3 (docs kit `apply-theme`) renders values for the names in the VALUES CONTRACT below, and only those.

## Goal

1. `oauth2-proxy` chart: make `templates/keycloakrealm.yaml` take `displayName`, `loginTheme`, `emailTheme` and an optional `smtp` from values.
2. `keycloak-helm` chart: deliver a child login+email theme from a ConfigMap, next to the vendor `codemie` parent theme.
3. First helm-unittest suites in this repo.

## Verified facts (CRD keycloak-operator 1.34.0, `crds/v1.edp.epam.com_keycloakrealms.yaml`)

- `spec.displayName` (string); `spec.themes.{accountTheme,emailTheme,loginTheme}` (nullable strings).
- `spec.smtp` is nullable, but when present it **requires** `connection` and `template`. `connection.host` is required (`port` default 25, `enableSSL`, `enableStartTLS` optional). `template.from` is required. The sender fields `fromDisplayName`, `envelopeFrom`, `replyTo`, `replyToDisplayName` live under `smtp.template`, **not** directly under `smtp`. So the sender name cannot be set alone: it needs host and from.
- `connection.authentication` is optional, but if present needs both `username` and `password`. Each takes `secretKeyRef`, `configMapKeyRef` or (`username`/`password`) `value`.
- Not verifiable from the CRD: whether the operator clears realm SMTP when `spec.smtp` is absent. So the chart renders `smtp` and `emailTheme` only when set.
- keycloakx 7.1.9: `extraVolumes`, `extraVolumeMounts`, `extraInitContainers` are strings rendered with `tpl`; `podAnnotations` is a map. The chart has no way to ship a ConfigMap. `values.schema.json` does not reject unknown top-level keys.

## Decisions

1. **Realm values live in a new top-level `realm:` block** of `oauth2-proxy`. The chart has no `values.yaml`, so defaults come from the template (`default`, `hasKey`), which keeps it safe under `--reuse-values`.
2. **Byte-identical default.** With no new value set, the template renders exactly today's file: `loginTheme: codemie`, no `displayName`, `emailTheme`, `smtp`. `loginTheme` defaults to `codemie` when unset.
3. **SMTP sender (resolved).** `smtp` renders only when `realm.smtp.host` and `realm.smtp.from` are both set. Only one of them set: the template calls `fail` with a clear message. Sender name is therefore applied only together with a full SMTP connection. Rendering `smtp` makes the CR the owner of the whole realm SMTP config and overwrites any admin-console setting. This is opt-in and documented. When the customer gives no SMTP connection, the kit must not set `fromDisplayName` and must tell the user it was not applied.
4. **Password handling.** The chart never takes a literal password. `authentication.password` must be a `secretKeyRef` or `configMapKeyRef`; a `value` key makes the template `fail`. `username` is passed through as given.
5. **Sender name source** is `email.senderName` of the package, set by the kit into `realm.smtp.fromDisplayName`. `displayName` = `product.name`.
6. **Default delivery = ConfigMap** (no registry, no image build, map values merge under `--reuse-values`). The JAR/init-container route is the documented alternative for assets over the size cap. It is not built here.
7. **Hook, not override.** The vendor `extraInitContainers`/`extraVolumes`/`extraVolumeMounts` strings keep their vendor content. Each of `extraVolumes` and `extraVolumeMounts` gets one added `tpl` line that includes a named template from `keycloak-helm/templates/_helpers.tpl`. The helper emits nothing when the block is disabled or absent. The kit never sets these strings. Existing installs get the hook through the normal chart deploy (`helm-charts.sh` does not use `--reuse-values`). The chart template `fails` when `childTheme.enabled` is true but the stored strings lack the hook, so a missing hook can never pass silently.
8. **Restart trigger.** The ConfigMap name carries a hash of its content (`<release>-child-theme-<8 hex>`), and the volume references it. A content change changes the pod template and rolls the StatefulSet. This replaces a `checksum/...` pod annotation: an annotation would have to be a stored `podAnnotations` entry that is always present and would restart existing pods once with the block off. The name hash has zero footprint when disabled.
9. **No chart version or image tag change.** Release owner bumps versions at release. The vendor parent image must already hold the slice-1 bundle (release order: parent image, then this chart).

## VALUES CONTRACT (for slice 3)

### oauth2-proxy (`realm:`, top level, beside `keycloak:`)

| Path | Type | Default | Rendered to |
|---|---|---|---|
| `realm.displayName` | string | `""` (omit) | `spec.displayName` |
| `realm.themes.loginTheme` | string | `codemie` | `spec.themes.loginTheme` |
| `realm.themes.emailTheme` | string | `""` (omit) | `spec.themes.emailTheme` |
| `realm.smtp.host`, `.from` | string | `""` | `smtp.connection.host`, `smtp.template.from` (both or none) |
| `realm.smtp.port` | int | unset (CRD default 25) | `smtp.connection.port` |
| `realm.smtp.enableSSL`, `.enableStartTLS` | bool | unset (omit) | `smtp.connection.*` |
| `realm.smtp.fromDisplayName`, `.envelopeFrom`, `.replyTo`, `.replyToDisplayName` | string | omit if empty | `smtp.template.*` |
| `realm.smtp.authentication.{username,password}` | object (CRD ref shapes) | omit | `smtp.connection.authentication` (both or none; password by ref only) |

Empty string means unset. `realm.smtp` default is `{}`. Realm name and `keycloakRef` stay hard-coded.

### keycloak-helm (`keycloakx.childTheme:`, under the existing `keycloakx:` key, so the subchart hook can read it as `.Values.childTheme`)

| Path | Type | Default |
|---|---|---|
| `keycloakx.childTheme.enabled` | bool | `false` |
| `keycloakx.childTheme.name` | string | `""`; must match `[a-z0-9-]+`, not `codemie`, `base`, `keycloak`; else `fail` |
| `keycloakx.childTheme.data` | map key to UTF-8 text | `{}` |
| `keycloakx.childTheme.binaryData` | map key to base64 text | `{}` |

**ConfigMap key naming** (flat, ConfigMap-legal; the template maps key to path with `items`; an unknown key makes the template `fail`):

| Key | Mounted path under `/opt/keycloak/themes/<name>/` |
|---|---|
| `login.theme.properties` | `login/theme.properties` |
| `login.brand.css` | `login/resources/css/brand.css` |
| `img.<file>` | `login/resources/img/<file>` (`<file>` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$`) |
| `email.theme.properties` | `email/theme.properties` |
| `email.messages_en.properties` | `email/messages/messages_en.properties` |

Text files go in `data`; images (PNG, ICO) in `binaryData`; SVG may use either. One key in both maps makes the template `fail`.

**How apply-theme sets them** (idempotent, `--reuse-values`, release names and chart refs are kit parameters):

1. Keycloak release first: `helm upgrade <kc-release> <chart> --reuse-values -f <keycloak.brand.yaml> --wait`, with file content `keycloakx: {childTheme: {...}}`. Maps merge key by key, so a key removed from the package must be sent as `key: null` to delete it.
2. Then, after the rollout, the proxy release: `helm upgrade <proxy-release> <chart> --reuse-values -f <realm.brand.yaml>` with `realm: {...}`. The operator reconciles the CR. The values live in the Helm release, so a later reconcile does not revert them.
3. Preflight the kit must run: `helm get values <kc-release> -o json` shows both `extraVolumes` and `extraVolumeMounts` containing the marker `keycloak-child-theme` (the hook). If not, tell the user to run the normal chart deploy once.
4. Size: sum of `data` plus `binaryData` string lengths must stay under **400000** characters (chart `fail`s above it; the Helm release Secret also stores values and manifest, 1 MiB cap). The plan may lower this after measuring. Larger assets use the JAR route.
5. Restart: a content change rolls the single Keycloak replica (short login outage). A realm change does not restart anything.

**Redeploy warning.** `helm-charts.sh` deploys without `--reuse-values`, so a routine full deploy resets the brand to the per-cloud defaults. The brand values files must be passed again (or apply-theme re-run). Documented; changing `helm-charts.sh` is a non-goal.

## Requirements

- New value blocks appear default-off in all three `values-<cloud>.yaml` of both charts, identical across clouds (azure keeps its own `relativePath` and host differences). The two hook lines are added to the three `keycloak-helm` files.
- ConfigMap mounted `readOnly` only at `/opt/keycloak/themes/<name>`, never at `themes/`. Parent `codemie` stays through the existing `theme` emptyDir at `/opt/keycloak/providers/`.
- Tests: `oauth2-proxy/tests/` and `keycloak-helm/tests/` (helm-unittest; needs a one-time `helm dependency build`, network).
- Docs: values-file comments for every new key, and a short root `README.md` section (the sub-charts have no README) with the contract, the redeploy warning and the JAR alternative.

## Acceptance criteria

1. No new value set: `oauth2-proxy` KeycloakRealm output is byte-identical to `main` (checked by diff against the old static file, and by a unittest).
2. Realm renders `displayName`, `loginTheme`, `emailTheme` when set; `emailTheme` and `smtp` are absent when unset.
3. `smtp` renders the exact CRD nesting (`connection`, `template`); host without from (or reverse), a literal password, or half an authentication block fails with a clear message.
4. `childTheme.enabled=false` or block absent: no ConfigMap, StatefulSet volumes and mounts equal `main` semantically (works under `--reuse-values` with the block missing).
5. Enabled: one ConfigMap with the given `data`/`binaryData`; volume `items` map every key to its path from the table; mount only at `/opt/keycloak/themes/<name>`, read-only; vendor `theme` volume and mount still present.
6. Changing any value in `data`, `binaryData` or `name` changes the ConfigMap name and so the pod template.
7. Invalid name, unknown key, duplicate key in both maps, oversize, or missing hook make the template fail.
8. `helm lint` passes with each of the six values files; pre-commit hooks pass; no internal names in new defaults.

## Non-goals

- Chart version bumps, image tag changes, the `codemie-keycloak-theme` image or its release.
- `helm-charts.sh`, `codemie-ui`, `codemie` chart folders, `keycloak-operator-helm`, other CRs in `oauth2-proxy/templates`.
- Account or admin-console theme, more locales, a JAR/init-container delivery for child themes (documented only).
- Managing SMTP when the customer gives no connection; literal SMTP passwords; creating secrets.
- The kit, schema and docs pages (slice 3).
- CI configuration.
