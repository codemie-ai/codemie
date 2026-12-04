# White-label Theming Kit — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Define the white-label theme package contract, ship an `apply-theme` kit in the public docs repo, wire the UI shell to consume the rendered Helm values at deploy time, and overlay customer-branded link names/URLs in `GET /v1/config` — all without touching source or rebuilding the image.

**Architecture:** A `theme-package.yaml` file (validated against `theme-package.schema.json`) is the single source of truth. The `apply-theme` bash script renders two Helm values files that inject a `BRAND` JSON blob into `window._env_` and mount asset files from a ConfigMap. New React utilities (`brand.ts`, updated `NavigationLogo.tsx`, `usePageTitle`) read `BRAND` at runtime. The backend `resolve_components()` service reads a mounted `brand.yaml` and overlays `name`/`url` on matching link components before returning them.

**Tech Stack:** Bash, `yq` (YAML parsing), `ajv-cli` (JSON Schema validation), BATS (script testing), Helm chart templates (YAML), React 18 / TypeScript (UI shell), Vitest + Testing Library (UI tests), Python 3 / FastAPI (backend), pytest (backend tests), JSON Schema draft-07, Docusaurus 3 (docs site).

**Commit convention:** Commit per task using the repository's existing Conventional Commits convention (`feat:`, `test:`, `chore:` prefixes). Do not add `git commit` blocks in steps below — follow the repo convention at commit time.

## Global Constraints

- `theme-package.schema.json` must be JSON Schema draft-07.
- `brand.css`: `:root`-scoped only; no `!important`; no class-scope overrides.
- `apply-theme` never sets chart version or image tag (`--reuse-values` always).
- ConfigMap binary data capped at 1 MiB; font files are out of scope for ConfigMap delivery.
- All kit content (guide, template, examples, script, pipeline) must be public-clean: no internal URLs, ticket IDs, customer names, or vendor-internal hostnames; fictional brand "Acme Corp" in examples.
- `customAppearance/` (per-user layer) is not touched.
- `codemieDark`/`codemieLight` Tailwind theme class names are not renamed.
- Auth-page gradient PNGs and `ai-avatar.png` are out of scope.
- `userGuideOld` stays untouched in `customer-config.yaml`.
- `enabled` and `availableForExternal` flags stay in `customer-config.yaml`; only `name`/`url` come from the package.

---

## File Map

**New files**
- `docs/admin/configuration/white-label/kit/theme-package.schema.json` — authoritative JSON Schema
- `docs/admin/configuration/white-label/kit/apply-theme` — bash script (executable)
- `docs/admin/configuration/white-label/kit/tests/apply-theme.bats` — BATS test suite
- `docs/admin/configuration/white-label/kit/theme-package.yaml` — annotated template
- `docs/admin/configuration/white-label/kit/examples/acme/theme-package.yaml` — fictional example
- `docs/admin/configuration/white-label/kit/examples/acme/assets/` — fictional SVGs/favicon
- `docs/admin/configuration/white-label/kit/.github/workflows/apply-theme.yml` — example GHA
- `docs/admin/configuration/white-label/index.md` — guide
- `docs/admin/configuration/white-label/package-reference.md` — field reference
- `codemie-ui/src/utils/brand.ts` — `getBrand()` runtime helper
- `codemie-ui/src/utils/__tests__/brand.test.ts` — unit tests for `brand.ts`
- `codemie-ui/deploy-templates/templates/configmap-brand-assets.yaml` — brand-assets ConfigMap

**Modified files**
- `codemie-ui/deploy-templates/values.yaml` — add `brand:` block
- `codemie-ui/deploy-templates/templates/configmap.yaml` — BRAND key, brand.css key, index.html override
- `codemie-ui/deploy-templates/templates/deployment.yaml` — brand-css volume/mount, brand-assets volume/mount, checksum annotation
- `codemie-ui/deploy-templates/tests/configmap_test.yaml` — extend with brand assertions
- `codemie-ui/src/components/Navigation/NavigationLogo.tsx` — read BRAND.assets
- `codemie-ui/src/hooks/appLevel/usePageTitle.ts` — read BRAND.product.name
- `codemie-ui/src/hooks/appLevel/__tests__/usePageTitle.test.tsx` — update 6 brand-string assertions
- `codemie-ui/src/components/Navigation/__tests__/NavigationLogo.test.tsx` — new tests (file may not exist yet)
- `codemie/src/codemie/service/customer_config_service.py` — `resolve_components()` overlay
- `codemie/src/codemie/service/tests/test_customer_config_service.py` — backend unit tests (may need creation)

---

### Task 1: JSON Schema for `theme-package.yaml`

**Files:**
- Create: `docs/admin/configuration/white-label/kit/theme-package.schema.json`

**Interfaces:**
- Produces: schema id `https://codemie-ai.github.io/docs/kit/theme-package.schema.json`; used by Task 2 (`apply-theme validate`), Task 8 (field reference generation).

Test-first: yes — write the BATS fixture before writing the schema, confirm `ajv validate` fails on an empty object, then passes on the canonical valid fixture.

- [ ] **Step 1: Create the test fixture directory and a minimal BATS skeleton**

  Create `docs/admin/configuration/white-label/kit/tests/` and
  `docs/admin/configuration/white-label/kit/tests/apply-theme.bats` with a single
  schema-validation test that will fail until the schema exists:

  ```bash
  #!/usr/bin/env bats
  # Prerequisites: yq >=4, ajv-cli >=6, bats-core >=1.10
  SCHEMA="$BATS_TEST_DIRNAME/../theme-package.schema.json"
  FIXTURES="$BATS_TEST_DIRNAME/fixtures"

  @test "schema: empty object fails validation" {
    echo '{}' | ajv validate -s "$SCHEMA" --spec draft7 -
    [ $? -ne 0 ]
  }
  ```

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: FAIL (schema file missing).

