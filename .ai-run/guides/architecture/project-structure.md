# Project Structure

## Main Packages

`codemie` contains backend application logic; `codemie_tools` contains reusable tool integrations; `codemie_acs` contains the access control system (ACS), tested on a real PostgreSQL 17 with `make test-acs`.

| Area | Use |
|---|---|
| `src/codemie/rest_api/` | FastAPI app, routers, request security |
| `src/codemie/service/` | Business services and orchestration |
| `src/codemie/repository/` | Persistence and storage abstractions |
| `src/codemie/agents/` | LangChain agent runtime |
| `src/codemie/workflows/` | LangGraph workflow execution |
| `src/codemie_tools/` | Agent-facing tools and external adapters |

Evidence: Poetry includes the three packages from `src` at `pyproject.toml:16`.

### `codemie_acs` import rules

- `codemie` imports only `codemie_acs/api.py` (the forms), `codemie_acs/context_api.py` (the request and worker context) and `codemie_acs/bootstrap.py`. Tests may also import `codemie_acs/testing.py`.
- Only `codemie_acs/legacy` imports feature modules of `codemie` (for example `Ability`, and the models and repositories of assistants, integrations and conversations).
- Other `codemie_acs` modules import only the configuration, `clients/postgres.py`, the exceptions, the `User` model, the logger and `service/monitoring/base_monitoring_service.py` (alarms).
- `codemie_acs/rest_api` and `codemie_acs/testing.py` may also import `rest_api/security/authentication.py` (`authenticate`, `finish_authentication`).
- `codemie_acs/legacy` does not import `codemie_acs/models.py`.

## Where New Code Belongs

Choose the narrowest existing package that owns the behavior.

| Avoid | Prefer |
|---|---|
| Adding integration logic to routers | Put provider logic in services or `codemie_tools` adapters |
| Mixing workflow node behavior with generic service code | Use `src/codemie/workflows/nodes/` for node behavior |
| Putting save-time contract analysis (derivation, simulation, mode policy) in nodes or services | `src/codemie/workflows/contracts/`, a leaf package; API issue shaping and the tool-schema resolver stay in `src/codemie/workflows/validation/`; see `.ai-run/guides/workflows/langgraph-workflows.md` (Contract Linker Package) |
| Creating new top-level packages without precedent | Extend the existing package boundary |

Evidence: integration-heavy tool packages exist under `src/codemie_tools/git/`, `src/codemie_tools/cloud/`, and `src/codemie_tools/qa/`.
