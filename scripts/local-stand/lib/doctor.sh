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

# `codeminion-stand doctor`: host prerequisites, one line per problem with its fix. Sourced by `stand`, never executed.
# stand_doctor prints "problem: <what>; fix: <how>" per failure and "warning: ..." per advisory, and returns
# non-zero when there is a problem. It also writes $STAND_HOME/state/routers.env for the bootstrap component.
# Read-only on the host: it never starts or stops a VM and never prints a credential.

_DOCTOR_BAD=0

_doc_problem() {
  printf 'problem: %s; fix: %s\n' "$1" "$2"
  _DOCTOR_BAD=1
}

_doc_warning() { printf 'warning: %s; fix: %s\n' "$1" "$2"; }

_doc_check_sources() {
  local x var dir
  for x in RUNTIME UI BACKEND; do
    var=${x}_SRC
    dir=${!var:-}
    if [[ -z "$dir" ]]; then
      _doc_problem "$var is not set" "export $var=/path/to/the/$(printf '%s' "$x" | tr '[:upper:]' '[:lower:]') checkout (or set it in $STAND_HOME/stand.env)"
    elif [[ ! -d "$dir" ]]; then
      _doc_problem "$var=$dir is not a directory" "check the path, or clone the repository there"
    fi
  done
}

# _doc_port_holders <port>: "<command> <pid>" per listener of the port (lsof; empty when it is free or lsof is absent).
_doc_port_holders() {
  command -v lsof >/dev/null 2>&1 || return 0
  { lsof -nP -iTCP:"$1" -sTCP:LISTEN 2>/dev/null || true; } | awk 'NR > 1 { print $1, $2 }'
}

# _doc_recorded_pids: the pids this stand recorded in $STAND_HOME/pids/*.pid, one per line.
_doc_recorded_pids() {
  local f
  for f in "$STAND_HOME"/pids/*.pid; do
    if [[ -f "$f" ]]; then
      tr -d '[:space:]' <"$f"
      printf '\n'
    fi
  done
  return 0
}

# _doc_own_listener <var> <pid> <recorded pids>: the listener is the stand's own: a recorded pid or a process one of
# them started (the UI's vite runs under the recorded npx), or, for BACKEND_PORT, the Lima host agent of $STAND_VM
# (it holds the Mac side of the port lima.yaml forwards; the recorded forward loop runs kubectl inside the VM).
_doc_own_listener() {
  local var=$1 pid=$2 recorded=$3 cmd depth=0
  if [[ "$var" == BACKEND_PORT && -n "${STAND_VM:-}" ]]; then
    cmd=$(ps -o command= -p "$pid" 2>/dev/null || true)
    if [[ "$cmd" == *limactl*hostagent* && " $cmd " == *" $STAND_VM "* ]]; then return 0; fi
  fi
  while [[ "$pid" =~ ^[0-9]+$ ]] && ((pid > 1 && depth < 32)); do
    if printf '%s\n' "$recorded" | grep -qx -- "$pid"; then return 0; fi
    pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)
    depth=$((depth + 1))
  done
  return 1
}

_doc_check_ports() {
  local var port name pid recorded
  recorded=$(_doc_recorded_pids)
  for var in UI_PORT BACKEND_PORT; do
    port=${!var:-}
    [[ -n "$port" ]] || continue
    while read -r name pid; do
      [[ -n "$pid" ]] || continue
      if ! _doc_own_listener "$var" "$pid" "$recorded"; then
        _doc_problem "$var $port is held by $name (pid $pid), not by this stand" \
          "stop that process (kill $pid) or choose another port: $var=<free port> codeminion-stand doctor"
        break
      fi
    done < <(_doc_port_holders "$port")
  done
}

# _doc_enterprise_pin <src> <ref>: the codemie-enterprise version pyproject.toml pins at the ref.
_doc_enterprise_pin() {
  { git -C "$1" show "$2:pyproject.toml" 2>/dev/null || true; } |
    sed -n 's/^codemie-enterprise *= *{.*version *= *"\([^"]*\)".*/\1/p' | head -n 1
}