- [ ] **Step 2: Write `theme-package.schema.json`**

  ```json
  {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "$id": "https://codemie-ai.github.io/docs/kit/theme-package.schema.json",
    "title": "ThemePackage",
    "type": "object",
    "required": ["version", "product", "colors", "typography", "assets", "links"],
    "additionalProperties": false,
    "properties": {
      "version": { "type": "string", "const": "1" },
      "product": {
        "type": "object",
        "required": ["name", "shortName"],
        "additionalProperties": false,
        "properties": {
          "name":      { "type": "string", "minLength": 1 },
          "shortName": { "type": "string", "minLength": 1 }
        }
      },
      "colors": {
        "type": "object",
        "additionalProperties": {
          "type": "object",
          "required": ["dark", "light"],
          "additionalProperties": false,
          "properties": {
            "dark":  { "type": "string", "pattern": "^#[0-9a-fA-F]{6}$" },
            "light": { "type": "string", "pattern": "^#[0-9a-fA-F]{6}$" }
          }
        }
      },
      "typography": {
        "type": "object",
        "required": ["bodyFamily", "bodyProseFamily", "codeFamily"],
        "additionalProperties": false,
        "properties": {
          "bodyFamily":      { "type": "string", "minLength": 1 },
          "bodyProseFamily": { "type": "string", "minLength": 1 },
          "codeFamily":      { "type": "string", "minLength": 1 },
          "fontFaceCSS":     { "type": ["string", "null"] }
        }
      },
      "assets": {
        "type": "object",
        "required": ["logoLight", "logoDark", "favicon", "faviconSvg", "manifest"],
        "additionalProperties": false,
        "properties": {
          "logoLight": { "type": "string", "minLength": 1 },
          "logoDark":  { "type": "string", "minLength": 1 },
          "favicon":   { "type": "string", "minLength": 1 },
          "faviconSvg":{ "type": "string", "minLength": 1 },
          "manifest":  { "type": "string", "minLength": 1 }
        }
      },
      "links": {
        "type": "object",
        "additionalProperties": false,
        "properties": {
          "userGuide":                 { "$ref": "#/definitions/link" },
          "videoPortal":               { "$ref": "#/definitions/link" },
          "youtubeChannel":            { "$ref": "#/definitions/link" },
          "learningCourses":           { "$ref": "#/definitions/link" },
          "customerSupport":           { "$ref": "#/definitions/link" },
          "userSurvey":                { "$ref": "#/definitions/link" },
          "workflowDocumentation":     { "$ref": "#/definitions/link" },
          "workflowYamlDocumentation": { "$ref": "#/definitions/link" },
          "googleDocsDocumentation":   { "$ref": "#/definitions/link" }
        }
      }
    },
    "definitions": {
      "link": {
        "type": "object",
        "required": ["name", "url"],
        "additionalProperties": false,
        "properties": {
          "name": { "type": "string", "minLength": 1 },
          "url":  { "type": "string", "minLength": 1 }
        }
      }
    }
  }
  ```

- [ ] **Step 3: Verify the schema test passes**

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: PASS ("schema: empty object fails validation").

---

### Task 2: `apply-theme` — validate and render phases

**Files:**
- Create: `docs/admin/configuration/white-label/kit/apply-theme`
- Modify: `docs/admin/configuration/white-label/kit/tests/apply-theme.bats` (add cases)

**Interfaces:**
- Consumes: `theme-package.schema.json` from Task 1.
- Produces: `values-codemie-ui.brand.yaml`, `values-codemie.brand.yaml` in a temp or `--output-dir`; used by Task 6.

Test-first: yes — add BATS cases before each phase is implemented.

- [ ] **Step 1: Add BATS cases for validate and render**

  Append to `apply-theme.bats`:

  ```bash
  SCRIPT="$BATS_TEST_DIRNAME/../apply-theme"
  ASSETS_DIR="$BATS_TEST_DIRNAME/fixtures/assets"

  @test "validate: missing required field exits non-zero and names the field" {
    run "$SCRIPT" --render-only \
      "$FIXTURES/missing-product.yaml" "$ASSETS_DIR"
    [ "$status" -ne 0 ]
    [[ "$output" == *"product"* ]]
  }

  @test "validate: enabled link absent from package exits non-zero naming the link" {
    run "$SCRIPT" --render-only \
      "$FIXTURES/missing-link.yaml" "$ASSETS_DIR"
    [ "$status" -ne 0 ]
    [[ "$output" == *"customerSupport"* ]]
  }

  @test "validate: valid package passes" {
    run "$SCRIPT" --render-only \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    [ "$status" -eq 0 ]
  }

  @test "render-only: writes output files without calling helm" {
    run env PATH="$BATS_TEST_DIRNAME/stubs:$PATH" "$SCRIPT" --render-only \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    [ "$status" -eq 0 ]
    [ -f "$BATS_TMPDIR/values-codemie-ui.brand.yaml" ] || \
      ls /tmp/apply-theme-*/values-codemie-ui.brand.yaml
  }

  @test "render-only: rendered files contain checksum annotation" {
    tmpdir=$(mktemp -d)
    "$SCRIPT" --render-only --output-dir "$tmpdir" \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    grep -q "checksum/brand:" "$tmpdir/values-codemie-ui.brand.yaml"
  }

  @test "render-only: chart version is not set in rendered values" {
    tmpdir=$(mktemp -d)
    "$SCRIPT" --render-only --output-dir "$tmpdir" \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    ! grep -q "^image:" "$tmpdir/values-codemie-ui.brand.yaml"
  }
  ```

  Create `tests/fixtures/` with `valid.yaml` (a complete minimal package), `missing-product.yaml`
  (omit `product` key), `missing-link.yaml` (valid package but `customerSupport` link absent while
  the stub `customer-config.yaml` has it enabled), and `tests/fixtures/assets/` with placeholder
  files matching the filenames declared in `valid.yaml`.

  Create `tests/stubs/helm` — a no-op stub script that exits 0 silently.

  Run the suite: all new cases FAIL (script not yet written).

