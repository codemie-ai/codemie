# EPMCDME-18032 ACS Boundary Architecture Test Implementation Plan

> **For agentic workers:** Steps use checkbox (`- [ ]`) syntax for tracking. Commit per task using the repository's existing convention.

**Goal:** One AST guard in `tests/architecture/` that fails CI when code outside the ACS package imports ACS internals, holds `acs_`/`acs.` literals, or sets `acs.*` settings.

**Architecture:** A pure-AST checker in the test module itself. `check_module(rel_path, source)` checks one module given its path relative to a `src` root. `check_src(src_root, host_package)` runs it over every `*.py` under that root. Synthetic sources cover AC1–AC12, and the real `src/` tree covers AC13. No database and no fixtures beyond `tmp_path`.

**Tech Stack:** Python 3.12, `ast`, `re`, pytest (root run: `--import-mode=importlib -n 3`).

**Requirements:** `story.md` and `ticket.local.md` in this task dir (AC1–AC14, D1–D12). Research: `technical-analysis.md`.

## Acceptance criteria

- [ ] `make test` runs the new guard with the other `tests/architecture` guards, and it passes without PostgreSQL (AC14).
- [ ] A `src/codemie` module that imports any `codemie_acs` module other than `api`/`bootstrap`, in any import form, fails. The message names the path, the line and the rule (AC1, AC4, AC5).
- [ ] `codemie_acs.models` can be imported only from `codemie_acs/service` and `codemie_acs/repository`. `legacy` must not import it (AC2).
- [ ] ACS routers and `codemie_acs/rest_api/security.py` import only `rest_api.schemas` and `service` from `codemie_acs` (AC3).
- [ ] Non-legacy `codemie_acs` modules import only the six shared modules. `codemie.rest_api.security.authentication` is allowed only in routers and `rest_api/security.py` (AC6, AC7, AC7a).
- [ ] An `acs.*` `set_config`/`SET LOCAL` passes only in `clients/postgres.py`, `codemie_acs/repository` and `external/alembic/versions`. Other settings are ignored (AC8, AC9).
- [ ] A word-start `acs_`/`acs.` literal (any case) fails outside the allowed places. Package names such as `"codemie_acs.api"` pass, `acs_*` literals in `clients/postgres.py` fail, and only the listed SAML literals in `enterprise/mcp_auth` pass (AC10–AC12).
- [ ] The real tree passes with no `src/codemie_acs` and with an empty one, and the check fails when no host-package module was scanned (AC13).

## Global Constraints

- Scan `src/` only, never `tests/` (D3). `.py` files only.
- Shared list, module by module (D7, D11): `codemie.configs.config`, `codemie.configs.logger`, `codemie.clients.postgres`, `codemie.core.exceptions`, `codemie.rest_api.security.user`, `codemie.utils.leader_lock`.
- Literal regex: `(?<![a-z0-9_])acs[_.]` with `re.IGNORECASE` (D1, D8), applied to every `str` `ast.Constant` (docstrings and f-string parts included).
- SAML exemption: `{"codemie/enterprise/mcp_auth/": frozenset({"acs_url="})}`. The value must match the whole constant exactly. The folder itself is not exempt (D5).
- Router modules: `codemie_acs.rest_api.routers` and below. The "facade" is any module of `codemie_acs.service` (D6).
- No explanatory code comments. Keep a module docstring and Apache header like `tests/architecture/test_routing_meta_isolation.py:1-39`. No docs pages, no Postgres.

## Review Focus

- `from codemie.configs import config, logger` must pass, while `from codemie.configs import customer_config` and `import codemie.configs` fail. Pinned in Task 2.
- A relative import inside `codemie_acs/legacy/__init__.py` (where the package is the module itself) must resolve correctly. Pinned in Task 1.
- `"codemie_acs.models"` passed to `importlib.import_module` from `src/codemie` fails package rule 1, but the literal rule does not flag it (`_acs.` is not at a word start). Pinned in Task 1 and Task 4.
- A syntax error in a scanned file should surface as a test error, not a silent skip. `ast.parse` raises; do not catch it.
- Mixed-case `SET LOCAL "ACS.actor_id"` (quoted, upper case) is still an acs setting. Pinned in Task 3.

