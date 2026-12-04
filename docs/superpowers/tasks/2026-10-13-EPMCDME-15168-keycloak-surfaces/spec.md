# Spec: Keycloak surfaces, slice 1 of 3 (codemie-ui)

Repo `codemie-ui`, branch `EPMCDME-15168_white-label-theming` (draft MR !2081). Story: `jira/story-3/story-3.md`. Slice 2 (`codemie-helm-charts`: delivery, realm `spec.themes`) and slice 3 (docs kit: `apply-theme` Keycloak renderer, schema) consume the CONTRACT below.

## Goal

Make the keycloakify bundle (`src/authentication/keycloak-theme/`) brand-aware from a child Keycloak theme. Remove vendor literals and the silent vendor fallback. Add a Keycloak email theme. Add first-time login-theme tests.

## Decisions

1. **Mechanism: child `theme.properties` via `kcContext.properties`** (not `environmentVariables`). Reasons: brand sits in the theme, so no jar rebuild and no pod env per customer. Logos come from Keycloak itself (`kcContext.url.resourcesPath`), same origin, no UI-host or CSP dependency. `KcContext.ts` already types `properties`. Colours and fonts reuse the story-1 CSS contract: the child ships the kit's `brand.css` as a static file, so no colour serialisation into properties. Gate: a stand check (README "Keycloak Theme Development") must show child properties reach `kcContext` before merge. If the gate fails, fall back to `environmentVariables` and re-issue the contract. Not built now.
2. **Three states, one resolver** (`login/brand.ts`, pure): `branded` (marker valid and required keys present), `incomplete` (any `brand.*` key present but marker or required keys missing or invalid), `unbranded` (no `brand.*` keys). `incomplete` and `unbranded` both render the **documented neutral default**. Neither uses a vendor value. `incomplete` also calls `console.error` with the missing keys.
3. **Neutral default (login):** heading "Welcome", text "Please, sign in to continue.", no logo, no gradients, page title = `kcContext.realm.displayName` or "Sign in", compiled base palette and fonts. No favicon link.
4. The vendor brand becomes one more customer brand: the vendor's own install needs a child theme made from its own package (slice 2/3 decide who ships it).
5. Keycloak pages never read `getBrand()`, `window._env_` or `brandAssetUrl()`. `StandaloneLayout` gets optional `logoNode` (`null` means no logo) and `showGradients`. Without them, main-app behaviour is unchanged. Template passes both. Literal alt "EPAM AI/Run Codemie logo" becomes "Logo".
6. Brand CSS and head tags are applied in `keycloakify.tsx` before `createRoot` (no flash). Title, favicon, `brand.css` link: set via DOM properties only.
7. Email theme `codemie` (type `email`, `parent=base`) overrides only `html/template.ftl`, the layout wrapper of every Keycloak mail. Subject and body keep Keycloak's keys. The realm display name fills the product name in them (slice 2/3 set it). Authoring route (keycloakify email support or a post-build step adding `email/` to the jar) is the plan's choice. The jar must contain `theme/codemie/email/`. Same jar and image: `multistage.kc-theme.Dockerfile` needs no change.

## Requirements

- `Login.tsx:76` heading uses the product name. Remove vendor literals from `index-keycloak.html` (title `Sign in`, drop manifest and `theme-color` links), `StandaloneLayout.tsx:67`, and `EPAM SSO` in `.keycloakify/realm-kc-26.template.json` (use `SSO`).
- Logo `alt` = `<product name> logo`. Light or dark logo follows `useTheme().isDark`.
- Email `template.ftl` HTML-escapes every property value. Logo missing: show the product name as text. Palette keys missing: use the neutral email palette per key (below).
- README gains a short section: the three states, the neutral default, the stand check.

## CONTRACT (child theme, produced by slice 2 and 3)

Child name: `[a-z0-9-]+`, not `codemie`. Realm `loginTheme` and `emailTheme` both equal it. Tree (same inside a JAR under `theme/<name>/` or a mounted directory `<name>/`):

```
login/theme.properties          parent=codemie + brand.* keys
login/resources/css/brand.css   byte-identical to the kit brand.css (colours dark/light, fonts, fontFaceCSS)
login/resources/img/<files>     logos, favicons (names as in assets.*)
email/theme.properties          parent=codemie + brand.* keys
email/messages/messages_en.properties   optional subject/body overrides
```