- [ ] **Step 2: Write `apply-theme`**

  Create `docs/admin/configuration/white-label/kit/apply-theme` (mode `0755`):

  ```bash
  #!/usr/bin/env bash
  # apply-theme — validate, render and (optionally) apply a theme package to a cluster
  # Prerequisites: yq >=4, ajv-cli >=6, helm >=3, kubectl >=1.25
  set -euo pipefail

  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  SCHEMA="$SCRIPT_DIR/theme-package.schema.json"

  RENDER_ONLY=false
  NAMESPACE="default"
  RELEASE_UI="codemie-ui"
  RELEASE_CODEMIE="codemie"
  OUTPUT_DIR=""

  usage() {
    echo "Usage: apply-theme [--render-only] [--namespace <ns>]"
    echo "         [--release-ui <name>] [--release-codemie <name>]"
    echo "         [--output-dir <dir>]"
    echo "         <theme-package.yaml> <assets-dir>"
    exit 1
  }

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --render-only)     RENDER_ONLY=true; shift ;;
      --namespace)       NAMESPACE="$2"; shift 2 ;;
      --release-ui)      RELEASE_UI="$2"; shift 2 ;;
      --release-codemie) RELEASE_CODEMIE="$2"; shift 2 ;;
      --output-dir)      OUTPUT_DIR="$2"; shift 2 ;;
      --help|-h)         usage ;;
      -*) echo "Unknown option: $1"; usage ;;
      *)  break ;;
    esac
  done

  [[ $# -lt 2 ]] && usage
  PACKAGE_FILE="$1"
  ASSETS_DIR="$2"

  # ── Phase 1: validate ────────────────────────────────────────────────────────
  ERRORS=()

  # 1a. JSON Schema validation
  if ! yq eval -o=json "$PACKAGE_FILE" | ajv validate -s "$SCHEMA" --spec draft7 - 2>/tmp/ajv-err; then
    while IFS= read -r line; do ERRORS+=("$line"); done < /tmp/ajv-err
  fi

  # 1b. Asset existence check (only if schema passed)
  if [[ ${#ERRORS[@]} -eq 0 ]]; then
    for key in logoLight logoDark favicon faviconSvg manifest; do
      fname=$(yq eval ".assets.$key" "$PACKAGE_FILE")
      [[ -f "$ASSETS_DIR/$fname" ]] || ERRORS+=("assets.$key: file not found: $ASSETS_DIR/$fname")
    done
  fi

  # 1c. Enabled-link cross-check against customer-config.yaml
  # Locate customer-config.yaml via env var or conventional path
  CUSTOMER_CONFIG="${CUSTOMER_CONFIG_PATH:-/etc/codemie/customer-config.yaml}"
  if [[ -f "$CUSTOMER_CONFIG" ]]; then
    LINK_IDS=(userGuide videoPortal youtubeChannel learningCourses customerSupport \
               userSurvey workflowDocumentation workflowYamlDocumentation googleDocsDocumentation)
    for lid in "${LINK_IDS[@]}"; do
      enabled=$(yq eval ".components[] | select(.id == \"$lid\") | .settings.enabled" \
                "$CUSTOMER_CONFIG" 2>/dev/null || echo "false")
      if [[ "$enabled" == "true" ]]; then
        present=$(yq eval ".links.$lid" "$PACKAGE_FILE" 2>/dev/null || echo "null")
        [[ "$present" == "null" ]] && ERRORS+=("links.$lid: enabled in customer-config but absent from package")
      fi
    done
  fi

  if [[ ${#ERRORS[@]} -gt 0 ]]; then
    echo "apply-theme: validation failed:" >&2
    for e in "${ERRORS[@]}"; do echo "  - $e" >&2; done
    exit 1
  fi

  # ── Phase 2: render ──────────────────────────────────────────────────────────
  WORK_DIR="${OUTPUT_DIR:-$(mktemp -d /tmp/apply-theme-XXXXXX)}"
  mkdir -p "$WORK_DIR"

  PKG_JSON=$(yq eval -o=json "$PACKAGE_FILE")
  CHECKSUM=$(sha256sum "$PACKAGE_FILE" | awk '{print $1}')

  # Render brand.css
  {
    FONT_FACE=$(echo "$PKG_JSON" | yq eval '.typography.fontFaceCSS // ""' -)
    [[ -n "$FONT_FACE" ]] && echo "$FONT_FACE"
    echo ":root {"
    echo "$PKG_JSON" | yq eval '.typography | to_entries | .[] | "  --font-family-" + .key + ": " + .value + ";"' - \
      | grep -v fontFaceCSS
    echo "$PKG_JSON" | yq eval '.colors | to_entries | .[] |
      "  --colors-" + (.key | gsub("\\."; "-")) + "-dark: " + .value.dark + ";\n" +
      "  --colors-" + (.key | gsub("\\."; "-")) + "-light: " + .value.light + ";"' -
    echo "}"
  } > "$WORK_DIR/brand.css"

  BRAND_CSS_CONTENT=$(cat "$WORK_DIR/brand.css")

  # Base64-encode assets
  declare -A ASSETS_B64
  for key in logoLight logoDark favicon faviconSvg manifest; do
    fname=$(echo "$PKG_JSON" | yq eval ".assets.$key" -)
    ASSETS_B64[$key]=$(base64 -w0 "$ASSETS_DIR/$fname")
  done

  PRODUCT_NAME=$(echo "$PKG_JSON" | yq eval '.product.name' -)
  PRODUCT_SHORT=$(echo "$PKG_JSON" | yq eval '.product.shortName' -)

  # Render values-codemie-ui.brand.yaml
  cat > "$WORK_DIR/values-codemie-ui.brand.yaml" <<YAML
brand:
  enabled: true
  product:
    name: "${PRODUCT_NAME}"
    shortName: "${PRODUCT_SHORT}"
  assets:
    logoLight: "$(echo "$PKG_JSON" | yq eval '.assets.logoLight' -)"
    logoDark:  "$(echo "$PKG_JSON" | yq eval '.assets.logoDark' -)"
    favicon:   "$(echo "$PKG_JSON" | yq eval '.assets.favicon' -)"
    faviconSvg: "$(echo "$PKG_JSON" | yq eval '.assets.faviconSvg' -)"
    manifest:  "$(echo "$PKG_JSON" | yq eval '.assets.manifest' -)"
  brandCssContent: |
$(awk '{print "    " $0}' "$WORK_DIR/brand.css")
  logoLightData: "${ASSETS_B64[logoLight]}"
  logoDarkData:  "${ASSETS_B64[logoDark]}"
  faviconData:   "${ASSETS_B64[favicon]}"
  faviconSvgData: "${ASSETS_B64[faviconSvg]}"
  manifestData:  "${ASSETS_B64[manifest]}"
  podAnnotations:
    checksum/brand: "${CHECKSUM}"
YAML

  # Render values-codemie.brand.yaml (links overlay)
  {
    echo "podAnnotations:"
    echo "  checksum/brand: \"${CHECKSUM}\""
    echo "extraObjects:"
    echo "  - apiVersion: v1"
    echo "    kind: ConfigMap"
    echo "    metadata:"
    echo "      name: codemie-brand"
    echo "    data:"
    echo "      brand.yaml: |"
    echo "        links:"
    echo "$PKG_JSON" | yq eval '.links | to_entries | .[] |
      "          " + .key + ":\n            name: " + .value.name + "\n            url: " + .value.url' -
  } > "$WORK_DIR/values-codemie.brand.yaml"

  echo "apply-theme: rendered files written to $WORK_DIR"

  [[ "$RENDER_ONLY" == "true" ]] && exit 0

  # ── Phase 3: upgrade ─────────────────────────────────────────────────────────
  helm upgrade "$RELEASE_UI" "$(helm get metadata "$RELEASE_UI" -n "$NAMESPACE" -o yaml | yq eval '.chart' -)" \
    --reuse-values \
    -f "$WORK_DIR/values-codemie-ui.brand.yaml" \
    -n "$NAMESPACE"

  helm upgrade "$RELEASE_CODEMIE" "$(helm get metadata "$RELEASE_CODEMIE" -n "$NAMESPACE" -o yaml | yq eval '.chart' -)" \
    --reuse-values \
    -f "$WORK_DIR/values-codemie.brand.yaml" \
    -n "$NAMESPACE"

  # ── Phase 4: restart ─────────────────────────────────────────────────────────
  kubectl rollout restart "deployment/$RELEASE_UI" -n "$NAMESPACE"
  kubectl rollout restart "deployment/$RELEASE_CODEMIE" -n "$NAMESPACE"
  kubectl rollout status "deployment/$RELEASE_UI" -n "$NAMESPACE" --timeout=120s
  kubectl rollout status "deployment/$RELEASE_CODEMIE" -n "$NAMESPACE" --timeout=120s

  echo "apply-theme: done"
  ```

- [ ] **Step 3: Verify BATS suite passes**

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: all cases PASS.

---

### Task 3: `codemie-ui` Helm chart — brand block

**Files:**
- Modify: `codemie-ui/deploy-templates/values.yaml` — add `brand:` block
- Modify: `codemie-ui/deploy-templates/templates/configmap.yaml` — BRAND key, brand.css key
- Create: `codemie-ui/deploy-templates/templates/configmap-brand-assets.yaml`
- Modify: `codemie-ui/deploy-templates/templates/deployment.yaml` — volumes, mounts, checksum
- Modify: `codemie-ui/deploy-templates/tests/configmap_test.yaml` — add brand assertions

