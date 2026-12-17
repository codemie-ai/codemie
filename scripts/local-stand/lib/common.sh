#!/usr/bin/env bash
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

# Shared helpers of the local stand: output, print-or-run, bounded commands, the error format and the config
# layers. Sourced by `stand`, never executed. It sets no shell options: the entrypoint owns `set -euo pipefail`.

: "${STAND_PRINT:=0}"
: "${STAND_HOME:=${HOME}/.codemie-local-stand}"

say() { printf '==> %s\n' "$*"; }

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

# dotenv_py: Python source that defines read_dotenv(who, src, allowed) -> {key: value} for the named keys of the dotenv
# file src. It never sources the file and never returns a key outside `allowed`. Used by the backend (LiteLLM and
# superadmin settings) and by bootstrap (the superadmin login).
dotenv_py() {
  cat <<'PY'
import re, sys


def read_dotenv(who, src, allowed):
    env = {}
    try:
        with open(src, encoding="utf-8") as f:
            for line in f:
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                if allowed is not None and key not in allowed:
                    continue
                v = v.strip()
                quoted = re.fullmatch(r"""(["'])(.*?)\1\s*(?:#.*)?""", v)
                env[key] = quoted.group(2) if quoted else re.split(r"\s+#", v, maxsplit=1)[0].strip()
    except (OSError, UnicodeError):
        sys.exit(who + ": BACKEND_ENV_FILE must be a readable UTF-8 dotenv file")
    return env
PY
}

need() {
  command -v "$1" >/dev/null 2>&1 || die "missing required tool: $1"
}

# fail <component> <step> <observed>: the stand's error format. Names the component, the step, what was last
# observed (never a secret value) and the command that continues.
fail() {
  local component=$1 step=$2 observed=${3:-}
  {
    printf 'error: %s: step "%s" failed\n' "$component" "$step"
    printf '  observed: %s\n' "$observed"
    printf 'continue with: codeminion-stand up %s\n' "$component"
  } >&2
  exit 1
}

# run [--print] <cmd...>: with --print (or STAND_PRINT=1) print the command instead of running it.
run() {
  local print=$STAND_PRINT
  if [[ "${1:-}" == --print ]]; then
    print=1
    shift
  fi
  if [[ "$print" == 1 ]]; then
    printf '+ %s\n' "$*"
    return 0
  fi
  "$@"
}

# _kill_tree <pid>: stop a process and everything it started (children are listed before their parent dies).
_kill_tree() {
  local kids c
  kids=$(pgrep -P "$1" 2>/dev/null || true)
  kill -TERM "$1" 2>/dev/null || true
  for c in $kids; do _kill_tree "$c"; done
}

# bounded <seconds> <cmd...>: run the command and stop it, with whatever it started, once the seconds have
# passed; then print "timed out after <n>s" on stderr and return the killed command's status.
bounded() {
  local secs=$1 pid watcher kids rc=0
  shift
  "$@" &
  pid=$!
  (
    sleep "$secs"
    printf 'timed out after %ss: %s\n' "$secs" "$*" >&2
    _kill_tree "$pid"
  ) &
  watcher=$!
  wait "$pid" || rc=$?
  kids=$(pgrep -P "$watcher" 2>/dev/null || true)
  kill -TERM "$watcher" 2>/dev/null || true
  # shellcheck disable=SC2086 # a list of pids
  [[ -z "$kids" ]] || kill -TERM $kids 2>/dev/null || true
  wait "$watcher" 2>/dev/null || true
  return "$rc"
}

# backend_source_defaults: BACKEND_SRC is the repository that holds the stand (scripts/local-stand/../..) and
# BACKEND_REF main, which carries the CodeMinions S1 routes (README "The sources"); an explicitly empty value falls back
# too. Every command takes them from here, so up, status, info, logs, down and --print resolve the same ref.
backend_source_defaults() {
  [[ -n "${BACKEND_SRC:-}" ]] || BACKEND_SRC=$(cd "$STAND_ROOT/../.." && pwd)
  [[ -n "${BACKEND_REF:-}" ]] || BACKEND_REF=main
}

