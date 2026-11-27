# EPMCDME-13306 Bitbucket Cloud API init: plan

Spec: `spec.md` (same dir). Commit per task using the repository's existing convention. Tests use pytest + `unittest.mock`; load `.ai-run/guides/testing/testing-patterns.md` first. All paths under `src/codemie_tools/git/` unless noted; tests under `tests/codemie_tools/git/`.

Negative-constraints: honored. Non-goals (no Server/DC client, no new fields or `codemie-ui`, no clone/indexing files, `GitCredentials`/`GIT_FIELDS` shape unchanged, GitHub/GitLab swallow pattern unchanged, no client caching) are untouched by every task. The token is never sent to a non-`bitbucket.org` host (Task 1 rejects before any network call). Plan notes from the arch review land in Tasks 2, 3, 4 and 5.

## Task 1 — derive_bitbucket_cloud_target and typed errors
- Files: `bitbucket/bitbucket_errors.py` (new), `bitbucket/custom_bitbucket_wrapper.py:181`.
- Add `derive_bitbucket_cloud_target(repo_link) -> (api_url, project, slug)`: parse with `urllib.parse.urlparse`; require scheme `https` and `hostname == "bitbucket.org"` (exact); map to `https://api.bitbucket.org`; project and slug are path segments 0 and 1 (`.git` suffix stripped). Anything else raises `BitbucketUnsupportedHostError(InvalidCredentialsError)` with "Bitbucket Server/Data Center and other non-bitbucket.org hosts are not supported; host <host>". Check the current `url` form against what `Cloud(url=...)` expects (atlassian default is `https://api.bitbucket.org/2.0/`) and keep today's working value.
- Remove the substring rewrite in `CustomBitbucketApiWrapper.__init__`; it takes the derived `url` as is.
- Test-first: yes — `test_bitbucket_derive.py`: `https://bitbucket.org/ws/repo.git` returns `api.bitbucket.org`, `ws`, `repo`; `https://host/scm/PROJ/repo.git`, `https://bitbucket.org.evil.example/a/b` and `https://evil.example/bitbucket.org/a` raise the "not supported" error naming the host (fails before the function exists).

## Task 2 — auth style and timeout in the Cloud client
- File: `bitbucket/custom_bitbucket_wrapper.py:177-187`.
- Choose auth in the wrapper: token matching `user:app_password` (contains one `:`) passes `username`/`password` to `Cloud`; otherwise `token=` (bearer). Read the atlassian default timeout first, then pass an explicit short `timeout` to `Cloud(...)`. No caching.
- Test-first: yes — patch `Cloud` in the wrapper module: `user:pw` token yields `Cloud(username=..., password=...)`, a plain token yields `Cloud(token=...)`, and `timeout` is set in both.

## Task 3 — error builder from fields, raised by the builder
- Files: `bitbucket/bitbucket_errors.py`, `utils.py:199-282`.
- Add a provider-neutral `build_api_error(status, api_host, provider)` returning a `BitbucketApiError(InvalidCredentialsError)` subclass. The message is built from status, API host and hint only, never `str(exception)`. Hints: 401 (token type or credentials may not be accepted by the Bitbucket Cloud API: access token as bearer or `username:app_password`; missing scope is only one possible cause), 403 (no repository read/write permission), 404 (wrong project/repo or no access), 429, 5xx, timeout/connection each separate.
- Add `build_bitbucket_api_wrapper(git_creds)` in `utils.py`: derives the target, builds the wrapper, maps `requests.HTTPError`/`Timeout`/`ConnectionError` through `build_api_error`, and logs clone host, API host, auth style and token presence only. `init_bitbucket_api_wrapper` calls it and keeps its None-returning contract (catches everything, as now). `validate_bitbucket` calls the builder directly and lets `InvalidCredentialsError` subclasses pass its generic `except`; the generic text stays for other exceptions.
- Test-first: yes — mocked `Cloud`/session raising 401, 403, 404, 429, 500 and `Timeout`: each `validate_bitbucket` call raises the matching message with status and `api.bitbucket.org`, no token in the text, and the 401 text does not name scope as the only cause; `init_bitbucket_api_wrapper` still returns None; `humanize_error(err)` returns the same message.

## Task 4 — validate_bitbucket returns the wrapper; tools use it
- Files: `utils.py:261-263`, `bitbucket/bitbucket_openai_tools.py:67,87,112,144,176,214,249,253,332,364`, `tests/codemie_tools/git/test_git_utils.py:95`.
- `validate_bitbucket` returns the passed wrapper when it is not None. Every tool call becomes `self.repo_wrapper = validate_bitbucket(self.repo_wrapper, self.credentials)`. Also update the Bitbucket init tests at `test_git_utils.py:95` for the new URL derivation only; leave the GitHub and GitLab tests untouched.
- Test-first: yes — `test_bitbucket_tools.py` with a mocked Cloud/wrapper: `ListBranchesTool` starting with `repo_wrapper=None` and a successful re-init returns the branches (fails today with AttributeError); the create-or-update-file, commit and create-PR tools run through the same wrapper and call `sources.create` / `pullrequests.create`.

## Task 5 — healthcheck surfaces typed errors; no secrets in debug logs
- Files: `toolkit.py:107-124`, `service/settings/settings_tester.py:173` (read first), `bitbucket/custom_bitbucket_wrapper.py:60,81-82`.
- Make sure the healthcheck lets the typed message through to the result instead of a generic text. Read atlassian `log_curl_debug`; override or filter it in `Sources` if it prints the Authorization header, and stop `Sources.request` from logging full response bodies (log status only).
- Test-first: yes — healthcheck with a mocked 401 returns the typed message; with `caplog` at DEBUG and a mocked session, no log record contains the token or an `Authorization` value for init and a `Sources` request.