---

### Task 1: Checker core, import collection, package rule 1 and ACS data rule

**Files:** Create `tests/architecture/test_acs_boundary.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str
    def __str__(self) -> str: ...  # f"{path}:{line}: [{rule}] {detail}"

def check_module(rel_path: str, source: str) -> list[Violation]: ...
def _imports(rel_path: str, tree: ast.Module) -> list[tuple[str, int]]: ...
```
Rule ids: `"package-1"`, `"acs-data"`. Later tasks add `"acs-router"`, `"package-2"`, `"acs-setting"` and `"acs-literal"`.

`_imports` yields fully dotted targets:
- `import a.b` gives `a.b`.
- `from m import n` gives `m.n` for each alias. The bare `m` is not yielded.
- A relative `from` is resolved against the module's package (`__init__.py` is its own package).
- `importlib.import_module("x")` or `import_module("x")` with a constant first argument gives `x`.

Imports are collected with `ast.walk`, so in-function imports count. A target matches a prefix `p` when it equals `p` or starts with `p + "."`.

Rules:
- `package-1` applies when the importer is under the `codemie` package and the target is in `codemie_acs`. It passes only for `codemie_acs.api` and `codemie_acs.bootstrap`.
- `acs-data` applies when the target is under `codemie_acs.models`. It passes only for importers under `codemie_acs.service` and `codemie_acs.repository`.

- [ ] **Step 1: Write the failing tests.**
  - `test_violation_names_module_line_and_rule`: `str(v)` contains `codemie/service/assistant/x.py:2` and `package-1`.
  - `test_forbidden` is parametrized `(rel_path, source, rule)` and asserts `rule in {v.rule for v in check_module(...)}`. Rows:
    - Assistant module with `from codemie_acs.models import AcsGrant` gives `acs-data` and `package-1`.
    - Assistant module with `from codemie_acs.service import x` gives `package-1`.
    - AC5 import forms from an assistant module, each giving `package-1`: `import codemie_acs.models`, `from codemie_acs import models`, an in-function import, and `importlib.import_module("codemie_acs.service")`.
    - `codemie_acs/legacy/__init__.py` with `from ..models import M` gives `acs-data`.
    - `codemie_acs/legacy/a.py` with `from ..models import M` gives `acs-data`.
    - `codemie_acs/api.py`, `codemie_acs/bootstrap.py` and `codemie_acs/rest_api/routers/r.py` each importing models give `acs-data`.
  - `test_allowed` is parametrized `(rel_path, source)` and asserts `== []`. Rows:
    - An assistant module importing `codemie_acs.api` and `codemie_acs.bootstrap`.
    - `codemie_acs/service/s.py` and `codemie_acs/repository/r.py` importing `codemie_acs.models` (absolute and relative).
- [ ] **Step 2:** Run `poetry run pytest tests/architecture/test_acs_boundary.py -p no:xdist -q`. Expected: fails with `NameError: check_module`.
- [ ] **Step 3:** Implement `Violation`, `_imports`, `_module_name(rel_path) -> tuple[str, bool]` (dotted name, is_package) and `check_module` with the two rules.
- [ ] **Step 4:** Re-run the command from Step 2. Expected: PASS.

Test-first: yes — `test_forbidden`/`test_allowed` rows for AC1, AC2, AC4 and AC5 fail with `NameError` until `check_module` exists.

### Task 2: Package rule 2 and router rule

**Files:** Modify `tests/architecture/test_acs_boundary.py`

**Interfaces:** consumes `_imports` and `check_module` from Task 1. Module constants: `SHARED_CODEMIE_MODULES: tuple[str, ...]` (Global Constraints) and `ROUTER_ONLY_CODEMIE_MODULES = ("codemie.rest_api.security.authentication",)`.