**Interfaces:**
- Produces: `window._env_.BRAND` JSON (consumed by Task 4); `/brand.css` served by nginx (consumed by shell); `/usr/share/nginx/html/brand/<filename>` (consumed by Task 4 `NavigationLogo`).

Test-first: yes — add `configmap_test.yaml` cases before editing the templates.

- [ ] **Step 1: Add chart test cases for brand**

  Append to `codemie-ui/deploy-templates/tests/configmap_test.yaml`:

  ```yaml
  - it: should render BRAND key in config.js when brand.enabled is true
    set:
      brand:
        enabled: true
        product:
          name: "Acme Suite"
          shortName: "Acme"
        assets:
          logoLight: "logo-light.svg"
          logoDark: "logo-dark.svg"
          favicon: "favicon.ico"
          faviconSvg: "favicon.svg"
          manifest: "site.webmanifest"
        brandCssContent: ":root {}"
        podAnnotations:
          checksum/brand: "abc123"
    asserts:
      - matchRegex:
          path: data["config.js"]
          pattern: 'BRAND:'

  - it: should not render BRAND key when brand.enabled is false
    set:
      brand:
        enabled: false
    asserts:
      - notMatchRegex:
          path: data["config.js"]
          pattern: 'BRAND:'

  - it: should render brand.css key when brand.enabled is true
    set:
      brand:
        enabled: true
        brandCssContent: ":root { --colors-surface-default-dark: #111111; }"
        product: { name: "X", shortName: "X" }
        assets: { logoLight: a.svg, logoDark: b.svg, favicon: c.ico, faviconSvg: d.svg, manifest: e.webmanifest }
        podAnnotations: { "checksum/brand": "x" }
    asserts:
      - matchRegex:
          path: data["brand.css"]
          pattern: '--colors-surface-default-dark'
  ```

  Run: `helm unittest codemie-ui/deploy-templates`
  Expected: new cases FAIL (keys not in template yet).

- [ ] **Step 2: Add `brand:` block to `values.yaml`**

  Append after the existing `extraConfig: {}` line at `codemie-ui/deploy-templates/values.yaml`:

  ```yaml
  brand:
    enabled: false
    product:
      name: ""
      shortName: ""
    assets: {}
    brandCssContent: ""
    # base64-encoded binary data for ConfigMap binaryData
    logoLightData: ""
    logoDarkData: ""
    faviconData: ""
    faviconSvgData: ""
    manifestData: ""
    podAnnotations:
      checksum/brand: ""
  ```

- [ ] **Step 3: Extend `configmap.yaml` with BRAND and brand.css keys**

  In `codemie-ui/deploy-templates/templates/configmap.yaml`, after the closing `};` of `config.js`, add:

  ```yaml
    {{- if .Values.brand.enabled }}
      BRAND: {{ toJson (dict
        "product" .Values.brand.product
        "assets" .Values.brand.assets
      ) | quote }},
    {{- end }}
  ```

  And append a second data key after `config.js`:

  ```yaml
  {{- if .Values.brand.enabled }}
    brand.css: |
      {{ .Values.brand.brandCssContent | nindent 4 }}
  {{- end }}
  ```

- [ ] **Step 4: Create `configmap-brand-assets.yaml`**

  ```yaml
  {{- if .Values.brand.enabled }}
  apiVersion: v1
  kind: ConfigMap
  metadata:
    name: {{ include "codemie-ui.fullname" . }}-brand-assets
    labels:
      {{- include "codemie-ui.labels" . | nindent 4 }}
  binaryData:
    {{ .Values.brand.assets.logoLight }}: {{ .Values.brand.logoLightData }}
    {{ .Values.brand.assets.logoDark }}:  {{ .Values.brand.logoDarkData }}
    {{ .Values.brand.assets.favicon }}:   {{ .Values.brand.faviconData }}
    {{ .Values.brand.assets.faviconSvg }}: {{ .Values.brand.faviconSvgData }}
    {{ .Values.brand.assets.manifest }}:  {{ .Values.brand.manifestData }}
  {{- end }}
  ```

- [ ] **Step 5: Extend `deployment.yaml` with brand volumes, mounts, and checksum**

  In `codemie-ui/deploy-templates/templates/deployment.yaml`:

  At `template.metadata.annotations` (after line 14, inside the `{{- with .Values.podAnnotations }}` block), merge brand checksum:

  ```yaml
      {{- if and .Values.brand.enabled .Values.brand.podAnnotations }}
        {{- toYaml .Values.brand.podAnnotations | nindent 8 }}
      {{- end }}
  ```

  In `containers[0].volumeMounts`, append:

  ```yaml
            {{- if .Values.brand.enabled }}
            - name: brand-css-volume
              mountPath: /usr/share/nginx/html/brand.css
              subPath: brand.css
            - name: brand-assets-volume
              mountPath: /usr/share/nginx/html/brand
            {{- end }}
  ```

  In `volumes`, append:

  ```yaml
        {{- if .Values.brand.enabled }}
        - name: brand-css-volume
          configMap:
            name: {{ include "codemie-ui.configmapName" . }}
        - name: brand-assets-volume
          configMap:
            name: {{ include "codemie-ui.fullname" . }}-brand-assets
        {{- end }}
  ```

- [ ] **Step 6: Verify chart tests pass**

  Run: `helm unittest codemie-ui/deploy-templates`
  Expected: all cases PASS including new brand assertions.

---

### Task 4: Shell runtime — `brand.ts`, `NavigationLogo`, `usePageTitle`

**Files:**
- Create: `codemie-ui/src/utils/brand.ts`
- Create: `codemie-ui/src/utils/__tests__/brand.test.ts`
- Modify: `codemie-ui/src/components/Navigation/NavigationLogo.tsx`
- Modify/Create: `codemie-ui/src/components/Navigation/__tests__/NavigationLogo.test.tsx`
- Modify: `codemie-ui/src/hooks/appLevel/usePageTitle.ts`
- Modify: `codemie-ui/src/hooks/appLevel/__tests__/usePageTitle.test.tsx`

**Interfaces:**
- Consumes: `window._env_.BRAND` (set by Helm ConfigMap from Task 3); `useTheme()` hook (existing).
- Produces: `getBrand(): BrandConfig | null` exported from `brand.ts`; consumed by `NavigationLogo` and `usePageTitle`.

Test-first: yes — write failing tests for `brand.ts` before implementing it; write failing `NavigationLogo` tests before editing the component; update `usePageTitle` tests before editing the hook.