Properties files: UTF-8, one key per line, no value containing `${`, `<`, `>`, `"` or `\`+newline. Values come from the package (already pattern-checked by the schema).

| Key (login/theme.properties) | Package field | Required | Format |
|---|---|---|---|
| `brand.version` | none | yes | literal `1` |
| `brand.product.name` | `product.name` | yes | text, up to 100 chars |
| `brand.product.shortName` | `product.shortName` | no | text |
| `brand.logo.light` | `assets.logoLight` | yes | file in `img/`, `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` |
| `brand.logo.dark` | `assets.logoDark` | yes | same |
| `brand.favicon` | `assets.favicon` | no | same |
| `brand.faviconSvg` | `assets.faviconSvg` | no | same |

`assets.manifest` is not used on Keycloak. `brand.css` presence is part of the child; the parent cannot detect a missing file, so slice 3 validates it.

| Key (email/theme.properties) | Package field | Required | Format |
|---|---|---|---|
| `brand.version`, `brand.product.name` | as above | yes | as above |
| `brand.email.logo` | `email.images.logo` | no | absolute `https://` URL to a PNG/JPG/GIF, or `data:image/png;base64,...`. SVG is not allowed. Slice 3 chooses the URL so recipients can reach it |
| `brand.email.color.primary`, `.primaryText`, `.text`, `.background`, `.surface` | `email.palette.*` | no | `#RRGGBB` |
| `brand.email.signature` | `email.signature` | no | plain text, `\n` for line breaks |

Neutral email palette: primary `#374151`, primaryText `#FFFFFF`, text `#111827`, background `#F3F4F6`, surface `#FFFFFF`.

Realm fields (not theme files; slice 2 parametrises, slice 3 fills): `displayName` = `product.name`; `smtpServer.fromDisplayName` = `email.senderName`; `loginTheme` and `emailTheme` = child name. Slice 2 must keep the `codemie` parent installed. A ConfigMap delivery needs `items` path mapping and stays under 1 MiB (slice 2).

## Acceptance criteria

1. Branded properties: login shows product name in heading, `<title>` and logo `alt`; logo `src` = `resourcesPath/img/<file>` (light or dark); `brand.css` linked; favicon links set.
2. Rendered Keycloak DOM has no match for `/codemie|epam|ai\/run/i` in any of the three states (vitest, `Login` and `Template`).
3. `unbranded` and `incomplete` render the neutral default (decision 3). `incomplete` logs the missing keys. Unsafe values (`${`, `<`) and a wrong `brand.version` yield `incomplete`.
4. Keycloak origin never calls `getBrand()`.
5. Jar contains `theme/codemie/email/` with `parent=base` and `html/template.ftl` reading only `properties['brand.*']`. Static test checks keys and absence of vendor literals. Real FTL render checked once on the local stand and noted in the MR.
6. Source guard test: `src/authentication/keycloak-theme/**` (comments excluded) and `index-keycloak.html` contain no vendor literal.
7. `StandaloneLayout` tests pass unchanged for the main app and cover `logoNode` and `showGradients`.
8. Slice 2 (not here): chart delivers the tree, parametrises `spec.themes`, SMTP sender. Story AC5 and AC6, and apply-theme output, are slice 2/3.

## Tests (vitest, `npm run test:unit`)

`login/__tests__/brand.test.ts` (resolver, head application), `Login.test.tsx` and `Template.test.tsx` (fake `kcContext`, `useTheme` mocked), `email.test.ts` (static FTL checks), `literals.test.ts` (guard).

## Non-goals

- Chart, ConfigMap, Helm, `spec.themes`, SMTP, `apply-theme`, kit schema, docs pages (slices 2 and 3).
- Building or publishing a customer theme image; new Dockerfile steps.
- Account theme, locales beyond `en`, per-mail-id copy, new package fields.
- Removing vendor SVG and gradient assets from the shared bundle (not rendered on Keycloak).
- Changing the main-app brand flow (`getBrand`, `brand.css`, `/brand/*`).
- Platform (non-Keycloak) emails; Keycloak-to-platform auth bridges.
- Real-Keycloak e2e in CI.
