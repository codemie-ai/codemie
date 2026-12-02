# [G0] AD-2 import test in codemie: only ACS code touches ACS data — Story

**Date**: 2026-12-01
**Status**: Approved
**Architecture review**: intent, 2026-12-01, 966c2226f169
**Ticket**: EPMCDME-18032

---

## Context

- The ACS design was updated after this ticket was created. ACS code now lives in its own import package, `src/codemie_acs`, next to `src/codemie` (spine AD-1, decided 2026-12-01). The ticket's old paths `service/acs`, `repository/acs` and `rest_api/models/acs.py` are now `codemie_acs/service`, `codemie_acs/repository` and `codemie_acs/models.py`. AD-2 adds two package import rules, and the string literal allow-list is decided, so the ticket's open question is closed.
- `tests/architecture/` holds one guard today, `test_routing_meta_isolation.py`. It parses `src/codemie` with `ast`, has no marker and no conftest, and runs in the root test run (`make test`). The closest import-rule example is `tests/codemie/repository/cli_analytics/test_layering.py`. Neither test checks made-up source.
- `src/codemie_acs` does not exist on main. Part G0.1 (ACS test target, same story EPMCDME-18030) adds it empty. Today the scan of the real tree finds nothing to stop, so the failing cases of this ticket are shown on made-up modules.
- Today `src/` holds one string literal with `acs_`: the SAML part `"acs_url="` in `enterprise/mcp_auth/_initiate.py`. The other SAML names there (`build_saml_acs_url`, `_SAML_ACS_PATH`, `"/saml/acs"`) are identifiers or literals with no `acs_` or `acs.`. Every `set_config` and `SET LOCAL` today sets `statement_timeout`, `lock_timeout` or `search_path` (`spend_logs_repository.py`, `repository/cli_analytics`, migrations).
- The shared modules of codemie that AD-2 names are `codemie.configs.config` (configuration), `codemie.configs.logger`, `codemie.clients.postgres`, `codemie.core.exceptions` and `codemie.rest_api.security.user` (the `User` model).
- Related: EPMCDME-18033 (G0.3) runs this same test in the codemie-enterprise CI and is blocked by this ticket. A separate guard, `tests/architecture/test_acs_test_seam.py` (test-seam.md §6), owns the rules for `tests/` and for `codemie_acs.testing`.

---

## Complexity

**Size**: S (11/36) · **Recommended flow**: sdlc-light

One self-contained test module in `tests/architecture/`, no production code. The risk is moderate because no existing guard checks string literals, `func` calls or setting names, or runs on made-up sources.

---

## Story

**As a** developer of codemie, **I want** a CI test that stops any code outside the ACS package from importing ACS internals, touching `acs_*` tables or functions, or setting `acs.*` database settings, **so that** no layer can build a second, divergent access rule next to ACS.

---

## Background

ACS is the single policy decision point. If a feature service, repository or model reads `acs_*` tables, calls `acs_*` SQL functions or writes grants directly, the platform gets a second access rule that drifts from ACS (spine AD-2). ACS code merges into main ticket by ticket, so the guard must be in place before the first ACS code lands. Main has no ACS code yet, so the test prevents later mistakes and changes no behaviour today.

---

## Acceptance Criteria

Import rule: ACS data (AD-2)

- [ ] AC1: Given a module under `src/codemie/service/assistant` that imports `codemie_acs/models.py` or anything in `codemie_acs/service`, when the architecture tests run in CI, then the test fails and names the module, the line and the broken rule.
- [ ] AC2: Given any module other than those of `codemie_acs/service` and `codemie_acs/repository` (for example `codemie_acs/legacy`, `codemie_acs/rest_api`, `codemie_acs/api.py` or `codemie_acs/bootstrap.py`) that imports `codemie_acs/models.py`, when the test runs, then it fails. Given a module of `codemie_acs/service` or `codemie_acs/repository` that imports it, then it passes.
- [ ] AC3: Given an ACS router or `codemie_acs/rest_api/security.py` that imports `codemie_acs/repository`, `codemie_acs/models.py` or `codemie_acs/legacy`, when the test runs, then it fails. Given one that imports only `codemie_acs/rest_api/schemas.py` and `codemie_acs/service`, then it passes.

Package rule 1: codemie uses ACS only through its entry modules

- [ ] AC4: Given a module of `src/codemie` that imports `codemie_acs/api.py` or `codemie_acs/bootstrap.py`, when the test runs, then it passes. Given one that imports any other module of `codemie_acs`, then it fails.
- [ ] AC5: Given a forbidden import written as `import codemie_acs.models`, `from codemie_acs import models`, an import inside a function, an `importlib.import_module` call with a constant name, or a relative import inside `codemie_acs`, when the test runs, then each form fails the same way as a plain `from … import`.

Package rule 2: only the legacy adapter reaches into codemie features