# _restore_environment <names> <values...>: the exported variables named (one per line) get back the values the
# environment gave them, whatever a sourced layer assigned since.
_restore_environment() {
  local names=$1 n i=0
  shift
  local values=("$@")
  while IFS= read -r n; do
    [[ -n "$n" ]] || continue
    [[ "${!n-}" == "${values[i]}" ]] || printf -v "$n" '%s' "${values[i]}"
    i=$((i + 1))
  done <<<"$names"
}

# load_config: layer the configuration. Precedence, lowest to highest: components/names.env, each component's
# defaults.env, profiles/$STAND_PROFILE.env, $STAND_HOME/stand.env (optional), the environment. A layer's value is
# `: "${VAR:=default}"` (the first assignment wins), so the layers are sourced from the highest down; stand.env may
# also hold plain NAME=value lines, so after it (and the profile) every variable the environment set is restored.
# Sets STAND_CONFIG_VARS to the names the layers define.
load_config() {
  local f profile_file layers=() env_names env_values=() n
  : "${STAND_COMPONENTS_DIR:=$STAND_ROOT/components}"
  : "${STAND_PROFILES_DIR:=$STAND_ROOT/profiles}"
  env_names=$(compgen -e | grep -E '^[A-Za-z_][A-Za-z0-9_]*$' || true)
  while IFS= read -r n; do
    if [[ -n "$n" ]]; then env_values+=("${!n-}"); fi
  done <<<"$env_names"
  if [[ -f "$STAND_HOME/stand.env" ]]; then
    layers+=("$STAND_HOME/stand.env")
    # shellcheck disable=SC1091
    source "$STAND_HOME/stand.env"
    _restore_environment "$env_names" ${env_values[@]+"${env_values[@]}"}
  fi
  profile_file="$STAND_PROFILES_DIR/${STAND_PROFILE:-default}.env"
  if [[ -f "$profile_file" ]]; then
    layers+=("$profile_file")
    # shellcheck disable=SC1090
    source "$profile_file"
    _restore_environment "$env_names" ${env_values[@]+"${env_values[@]}"}
  elif [[ -n "${STAND_PROFILE:-}" && "$STAND_PROFILE" != default ]]; then
    die "unknown profile '$STAND_PROFILE': no $profile_file"
  fi
  for f in "$STAND_COMPONENTS_DIR"/*/defaults.env; do
    [[ -f "$f" ]] || continue
    layers+=("$f")
    # shellcheck disable=SC1090
    source "$f"
  done
  if [[ -f "$STAND_COMPONENTS_DIR/names.env" ]]; then
    layers+=("$STAND_COMPONENTS_DIR/names.env")
    # shellcheck disable=SC1091
    source "$STAND_COMPONENTS_DIR/names.env"
  fi
  backend_source_defaults
  : "${BACKEND_ENV_FILE:=$BACKEND_SRC/.env}"
  # the names the layers set: every `${NAME:=` of a layer file (one the environment set counts too), the plain
  # `NAME=` / `export NAME=` lines of stand.env, and the backend source names
  STAND_CONFIG_VARS=$(
    {
      if ((${#layers[@]})); then
        grep -ho '\${[A-Za-z_][A-Za-z0-9_]*:=' "${layers[@]}" | tr -d '${:=' || true
      fi
      if [[ -f "$STAND_HOME/stand.env" ]]; then
        sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' "$STAND_HOME/stand.env"
      fi
      printf 'BACKEND_SRC\nBACKEND_REF\nBACKEND_ENV_FILE\n'
    } | sort -u
  )
}

# print_config: NAME=value for every variable the layers defined, plus STAND_HOME.
print_config() {
  local v
  printf 'STAND_HOME=%s\n' "$STAND_HOME"
  for v in $STAND_CONFIG_VARS; do
    [[ "$v" == STAND_HOME ]] || printf '%s=%s\n' "$v" "${!v}"
  done
}
