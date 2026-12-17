# Local stand

One command that brings up the whole chain on a Mac: UI -> backend -> sandbox -> an agent turn (CodeMinions).
It runs a Lima VM with a kind cluster inside, installs the pieces as components, and starts the UI on the host.

```
make codeminion-stand ARGS=doctor     # check the host first
make codeminion-stand ARGS=up         # bring everything up (first run: one to a few hours)
make codeminion-stand ARGS=status
make codeminion-stand ARGS=down
make codeminion-stand                 # usage
```

`make codeminion-stand ARGS=...` is `scripts/local-stand/codeminion-stand ...`; call the script directly if you prefer. Reading this page
takes about five minutes. The first `up` does not: it builds images and downloads a lot, and takes one to a few hours.
A second `up` on a running stand re-applies nothing.

## Not docker-compose

The root `docker-compose.yml` runs the backend's own dependencies (postgres, Elasticsearch, optional LiteLLM) for
day-to-day backend work. The stand is a different thing: a Kubernetes cluster with the sandbox substrate, the
integration gateway, the backend as it would run next to them, and the UI. Use compose to develop the backend; use the
stand to see a CodeMinions session work end to end. They do not share state.

## Prerequisites

- Apple silicon Mac (M3 or newer), macOS with enough room for the VM: 8 CPUs, 24 GiB memory, 120 GiB disk by default
  (`STAND_CPUS`, `STAND_MEMORY_GIB`, `STAND_DISK_GIB`).