- [ ] AC6: Given a module of `codemie_acs/service` that imports a feature module of codemie (for example `codemie.core.ability`), when the test runs, then it fails. Given the same import in `codemie_acs/legacy`, then it passes.
- [ ] AC7: Given a module of `codemie_acs/service` that imports only the shared modules on the test's list (`codemie.configs.config`, `codemie.configs.logger`, `codemie.clients.postgres`, `codemie.core.exceptions`, `codemie.rest_api.security.user`, `codemie.utils.leader_lock`), when the test runs, then it passes. Given `from codemie.configs import customer_config`, then it fails.
- [ ] AC7a: Given an ACS router or `codemie_acs/rest_api/security.py` that imports `codemie.rest_api.security.authentication`, when the test runs, then it passes. Given the same import in `codemie_acs/service` or `codemie_acs/repository`, then it fails.

Settings rule

- [ ] AC8: Given a module of `src/codemie/service/assistant` or of `codemie_acs/service` that sets an `acs.*` setting through `set_config` or `SET LOCAL`, when the test runs, then it fails. Given the same call in `clients/postgres.py`, in `codemie_acs/repository` (its SQL sources included), or in a migration under `src/external/alembic/versions` (for example one that sets `acs.gap_rule`), then it passes.
- [ ] AC9: Given the `set_config` and `SET LOCAL` calls of today for `statement_timeout`, `lock_timeout` and `search_path` (for example in `repository/cli_analytics`), when the test runs, then it passes.

String literal rule

- [ ] AC10: Given a module of `src/codemie/service/assistant` that holds a string literal with `acs_` or `acs.` at the start of a word (for example `"SELECT * FROM acs_grant"`, `"codemie.acs_grant"` or `"acs.actor"`), in any letter case, when the test runs, then it fails.
- [ ] AC11: Given a string literal with `acs_` or `acs.` in a module of `src/codemie_acs`, in `src/external/alembic/versions`, or an `acs.*` setting name in `clients/postgres.py`, when the test runs, then it passes. Given a literal that names the package, for example `"see codemie_acs.api"`, in a `src/codemie` module, then it passes.
- [ ] AC11b: Given `clients/postgres.py` with a string literal that names an `acs_*` table or function (for example `"SELECT mode FROM acs_mode"`), when the test runs, then it fails. Only `acs.*` setting names pass there.
- [ ] AC12: Given the SAML code of today in `enterprise/mcp_auth` (the literal `"acs_url="`), when the test runs, then it passes. Given a new literal with `acs_` in `enterprise/mcp_auth` that is not on the SAML list, then it fails.

SQL function call rule

- [ ] AC12a: Given a module of `src/codemie/repository` that calls an ACS SQL function in SQLAlchemy form, `func.acs_<name>(...)`, in any letter case, when the test runs, then it fails. Given the same call in `codemie_acs/service` or `codemie_acs/repository`, then it passes.

Real tree and CI

- [ ] AC13: Given main with no `src/codemie_acs` package, and given main with the empty package of G0.1, when the root test run executes, then the test passes in both cases and fails if it scanned no `src/codemie` module at all.
- [ ] AC14: Given the root test run (`make test`), when it runs, then the test runs with the other `tests/architecture` guards and needs no PostgreSQL.

---

## Out of Scope

- NG1: Running the test in the codemie-enterprise CI. That is EPMCDME-18033 (G0.3). This ticket only keeps the checker reusable for a second package root.
- NG2: Rules for `tests/`: test imports of `codemie_acs.testing`, patch targets and `dependency_overrides`. These belong to `tests/architecture/test_acs_test_seam.py` (test-seam.md §6).
- NG3: The ACS test target, the empty `src/codemie_acs` package and the AD-2 text in `.ai-run/guides/architecture/project-structure.md`. These belong to G0.1.
- NG4: Checks of SQL text that names an `acs_*` table without the prefix (for example through a variable or a synonym). The test checks imports, literals and setting calls, as AD-2 gives.

---

## Decisions