# enterprise_source <src> <ref>: where the codemie-enterprise package comes from, as one line "<kind> <pin> <path>":
# kind wheel (CODEMIE_ENTERPRISE_WHEEL), cache (the Poetry cache's wheel of the version pyproject.toml pins at the ref)
# or gcloud (GOOGLE_APPLICATION_CREDENTIALS, a credentials file used at build time); pin is "-" when not looked up.
# Fails, printing nothing, when there is none. Only checks that a file exists; never reads or prints a credential.
# Shared by doctor and the backend component (which ships the file it names), so both take the same source.
enterprise_source() {
  local src=$1 ref=$2 pin cache found
  if [[ -n "${CODEMIE_ENTERPRISE_WHEEL:-}" && -f "$CODEMIE_ENTERPRISE_WHEEL" ]]; then
    printf 'wheel - %s\n' "$CODEMIE_ENTERPRISE_WHEEL"
    return 0
  fi
  pin=$(_doc_enterprise_pin "$src" "$ref")
  if [[ -n "$pin" ]]; then
    if [[ -n "${POETRY_CACHE_DIR:-}" ]]; then
      cache=$POETRY_CACHE_DIR
    elif [[ "$(uname -s)" == Darwin ]]; then
      cache=$HOME/Library/Caches/pypoetry
    else
      cache=$HOME/.cache/pypoetry
    fi
    found=
    # Poetry keeps downloaded wheels under artifacts/<2>/<2>/<2>/<hash>/; the rest of the cache (virtualenvs above all)
    # is large, and a find over all of it took a minute on every component call.
    if [[ -d "$cache/artifacts" ]]; then
      found=$(find "$cache/artifacts" -maxdepth 6 -name "codemie_enterprise-$pin-*.whl" -print 2>/dev/null | head -n 1 || true)
    fi
    if [[ -n "$found" ]]; then
      printf 'cache %s %s\n' "$pin" "$found"
      return 0
    fi
  fi
  if [[ -n "${GOOGLE_APPLICATION_CREDENTIALS:-}" && -f "$GOOGLE_APPLICATION_CREDENTIALS" ]]; then
    printf 'gcloud - %s\n' "$GOOGLE_APPLICATION_CREDENTIALS"
    return 0
  fi
  return 1
}

# _doc_check_enterprise <src> <ref>: says which source enterprise_source found, or that there is none.
_doc_check_enterprise() {
  local src=$1 ref=$2 kind pin path pinned
  if read -r kind pin path < <(enterprise_source "$src" "$ref"); then
    case "$kind" in
      wheel) printf 'enterprise package: CODEMIE_ENTERPRISE_WHEEL (%s)\n' "$path" ;;
      cache) printf 'enterprise package: Poetry cache (codemie-enterprise %s: %s)\n' "$pin" "$path" ;;
      gcloud) printf 'enterprise package: GOOGLE_APPLICATION_CREDENTIALS (downloaded at build time)\n' ;;
    esac
    return 0
  fi
  pinned=$(_doc_enterprise_pin "$src" "$ref")
  _doc_problem "no source for the codemie-enterprise package${pinned:+ (pinned $pinned)}" \
    "set CODEMIE_ENTERPRISE_WHEEL=/path/to/codemie_enterprise-<version>-py3-none-any.whl, or run make install-enterprise once to fill the Poetry cache, or set GOOGLE_APPLICATION_CREDENTIALS to the Artifact Registry credentials file"
}