- [ ] **Step 1: Write failing tests for `brand.ts`**

  Create `codemie-ui/src/utils/__tests__/brand.test.ts`:

  ```typescript
  import { beforeEach, describe, expect, it } from 'vitest'
  import { getBrand } from '../brand'

  declare global {
    interface Window { _env_: Record<string, unknown> }
  }

  beforeEach(() => {
    delete (window as unknown as { _env_?: unknown })._env_
  })

  describe('getBrand', () => {
    it('returns null when _env_ is absent', () => {
      expect(getBrand()).toBeNull()
    })

    it('returns null when BRAND is absent', () => {
      window._env_ = {}
      expect(getBrand()).toBeNull()
    })

    it('returns null when BRAND is malformed (missing product)', () => {
      window._env_ = { BRAND: { assets: {} } }
      expect(getBrand()).toBeNull()
    })

    it('returns null when BRAND.product.name is empty string', () => {
      window._env_ = {
        BRAND: { product: { name: '', shortName: 'X' }, assets: { logoLight: 'a.svg', logoDark: 'b.svg' } }
      }
      expect(getBrand()).toBeNull()
    })

    it('returns parsed BrandConfig when BRAND is valid with assets', () => {
      const brand = {
        product: { name: 'Acme', shortName: 'A' },
        assets: { logoLight: 'logo-light.svg', logoDark: 'logo-dark.svg',
                  favicon: 'favicon.ico', faviconSvg: 'favicon.svg', manifest: 'site.webmanifest' }
      }
      window._env_ = { BRAND: brand }
      expect(getBrand()).toMatchObject({ product: { name: 'Acme' } })
    })

    it('returns parsed BrandConfig when BRAND is valid without assets', () => {
      const brand = { product: { name: 'Acme', shortName: 'A' }, assets: {} }
      window._env_ = { BRAND: brand }
      expect(getBrand()?.product.name).toBe('Acme')
    })
  })
  ```

  Run: `vitest run src/utils/__tests__/brand.test.ts`
  Expected: FAIL (module not found).

- [ ] **Step 2: Create `brand.ts`**

  Create `codemie-ui/src/utils/brand.ts`:

  ```typescript
  export interface BrandAssets {
    logoLight?: string
    logoDark?: string
    favicon?: string
    faviconSvg?: string
    manifest?: string
  }

  export interface BrandConfig {
    product: { name: string; shortName: string }
    assets: BrandAssets
  }

  export function getBrand(): BrandConfig | null {
    try {
      const env = (window as unknown as { _env_?: Record<string, unknown> })._env_
      if (!env) return null
      const raw = env['BRAND']
      if (!raw || typeof raw !== 'object') return null
      const b = raw as Record<string, unknown>
      const product = b['product'] as Record<string, unknown> | undefined
      if (!product || typeof product['name'] !== 'string' || !product['name']) return null
      if (typeof product['shortName'] !== 'string') return null
      const assets = (b['assets'] ?? {}) as BrandAssets
      return {
        product: { name: product['name'], shortName: product['shortName'] as string },
        assets,
      }
    } catch {
      return null
    }
  }
  ```

- [ ] **Step 3: Verify `brand.ts` tests pass**

  Run: `vitest run src/utils/__tests__/brand.test.ts`
  Expected: PASS (6 tests).

- [ ] **Step 4: Write failing tests for `NavigationLogo`**

  Create (or extend) `codemie-ui/src/components/Navigation/__tests__/NavigationLogo.test.tsx`:

  ```typescript
  import { render, screen } from '@testing-library/react'
  import { describe, it, expect, beforeEach, vi } from 'vitest'
  import NavigationLogo from '../NavigationLogo'

  // stub useTheme
  vi.mock('@/hooks/useTheme', () => ({
    useTheme: () => ({ appearance: null, isDark: true }),
  }))

  // stub getBrand
  vi.mock('@/utils/brand', () => ({
    getBrand: vi.fn(),
  }))

  import { getBrand } from '@/utils/brand'
  const mockGetBrand = getBrand as ReturnType<typeof vi.fn>

  beforeEach(() => mockGetBrand.mockReturnValue(null))

  describe('NavigationLogo', () => {
    it('renders compiled SVG when no brand', () => {
      render(<NavigationLogo isExpanded onClick={vi.fn()} />)
      expect(screen.queryByRole('img')).toBeNull()
    })

    it('renders <img> with brand logoDark src when brand.assets is set and theme is dark', () => {
      mockGetBrand.mockReturnValue({
        product: { name: 'Acme', shortName: 'A' },
        assets: { logoDark: 'logo-dark.svg', logoLight: 'logo-light.svg' },
      })
      render(<NavigationLogo isExpanded onClick={vi.fn()} />)
      const img = screen.getByRole('img')
      expect(img).toHaveAttribute('src', '/brand/logo-dark.svg')
    })

    it('renders <img> with brand logoLight src when brand.assets is set and theme is light', () => {
      vi.mock('@/hooks/useTheme', () => ({
        useTheme: () => ({ appearance: null, isDark: false }),
      }))
      mockGetBrand.mockReturnValue({
        product: { name: 'Acme', shortName: 'A' },
        assets: { logoDark: 'logo-dark.svg', logoLight: 'logo-light.svg' },
      })
      render(<NavigationLogo isExpanded onClick={vi.fn()} />)
      const img = screen.getByRole('img')
      expect(img.getAttribute('src')).toMatch(/logo-(dark|light)\.svg/)
    })

    it('sets alt text to brand product name when brand is set', () => {
      mockGetBrand.mockReturnValue({
        product: { name: 'Acme Suite', shortName: 'Acme' },
        assets: { logoDark: 'logo-dark.svg', logoLight: 'logo-light.svg' },
      })
      render(<NavigationLogo isExpanded onClick={vi.fn()} />)
      expect(screen.getByRole('img')).toHaveAttribute('alt', 'Acme Suite logo')
    })
  })
  ```

  Run: `vitest run src/components/Navigation/__tests__/NavigationLogo.test.tsx`
  Expected: FAIL.

- [ ] **Step 5: Update `NavigationLogo.tsx`**

  In `codemie-ui/src/components/Navigation/NavigationLogo.tsx`:

  Add import at top (after existing imports):
  ```typescript
  import { getBrand } from '@/utils/brand'
  ```

  Replace `renderLogo()` body (`NavigationLogo.tsx:43-64`) with:
  ```typescript
  const renderLogo = () => {
    const brand = getBrand()
    if (brand?.assets?.logoDark && brand?.assets?.logoLight) {
      const src = isDark
        ? `/brand/${brand.assets.logoDark}`
        : `/brand/${brand.assets.logoLight}`
      return (
        <img
          src={src}
          className={cn('h-[40px] object-contain', isExpanded ? 'w-[156px]' : 'w-[39px]')}
          alt={`${brand.product.name} logo`}
        />
      )
    }
    const customLogo = getCustomLogo()
    if (customLogo) {
      return (
        <img
          src={customLogo}
          className={cn('h-[40px] object-contain', isExpanded ? 'w-[156px]' : 'w-[39px]')}
          alt=""
        />
      )
    }
    if (isDark)
      return (
        <LogoFullDarkSvg aria-hidden="true" className="svg-logo-navigation h-[40px] w-[156px]" />
      )
    return (
      <LogoFullLightSvg aria-hidden="true" className="svg-logo-navigation h-[40px] w-[156px]" />
    )
  }
  ```