- D1: Does the string check match `acs_` / `acs.` anywhere in a literal, or only at the start of a word? → Only at the start of a word: the character before `acs` is not a letter, digit or `_`. So `codemie_acs.api` passes, and `acs_grant`, `codemie.acs_grant` and `acs.actor` fail. — user
- D2: The ticket's open question, which modules may hold an `acs_` / `acs.` literal → each module of `src/codemie_acs`, `src/external/alembic/versions`, and `clients/postgres.py` for the names of the `acs.*` settings. The check examines `src/` only, not `tests/`. — proposed by PO: decided in spine AD-2 on 2026-12-01; this also unblocks EPMCDME-18033.
- D3: Do the import rules scan `tests/`? → No. All rules of this test scan `src/` only. The rules for `tests/` are in `test_acs_test_seam.py`. — proposed by PO: test-seam.md §1 and §6 put ACS tests in `tests/codemie_acs` with access to internals, and give the test-side rules to a separate guard.
- D4: How do the failing cases run while main has no ACS code? → The test runs its checker on made-up module sources for each rule (AC1–AC12) and on the real `src/` tree (AC13). — proposed by PO: technical analysis, the real tree has nothing to stop.
- D5: How is the SAML code exempt? → Only the known SAML literals of `enterprise/mcp_auth` are on a list in the test (today `"acs_url="`). The folder as a whole is not exempt. — proposed by PO: spine Consistency Conventions; exempting the folder would also hide a future ACS literal there.
- D6: What is "the facade" in the router rule while its module does not exist? → Any module of `codemie_acs/service`. A later ticket may narrow this to the facade module as a change of the test. — proposed by PO: the design names the facade's layer, not its file.
- D7: How fine is the shared-module list? → Module by module: `codemie.configs.config`, `codemie.configs.logger`, `codemie.clients.postgres`, `codemie.core.exceptions`, `codemie.rest_api.security.user`. Through the package `codemie.configs`, only the names `config` and `logger` pass. A change of the list is a change of the test. — proposed by PO: spine AD-2 names these modules and the logger; `codemie.configs` also re-exports feature configuration.
- D12: Must the test also fail on an ACS SQL function called as `func.acs_*(...)` outside `codemie_acs/service` and `codemie_acs/repository`? → Yes, AC12a. AD-2 forbids such calls, and the literal rule alone does not see attribute access. — user
- D13: How does the installer in `clients/postgres.py` read the `acs_mode` row once per transaction (spine AD-14)? → `codemie_acs/bootstrap.py` registers a mode reader with the installer at startup; the read itself is in `codemie_acs/repository`. `clients/postgres.py` holds only `acs.*` setting names, and an `acs_mode` literal there fails the test (AC11b). The installer gets the current `AcsContext` the same way: `codemie_acs/bootstrap.py` registers a context reader with it. Thus `clients/postgres.py` imports nothing from `codemie_acs`, and no import cycle forms with `codemie_acs/repository`, which imports `clients/postgres.py`. — user
- D10: May an ACS migration set an `acs.*` setting? → Yes. `src/external/alembic/versions` is an allowed place for the settings rule, as it already is for the literal rule. — proposed by PO: architecture review; spine AD-36 puts a fixed copy of each ACS SQL source in a migration, and the translator sets `acs.gap_rule` and the reverse-writer trigger sets `acs.origin`.
- D11: What may be added to the shared-module list, and what do the ACS jobs and routers need? → The modules that spine AD-2 names (`codemie.configs.config`, `codemie.configs.logger`, `codemie.clients.postgres`, `codemie.core.exceptions`, `codemie.rest_api.security.user`) are fixed members of the list. A new module joins the list only when it holds no access rule and imports no feature module of codemie (no governed-type model, repository or service). `codemie.utils.leader_lock` meets this (it imports only `clients/postgres` and the logger) and is on the list for the ACS jobs. `codemie.rest_api.security.authentication` does not meet it, so only the ACS routers and `codemie_acs/rest_api/security.py` may import it, for `authenticate`. — proposed by PO: architecture review; spine AD-39 and the Advisory locks convention (`LeaderLockContext`), api-contract.md (routers depend on `authenticate`).
- D14: What counts as "an ACS router" in AC3 and AC7a? → Every module of `codemie_acs/rest_api`, wherever the file sits in it. Those modules may import `codemie_acs/rest_api` itself (schemas, `security.py`, sibling routers) and `codemie_acs/service`, nothing else of `codemie_acs`. A module of `codemie_acs` outside `codemie_acs/rest_api` that imports or calls `fastapi.APIRouter` fails (`acs-router-location`), so a router cannot sit where the router rule does not look. — user: MR review found that a router outside `rest_api/routers` escaped AC3, and that the routers package could not import its own routers or `rest_api/security.py`.
- D8: Is the string check case-sensitive? → No. `ACS_GRANT` fails like `acs_grant`. — proposed by PO: PostgreSQL folds unquoted names, and the scan of today gives the same result either way.
- D9: Owner, release and risk → Development team; ACS release (the first release that contains ACS); risk low, because main has no ACS code and the test only stops later mistakes. — proposed by PO: G0.toml entry 2.

---

## Open Questions

- None

---

## Sources

- `docs/ACS-Design/initiative-barracuda/architecture-barracuda/architecture-barracuda.md` — AD-1, AD-2, Consistency Conventions, Open Item 7
- `docs/ACS-Design/initiative-barracuda/epic-g0-platform-baseline/story-g0-acs-ci-target-ad-2-import-tests-switch-removal-and-the-l2.md` — Part G0.2
- `docs/ACS-Design/initiative-barracuda-ticket-parts/G0.toml` — entry 2
- `docs/ACS-Design/initiative-barracuda/spec-barracuda/test-seam.md` — §1, §6
