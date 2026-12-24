# AGENTS.md

**Purpose**: AI-optimized execution guide for agents working with the CodeMie backend repository.

Detailed project guidance lives under `.ai-run/guides/`, which is the source of truth for AI-assisted development in this repo.

## Guide Imports

<!-- ai-run-init:guide-imports start -->
| Category | Guide Path | Purpose |
|---|---|---|
| Project | `.ai-run/guides/project.md` | Project identity, tracker, source control, and MR adapter context |
| Quality Gates | `.ai-run/guides/quality-gates.md` | Exact validation commands and gate policy |
| Agents | `.ai-run/guides/agents/langchain-agent-patterns.md` | LangChain agent runtime patterns |
| Agent Tools | `.ai-run/guides/agents/agent-tools.md` | Agent-facing tool patterns |
| Custom Tools | `.ai-run/guides/agents/custom-tool-creation.md` | Tool creation workflow |
| Tool Overview | `.ai-run/guides/agents/tool-overview.md` | Toolkit layering overview |
| API | `.ai-run/guides/api/rest-api-patterns.md` | FastAPI router patterns |
| Endpoint Conventions | `.ai-run/guides/api/endpoint-conventions.md` | Route and response conventions |
| Provisioning API | `.ai-run/guides/api/provisioning-api.md` | `/v1/provisioning` rules: client registry, permissions, change reference, all-or-nothing contract |
| Architecture | `.ai-run/guides/architecture/layered-architecture.md` | Layered architecture |
| Project Structure | `.ai-run/guides/architecture/project-structure.md` | Package boundaries |
| Service Layer | `.ai-run/guides/architecture/service-layer-patterns.md` | Service orchestration |
| Database | `.ai-run/guides/data/database-patterns.md` | SQLModel and session patterns |
| Repository | `.ai-run/guides/data/repository-patterns.md` | Repository access patterns |
| Database Optimization | `.ai-run/guides/data/database-optimization.md` | Pagination and batching |
| Elasticsearch | `.ai-run/guides/data/elasticsearch-integration.md` | Elasticsearch repository patterns |
| Error Handling | `.ai-run/guides/development/error-handling.md` | Typed exceptions and handlers |
| Logging | `.ai-run/guides/development/logging-patterns.md` | Safe contextual logging |
| Security | `.ai-run/guides/development/security-patterns.md` | Auth, validation, and secrets |
| Performance | `.ai-run/guides/development/performance-patterns.md` | Async and batching patterns |
| Configuration | `.ai-run/guides/development/configuration-patterns.md` | Config and environment patterns |
| Setup | `.ai-run/guides/development/setup-guide.md` | Local setup and Claude Code Stop hook prerequisites — see [Claude Code Stop Hook](.ai-run/guides/development/setup-guide.md#claude-code-stop-hook) |
| Local Testing | `.ai-run/guides/development/local-testing.md` | Local validation flow |
| CodeMinions Local Stand | `.ai-run/guides/development/codeminions-local-stand.md` | `codeminion-stand`: run UI, backend, sandbox and an agent turn locally on a Mac |
| External Services | `.ai-run/guides/integration/external-services.md` | Integration boundaries |
| Cloud | `.ai-run/guides/integration/cloud-integrations.md` | Cloud provider integrations |
| LLM Providers | `.ai-run/guides/integration/llm-providers.md` | Model provider configuration |
| Request Hedging | `.ai-run/guides/integration/request-hedging.md` | Racing a fast-path tool against the agent pipeline: timeout, cancellation, providers |
| Confluence | `.ai-run/guides/integration/confluence-integration.md` | Confluence integration |
| Jira | `.ai-run/guides/integration/jira-integration.md` | Jira integration |
| X-ray | `.ai-run/guides/integration/xray-integration.md` | X-ray integration |
| A2A | `.ai-run/guides/integration/a2a-integration.md` | A2A protocol version decision and wire-shape markers |
| Google Docs | `.ai-run/guides/integration/google-docs-integration.md` | Google Docs integration |
| MCP | `.ai-run/guides/integration/mcp-integration.md` | MCP configuration and tools |
| Budget Attribution | `.ai-run/guides/integration/budget-attribution.md` | Which budget pays: target → default project → personal, web and CLI |
| CLI Analytics Storage | `.ai-run/guides/integration/cli-analytics-storage.md` | PostgreSQL storage for OTel CLI analytics: settings, sizing, operations |
| CLI Analytics Events | `.ai-run/guides/integration/cli-analytics-events.md` | Contract of the six plugin events: JSON, stored columns, identity and re-sends |
| FAQ Git | `.ai-run/guides/integration/faq-git-integration.md` | Git FAQ (llm_routing_faq) datasource: parser, routing, contracts |
| Headroom | `.ai-run/guides/integration/headroom-integration.md` | Per-assistant context compression: settings, precedence, strategies, deployment, API contract |
| Code Quality | `.ai-run/guides/standards/code-quality.md` | Python and Ruff standards |
| Git Workflow | `.ai-run/guides/standards/git-workflow.md` | Branch, commit, and review conventions |
| Testing | `.ai-run/guides/testing/testing-patterns.md` | pytest policy and patterns |
| Local Verification | `.ai-run/guides/testing/local-verification.md` | Harness sanity, area tests and live API checks before an MR |
| API Testing | `.ai-run/guides/testing/testing-api-patterns.md` | API test patterns |
| Service Testing | `.ai-run/guides/testing/testing-service-patterns.md` | Service test patterns |
| Workflows | `.ai-run/guides/workflows/langgraph-workflows.md` | LangGraph workflow patterns |
| Vulnerability Remediation | `.ai-run/guides/security/README.md` | CVE remediation: order, `/sanity` handoff, traps; routes on to dependencies and images |
| Dependency Remediation | `.ai-run/guides/security/dependencies.md` | Changing a package to fix a CVE: where it is pinned, lock file, enterprise checkout |
| Image Remediation | `.ai-run/guides/security/images.md` | A finding in the image, a build stage or an OS package: rebuild and rescan |
<!-- ai-run-init:guide-imports end -->

## Task Classifier

<!-- ai-run-init:task-classifier start -->
| Category | User Intent | Example Requests | P0 Guide | P1 Guide |
|---|---|---|---|---|
| Architecture | system structure, boundaries, where code belongs | where should this go?; refactor service boundaries | `.ai-run/guides/architecture/layered-architecture.md` | `.ai-run/guides/architecture/project-structure.md` |
| Agents & Tools | agents, tools, toolkits, callbacks | add tool; modify agent; tool schema | `.ai-run/guides/agents/langchain-agent-patterns.md` | `.ai-run/guides/agents/agent-tools.md` |
| API | FastAPI routes, models, validation | add endpoint; change response model | `.ai-run/guides/api/rest-api-patterns.md` | `.ai-run/guides/api/endpoint-conventions.md` |
| Provisioning API | `/v1/provisioning` endpoints for external systems | add provisioning endpoint; new provisioning permission; register a client | `.ai-run/guides/api/provisioning-api.md` | `.ai-run/guides/api/endpoint-conventions.md` |
| Database | SQLModel, repositories, PostgreSQL | add query; change model; optimize DB | `.ai-run/guides/data/database-patterns.md` | `.ai-run/guides/data/repository-patterns.md` |
| Search | Elasticsearch, vector or hybrid search | index stats; ES query; search bug | `.ai-run/guides/data/elasticsearch-integration.md` | `.ai-run/guides/data/database-optimization.md` |
| Development | errors, logging, config, performance | handle error; add logging; config var | `.ai-run/guides/development/error-handling.md` | `.ai-run/guides/development/logging-patterns.md` |
| Security | auth, permissions, validation, secrets | auth bug; sanitize input; secret handling | `.ai-run/guides/development/security-patterns.md` | `.ai-run/guides/development/configuration-patterns.md` |
| Vulnerability Remediation | a scanner or CVE ticket names this repo | fix CVE-XXXX; bump vulnerable package; patch base image; rescan container | `.ai-run/guides/security/README.md` | `.ai-run/guides/quality-gates.md` |
| Integrations | cloud, Jira, Confluence, X-ray, GDocs, MCP | add integration; fix provider call | `.ai-run/guides/integration/external-services.md` | `.ai-run/guides/integration/llm-providers.md` |
| Budget Attribution | which project or personal budget pays for an LLM request | wrong project charged; budget fallback; trigger or workflow billing; LiteLLM customer id | `.ai-run/guides/integration/budget-attribution.md` | `.ai-run/guides/integration/llm-providers.md` |
| CodeMinions Local Stand | run CodeMinions locally, end-to-end check of a session or sandbox change | start the stand; why does `codeminion-stand up` fail; check an agent turn locally | `.ai-run/guides/development/codeminions-local-stand.md` | `scripts/local-stand/README.md` |
| Testing | only when user explicitly asks tests | write tests; run tests; fix failing test | `.ai-run/guides/testing/testing-patterns.md` | `.ai-run/guides/testing/testing-api-patterns.md` |
| Git | only when user explicitly asks git ops | commit; push; create MR | `.ai-run/guides/standards/git-workflow.md` | `.ai-run/guides/quality-gates.md` |
| Workflows | LangGraph workflows and execution | workflow node; transition; interrupt | `.ai-run/guides/workflows/langgraph-workflows.md` | `.ai-run/guides/architecture/service-layer-patterns.md` |
<!-- ai-run-init:task-classifier end -->

## Critical Rules

<!-- ai-run-init:critical-rules start -->
| Rule | Trigger | Action |
|---|---|---|
| Check Guides First | ANY task | Match request to category, load the P0 `.ai-run/guides/` guide before broad code search. |
| Reuse First | Writing a new helper, client, util or constant | Search `src/` for an existing one and reuse or extend it; write a new one only when none fits. |
| Untrusted Tool Input | A tool or endpoint takes a URL, file path, token or regular expression | Follow `.ai-run/guides/development/security-patterns.md`, Untrusted Input In Tools. |
| Backward Compatibility | Changing an API shape, a default, stored data or configuration | Follow `.ai-run/guides/api/endpoint-conventions.md`, Backward Compatibility. |
| Testing | User asks to write, run, or fix tests | Only then work on tests; load `.ai-run/guides/testing/testing-patterns.md` first. |
| Git Operations | User asks to commit, push, create MR, or similar | Only then perform git side effects; load `.ai-run/guides/standards/git-workflow.md` first. |
| Python Environment | Python, Poetry, or tool commands | Load `.ai-run/guides/development/setup-guide.md` or `.ai-run/guides/quality-gates.md` before running. |
| Stop Hook | `make ruff` fails with `poetry: No such file or directory` | Load `.ai-run/guides/development/setup-guide.md` — see **Claude Code Stop Hook** section. |
| Shell | ANY shell command | Use bash/Linux syntax and report commands actually run. |
| Project Conventions | Any project-specific convention | Load the relevant guide; do not infer exact values from this entrypoint. |
<!-- ai-run-init:critical-rules end -->

## Repository Rules

<!-- Outside the ai-run-init managed regions on purpose: the generator preserves content
     outside its markers, and this rule is not derivable from the guides or manifests. -->

| Rule | Trigger | Action |
|---|---|---|
| Sanity Regression | Opening an MR that touches dependencies, the Dockerfile, or security-relevant code | The regression (sanity) suite is not re-run automatically, so the MR description must ask a reviewer to post `/sanity`. The gates an MR passes are listed in `CONTRIBUTING.md`. |

## Commands

<!-- ai-run-init:commands start -->
| Need | Source Guide | Source Evidence | Notes |
|---|---|---|---|
| Setup and local environment | `.ai-run/guides/development/setup-guide.md` | README, Makefile, pyproject | Load before dependency or environment commands. |
| Run the application | `.ai-run/guides/development/setup-guide.md` | README, Makefile | Load before starting local services. |
| Lint, format, build, and verification | `.ai-run/guides/quality-gates.md` | Makefile, pyproject | Use the guide for exact commands and skip policy. |
| Tests and coverage | `.ai-run/guides/testing/testing-patterns.md` | Makefile, pytest config | Only run or write tests when explicitly requested. |
| Secure coding, auth, secret handling | `.ai-run/guides/development/security-patterns.md` | Quality gates guide, Makefile | Application-level security, not vulnerability remediation. |
| Fixing a reported CVE or scanner finding | `.ai-run/guides/security/README.md` | Makefile, pyproject, Dockerfile | Covers dependencies, image rebuild and scan, and the `/sanity` handoff. |
<!-- ai-run-init:commands end -->

## Pre-Delivery Checklist

- Requirements handled and scoped to the user request.
- Relevant `.ai-run/guides/` P0 guide was checked first.
- Project-specific exact values came from a guide, not from this entrypoint.
- Validation commands actually run are reported exactly in the final response.
- Tests are only run or written when explicitly requested.
- Git operations are only performed when explicitly requested.

## Conflict Handling

| Conflict | Action |
|---|---|
| A guide conflicts with source code | Trust current source, then update guidance only if the task owns that documentation change. |
| README and Makefile disagree on a command | Prefer the Makefile target and note the README mismatch in the response. |
| User asks for tests but scope is unclear | Ask for the intended scope or run the narrowest relevant test. |
| User asks for git work without a required work item | Ask for the missing work item before committing. |
| Existing host-specific skills disagree with `.ai-run/guides/` | Follow `.ai-run/guides/` unless the user explicitly selects the host-specific workflow. |

## Source Evidence Priority

| Evidence type | Priority |
|---|---|
| Current source files | Highest for implementation behavior. |
| `Makefile` and manifests | Highest for commands and dependencies. |
| README and contribution docs | Useful for workflow context. |
| `.ai-run/guides/` | Primary AI guidance source. |
| Host-specific skill files | Use only when that skill is explicitly invoked. |