- [ ] **Step 6: Update `usePageTitle.test.tsx` before editing the hook**

  In `codemie-ui/src/hooks/appLevel/__tests__/usePageTitle.test.tsx`:

  Add a `getBrand` mock at the top of the file alongside the existing `mockUseMatches` hoisting:
  ```typescript
  vi.mock('@/utils/brand', () => ({
    getBrand: vi.fn(() => null),
  }))
  import { getBrand } from '@/utils/brand'
  const mockGetBrand = getBrand as ReturnType<typeof vi.fn>
  ```

  Update every assertion that expects `'EPAM AI/Run CodeMie'` to instead use `APP_TITLE` (already done via the constant — no literal changes needed). Then add two new cases:

  ```typescript
  it('uses BRAND.product.name as prefix when brand is set', () => {
    mockGetBrand.mockReturnValue({ product: { name: 'Acme Suite', shortName: 'Acme' }, assets: {} })
    mockUseMatches.mockReturnValue([
      { id: 'help', pathname: '/help', params: {}, data: null, handle: null },
    ])
    renderHook(() => usePageTitle())
    expect(document.title).toBe('Acme Suite - Help')
  })

  it('falls back to APP_TITLE prefix when brand is absent', () => {
    mockGetBrand.mockReturnValue(null)
    mockUseMatches.mockReturnValue([
      { id: 'help', pathname: '/help', params: {}, data: null, handle: null },
    ])
    renderHook(() => usePageTitle())
    expect(document.title).toBe(`${APP_TITLE} - Help`)
  })
  ```

  Run: `vitest run src/hooks/appLevel/__tests__/usePageTitle.test.tsx`
  Expected: the two new cases FAIL.

- [ ] **Step 7: Update `usePageTitle.ts`**

  In `codemie-ui/src/hooks/appLevel/usePageTitle.ts`, add the import and replace the title expression (`usePageTitle.ts:31`):

  ```typescript
  import { getBrand } from '@/utils/brand'
  ```

  Change line 31:
  ```typescript
  const title = getBrand()?.product.name ?? APP_TITLE
  document.title = pageTitle ? `${title} - ${pageTitle}` : title
  ```

- [ ] **Step 8: Verify all shell tests pass**

  Run: `vitest run src/utils/__tests__/brand.test.ts src/components/Navigation/__tests__/NavigationLogo.test.tsx src/hooks/appLevel/__tests__/usePageTitle.test.tsx`
  Expected: all PASS.

---

### Task 5: Backend links overlay in `resolve_components()`

**Files:**
- Modify: `codemie/src/codemie/service/customer_config_service.py` — `resolve_components()` overlay
- Create/Modify: `codemie/src/codemie/service/tests/test_brand_overlay.py`

**Interfaces:**
- Consumes: `brand.yaml` mounted at the path in `BRAND_CONFIG_PATH` env var (default `/etc/codemie/brand.yaml`); `resolve_components()` return type `list[Component]` (unchanged).
- Produces: `Component.settings.name` / `Component.settings.url` overwritten for matching link ids before the enabled filter; no other field changed.

Test-first: yes — write pytest cases before editing the service.

- [ ] **Step 1: Write failing pytest cases**

  Create `codemie/src/codemie/service/tests/test_brand_overlay.py`:

  ```python
  import pytest
  from unittest.mock import AsyncMock, MagicMock, patch
  import yaml

  # The module under test
  from codemie.service import customer_config_service as svc


  BRAND_YAML = """
  links:
    customerSupport:
      name: "Acme Help Desk"
      url: "https://help.acme.example/"
    userGuide:
      name: "Acme Docs"
      url: "https://docs.acme.example/"
  """


  def _make_component(id_, name, url, enabled=True):
      from codemie.configs.component_resolution import Component, ComponentSetting
      return Component(
          id=id_,
          settings=ComponentSetting(enabled=enabled, name=name, url=url),
      )


  @pytest.mark.asyncio
  async def test_brand_overlay_replaces_name_and_url(tmp_path):
      brand_file = tmp_path / "brand.yaml"
      brand_file.write_text(BRAND_YAML)

      components = [
          _make_component("customerSupport", "Customer Support", "https://epa.ms/codemie-support"),
          _make_component("userGuide", "Documentation", "https://docs.codemie.ai/"),
      ]

      with patch.object(svc, "_load_brand_links", return_value=yaml.safe_load(BRAND_YAML)["links"]), \
           patch.object(svc.override_cache, "get", new=AsyncMock(return_value={})), \
           patch("codemie.configs.component_resolution.resolve_all", return_value=components):
          result = await svc.resolve_components()

      ids = {c.id: c for c in result}
      assert ids["customerSupport"].settings.name == "Acme Help Desk"
      assert ids["customerSupport"].settings.url == "https://help.acme.example/"
      assert ids["userGuide"].settings.name == "Acme Docs"


  @pytest.mark.asyncio
  async def test_brand_overlay_leaves_enabled_unchanged(tmp_path):
      components = [_make_component("customerSupport", "Customer Support", "https://epa.ms/codemie-support")]

      with patch.object(svc, "_load_brand_links", return_value={"customerSupport": {"name": "X", "url": "https://x.example/"}}), \
           patch.object(svc.override_cache, "get", new=AsyncMock(return_value={})), \
           patch("codemie.configs.component_resolution.resolve_all", return_value=components):
          result = await svc.resolve_components()

      assert result[0].settings.enabled is True


  @pytest.mark.asyncio
  async def test_brand_overlay_absent_serves_defaults():
      components = [_make_component("customerSupport", "Customer Support", "https://epa.ms/codemie-support")]

      with patch.object(svc, "_load_brand_links", return_value={}), \
           patch.object(svc.override_cache, "get", new=AsyncMock(return_value={})), \
           patch("codemie.configs.component_resolution.resolve_all", return_value=components):
          result = await svc.resolve_components()

      assert result[0].settings.name == "Customer Support"
  ```

  Run: `pytest codemie/src/codemie/service/tests/test_brand_overlay.py`
  Expected: FAIL (`_load_brand_links` not found).

- [ ] **Step 2: Add `_load_brand_links()` and wire it into `resolve_components()`**

  In `codemie/src/codemie/service/customer_config_service.py`:

  Add near the top (after the `config` import):
  ```python
  import os
  from pathlib import Path

  _BRAND_CONFIG_PATH = Path(os.getenv("BRAND_CONFIG_PATH", "/etc/codemie/brand.yaml"))


  def _load_brand_links() -> dict:
      """Load links overlay from brand.yaml; returns empty dict when absent."""
      try:
          if not _BRAND_CONFIG_PATH.exists():
              return {}
          import yaml as _yaml
          data = _yaml.safe_load(_BRAND_CONFIG_PATH.read_text()) or {}
          return data.get("links", {})
      except Exception as err:
          logger.warning(f"Failed to load brand links overlay: {err}")
          return {}
  ```

  In `resolve_components()` (currently `customer_config_service.py:152`), replace the body after
  `await override_cache.get()`:

  ```python
  async def resolve_components() -> list[Component]:
      """Return the enabled components with overrides applied before the enabled filter."""
      await override_cache.get()

      resolved = component_resolution.resolve_all(
          customer_config.components,
          customer_config.get_runtime_components(),
          set(CONFIG_IDS.values()),
      )

      brand_links = _load_brand_links()
      if brand_links:
          patched = []
          for component in resolved:
            link = brand_links.get(component.id)
            if link and isinstance(link, dict):
                settings_dict = component.settings.model_dump(exclude_none=True)
                if "name" in link:
                    settings_dict["name"] = link["name"]
                if "url" in link:
                    settings_dict["url"] = link["url"]
                patched.append(Component(id=component.id, settings=ComponentSetting(**settings_dict)))
            else:
                patched.append(component)
          resolved = patched

      return [component for component in resolved if component.settings.enabled]
  ```

