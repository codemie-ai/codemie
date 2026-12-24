# Contributing to CodeMie

Changes to this repository are merged on EPAM GitLab, `gitbud.epam.com/epm-cdme/codemie`. Every merge request (MR)
passes the same gates before a Maintainer merges it. This guide lists them in the order you meet them: what each one
checks, how to pass it, and how to check it before you push.

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

## The gates at a glance

Last checked against live MRs: 2026-12-09.

**Definition of done for a gate change** (a hook, a local check, a KRCI task, a compliance item): the same MR
updates this file, the table below and the section that describes the
gate, and the matching change to `codemie-ui/CONTRIBUTING.md` is opened at the same time, each MR linking the other.

The first three rows run on your machine only (local), in the order you meet them: the commit hooks at each commit,
the local checks before you push, the pre-push hook at the push. The rest run on GitLab after you push. There
`wait-ci-init` starts first; KRCI, the compliance bot and autoreview then run in parallel, each reporting its own
status. In KRCI, `mr-title-validate` runs first: when it fails, the pipeline stops there and no build or test runs.

| Gate | What it checks | How to pass | Check before push |
|---|---|---|---|
| Commit hooks, local (`pre-commit`, `commit-msg`) | Ruff, licence headers and gitleaks on staged changes; the `EPMCDME-<n>:` commit subject | Fix what the hook reports | Section 3 |
| Local checks, local | The local equivalents of the KRCI tasks | Run them after `git fetch origin main`, before the push | Section 4 |
| Pre-push hook, local | Always: Alembic heads. Opt-in: full tests and `make sonar-local` | Fix what the hook reports | `make check-alembic` (section 3) |
| GitLab pipeline (`wait-ci-init`), first after the push | `ci-pipeline` and `compliance-report` are registered (started, not finished) on the MR's latest pipeline within 14 minutes | Push again or comment `/recheck` when it timed out (for example outside KRCI hours) | Section 7 |
| MR title (KRCI `mr-title-validate`, the first KRCI task) | The title matches `^((EPMCDME\|AMNAAIRN)-\d+:\s[A-Z][a-z]*.*\|Revert "(EPMCDME\|AMNAAIRN)-\d+:\s[A-Z][a-z]*.*")$`, the pattern the task prints: `EPMCDME-<n>: Capital sentence` (the form to use; an `AMNAAIRN-<n>` key passes the pattern, but the `commit-msg` hook takes `EPMCDME-<n>:` subjects only, so work under an EPMCDME ticket), or the revert of such a title, `Revert "EPMCDME-<n>: Capital sentence"` as git writes it. No line over 300 characters. When it fails, the pipeline stops | Start the title with the ticket key, a colon, a space and a capital letter. A `Draft:` title fails until the MR is ready | Compare the title with the pattern |
| KRCI review pipeline (`ci-pipeline`) | Lock file, Alembic heads, secrets, ruff, build, ACS tests, Sonar, `helm-lint` (the chart in `deploy-templates`), `helm-docs` (`deploy-templates/README.md` matches what `helm-docs` generates from the chart), Dockerfile, and two image builds: `docker-build-verify` (the application image) and `docker-build-verify-validator` (the hosted-applications validator image, `hosted-applications/Dockerfile.validator`) | Make the local checks in section 4 pass; `helm-lint`, the Dockerfile and the application image build have no local target and run only in CI. After a chart change, run `helm-docs --chart-search-root deploy-templates` and commit the regenerated `deploy-templates/README.md`; edit its text in `README.md.gotmpl`, not in `README.md`. Build the validator image with the command in [hosted-applications/README.md, section 7](hosted-applications/README.md#7-validator-and-scanner), from the repository root: `docker build -f hosted-applications/Dockerfile.validator -t <registry>/codemie-hosted-validator:<commit> .` | Section 4 |
| Ticket key in the title (compliance 1.1) | The title starts with a Jira key | Start the title with the ticket key | The title |
| Ticket matches the change (compliance 1.2) | A model compares the ticket with the diff | One ticket per change; its summary and description say what the MR does | Read the ticket next to your diff |
| Ticket type (compliance 2.1) | The ticket's issue type is an allowed one (section 2) | Use a ticket of an allowed type | The ticket in Jira |
| Ticket status (compliance 2.2) | The ticket's status is an allowed one (section 2) | In Progress while you work, Ready for Review when you ask for review | The ticket in Jira |
| Ticket assignee (compliance 2.3) | The ticket has an assignee | Assign it to yourself | The ticket in Jira |
| Review record (compliance 3.1) | The MR adds an approving code review record | Commit `code-review-final.json` (decision `approve`) or `code-review.md`; `code-review-check.json` if the final review did not approve | `git diff --name-only --diff-filter=A origin/main...HEAD` |
| Test-harness run (compliance 4.1) | The MR description has the harness summary | Run `make test-harness`, paste the summary as a code block under `## Test harness` | The description file |
| All tests passed (compliance 4.2) | The pasted run has no unexplained failure | Fix failures, or explain each under `### Failed tests` with evidence that main fails the same way | The description file |
| Autoreview (`ai-review`) | No open autoreview blocker, and an approver has given `/ai-score` | Fix the findings it posts as threads | The `ai-review` status on the MR |
| Threads | Every discussion thread is resolved | Answer each thread: push the fix or explain | The MR page |
| Sanity pipeline (`sanity-pipeline`), when requested | A regression run against a deployment of the MR. Requested for an MR that touches dependencies, the Dockerfile or security-relevant code; once requested, it blocks the merge until it passes | Ask a reviewer in the MR description to post `/sanity` (section 6, step 5); the reviewer posts it as an MR comment | The MR description asks for it |
| Merge | A Maintainer merges, fast-forward with squash; a Low or Medium risk MR may be set to merge when its pipeline succeeds (section 8) | Keep the branch rebased on main; ask the reviewing Maintainer to merge | The MR page |

The compliance bot reports items 1.1-4.2 in one note and sets the `compliance-report` status from them.

Where these rules come from: the compliance bot's reports on MRs (its source is not public), the KRCI pipeline reports
on MRs, the project's merge settings in GitLab, and `scripts/git-hooks/` in this repository.

## Where to read more

| Source | What it answers |
|---|---|
| [CodeMie documentation](https://docs.codemie.ai/) (source: [codemie-ai/docs](https://github.com/codemie-ai/docs)) | How a feature works for users today, and where its page is |
| [Jira Ticket Creation Template & Rules](https://kb.epam.com/pages/viewpage.action?pageId=2311461950) | How a ticket is written |
| [codemie-onboarding README, Development Workflow](https://gitbud.epam.com/epm-cdme/codemie-onboarding/-/blob/main/README.md#development-workflow) | Ticket lifecycle, code freeze, the test harness, when documentation is due |
| Contributors FAQ and the [CodeMie Contributors Assistant](https://codemie.lab.epam.com/#/assistants/codemie-onboarding-for-developers/start) | Access, environments, anything else; the FAQ is linked under Useful Links in the codemie-onboarding README |
| [codemie-workspace](https://gitbud.epam.com/epm-cdme/codemie-workspace) | Which CodeMie repository does what and where a change belongs; the `/setup` and `/contribute` skills |
| `AGENTS.md` and the `.ai-run/guides/` files it lists | How code is written here, for people and agents |

## 1. Access and local setup

**Recommended: start from the workspace.** Once you have repository access (step 1), clone
[codemie-workspace](https://gitbud.epam.com/epm-cdme/codemie-workspace), start Claude Code or CodeMie Code in that
folder and run `/setup`. It clones this repository next to codemie-ui and the other CodeMie repositories, checks your
tools and starts the local stack. It does not install this repository's dependencies or Git hooks: run the install
commands of step 4 here before your first commit. Then `/contribute EPMCDME-<n>` walks you through this guide, from the
ticket to the merge. Without the workspace, follow all the steps below.

1. **Repository access.** Ask the [CodeMie Contributors Assistant](https://codemie.lab.epam.com/#/assistants/codemie-onboarding-for-developers/start)
   for access, naming the repositories (for example codemie, codemie-ui). Clone the repository itself; MRs come from
   branches in it, not from forks.
2. **GitLab CLI.** Install `glab` and log in with a personal access token in your own terminal:
   `glab auth login --hostname gitbud.epam.com`. Never paste a token into a chat or a file in the repository.
3. **Jira.** An account on [jiraeu.epam.com](https://jiraeu.epam.com) that can see the EPMCDME project. No token is
   needed.
4. **Local stack.** VPN, a container engine, the DIAL key and the installer are described in the
   [codemie-onboarding README](https://gitbud.epam.com/epm-cdme/codemie-onboarding). In this repository:

   ```bash
   cp -n .env.example .env     # then fill in the required values; .env and .env.local are never committed
   make install-enterprise     # poetry install -E enterprise --sync; needs access to the enterprise package registry
   make install-hooks          # pre-commit, commit-msg and pre-push hooks
   docker compose up -d        # services and COMPOSE_PROFILES: see README
   ```

   Without registry access, run `make install-oss` instead and add `--skip-enterprise` to test runs
   (`poetry run pytest tests/ --skip-enterprise`); without it the tests that need `codemie_enterprise` fail.

5. **Test harness.** `make test-harness` needs the stack running this branch and `~/.codemie/test-harness.json`
   (codemie-onboarding README, "Running autotests").

## 2. Jira ticket

Every change has one EPMCDME ticket.

- To find work, use the contributor tasks filter (Jira filter 196403) or ask in the CodeMie Network Teams channel.
- To create a ticket, use the Jira UI or the `codemie-jira-assistant` skill. Give it an allowed type, a summary and
  description of the change, and acceptance criteria you can test. No acceptance criteria, no code: agree them with
  the reporter or a Maintainer first.
- Assign it to yourself and move it to In Progress before the first push.

The compliance bot checks these ticket rules (items 1.1 and 2.1-2.3):

- The MR title starts with the ticket key (`EPMCDME-<n>: Capital sentence`).
- Issue type: Story, Task, Bug, Sub-task, Sub-bug or Improvement.
- Status: In Progress, Ready for Review or Ready for Merge. A Done, Closed or Resolved ticket is never reopened: the
  change needs an open ticket.
- The ticket has an assignee.

**Plan before you code.** Write down, for each acceptance criterion, what changes, in which repository and the test that
proves it, with the error and empty-input cases as rows of their own; name the existing helper you reuse; list who uses
any data, default or API shape you change; and list the companion MRs (codemie-ui, codemie-sdk) and the documentation
change. Keep the plan out of the repository.

## 3. Branch and commits

- Branch from a fresh main: `git fetch origin main && git switch -c EPMCDME-<n>_short-description origin/main`.
- Commit subjects start with `EPMCDME-<n>:`; the `commit-msg` hook rejects any other start (it lets `Merge`,
  `Revert`, `fixup!`, `squash!` and `amend!` subjects through, and commits made during a merge, rebase or
  cherry-pick). Write the rest as a capital sentence in the imperative (`Add`, not `Added`): no hook checks that, but
  the MR title needs it.
- The MR is squashed on merge, so its title becomes the commit on main.
- Never commit or push with `--no-verify`. If a hook fails, fix what it reports.

What the hooks run:

| Hook | Runs |
|---|---|
| pre-commit | ruff format and fix check on staged files, `ruff check`, licence headers, gitleaks on staged changes (needs Docker or Podman) |
| commit-msg | the `EPMCDME-<n>:` subject check |
| pre-push | always: the Alembic heads check; with `CODEMIE_PREPUSH_ENABLED=true` also the full tests and `make sonar-local` |

**Size and split.** One MR per repository and per group of acceptance criteria. Above about 1,000 changed lines of code
(lock files, generated files and the `docs/superpowers/` records do not count), split the change into MRs that each
pass on their own, unless a Maintainer agrees to the size first. Large contributor MRs get several times more review
threads and are reverted more often.

## 4. Local checks (local): what CI runs

Everything in this section runs on your machine only. The KRCI review pipeline runs on every push to an MR that
targets main. Run the local equivalents first, after `git fetch origin main`: `make check-alembic`
compares against your local `origin/main`. No single `make` command runs everything CI runs.

| Local command | CI task | Notes |
|---|---|---|
| `make ruff` | build | format, lint and import contracts |
| `make check-deps` | changed-checks | when `pyproject.toml` or `poetry.lock` changed; fix with `poetry lock` |
| `make check-alembic` | alembic-heads | one migration head after merging main; `make verify` runs it |
| `make license-check` | build | `make license-fix` adds missing headers |
| `make test` | build | unit tests; `make test-pg` for migrations and PostgreSQL-only SQL. Without the enterprise extra, run `poetry run pytest tests/ --skip-enterprise` instead |
| `make test-acs` | acs-tests | `tests/codemie_acs` with `pytest-acs.ini` against PostgreSQL: the server `ACS_TEST_PG_URL` names, else one the target starts |
| `make gitleaks` | gitleaks-scan | needs Docker |
| `make sonar-local` | sonar | needs SonarQube access |

`make verify` runs ruff, licence, gitleaks, the Alembic heads check and the unit tests in one go. Without the enterprise extra its test step fails on
`tests/enterprise`: run the other steps, then `poetry run pytest tests/ --skip-enterprise`.

**A migration** is written last, after the code it serves, and sits on the current migration head: after each rebase
run `make check-alembic`, and when it reports two heads, set your migration's `down_revision` to the new head
(`.ai-run/guides/data/database-patterns.md`, Migrations).

**Sonar findings that only CI shows.** The two Sonar rules contributor MRs fail most are cognitive complexity
(python:S3776, a function above 15) and duplicated string literals (python:S1192, the same literal three times or
more). Split a long function into named steps and put a repeated literal in a constant before you push. With SonarQube
access, `make sonar-local` runs the same rules on your machine.

**A test that fails without a code reason.** Run it again on its own and on main. When it fails on main too, say so in
the MR description with the evidence (`.ai-run/guides/testing/local-verification.md`, Triage Of Failures); when it fails
only on your branch, your change broke it. Never add retries, sleeps or `@pytest.mark.flaky` to make a test pass.

## 5. Review record and test-harness evidence

**Review record (compliance 3.1).** The compliance bot looks for an approving review record among the files the MR
adds: `code-review-final.json` with decision `approve`, or `code-review.md`, or `code-review-check.json` when the final
review did not approve. The [SDLC Factory](https://gitbud.epam.com/epm-cdme/codemie-public-skills) plugin for Claude
Code writes these files. Install it once:

```text
/plugin marketplace add obra/superpowers
/plugin install superpowers
/plugin marketplace add https://gitbud.epam.com/epm-cdme/codemie-public-skills.git
/plugin install sdlc-factory@sdlc-factory
```

| Command | Use it for | Writes the record to |
|---|---|---|
| `/sdlc-factory:code-review` | reviewing a branch you wrote yourself | `docs/superpowers/reviews/<date>-<slug>/` |
| `/sdlc-light EPMCDME-<n>` | a small, clear change (1-3 files); runs without stopping | `docs/superpowers/tasks/<date>-<slug>/` |
| `/sdlc-standard EPMCDME-<n>` | a larger change where you approve each step | `docs/superpowers/tasks/<date>-<slug>/` |
| `/sdlc-autonomous EPMCDME-<n>` | a well-scoped ticket with few interruptions | `docs/superpowers/tasks/<date>-<slug>/` |

Commit the record with your change. If you change code after the review, run it again. Before you mark the MR ready,
run `/sdlc-factory:code-review` on the branch (or let a flow review it) and fix what it finds: it catches the same
kinds of findings autoreview posts.

**Test-harness evidence (compliance 4.1, 4.2).** Run `make test-harness` against the stack running your branch; it
runs the suite shortcut `uvx codemie-test-harness --sanity-api`. Its many parallel workers can overload a local
backend; the same suite through the `run` subcommand with explicit limits,
`uvx codemie-test-harness run sanity-api -n 2 --reruns 2`, is gentler (`.ai-run/guides/testing/local-verification.md`;
harness 0.1.777 accepts both forms); if you run it, put that command on the template's `Command:` line. The
harness reruns a failed test (`--reruns`) and counts it in its summary (`5 rerun`): that retry is reported, not
hidden. The no-retries rule of section 4 is about the tests in this repository.
Paste the terminal summary into the MR description as described in section 6. Screenshots of the run are not
accepted.

## 6. Open the MR

1. Fill in the template `.gitlab/merge_request_templates/Default.md` in a file outside the repository. Keep the
   `## Test harness` heading and its code block; explain failed tests under `### Failed tests`.
2. Push and create the MR as Draft:

   ```bash
   git push -u origin HEAD
   glab mr create --draft --target-branch main --remove-source-branch \
     --title "EPMCDME-<n>: Capital sentence" --description "$(cat <file>)"
   ```

   Run it from Git Bash: Windows PowerShell joins the lines of `$(cat <file>)` into one and drops double quotes.
   The GitLab UI uses the same template; its last line makes the MR a Draft.
3. When the work is complete (and any companion MRs in codemie-ui or codemie-sdk exist), mark it ready
   (`glab mr update <iid> --ready`) and comment `/recheck`, so the pipeline re-runs on the title without `Draft:`. From
   Git Bash post it as a plain note with `MSYS_NO_PATHCONV=1`, or Git Bash turns `/recheck` into a file path:
   `MSYS_NO_PATHCONV=1 glab api -X POST "projects/:id/merge_requests/<iid>/notes" -f body=/recheck`.
4. Move the ticket to Ready for Review and tell the team (CodeMie Network Teams channel, or the
   `codemie-contributor-review-notify` plugin from codemie-onboarding).
5. If the MR touches dependencies, the Dockerfile or security-relevant code, ask a reviewer in the description to post
   `/sanity`.

## 7. CI, compliance and autoreview

Statuses on the MR's head commit:

| Status | Set by | Blocks merge | What to do when it fails |
|---|---|---|---|
| `wait-ci-init` (GitLab pipeline job) | `.gitlab-ci.yml` in this repository | yes: this is the "green pipeline" GitLab requires | It waits up to 14 minutes for `ci-pipeline` and `compliance-report` to be registered on the same pipeline, then passes. It fails on timeout (KRCI or the compliance bot did not start, for example outside KRCI hours) or when a newer commit was pushed; its log says which. Push again or comment `/recheck`, and use the latest pipeline |
| `ci-pipeline` | KRCI review pipeline | yes | The pipeline note on the MR names the failed task and shows its log. Fix and push, or comment `/recheck` |
| `compliance-report` | compliance bot | yes | Its note lists each item with a reason. Fix the ticket, title, description or record; it re-runs on a title or description edit, or on `/compliance-report` |
| `ai-review` | autoreview | yes | `blockers: N open`: fix and push, autoreview re-checks. If you disagree, reply in the thread; a Maintainer decides and comments `/review`. `score needed`: an approver comments `/ai-score` |
| `SonarQube` | Sonar | yes, through the `sonar` task | The Sonar note lists new issues and coverage on new code |
| `sanity-pipeline` | `/sanity` from a reviewer | when requested | Regression run against a deployment of the MR |

- KRCI runs 07:00-21:00 UTC. A push or `/recheck` outside those hours waits until the morning.
- `/recheck`, `/compliance-report` and `/review` are plain MR comments.
- The labels `skip-compliance-check` and `no-ai-review` are set only by Maintainers, after agreement.
- An MR with no activity for 7 days gets an auto-close warning; any comment or push restarts the countdown.
- A bot note may point to another open MR for the same ticket that changes the same files: agree with its author who
  goes first.

## 8. Review and merge

- Only Maintainers merge into main. The project merges fast-forward with squash, and requires a green pipeline and all
  threads resolved.
- Answer every thread: push the fix, or reply with your reason.
- If GitLab asks for a rebase, use the Rebase button, or `git fetch origin main && git rebase origin/main`, then
  `git push --force-with-lease`. After the Rebase button, run `git pull --rebase` before you push again.
  The pipelines run again after a rebase.
- GitLab requires no approval count here; a Maintainer's review is the gate. When a Maintainer has reviewed the MR
  and every thread is resolved, ask them to merge it, or to set "merge when pipeline succeeds" while the pipeline is
  still running.
- **Merge when pipeline succeeds, for a simple MR.** When the MR's risk tier is Low or Medium, a Maintainer other than
  the author approved it and no thread is open, the author may set "merge when pipeline succeeds" pinned to the
  approved head, if GitLab lets them:
  `glab api --method PUT "projects/:id/merge_requests/<iid>/merge" -f merge_when_pipeline_succeeds=true -f sha=<head sha>`.
  The tier is the Maintainer's `risk::low|medium|high` label (the highest, when there are several), else the tier
  autoreview proposes in its note (`### Risk tier at <sha>: proposed <Tier>`) when that line names the current head.
  High tier (auth, migrations, budgets, deploy), or no tier: a Maintainer other than the author approves the MR first,
  then a Maintainer merges it.

## Code standards

- Python 3.12+ with type hints; async/await for all I/O.
- Follow the layering API, then service, then repository (`.ai-run/guides/architecture/layered-architecture.md`).
- Reuse before you write: search `src/` for an existing helper, client or constant first.
- A tool or endpoint that takes a URL, a file path, a token or a regular expression from a user follows
  `.ai-run/guides/development/security-patterns.md`, Untrusted Input In Tools.
- Keep existing clients, stored data and defaults working (`.ai-run/guides/api/endpoint-conventions.md`, Backward
  Compatibility).
- Apache 2.0 licence header on every source file (`make license-fix`).
- Guides for people and agents: `AGENTS.md` and `.ai-run/guides/`.

## Reporting issues

Report bugs and feature requests as EPMCDME tickets in Jira, with steps to reproduce, expected and actual behaviour,
and your environment.