Rules:
- `package-2` applies when the importer is in `codemie_acs` but not under `codemie_acs.legacy`, and the target is in `codemie`. It passes when the target is under a shared module, or under the authentication module and the importer is a router module or `codemie_acs.rest_api.security`.
- `acs-router` applies when the importer is a router module or `codemie_acs.rest_api.security`, and the target is in `codemie_acs`. It passes only for targets under `codemie_acs.rest_api.schemas` or `codemie_acs.service`.

- [ ] **Step 1: Add rows.**
  - Forbidden:
    - `codemie_acs/service/s.py` with `from codemie.core.ability import Ability` gives `package-2` (AC6).
    - The same file with `from codemie.configs import customer_config` gives `package-2`, and with `import codemie.configs` also gives `package-2` (AC7).
    - `codemie_acs/service/s.py` and `codemie_acs/repository/r.py` each with `from codemie.rest_api.security.authentication import authenticate` give `package-2` (AC7a).
    - `codemie_acs/rest_api/routers/r.py` and `codemie_acs/rest_api/security.py`, each importing `codemie_acs.repository.x`, `codemie_acs.models` and `codemie_acs.legacy.x`, give `acs-router` (AC3).
  - Allowed:
    - `codemie_acs/legacy/a.py` importing `codemie.core.ability`.
    - A service module importing all six shared modules plus `from codemie.configs import config, logger`.
    - A router and `rest_api/security.py` importing `authenticate`, `codemie_acs.rest_api.schemas` and `codemie_acs.service.facade`.
- [ ] **Step 2:** Run the Task 1 command. Expected: the new forbidden rows FAIL.
- [ ] **Step 3:** Add the two rules to `check_module`.
- [ ] **Step 4:** Re-run. Expected: PASS.

Test-first: yes — the service-imports-`codemie.core.ability` row fails because no `package-2` violation is reported yet.

### Task 3: Settings rule

**Files:** Modify `tests/architecture/test_acs_boundary.py`

Rule `acs-setting` reports:
- any `str` constant that matches `set_config\s*\(\s*'acs\.` or `set\s+local\s+"?acs\.` (IGNORECASE), and
- any `ast.Call` whose function name or attribute is `set_config` and whose first argument is a `str` constant starting with `acs.` (case-insensitive).

It is allowed in `codemie/clients/postgres.py`, `codemie_acs/repository/`, and `external/alembic/versions/`. Settings other than `acs.` never match.

- [ ] **Step 1: Add rows.**
  - Forbidden: the assistant module and `codemie_acs/service/s.py`, each with `text("SELECT set_config('acs.actor_id', :v, true)")`, `"SET LOCAL acs.channel = 'web'"`, `'SET LOCAL "ACS.actor_id" = 1'` and `func.set_config("acs.reason", r, True)`, give `acs-setting` (AC8).
  - Allowed (each asserted with `"acs-setting" not in rules`):
    - The same calls in `codemie/clients/postgres.py`, `codemie_acs/repository/r.py` and `external/alembic/versions/abc_acs.py` (`acs.gap_rule`).
    - `f"SET LOCAL statement_timeout = '{s}s'"`, `"SET LOCAL lock_timeout = 5"` and `"SELECT set_config('search_path', :p, true)"` in `codemie/repository/cli_analytics/postgres/x.py` (AC9, asserted `== []`).
- [ ] **Step 2:** Run. Expected: the forbidden rows FAIL.
- [ ] **Step 3:** Add the rule.
- [ ] **Step 4:** Re-run. Expected: PASS.

Test-first: yes — the `set_config('acs.actor_id')` row in `service/assistant` reports no `acs-setting` yet.

### Task 4: String literal rule and SAML list

**Files:** Modify `tests/architecture/test_acs_boundary.py`

**Interfaces:** `ACS_LITERAL = re.compile(r"(?<![a-z0-9_])acs[_.]", re.IGNORECASE)` and `SAML_LITERALS: dict[str, frozenset[str]]` (Global Constraints).

Rule `acs-literal`:
- Skipped under `codemie_acs/` and `external/alembic/versions/`.
- In `codemie/clients/postgres.py`, only matches of `acs_` fail.
- Elsewhere, any match fails unless the path starts with a `SAML_LITERALS` key and the whole constant is in that key's set.