# _doc_backend_env_names <manifest...>: the env names the manifests set: `- name: X`, `- {name: X, ...}` and
# `- { name: "X", ... }` items under an `env:` list whose X looks like an environment variable. Container,
# initContainer, volume and port names are not (they are not under an `env:` list).
_doc_backend_env_names() {
  awk '
    function indent(s) { match(s, /^ */); return RLENGTH }
    /^---/ { inenv = 0; next }
    /^[ \t]*(#.*)?$/ { next }
    {
      ind = indent($0)
      if (inenv) {
        if (ind < envind || (ind == envind && $0 !~ /^ *- /)) inenv = 0
      }
      if (!inenv && $0 ~ /^ *env: *$/) { inenv = 1; envind = ind; itemind = -1; next }
      n = ""
      if (inenv && $0 ~ /^ *- name: *[A-Za-z0-9_]+ *$/) {
        n = $0; sub(/^ *- name: */, "", n); sub(/ *$/, "", n)
      } else if (inenv && $0 ~ /^ *- *\{ *name: *["\047]?[A-Za-z0-9_]+["\047]? *[,}]/) {
        n = $0; sub(/^ *- *\{ *name: *["\047]?/, "", n); sub(/["\047]? *[,}].*$/, "", n)
      }
      if (n != "") {
        if (itemind < 0) itemind = ind
        if (ind == itemind && n ~ /^[A-Z][A-Z0-9_]*$/) print n
      }
    }' "$@" | sort -u
}

# Names the manifest sets for libraries or the OS, not for the application, so src/codemie/ never declares them:
# SSL_CERT_FILE (OpenSSL/Python ssl) and REQUESTS_CA_BUNDLE (requests/botocore) point them at the stand's CA bundle;
# PGDATA is read by the postgres image's entrypoint (manifests/postgres.yaml).
# Keep this list to names read by a library or the OS; an app setting the ref lacks must be reported instead.
_DOC_LIBRARY_ENV_NAMES=" SSL_CERT_FILE REQUESTS_CA_BUNDLE PGDATA "

# _doc_check_backend_env <src> <ref>: every env name the backend manifest sets must be read by src/codemie/ of
# the ref: literally, as a settings field in lowercase (pydantic settings match names case-insensitively:
# `name: type` or `name =`), through a declared `_PREFIX = "..."`, or (FEATURE_<X>) through a `features:<x>` flag;
# or be one of _DOC_LIBRARY_ENV_NAMES.
_doc_check_backend_env() {
  local src=$1 ref=$2 comp_dir manifests prefixes features name lower ok p
  comp_dir=${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}/backend/manifests
  manifests=$(find "$comp_dir" -maxdepth 1 \( -name '*.yaml' -o -name '*.yml' \) 2>/dev/null | sort || true)
  if [[ -z "$manifests" ]]; then
    printf 'info: no backend manifest in %s yet; env names not checked\n' "$comp_dir"
    return 0
  fi
  prefixes=$(git -C "$src" grep -h -o -E '_PREFIX *= *"[A-Z][A-Z0-9_]*"' "$ref" -- src/codemie/ 2>/dev/null |
    sed 's/.*"\(.*\)"/\1/' | sort -u || true)
  features=$(git -C "$src" grep -h -o -i -E 'features:[A-Za-z0-9]+' "$ref" -- src/codemie/ 2>/dev/null |
    sed 's/^[^:]*://' | tr '[:upper:]' '[:lower:]' | sort -u || true)
  # shellcheck disable=SC2086
  for name in $(_doc_backend_env_names $manifests); do
    ok=0
    if [[ "$_DOC_LIBRARY_ENV_NAMES" == *" $name "* ]]; then ok=1; fi
    if ((ok == 0)) && git -C "$src" grep -q -F -w -e "$name" "$ref" -- src/codemie/ 2>/dev/null; then ok=1; fi
    if ((ok == 0)); then
      lower=$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')
      if git -C "$src" grep -q -E -e "^[[:space:]]*${lower}[[:space:]]*(:|=[^=])" "$ref" -- src/codemie/ 2>/dev/null; then ok=1; fi
    fi
    if ((ok == 0)); then
      for p in $prefixes; do
        if [[ "$name" == "$p"* ]]; then
          ok=1
          break
        fi
      done
    fi
    if ((ok == 0)) && [[ "$name" == FEATURE_* ]]; then
      lower=$(printf '%s' "${name#FEATURE_}" | tr -d '_' | tr '[:upper:]' '[:lower:]')
      if printf '%s\n' "$features" | grep -qx -- "$lower"; then ok=1; fi
    fi
    if ((ok == 0)); then
      _doc_problem "backend manifest sets $name, which $ref does not read (src/codemie/)" \
        "remove $name from components/backend/manifests, or set BACKEND_REF to a ref that reads it"
    fi
  done
  return 0
}

# _doc_write_routers <src> <ref>: which CodeMinions routers the ref has, for the bootstrap component.
_doc_write_routers() {
  local src=$1 ref=$2 files a=0 p=0 u=0
  files=$(git -C "$src" ls-tree -r --name-only "$ref" -- src/codemie/ 2>/dev/null || true)
  if printf '%s\n' "$files" | grep -q '/codeminions_admin_projects\.py$'; then a=1; fi
  if printf '%s\n' "$files" | grep -q '/codeminions_projects\.py$'; then p=1; fi
  if printf '%s\n' "$files" | grep -q '/codeminions_user_sessions\.py$'; then u=1; fi
  mkdir -p "$STAND_HOME/state"
  printf 'ADMIN_PROJECTS=%s PROJECTS=%s USER_SESSIONS=%s\n' "$a" "$p" "$u" >"$STAND_HOME/state/routers.env"
  return 0
}

_doc_check_backend() {
  local src=${BACKEND_SRC:-} ref=${BACKEND_REF:-}
  [[ -d "$src" ]] || return 0
  if ! git -C "$src" rev-parse --verify --quiet "$ref^{commit}" >/dev/null 2>&1; then
    _doc_problem "BACKEND_REF=$ref is not a ref of $src" "git -C $src fetch, or set BACKEND_REF to an existing branch, tag or commit"
    return 0
  fi
  _doc_check_enterprise "$src" "$ref"
  _doc_check_backend_env "$src" "$ref"
  _doc_write_routers "$src" "$ref"
}

# _doc_running_lima_bytes: memory (bytes) of the running Lima VMs other than this stand's own; read-only listing.
_doc_running_lima_bytes() {
  local line name mem total=0 own=${STAND_VM:-${STAND_NAME:-}}
  command -v limactl >/dev/null 2>&1 || {
    echo 0
    return 0
  }
  while IFS= read -r line; do
    [[ "$line" == *'"status":"Running"'* || "$line" == *'"status": "Running"'* ]] || continue
    name=$(printf '%s' "$line" | sed -n 's/.*"name": *"\([^"]*\)".*/\1/p')
    [[ -n "$own" && "$name" == "$own" ]] && continue
    mem=$(printf '%s' "$line" | sed -n 's/.*"memory": *\([0-9][0-9]*\).*/\1/p')
    total=$((total + ${mem:-0}))
  done < <(limactl list --json 2>/dev/null || true)
  echo "$total"
}

_doc_check_memory() {
  local host vm others
  command -v sysctl >/dev/null 2>&1 || return 0
  host=$(sysctl -n hw.memsize 2>/dev/null || true)
  [[ "$host" =~ ^[0-9]+$ ]] || return 0
  vm=$((${STAND_MEMORY_GIB:-24} * 1073741824))
  others=$(_doc_running_lima_bytes)
  if ((host < vm + others)); then
    _doc_warning "host memory $((host / 1073741824)) GiB is below the VM size $((vm / 1073741824)) GiB plus running Lima VMs $((others / 1073741824)) GiB" \
      "stop other Lima VMs (limactl stop <name>) or lower STAND_MEMORY_GIB and the worker pool size"
  fi
  return 0
}

# _doc_check_superadmin: BACKEND_ENV_FILE holds SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD, the login of the stand. Only
# these two keys are read; their values are never printed.
_doc_check_superadmin() {
  local file=${BACKEND_ENV_FILE:-} out
  if [[ ! -r "$file" ]]; then
    _doc_problem "BACKEND_ENV_FILE=$file is not a readable file" \
      "put the backend dotenv file there (it needs SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD), or set BACKEND_ENV_FILE to it"
    return 0
  fi
  out=$(python3 -I -c "$(dotenv_py)
env = read_dotenv('doctor', sys.argv[1], {'SUPERADMIN_EMAIL', 'SUPERADMIN_PASSWORD', 'PASSWORD_MIN_LENGTH'})
missing = [k for k in ('SUPERADMIN_EMAIL', 'SUPERADMIN_PASSWORD') if not env.get(k)]
if missing:
    print(' '.join(missing))
raw = env.get('PASSWORD_MIN_LENGTH') or '12'
need = int(raw) if raw.isdigit() else 12  # 12 is the backend default
pw = env.get('SUPERADMIN_PASSWORD') or ''
if pw and not missing and len(pw) < need:
    print('short', need)" "$file") || return 0
  case "$out" in
    short\ *)
      _doc_problem "SUPERADMIN_PASSWORD in $file is shorter than ${out#short } characters (PASSWORD_MIN_LENGTH, default 12), so the backend refuses to create the superadmin" \
        "make the password longer, or lower PASSWORD_MIN_LENGTH in that file"
      ;;
    '') ;;
    *)
      _doc_problem "$file has no value for: ${out// /, }" \
        "set them in that file; the backend creates this superadmin and you log in to the UI with it"
      ;;
  esac
}

stand_doctor() {
  _DOCTOR_BAD=0
  backend_source_defaults # set by load_config already; again for a caller that sourced only the libraries
  if ! declare -F platform_doctor >/dev/null && declare -F load_platform >/dev/null; then
    load_platform
  fi
  if declare -F platform_doctor >/dev/null; then
    platform_doctor || _DOCTOR_BAD=1
  fi
  _doc_check_sources
  _doc_check_ports
  _doc_check_backend
  _doc_check_superadmin
  _doc_check_memory
  if ((_DOCTOR_BAD)); then
    printf 'doctor: problems found; fix them and run: codeminion-stand doctor\n'
    return 1
  fi
  printf 'doctor: ok\n'
  return 0
}
