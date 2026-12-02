# Security Patterns

## Authentication And Authorization

Use the central authentication dependency and role helpers.

| Avoid | Prefer |
|---|---|
| Reimplementing bearer or bind-key parsing in endpoints | Use `authenticate` |
| Inline role checks with inconsistent messages | Use admin/maintainer/project-admin helper dependencies |

Evidence: `authenticate` handles internal bind-key and external provider flows at `src/codemie/rest_api/security/authentication.py:59`.

## Secret Handling

Keep credentials in configuration and never log sensitive values.

| Avoid | Prefer |
|---|---|
| Hardcoded model provider keys | Environment/config-backed provider setup |
| Logging tokens, API keys, or full auth headers | Log sanitized operation context |

Evidence: README documents environment variables for Azure OpenAI local setup at `README.md:47`.

## Untrusted Input Handling

Parse external input exactly as received; reject what cannot be parsed. Any lossy
normalization before a security decision means the decision is made on data that was
never actually sent.

| Avoid | Prefer |
|---|---|
| Lossy repair before parsing (`errors="ignore"`/`"replace"`, stripping, silent coercion) | Strict parsing that fails closed on malformed input |
| Guessing what a malformed payload meant | Reject it explicitly (error or `None`) |

Evidence: strict UTF-8 decode with explicit rejection at `src/codemie/triggers/bindings/gitlab_webhook_security.py:68`.

## Identity Providers

An IdP declares `validates_token = True` only when its tokens are verified before they reach it: by its own signature check (`JwksValidatingIdp`), or by the gateway in front of it (`EnterpriseIdpWrapper`). A provider that trusts a header nothing verified must keep the default `False`.

| Avoid | Prefer |
|---|---|
| Setting `validates_token = True` on a provider that reads identity from a header (`LocalIdp`) | Leave the base default; wrap it with JWKS validation if its tokens must be trusted |

Evidence: default at `src/codemie/rest_api/security/idp/base.py:27`; JWKS wrapper at `src/codemie/rest_api/security/idp/jwks_validating.py:57`; enterprise wrapper at `src/codemie/enterprise/idp/dependencies.py:62`.

## Smart Tool Selection Permission Boundary

Known design trade-off (EPMCDME-9163), not an oversight: with Smart Tool Selection ON, the tool lookup is not scoped to the assistant's manually configured toolkits. Any indexed tool can reach an assistant when the query ranks it, and it runs with the invoking user's credentials, so a shared assistant scoped to read-only tools can gain write tools.

| Gated under Smart ON | Not gated under Smart ON |
|---|---|
| Web search and web scraper tools (`webSearch` customer flag and request `enable_web_search`) | Jira, GitLab, Slack, cloud, email and FileSystem write tools |
| Code executor (`dynamicCodeInterpreter` flag, request `enable_code_interpreter`, operator setting) | Any tool without a flag mapping |
| Workspace image generation (assistant `enable_image_generation`, not disabled by the request; owner sign-off 2026-10-20) | |

Evidence: `gated_tool_names` in `src/codemie/service/tools/smart_toolkit_universe.py`.

Author integration settings reach only the tools the author selected. A lookup tool gets the author's `settings` and `auto_credentials_lookup`, toolkit-level and tool-level, only when the author selected a tool with the same name in the same-name toolkit (matched by toolkit and tool name). Lookup tools the author did not select get no author settings, even in an author-configured toolkit. They resolve credentials from the invoking user's and project defaults only: `ToolkitService.get_core_tools` initializes every tool outside `author_selected_tool_keys` with `assistant_id=None`, so the assistant's pinned integrations and per-user mapping never reach it. This holds for lookup, feature-flag and skill tools alike. Git tools are built in `ToolkitService._add_git_related_tools`, outside `get_core_tools`, and follow the same rule: under Smart ON they are added for any CODE context, the author's selected Git tools resolve through the assistant, and the rest are built with `assistant_id=None`. A lookup toolkit that mixes both becomes two entries with the same toolkit name: a `ToolKitDetails` with the author's settings and only the selected tools, and a plain `ToolKit` with the rest. Feature-flag tools and skill tools are never merged into an entry that carries settings. Evidence: `apply_author_integration_settings` in `src/codemie/service/tools/smart_toolkit_universe.py` and `ToolkitService._add_flag_tools`.

Closing the gap needs a product decision (a deny-by-default allowlist of tool categories, or per-user entitlements), not a code-only fix. Do not widen or narrow this gating as a side effect of another change; raise it with the owner and record the sign-off.
