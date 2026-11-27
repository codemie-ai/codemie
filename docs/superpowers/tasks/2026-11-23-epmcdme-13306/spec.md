# EPMCDME-13306: Bitbucket agent tools fail when indexing works

## Problem
A Bitbucket Git datasource indexes fine, but Bitbucket agent tools (for example `list_branches_in_repo`) fail. Agent tools use one integration URL and token for both clone and API. The API base is derived from the repo link in `init_bitbucket_api_wrapper` (`src/codemie_tools/git/utils.py:199`) and the client is Bitbucket Cloud only (`custom_bitbucket_wrapper.py:177`, `Cloud(token=...)`, bearer only). Init exceptions are swallowed to `None` and `validate_bitbucket` rewrites every failure to a generic "check your Git credentials" text (`utils.py:215-221, 261-282`). Tools also drop the wrapper `validate_bitbucket` returns (`bitbucket_openai_tools.py:67,87,112,144,176,214,249`), so a wrapper that was `None` at toolkit build stays `None` after a successful re-init and the call fails with an AttributeError. The live failure itself is unverified (no screenshot or log).

## Scope (Cloud only)
1. The API URL stays derived from the repo link. No new integration fields, `codemie-ui` untouched.
2. Codify Cloud derivation in one pure function `derive_bitbucket_cloud_target(repo_link) -> (api_url, project, slug)`. It compares the hostname by exact equality with `bitbucket.org` over https and maps it to `api.bitbucket.org`. The wrapper's substring rewrite (`custom_bitbucket_wrapper.py:181`) is removed and the wrapper takes the derived URL. Any other host (including Server/DC links such as `/scm/PROJECT/repo.git`, `bitbucket.org.evil.example`, `evil.example/bitbucket.org`) fails before any network call with an explicit error: "Bitbucket Server/Data Center and other non-bitbucket.org hosts are not supported; host <host>". The token is never sent to such a host.
3. Auth style follows the credentials. A token of the form `username:app_password` uses basic auth; any other token uses bearer (access token). The choice is made in the builder, not assumed.
4. A raising builder with typed errors that subclass `InvalidCredentialsError` sits under `init_bitbucket_api_wrapper`, which stays a None-returning wrapper (its other caller `bitbucket_toolkit.py:82` and `test_git_utils.py:95` rely on that). `validate_bitbucket` calls the builder and lets these errors pass its generic `except`. Messages are built from fields (HTTP status, API host, hint), never from `str(exception)`, and carry no secrets. Hints: 401 says the token type or credentials may not be accepted by the Bitbucket Cloud API (access token as bearer, or `username:app_password`), and that missing scope is only one possible cause; 403 says the credential lacks repository read/write permission; 404 says wrong project/repo or no access; 429, 5xx and timeouts each get their own text. The helper is provider-neutral so a later GitHub/GitLab change can reuse it.
5. The healthcheck (`toolkit.py:107`, `settings_tester.py:173`) and every tool surface that error. Tools use the wrapper `validate_bitbucket` returns (assigned to `self.repo_wrapper`).
6. The Cloud client gets an explicit short timeout (read the atlassian default first); no caching.
7. API init logs the clone host, API host, auth style and token presence only. The debug paths `log_curl_debug` and `Sources.request` (`custom_bitbucket_wrapper.py:60,81-82`) are checked so the Authorization header and secrets never reach logs.
8. GitHub, GitLab and Azure behaviour and the `GitCredentials`/`GIT_FIELDS` shapes are unchanged.

## Acceptance criteria
- AC1: `derive_bitbucket_cloud_target` returns `api.bitbucket.org` with the correct project and slug for a `bitbucket.org` link, and is the only place that decides "is Cloud".
- AC2: Server/DC-style, `bitbucket.org.evil.example` and `evil.example/bitbucket.org` links fail with the explicit "not supported" error naming the host, with no network call and no credential sent.
- AC3: Basic auth is used for `username:app_password` tokens and bearer for others, verified on the mocked client.
- AC4: 401, 403, 404, 429, 5xx and timeout each give an error with HTTP status (where one exists), API host and the hint above; none contains the token; the 401 text does not claim scope as the only cause.
- AC5: The healthcheck and tool calls show those typed errors (also through `humanize_error`), not the generic text.
- AC6: Tests with a mocked Bitbucket cover `ListBranchesTool` and write operations: file create or update, commit, and pull request creation, all through the same wrapper. One test starts with a first init that returns `None` and a successful re-init, and the tool still works.
- AC7: A debug-level test against a mocked session finds no token or Authorization value in init logs or the curl debug log.
- AC8: No clone or indexing file is in the diff. The ticket's indexing regression test is waived because that code is not in this repo (acceptance by the requester, to be confirmed at the spec gate).
- AC9: GitHub and GitLab init tests still pass unchanged.
- AC10 (verification step): before the ticket closes, confirm the reporter's host, instance type and token type from the ticket's shared conversation; if the host is not `bitbucket.org`, open a Server/DC follow-up.

## Non-goals
- Bitbucket Server/Data Center API client.
- Separate API URL or API credential fields, or any `codemie-ui` change.
- Changes to clone or indexing code.
- Changes to the `GitCredentials` or `GIT_FIELDS` shape.
- Changing the swallow-to-None pattern for GitHub and GitLab.
- Caching of the API client.

## Decisions
- Cloud only over Cloud plus Server/DC: which Bitbucket does the ticket target? — user
- Derive the API URL from the repo link over separate API fields: should the integration take extra API settings? — user
- Fail fast with an actionable error over only rewording the message: what happens when clone works but the API does not? — user
- Fix in the Bitbucket init and validate path over a cross-provider change: keeps regression risk to GitHub/GitLab at zero.
- Typed "not supported" error for non-Cloud hosts over a best-effort attempt: a wrong project/slug gives a misleading 404 and sends the token to an unknown host.
- One exact-hostname derive function over the substring rewrite plus a second check in utils: "is Cloud" is decided in one place.
- Auth style chosen from the token shape (`username:app_password` means basic) over assuming bearer, with no new fields: the ticket's credential mismatch needs more than one hint. This is my call and the token-shape convention needs confirming.
- Raising builder under a None-returning `init_bitbucket_api_wrapper` over changing its return contract: the other caller and its tests keep working.

## Open risks
- The live failure is unverified. If the reporter is on Server/DC they get a clear "unsupported" error, not a working fix (AC10; no owner yet for a Server/DC follow-up).
- Assumption: no supported integration reaches Bitbucket Cloud through a non-bitbucket.org host (proxy, vanity domain). Check integration data; the hard reject removes today's pass-through.
- Which token types integrations hold today, and whether `username:app_password` fits the stored token field, is unconfirmed.
- Clone and indexing code was not found under `src/`; "indexing unaffected" rests on no edits, and the waiver in AC8.
- Real 401/403/404 behaviour cannot be reproduced locally; tests use mocked responses. The atlassian default timeout and the curl debug log content are unchecked.
- GitHub and GitLab keep the generic error pattern; a follow-up could reuse the neutral helper.
