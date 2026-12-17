# shellcheck shell=bash
# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# ui (host): the UI's Vite dev server on 127.0.0.1:UI_PORT, proxying /api to the backend forward
# (VITE_DEV_PROXY_TARGET=http://127.0.0.1:BACKEND_PORT) with the CodeMinions mock off (VITE_CODEMINIONS_MOCK=false).
# Both go in the process environment: Vite's loadEnv lets process.env win over a dotenv file for VITE_ names, so the
# UI's own dotenv files are never read or written here.
#   UI_MODE=in-place   (default) runs in the person's own checkout UI_SRC; hot reload works on their files.
#   UI_MODE=worktree   a detached worktree of UI_SRC at UI_REF under $STAND_HOME/ui-worktree (removed by c_delete).
# `npm ci` runs when node_modules is missing or package-lock.json changed since the last install.
# The process is detached (nohup, no stdin); its pid is $STAND_HOME/pids/ui.pid and `codeminion-stand down` kills it; its log is
# $STAND_HOME/logs/ui.log.

NEEDS="backend"
KIND=host
HOST_TOOLS="git npm npx curl"
INPUTS="UI_SRC UI_REF UI_MODE UI_PORT BACKEND_PORT"
DESTRUCTIVE_APPLY=0
READY_TIMEOUT=180

_ui_pid_file() { printf '%s/pids/ui.pid' "${STAND_HOME:?STAND_HOME is not set}"; }
_ui_worktree() { printf '%s/ui-worktree' "${STAND_HOME:?STAND_HOME is not set}"; }

# _ui_dir: where Vite runs.
_ui_dir() {
  [[ -n "${UI_SRC:-}" ]] || die "ui: UI_SRC is not set; point it at your codemie-ui checkout (stand.env)"
  [[ -d "$UI_SRC" ]] || die "ui: UI_SRC=$UI_SRC is not a directory"
  case "${UI_MODE:-in-place}" in
    in-place) printf '%s' "$UI_SRC" ;;
    worktree) _ui_worktree ;;
    *) die "ui: UI_MODE='$UI_MODE' is neither in-place nor worktree" ;;
  esac
}

# _ui_prepare_worktree: a detached worktree of UI_SRC at UI_REF; reused (moved to the ref) when it exists.
_ui_prepare_worktree() {
  local wt commit
  wt=$(_ui_worktree)
  commit=$(git -C "$UI_SRC" rev-parse --verify --quiet "${UI_REF:-HEAD}^{commit}") ||
    die "ui: UI_REF='${UI_REF:-HEAD}' is not a git ref in UI_SRC=$UI_SRC"
  if [[ -e "$wt/.git" ]]; then
    git -C "$wt" checkout -q --detach "$commit" || die "ui: cannot move $wt to $commit"
  else
    mkdir -p "$STAND_HOME"
    git -C "$UI_SRC" worktree prune
    git -C "$UI_SRC" worktree add -q --detach "$wt" "$commit" || die "ui: cannot add the worktree $wt"
  fi
}

_ui_lock_hash() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 <"$1" | cut -d' ' -f1; else sha256sum <"$1" | cut -d' ' -f1; fi
}

# _ui_install <dir>: npm ci unless node_modules is there and the lockfile hash is the installed one.
_ui_install() {
  local dir=$1 lock=$1/package-lock.json stamp="$STAND_HOME/state/ui-lock.sha256" h=
  [[ -f "$lock" ]] && h=$(_ui_lock_hash "$lock")
  if [[ -d "$dir/node_modules" && -n "$h" && -f "$stamp" && "$(cat "$stamp")" == "$h" ]]; then
    return 0
  fi
  say "ui: npm ci"
  (cd "$dir" && npm ci </dev/null >>"$STAND_HOME/logs/ui.log" 2>&1) ||
    die "ui: npm ci failed; see $STAND_HOME/logs/ui.log"
  mkdir -p "$STAND_HOME/state"
  printf '%s\n' "$h" >"$stamp"
}

_ui_stop() {
  local f pid
  f=$(_ui_pid_file)
  [[ -f "$f" ]] || return 0
  pid=$(cat "$f" 2>/dev/null || true)
  [[ -z "$pid" ]] || _kill_tree "$pid"
  rm -f "$f"
}

c_apply() {
  local dir
  dir=$(_ui_dir)
  mkdir -p "$STAND_HOME/pids" "$STAND_HOME/logs"
  _ui_stop
  [[ "${UI_MODE:-in-place}" == worktree ]] && _ui_prepare_worktree
  _ui_install "$dir"
  (
    cd "$dir" || exit 1
    export VITE_DEV_PROXY_TARGET="http://127.0.0.1:$BACKEND_PORT" VITE_CODEMINIONS_MOCK=false
    nohup npx --no-install vite --host 127.0.0.1 --port "$UI_PORT" --strictPort \
      </dev/null >>"$STAND_HOME/logs/ui.log" 2>&1 &
    printf '%s\n' "$!" >"$(_ui_pid_file)"
  )
  say "ui: started (pid $(cat "$(_ui_pid_file)")), http://127.0.0.1:$UI_PORT, log $STAND_HOME/logs/ui.log"
}

# c_ready: the recorded process is alive and the port answers.
c_ready() {
  local f pid
  f=$(_ui_pid_file)
  [[ -f "$f" ]] || die "ui: no pid file $f; run codeminion-stand up ui"
  pid=$(cat "$f" 2>/dev/null || true)
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || die "ui: the recorded process is not running; see $STAND_HOME/logs/ui.log"
  curl -sS -m 5 -o /dev/null "http://127.0.0.1:$UI_PORT/" || die "ui: nothing answers on 127.0.0.1:$UI_PORT yet"
}

# c_delete: stops the process; removes the stand's own worktree (never UI_SRC itself).
c_delete() {
  local wt
  _ui_stop
  rm -f "$STAND_HOME/state/ui-lock.sha256"
  wt=$(_ui_worktree)
  if [[ "${UI_MODE:-in-place}" == worktree && -n "${UI_SRC:-}" && -e "$wt/.git" ]]; then
    git -C "$UI_SRC" worktree remove --force "$wt" || die "ui: cannot remove the worktree $wt"
  fi
  say "ui: stopped"
}