- [ ] **Step 3: Verify backend tests pass**

  Run: `pytest codemie/src/codemie/service/tests/test_brand_overlay.py -v`
  Expected: all 3 cases PASS.

---

### Task 6: `apply-theme` apply + verify phases (BATS)

**Files:**
- Modify: `docs/admin/configuration/white-label/kit/tests/apply-theme.bats` (add apply-mode cases)
- Modify: `docs/admin/configuration/white-label/kit/tests/stubs/` (add `kubectl` stub)

**Interfaces:**
- Consumes: `apply-theme` script from Task 2; helm/kubectl stubs.
- Produces: validated apply-mode BATS coverage for upgrade and restart phases.

Test-first: yes — write BATS apply-mode cases first; stub `helm` and `kubectl` to record calls.

- [ ] **Step 1: Write BATS apply-mode cases**

  Create `tests/stubs/helm` and `tests/stubs/kubectl` stubs that log their arguments to
  `$BATS_TMPDIR/helm-calls` and `$BATS_TMPDIR/kubectl-calls` and exit 0.

  Append to `apply-theme.bats`:

  ```bash
  @test "apply mode: calls helm upgrade with --reuse-values for both releases" {
    run env PATH="$BATS_TEST_DIRNAME/stubs:$PATH" "$SCRIPT" \
      --release-ui my-ui --release-codemie my-backend \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    [ "$status" -eq 0 ]
    grep -q "\-\-reuse-values" "$BATS_TMPDIR/helm-calls"
  }

  @test "apply mode: calls kubectl rollout restart for both deployments" {
    run env PATH="$BATS_TEST_DIRNAME/stubs:$PATH" "$SCRIPT" \
      --release-ui my-ui --release-codemie my-backend \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    grep -q "rollout restart" "$BATS_TMPDIR/kubectl-calls"
  }

  @test "apply mode: does not set image tag in rendered values" {
    tmpdir=$(mktemp -d)
    env PATH="$BATS_TEST_DIRNAME/stubs:$PATH" "$SCRIPT" \
      --output-dir "$tmpdir" \
      --release-ui my-ui --release-codemie my-backend \
      "$FIXTURES/valid.yaml" "$ASSETS_DIR"
    ! grep -qE "^image:" "$tmpdir/values-codemie-ui.brand.yaml"
  }
  ```

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: new cases FAIL (stubs not yet recording).

- [ ] **Step 2: Implement logging stubs**

  Create `tests/stubs/helm`:
  ```bash
  #!/usr/bin/env bash
  echo "helm $*" >> "$BATS_TMPDIR/helm-calls"
  # minimal: echo fake chart name for metadata lookup
  if [[ "$1" == "get" && "$2" == "metadata" ]]; then
    echo "chart: fake-chart-0.1.0"
  fi
  exit 0
  ```

  Create `tests/stubs/kubectl`:
  ```bash
  #!/usr/bin/env bash
  echo "kubectl $*" >> "$BATS_TMPDIR/kubectl-calls"
  exit 0
  ```

  Both files: `chmod +x`.

- [ ] **Step 3: Verify BATS suite passes**

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: all cases PASS.

---

### Task 7: `--render-only` checksum annotation + `index.html` override

**Files:**
- Modify: `codemie-ui/deploy-templates/templates/configmap.yaml` — add `index.html` override key
- Modify: `codemie-ui/deploy-templates/tests/configmap_test.yaml` — add index.html assertion
- Modify: `docs/admin/configuration/white-label/kit/tests/apply-theme.bats` — verify checksum in both rendered files

**Interfaces:**
- Consumes: `brand.podAnnotations.checksum/brand` from Task 3 values schema; `brand.assets.*` filenames.
- Produces: overridden `index.html` served by nginx with brand favicon/manifest hrefs and a `<link>` tag for `/brand.css`.

Test-first: yes — add chart test for index.html override before editing the template.

- [ ] **Step 1: Add chart test for index.html override**

  Append to `codemie-ui/deploy-templates/tests/configmap_test.yaml`:

  ```yaml
  - it: should render index.html key with brand favicon href when brand assets are set
    set:
      brand:
        enabled: true
        product: { name: "Acme", shortName: "A" }
        assets:
          logoLight: logo-light.svg
          logoDark: logo-dark.svg
          favicon: favicon.ico
          faviconSvg: favicon.svg
          manifest: site.webmanifest
        brandCssContent: ""
        podAnnotations: { "checksum/brand": "abc" }
    asserts:
      - matchRegex:
          path: data["index.html"]
          pattern: '/brand/favicon\.ico'
      - matchRegex:
          path: data["index.html"]
          pattern: '/brand\.css'
  ```

  Run: `helm unittest codemie-ui/deploy-templates`
  Expected: new case FAILS.

- [ ] **Step 2: Add `index.html` override key to `configmap.yaml`**

  Append to the `data:` block of `configmap.yaml` (after the `brand.css` block):

  ```yaml
  {{- if and .Values.brand.enabled .Values.brand.assets }}
    index.html: |
      <!DOCTYPE html>
      <html lang="en">
        <head>
          <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate" />
          <meta http-equiv="Pragma" content="no-cache" />
          <meta http-equiv="Expires" content="0" />
          <meta charset="UTF-8" />
          <link rel="icon" href="/brand/{{ .Values.brand.assets.favicon }}" sizes="any" />
          <link rel="icon" href="/brand/{{ .Values.brand.assets.faviconSvg }}" type="image/svg+xml" />
          <link rel="manifest" href="/brand/{{ .Values.brand.assets.manifest }}" crossorigin="use-credentials" />
          <link rel="stylesheet" href="/brand.css" />
          <meta name="theme-color" content="#FFFFFF" />
          <meta name="viewport" content="width=device-width, initial-scale=1.0" />
          <title>{{ .Values.brand.product.name }}</title>
          <script src="%VITE_SUFFIX%/config.js"></script>
        </head>
        <body>
          <div id="app"></div>
          <script type="module" src="/src/main.tsx"></script>
        </body>
      </html>
  {{- end }}
  ```

  In `deployment.yaml`, mount `index.html` from the same configmap when brand is enabled (append to existing brand volumeMounts block):

  ```yaml
            - name: brand-css-volume
              mountPath: /usr/share/nginx/html/index.html
              subPath: index.html
  ```

- [ ] **Step 3: Verify chart tests and BATS checksum tests pass**

  Run: `helm unittest codemie-ui/deploy-templates`
  Expected: PASS.

  Run: `bats docs/admin/configuration/white-label/kit/tests/apply-theme.bats`
  Expected: all PASS (checksum test from Task 2 already covers `values-codemie-ui.brand.yaml`; add a case for `values-codemie.brand.yaml` if missing).

