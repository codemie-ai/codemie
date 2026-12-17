# CodeMinions Local Stand

Run CodeMinions locally: UI -> backend -> sandbox -> an agent turn. The stand is a Lima VM with a kind cluster inside, plus the UI on the host. Apple silicon Mac only. Full reference: `scripts/local-stand/README.md`.

## When To Use

| Need | Use |
|---|---|
| See a CodeMinions session work end to end, or check a change to the sandbox, gateway, bootstrap or session routes | `codeminion-stand` |
| Day-to-day backend work (postgres, Elasticsearch, optional LiteLLM) | root `docker-compose.yml`, not the stand |
| Unit tests of the stand itself | `poetry run pytest tests/scripts/test_local_stand_*.py` (no VM needed) |

## Commands

Entry: `scripts/local-stand/codeminion-stand <command>`, or `make codeminion-stand ARGS=<command>`.

| Command | Effect | Safe without asking the user |
|---|---|---|
| `doctor` | Checks tools, ports, resources, refs, enterprise package | Yes |
| `info --print-config`, `status`, `logs <component>` | Read-only | Yes |
| `--print up`, `--print down` | Print the plan, change nothing | Yes |
| `up [component]` | Creates the VM, builds images, starts everything; the first run takes one to a few hours and 120 GiB of disk by default | No |
| `down`, `down <component>` | Deletes the VM or a component and its data | No |

Ask the user before `up` or `down`: they use disk, memory and ports `25173` (UI) and `28080` (backend), and `down` deletes live sessions. After `up`, report the UI URL it prints. The stand creates no users: the UI login is `SUPERADMIN_EMAIL` and `SUPERADMIN_PASSWORD` from the backend `.env`. Never read or print that file; `doctor` fails when either value is missing, so ask the user to set them.

## Sources

| Variable | Meaning |
|---|---|
| `BACKEND_SRC`, `BACKEND_REF` | Backend checkout (default: this repo) and the ref built from it (default `main`) |
| `RUNTIME_SRC` | CodeMinions runtime checkout, no default |
| `UI_SRC` | UI checkout with `npm ci` done, no default |

Set them in `~/.codemie-local-stand/stand.env` or the environment. `RUNTIME_SRC` and `UI_SRC` must exist or `doctor` stops. The backend and the runtime must speak the same settings contract: if the agent turn fails right after the session starts, update the older of the two checkouts. The LiteLLM endpoint and the superadmin come from `$BACKEND_SRC/.env` (`LITE_LLM_URL`, `LITE_LLM_APP_KEY`, `LITE_LLM_MASTER_KEY`, `SUPERADMIN_EMAIL`, `SUPERADMIN_PASSWORD`); ask the user to fill it in.

## Checking A Change

1. `doctor` passes.
2. `up` exits 0 and `status` shows every component ready; a second `up` re-applies nothing.
3. Log in to the UI, start a CodeMinions session, and confirm the agent finishes a turn (`agent.turn_end` with `end_turn` in the session events).

| Avoid | Prefer |
|---|---|
| Reporting the stand as verified after `doctor` only | State which of the three steps ran |
| Running `up` to look for a failure a `--print` plan or the unit tests would show | Run those first |
| Debugging a failed component by re-running `up` blindly | Read `logs <component>` and `$STAND_HOME/logs/`, fix the cause, run `up` again |

Evidence: `scripts/local-stand/codeminion-stand` (commands), `scripts/local-stand/README.md` (sources, verified revisions), `Makefile` target `codeminion-stand`.