- [ ] **Step 1: Add rows.**
  - Forbidden (`acs-literal`):
    - The assistant module with `"SELECT * FROM acs_grant"`, `"codemie.acs_grant"`, `"acs.actor_id"` or `"ACS_GRANT"` (AC10).
    - `codemie/clients/postgres.py` with `"SELECT mode FROM acs_mode"` (AC11b).
    - `codemie/enterprise/mcp_auth/_x.py` with `"acs_token"`, and with `"see acs_url="` (not an exact match) (AC12).
  - Allowed (`"acs-literal" not in rules`):
    - `codemie_acs/service/s.py` with `"acs_grant"`.
    - `external/alembic/versions/v.py` with `"acs_grant"`.
    - `codemie/clients/postgres.py` with `"acs.actor_id"`.
    - An assistant module with `"see codemie_acs.api"` and `"tracs_x facs.y"` (AC11, D1).
    - `codemie/enterprise/mcp_auth/_initiate.py` with `f"acs_url={u}"` (AC12).
- [ ] **Step 2:** Run. Expected: the forbidden rows FAIL.
- [ ] **Step 3:** Add the rule.
- [ ] **Step 4:** Re-run. Expected: PASS.

Test-first: yes — the `"SELECT * FROM acs_grant"` assistant row reports no `acs-literal` yet.

### Task 5: Real-tree scan with empty-scan guard

**Files:** Modify `tests/architecture/test_acs_boundary.py`

**Interfaces:**
```python
SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
def check_src(src_root: Path, host_package: str = "codemie") -> None: ...
```
`check_src` parses every `src_root.rglob("*.py")` and passes paths relative to `src_root` in POSIX form. It raises `AssertionError` when no file under `src_root / host_package` was scanned, or when any violation is found. The message lists `str(v)` one per line. `host_package` is the hook for the second package root (EPMCDME-18033). That ticket is not implemented here.

- [ ] **Step 1: Write the tests.**
  - `test_real_src_tree_is_clean`: `check_src(SRC_ROOT)`.
  - `test_tree_without_acs_package_passes`: `tmp_path/codemie/a.py`.
  - `test_tree_with_empty_acs_package_passes`: adds an empty `tmp_path/codemie_acs/__init__.py`.
  - `test_tree_without_host_modules_fails`: only `codemie_acs/__init__.py`, under `pytest.raises(AssertionError)`.
  - `test_tree_violation_is_reported`: `codemie/service/assistant/x.py` importing `codemie_acs.models`. The `AssertionError` message contains `codemie/service/assistant/x.py:1`.
- [ ] **Step 2:** Run. Expected: fails with `NameError: check_src`.
- [ ] **Step 3:** Implement `check_src`.
- [ ] **Step 4:** Re-run the file, then `poetry run pytest tests/architecture -q` (with xdist). Expected: PASS. Today's `"acs_url="` in `_initiate.py` passes.

Test-first: yes — `test_tree_without_host_modules_fails` fails with `NameError` until `check_src` exists.

## Negative-constraint pass

- Does not scan `tests/` (D3, NG2): Task 5 walks `src_root` only. No task writes `tests/` rules or `codemie_acs.testing` checks.
- The SAML folder is not exempt as a whole (D5): Task 4 exempts exact literals per path, and the `"acs_token"` row pins this.
- Other settings are not checked (AC9): Task 3 patterns anchor on `acs.`, and the timeout and `search_path` rows pin this.
- A literal that names the package passes (D1): Task 4 uses the word-start regex, and the `"see codemie_acs.api"` row pins this.
- `legacy` does not import models: Task 1 rows. Only `acs.*` names pass in `clients/postgres.py` (AC11b): Task 4.
- No PostgreSQL (AC14): every task is pure AST with `tmp_path` only.
- Out of scope, and no task touches it: creating `src/codemie_acs`, `pyproject`/Sonar/Ruff/guide edits (NG3), codemie-enterprise CI (NG1), un-prefixed SQL names (NG4), `func.acs_*` checks (per caller and ticket), docs pages, and code comments.