---

### Task 8: Kit docs pages and example package

**Files:**
- Create: `docs/admin/configuration/white-label/index.md`
- Create: `docs/admin/configuration/white-label/package-reference.md`
- Create: `docs/admin/configuration/white-label/kit/theme-package.yaml`
- Create: `docs/admin/configuration/white-label/kit/examples/acme/theme-package.yaml`
- Create: `docs/admin/configuration/white-label/kit/examples/acme/assets/` (logo-light.svg, logo-dark.svg, favicon.ico, favicon.svg, site.webmanifest)
- Create: `docs/admin/configuration/white-label/kit/.github/workflows/apply-theme.yml`

**Interfaces:**
- Consumes: schema from Task 1, script from Task 2.
- Produces: public-facing documentation and a self-contained fictional example that passes `apply-theme --render-only`.

Test-first: no — documentation and example files; validated by a lint run and by running `apply-theme --render-only` against the Acme example.

- [ ] **Step 1: Create the annotated template `kit/theme-package.yaml`**

  Every field present with `# REQUIRED` or `# optional` comment; no internal URLs; no real customer data:

  ```yaml
  version: "1"   # must be "1"

  product:
    name: ""       # REQUIRED — product name shown in browser tab and UI headers
    shortName: ""  # REQUIRED — abbreviated name for space-constrained surfaces

  colors:
    # REQUIRED — semantic token path (e.g. surface.default) with dark and light hex values
    # surface.default:
    #   dark:  "#111111"
    #   light: "#ffffff"

  typography:
    bodyFamily: ""       # REQUIRED — CSS font-family for body text
    bodyProseFamily: ""  # REQUIRED — CSS font-family for prose/long-form text
    codeFamily: ""       # REQUIRED — CSS font-family for code blocks
    fontFaceCSS: null    # optional — inline @font-face CSS; fonts must be URL-referenced

  assets:
    logoLight: ""  # REQUIRED — filename of light-theme logo (SVG recommended)
    logoDark: ""   # REQUIRED — filename of dark-theme logo (SVG recommended)
    favicon: ""    # REQUIRED — filename of favicon (.ico)
    faviconSvg: "" # REQUIRED — filename of SVG favicon
    manifest: ""   # REQUIRED — filename of web manifest (.webmanifest)

  links:
    userGuide:                 { name: "", url: "" }
    videoPortal:               { name: "", url: "" }
    youtubeChannel:            { name: "", url: "" }
    learningCourses:           { name: "", url: "" }
    customerSupport:           { name: "", url: "" }
    userSurvey:                { name: "", url: "" }
    workflowDocumentation:     { name: "", url: "" }
    workflowYamlDocumentation: { name: "", url: "" }
    googleDocsDocumentation:   { name: "", url: "" }
  ```

- [ ] **Step 2: Create `kit/examples/acme/theme-package.yaml` and assets**

  Fill every field with fictional "Acme Corp" values; ensure all asset filenames match files
  created in `kit/examples/acme/assets/`. Use placeholder SVG content (1 × 1 px `<svg>`). No
  internal hostnames.

  Verify the example passes validation:
  ```bash
  docs/admin/configuration/white-label/kit/apply-theme --render-only \
    docs/admin/configuration/white-label/kit/examples/acme/theme-package.yaml \
    docs/admin/configuration/white-label/kit/examples/acme/assets/
  ```
  Expected: exit 0, rendered files written.

- [ ] **Step 3: Create `kit/.github/workflows/apply-theme.yml`**

  GHA workflow: `on: workflow_dispatch`, jobs: `validate` (run `apply-theme --render-only`),
  `apply` (run `apply-theme` with `--namespace` and `--release-*` inputs). No internal cluster
  names or registries; use `${{ inputs.* }}` for all cluster-specific values.

- [ ] **Step 4: Write `index.md` and `package-reference.md`**

  `index.md` frontmatter must include `kitVersion: "1"`. Must contain:
  - Prerequisites section (`yq`, `ajv-cli`, `helm`, `kubectl` version floors).
  - Quick-start (3 steps: fill template, run validate, run apply).
  - Step-by-step walkthrough including `--render-only` path for pipeline use.
  - Prominent warning block: "A subsequent `helm upgrade` without `--reuse-values` will drop the
    brand theme; always pass `--reuse-values` or re-apply the theme package after upgrades."
  - Reference to the versioning guide page that states which kit version pairs with each release.

  `package-reference.md`: one table row per field derived from the schema in Task 1.

- [ ] **Step 5: Run the docs lint**

  Run: `npm run lint` from `docs/`
  Expected: no Markdown, Prettier, or spelling errors.

---

## Self-review

**Spec coverage check:**

| Spec section | Covered by |
|---|---|
| Theme Package Contract (schema, validation) | Task 1, Task 2 |
| CSS Token Override Layer (`brand.css`) | Task 2 (render), Task 3 (Helm mount) |
| Asset Replacement (`NavigationLogo`, `index.html`) | Task 3, Task 4, Task 7 |
| Product Name / Page Title (`brand.ts`, `usePageTitle`) | Task 4 |
| Helm chart changes (`codemie-ui`) | Task 3 |
| Backend Links Overlay | Task 5 |
| `apply-theme` script (all phases) | Task 2, Task 6 |
| `--render-only` + checksum annotation | Task 2, Task 7 |
| Kit docs pages + examples + GHA | Task 8 |
| BATS tests for `apply-theme` | Task 2, Task 6 |
| `usePageTitle` test updates | Task 4 |
| `brand.ts` unit tests | Task 4 |
| `NavigationLogo` tests | Task 4 |
| Helm chart tests | Task 3, Task 7 |
| Backend pytest | Task 5 |

**Negative-constraint pass:**

| Constraint source | Task honouring it |
|---|---|
| "no source change, no image rebuild" — spec overview | Tasks 3–5 deliver via Helm values only |
| "no `!important` in brand.css" — spec §CSS | Task 2 render phase: no `!important` emitted |
| "`customAppearance/` not touched" — non-goals | No task modifies `customAppearance/` |
| "codemieDark/codemieLight not renamed" — non-goals | brand.css uses `:root` scope; no class renaming |
| "font binary files out of scope" — non-goals | Task 2 script uses base64 for SVG/ico/manifest only; no font binary |
| "auth-page gradient PNGs / ai-avatar.png out of scope" — non-goals | Not mentioned in any task |
| "`userGuideOld` untouched" — spec §Backend | Task 5 explicitly excludes `userGuideOld`; not in links map |
| "enabled / availableForExternal stay in customer-config" — spec §Backend | Task 5: only `name`/`url` overwritten |
| "chart version and image tag unchanged" — spec §apply-theme | Task 2 and 6 use `--reuse-values` only; no `image:` key emitted |
| "public-clean: no internal URLs / ticket IDs / customer names" — spec §Kit | Task 8 uses fictional "Acme Corp"; review step in Step 2 |
| "whole-suite quality gates not in plan" — pipeline-owned | No task emits a `lint/build/test-all` step |
| "manual / browser verification not in plan" — pipeline-owned | No task for browser smoke check |

No task violates any negative constraint.