- [Lima](https://lima-vm.io) (`limactl`), `git`, `python3`, and `node` with the UI's dependencies installed (`npm ci` in the UI checkout).
- `poetry` is not needed by the stand itself; the backend is built inside the VM.
- The `codemie-enterprise` package, from one of: `CODEMIE_ENTERPRISE_WHEEL` (path to the wheel), the Poetry cache
  (the wheel of the version `pyproject.toml` pins), or `GOOGLE_APPLICATION_CREDENTIALS` (used at build time).
  `doctor` says which source it found, or that there is none.

## The sources

The stand builds from checkouts you point it at:

| Variable | Meaning |
|---|---|
| `BACKEND_SRC` | the backend git checkout (default: this repository) |
| `BACKEND_REF` | the ref built from `BACKEND_SRC`, default `main` |
| `RUNTIME_SRC` | the CodeMinions runtime checkout (sandbox image), built as it is on disk |
| `UI_SRC` | the UI checkout |
| `UI_MODE`, `UI_REF` | `in-place` (default) or `worktree`; the UI ref, default `HEAD` |

`BACKEND_REF` defaults to `main` because `main` carries the CodeMinions S1 routes and settings that the stand's
manifest and bootstrap target (a checkout whose `main` is behind needs `git fetch` first). A ref without them fails `doctor` or bootstrap
with a message naming the missing feature flag (`FEATURE_CODEMINIONS`) or role.

`RUNTIME_SRC` and `UI_SRC` have no default: `doctor` and `up` stop and say so.

Put them in `~/.codemie-local-stand/codeminion-stand.env` (optional, plain `NAME=value` lines; a variable exported in the
environment still wins over its line there), or export them:

```
RUNTIME_SRC=/path/to/codeminions-runtime
UI_SRC=/path/to/codemie-ui
BACKEND_SRC=/path/to/codemie
BACKEND_REF=main
```

Layering, lowest to highest: component `defaults.env`, `profiles/<profile>.env`, `stand.env`, the environment.
`codeminion-stand info --print-config` prints the effective values. `STAND_HOME` (default `~/.codemie-local-stand`) holds all
host-side state: hashes, logs, pids, capabilities.

## Profiles

Pick one with `STAND_PROFILE`:

| Profile | What it adds |
|---|---|
| `default` | pki, substrate, gateway, sandbox, backend, bootstrap, ui |
| `with-gitlab` | the default set plus a GitLab in the cluster (opt-in, heavy; first start can take a long time) |

```
STAND_PROFILE=with-gitlab make codeminion-stand ARGS=up
```

## Superadmin

The stand creates no users of its own. As in a backend run from its checkout, the backend creates a superadmin at start
from `SUPERADMIN_EMAIL` and `SUPERADMIN_PASSWORD` in `$BACKEND_SRC/.env` (or `BACKEND_ENV_FILE`), and you log in to
the UI with them. `doctor` fails when either value is missing. The backend has no username setting: it derives the
username itself, and with `STAND_USER_PREFIX` set the stand prefixes it (it is the LiteLLM customer ID). A short password
makes the backend skip the superadmin: it needs at least `PASSWORD_MIN_LENGTH` characters (default 12), and `doctor`
checks that. After changing the password in the file, run `codeminion-stand up backend`; a user that already exists keeps
its old password until you change it in the backend.

## Other backend settings

The rest of the backend dotenv file goes to the backend too, so it runs with the settings of your checkout: the stand
puts every other setting into a Kubernetes Secret (`backend-env`) that the backend reads as environment variables. The
file itself is never shipped, and `up` prints how many settings went on, never their names or values. What the stand
sets itself (database, identity provider, CodeMinions and gateway settings, ...) wins over the file. Names matching
`BACKEND_ENV_EXCLUDE` (shell globs: the Mac's `PATH`, `HOME`, `PYTHON*`, `API_ROOT_PATH`, ...) are left out. Set
`BACKEND_ENV_PASSTHROUGH=0` to pass nothing but the LiteLLM and superadmin settings. After changing the file, run
`codeminion-stand up backend`.

## LiteLLM

The backend pod connects to the LiteLLM endpoint configured in the backend checkout's `.env`
(`$BACKEND_SRC/.env`). Set `BACKEND_ENV_FILE` only if you keep that backend dotenv file elsewhere.
The endpoint must be reachable from the backend pod. Set `LITE_LLM_URL`, `LITE_LLM_APP_KEY`
(or `LITE_LLM_PROXY_APP_KEY`), and `LITE_LLM_MASTER_KEY` as literal values in the file. The stand also imports
`LITE_LLM_PROXY_APP_KEY` and `LITE_LLM_TAGS_HEADER_VALUE` when present. It copies only these settings
into the backend's Kubernetes Secret. The backend runs in `lite_llm` mode, and a change to the dotenv
file causes it to re-apply. Stand usernames carry `STAND_USER_PREFIX` for customer IDs on shared LiteLLM.
Use the default profile if your local configuration still selects the retired `litellm` profile.

## What `up` does

1. `doctor` (tools, ports, resources, refs, enterprise package).
2. The platform adapter (Lima VM, kind cluster, registry, a NetworkPolicy self-test).
3. Each component in dependency order, skipped when ready and its inputs hash is unchanged.
   `codeminion-stand --print up` prints the plan and changes nothing; `codeminion-stand up <component>` runs just that one.
4. A forward of the backend on `127.0.0.1:BACKEND_PORT` (default 28080), the UI on `127.0.0.1:UI_PORT` (default 25173).

At the end it prints the UI URL. Log in with `SUPERADMIN_EMAIL` and `SUPERADMIN_PASSWORD` from the backend `.env` (see
Superadmin), start a CodeMinions
session, and check that the agent completes a turn using the configured LiteLLM endpoint.

## The UI

The UI runs on the host with Vite, started as `npx --no-install vite --host 127.0.0.1 --port $UI_PORT --strictPort`.
`VITE_DEV_PROXY_TARGET` and `VITE_CODEMINIONS_MOCK` are set in the process environment of that command only. Vite gives
process environment `VITE_*` values priority over values from the UI's `.env` files, so no `--mode` override is needed
and the UI's own `.env` is never read or changed by the stand.

In the default `in-place` mode the stand runs the UI from `UI_SRC` as it is on disk: `UI_REF` is part of the input
hash but is not checked out, and uncommitted edits are picked up by hot reload. `UI_MODE=worktree` runs a separate
git worktree of `UI_REF` under `$STAND_HOME/ui-worktree`.

## Troubleshooting

- `make codeminion-stand ARGS=doctor`: prints `problem: <what>; fix: <how>` per failure and exits non-zero; `warning:` lines
  (such as host memory) never fail it.
- `make codeminion-stand ARGS=status`: platform line, capabilities (including the NetworkPolicy probe), one line per component,
  and the forwards.
- `make codeminion-stand ARGS=logs` with a component name (for example `logs backend`) prints that component's logs. UI and
  forward logs are in `$STAND_HOME/logs/`.
- Busy ports: `doctor` reports `UI_PORT` or `BACKEND_PORT` held by another process (a process the stand started,
  or one it started in turn, and the stand VM's Lima host agent on `BACKEND_PORT` are accepted). Stop it or set another
  port in `stand.env`. `BACKEND_PORT` is fixed when the VM is created: to change it later, `down` then `up`.
- Enterprise package missing: set `CODEMIE_ENTERPRISE_WHEEL`, warm the Poetry cache, or set
  `GOOGLE_APPLICATION_CREDENTIALS`; see Prerequisites.
- A component fails its readiness wait: the wait is bounded (`READY_TIMEOUT` of the component, else
  `STAND_READY_TIMEOUT`, 900 s); read its logs, fix the cause, run `up` again. Only what changed is redone.
- If the UI dies at start (for example the port was taken after `doctor`), its readiness wait runs to the timeout
  before failing; check `$STAND_HOME/logs/ui.log`.
- `down` removes only the stand's own VM, forwards and host processes; `down <component>` removes one component.

## Compatibility

The backend and the runtime checkouts must support the same settings contract. If an agent turn fails right after
the session starts, check that `BACKEND_SRC` / `BACKEND_REF` and `RUNTIME_SRC` are from the same period (for
example a runtime that requires a settings field the backend does not send yet), and update the older one. `BACKEND_REF` defaults to the local `main` branch of `BACKEND_SRC`, which is only as new as
your last pull: run `git fetch` and update it, or set `BACKEND_REF=origin/main`.

## Tests

The tests need no Lima, kind or kubectl: they run `codeminion-stand` with stub binaries on `PATH` and a temporary `STAND_HOME`.

```
poetry run pytest tests/scripts/test_local_stand_*.py
```

Design notes are in `docs/local-stand/design.md`.
