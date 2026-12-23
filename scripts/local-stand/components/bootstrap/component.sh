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

# bootstrap (host): the CodeMinions projects and the superadmin's grants; the superadmin of BACKEND_ENV_FILE logs in to the UI.
#   superadmin  through platform_exec, in the tooling environment, against the backend's in-cluster Service (a
#               private port-forward that ends with the script): login as the superadmin the backend created from
#               SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD of BACKEND_ENV_FILE (read from the backend's Secret in the
#               cluster, never from the script's arguments), POST /v1/projects for BOOTSTRAP_PROJECT and
#               BOOTSTRAP_PROJECT_OFF, PUT /v1/admin/codeminions/projects/<p> (enabled / disabled), and the
#               superadmin's project grants. No other user is created and no credentials file is written: the UI login
#               is the superadmin of BACKEND_ENV_FILE, as for a backend run from its own checkout.
#   probe       on the host the superadmin logs in through the backend forward (127.0.0.1:BACKEND_PORT), with the
#               values read from BACKEND_ENV_FILE, and calls one gated CodeMinions route.
# A 404 from a present router or from the gated probe means FEATURE_CODEMINIONS is off; a 403 names the role the
# superadmin lacks. Which routers BACKEND_REF has comes from `codeminion-stand doctor` ($STAND_HOME/state/routers.env);
# an absent router is skipped and the skip is printed.
# Passwords and tokens are never printed or put on a command line: curl reads the login body and the Authorization
# header from files or stdin, Python reads the files itself.

NEEDS="backend"
KIND=host
HOST_TOOLS="curl python3"
INPUTS="BACKEND_NS BACKEND_SERVICE BACKEND_SERVICE_PORT BACKEND_PORT SECRET_BACKEND_ADMIN
BOOTSTRAP_PROJECT BOOTSTRAP_PROJECT_OFF BOOTSTRAP_ADMIN_SESSIONS_PATH"
DESTRUCTIVE_APPLY=0
READY_TIMEOUT=120

_BS_FEATURE="the CodeMinions feature is off in the backend: set FEATURE_CODEMINIONS to \"true\" in components/backend/manifests/backend.yaml, then run codeminion-stand up backend"

_bs_base() { printf 'http://127.0.0.1:%s' "$BACKEND_PORT"; }

# _bs_routers: ADMIN_PROJECTS, PROJECTS, USER_SESSIONS (0|1) from the record `codeminion-stand doctor` writes.
_bs_routers() {
  local f="$STAND_HOME/state/routers.env" v
  [[ -f "$f" ]] || die "bootstrap: no router record $f; run codeminion-stand doctor (it records which CodeMinions routers BACKEND_REF has)"
  ADMIN_PROJECTS='' PROJECTS='' USER_SESSIONS=''
  # shellcheck disable=SC1090
  source "$f"
  for v in ADMIN_PROJECTS PROJECTS USER_SESSIONS; do
    [[ "${!v}" == 0 || "${!v}" == 1 ]] || die "bootstrap: $f has no $v=0|1; run codeminion-stand doctor"
  done
}

_bs_skips() {
  [[ "$ADMIN_PROJECTS" == 1 ]] ||
    say "bootstrap: BACKEND_REF has no CodeMinions admin projects router (routers.env): project enablement skipped"
  [[ "$PROJECTS" == 1 ]] ||
    say "bootstrap: BACKEND_REF has no CodeMinions projects router (routers.env): the project probe skipped"
  [[ "$USER_SESSIONS" == 1 ]] ||
    say "bootstrap: BACKEND_REF has no CodeMinions user sessions router (routers.env): sessions are admin-only, the superadmin uses the admin route"
  return 0
}

# _bs_platform: the platform verbs (platform_exec, platform_fetch) in this host script.
_bs_platform() {
  local f=${STAND_PLATFORM_FILE:-${STAND_ROOT:?STAND_ROOT is not set}/platforms/${STAND_PLATFORM:-lima}.sh}
  [[ -f "$f" ]] || die "bootstrap: no platform adapter $f"
  # shellcheck disable=SC1090
  source "$f"
}

# _bs_cluster_script: the superadmin part, run by platform_exec in the tooling environment.
_bs_cluster_script() {
  printf '{\nset -euo pipefail\n'
  printf 'export BS_NS=%q BS_SVC=%q BS_SVC_PORT=%q BS_FORWARD_TIMEOUT=%q BS_ADMIN_SECRET=%q\n' \
    "$BACKEND_NS" "$BACKEND_SERVICE" "$BACKEND_SERVICE_PORT" "$BOOTSTRAP_FORWARD_TIMEOUT" "$SECRET_BACKEND_ADMIN"
  printf 'export BS_PROJECT=%q BS_PROJECT_OFF=%q BS_ADMIN_PROJECTS=%q\n' \
    "$BOOTSTRAP_PROJECT" "$BOOTSTRAP_PROJECT_OFF" "$ADMIN_PROJECTS"
  printf 'export BS_FEATURE=%q\n' "$_BS_FEATURE"
  cat <<'SCRIPT'
umask 077
d=$(mktemp -d "${TMPDIR:-/tmp}/stand-bootstrap.XXXXXX")
pf=
cleanup() { if [ -n "$pf" ]; then kill "$pf" 2>/dev/null || true; fi; rm -rf "$d"; }
trap cleanup EXIT
for k in email password; do
  kubectl -n "$BS_NS" get secret "$BS_ADMIN_SECRET" -o "jsonpath={.data.$k}" | base64 -d >"$d/$k"
done
export BS_DIR=$d
kubectl -n "$BS_NS" port-forward --address 127.0.0.1 "svc/$BS_SVC" ":$BS_SVC_PORT" </dev/null >"$d/pf.log" 2>&1 &
pf=$!
port=
for _ in $(seq 1 "$BS_FORWARD_TIMEOUT"); do
  port=$(sed -n '/^Forwarding from 127\.0\.0\.1:[0-9][0-9]* /{s/^Forwarding from 127\.0\.0\.1:\([0-9][0-9]*\) .*/\1/p;q;}' "$d/pf.log")
  [ -z "$port" ] || break
  if ! kill -0 "$pf" 2>/dev/null; then
    echo "bootstrap: kubectl port-forward svc/$BS_SVC ended: $(tail -n 1 "$d/pf.log")" >&2
    exit 1
  fi
  sleep 1
done
if [ -z "$port" ]; then
  echo "bootstrap: kubectl port-forward svc/$BS_SVC did not listen within ${BS_FORWARD_TIMEOUT}s" >&2
  exit 1
fi
export BS_BASE="http://127.0.0.1:$port"
python3 -I - <<'PY'
import json, os, sys, time, urllib.error, urllib.request

E = os.environ


def secret(name):
    with open(os.path.join(E["BS_DIR"], name)) as f:
        return f.read().strip()


def fail(msg):
    sys.exit("bootstrap: " + msg)


def call(method, path, body=None, tok=None):
    headers = {"Content-Type": "application/json"}
    if tok:
        headers["Authorization"] = "Bearer " + tok
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(E["BS_BASE"] + path, data, headers, method=method)
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")
        except urllib.error.URLError as e:
            if attempt == 4:
                fail(f"{method} {path}: no answer from the backend ({e.reason})")
            time.sleep(0.2)


def short(text):
    return " ".join(text[:200].split())


def known(status, text):
    """A create of something that exists: the rerun keeps it."""
    return status == 409 or "exist" in text.lower() or "already" in text.lower()


def login():
    status, text = call("POST", "/v1/local-auth/login", {"email": secret("email"), "password": secret("password")})
    if status != 200:
        fail(f"login of the superadmin answered {status}")
    return json.loads(text)["access_token"]


admin = login()
projects = [(E["BS_PROJECT"], True), (E["BS_PROJECT_OFF"], False)]
for project, enabled in projects:
    status, text = call("POST", "/v1/projects", {"name": project, "description": "CodeMie local stand: CodeMinions"}, admin)
    if status not in (200, 201) and not known(status, text):
        fail(f"create project {project}: {status} {short(text)}")
    if E["BS_ADMIN_PROJECTS"] != "1":
        continue
    path = "/v1/admin/codeminions/projects/" + project
    status, text = call("PUT", path, {"enabled": enabled}, admin)
    if status == 404 and "project not found" in text.lower():
        fail(f"PUT {path}: project {project} not found after its create")
    if status == 404:
        fail(f"PUT {path} answered 404 although BACKEND_REF has the router (routers.env): {E['BS_FEATURE']}")
    if status != 200:
        fail(f"PUT {path}: {status} {short(text)}")
    print(f"==> bootstrap: CodeMinions project {project} {'enabled' if enabled else 'disabled'}")

status, text = call("GET", "/v1/user", tok=admin)
me = json.loads(text) if status == 200 else {}
uid = me.get("user_id") or me.get("id") if isinstance(me, dict) else None
if not uid:
    fail(f"GET /v1/user as the superadmin: {status}")
for project, _ in projects:
    status, text = call("POST", f"/v1/admin/users/{uid}/projects", {"project_name": project}, admin)
    if status not in (200, 201) and not known(status, text):
        fail(f"grant project {project} to the superadmin: {status} {short(text)}")
print("==> bootstrap: the superadmin is a member of " + ", ".join(p for p, _ in projects))
PY
}
SCRIPT
}

# The backend forward restarts when the backend pod is replaced (a re-apply); a call in that gap gets no answer, so the
# calls retry transport errors (refused, reset, empty reply) for about a minute. Without --fail an HTTP status is not a
# curl error, so a 401 or 429 is never retried.
_BS_RETRY=(--retry 20 --retry-delay 3 --retry-connrefused --retry-all-errors)

# _bs_env_parser: writes <dir>/login.json (the login body) from SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD of the host
# dotenv file; no other key is read.
_bs_env_parser() {
  dotenv_py
  cat <<'PY'
import json, os

src, dst = sys.argv[1:3]
env = read_dotenv("bootstrap", src, {"SUPERADMIN_EMAIL", "SUPERADMIN_PASSWORD"})
if not (env.get("SUPERADMIN_EMAIL") and env.get("SUPERADMIN_PASSWORD")):
    sys.exit("bootstrap: BACKEND_ENV_FILE has no value for: SUPERADMIN_EMAIL, SUPERADMIN_PASSWORD")
fd = os.open(os.path.join(dst, "login.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as out:
    json.dump({"email": env["SUPERADMIN_EMAIL"], "password": env["SUPERADMIN_PASSWORD"]}, out)
PY
}

# _bs_login <dir>: the superadmin logs in through the backend forward; the token goes to <dir>/token.
_bs_login() {
  local dir=$1 code
  python3 -I -c "$(_bs_env_parser)" "$BACKEND_ENV_FILE" "$dir" || exit 1
  code=$(curl -sS -m 30 "${_BS_RETRY[@]}" -o "$dir/login" -w '%{http_code}' -H 'Content-Type: application/json' \
    --data-binary @"$dir/login.json" "$(_bs_base)/v1/local-auth/login") ||
    die "bootstrap: no answer from the backend at $(_bs_base) (its forward)"
  rm -f "$dir/login.json"
  [[ "$code" == 200 ]] || die "bootstrap: login of the superadmin at $(_bs_base) answered $code"
  sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p' "$dir/login" >"$dir/token"
  rm -f "$dir/login"
  [[ -s "$dir/token" ]] || die "bootstrap: the login of the superadmin answered no access_token"
}

# _bs_get <dir> <path>: the HTTP status of GET <path> as the superadmin (the header goes over stdin).
_bs_get() {
  local tok
  tok=$(<"$1/token")
  printf 'Authorization: Bearer %s\n' "$tok" | curl -sS -m 30 "${_BS_RETRY[@]}" -o /dev/null -w '%{http_code}' -H @- "$(_bs_base)$2" || true
}

# _bs_judge <status> <path> <role>
_bs_judge() {
  case "$1" in
    2??) return 0 ;;
    404) die "bootstrap: GET $2 answered 404 for the superadmin: $_BS_FEATURE" ;;
    403) die "bootstrap: GET $2 answered 403: the superadmin lacks the role $3; run codeminion-stand up bootstrap (it grants it)" ;;
    "" | 000) die "bootstrap: GET $2: no answer from the backend at $(_bs_base) (its forward)" ;;
    *) die "bootstrap: GET $2 answered $1 for the superadmin" ;;
  esac
}

# _bs_probe: the superadmin's login and the gated route (plus the projects route when BACKEND_REF has it).
_bs_probe() {
  local dir rc=0
  dir=$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/stand-bootstrap.XXXXXX") || die "bootstrap: cannot make a temporary directory"
  (
    local path role
    _bs_login "$dir"
    if [[ "$USER_SESSIONS" == 1 ]]; then
      path=/v1/codeminions/sessions role="member of project $BOOTSTRAP_PROJECT"
    else
      path=$BOOTSTRAP_ADMIN_SESSIONS_PATH role=admin
    fi
    _bs_judge "$(_bs_get "$dir" "$path")" "$path" "$role"
    if [[ "$PROJECTS" == 1 ]]; then
      path=/v1/codeminions/projects/$BOOTSTRAP_PROJECT
      _bs_judge "$(_bs_get "$dir" "$path")" "$path" "member of project $BOOTSTRAP_PROJECT"
    fi
  ) || rc=$?
  rm -rf "$dir"
  return "$rc"
}

c_apply() {
  _bs_routers
  _bs_skips
  _bs_platform
  _bs_cluster_script | platform_exec || die "bootstrap: the superadmin steps in the tooling environment failed"
  _bs_probe
  say "bootstrap: the superadmin reaches CodeMinions; log in to the UI with SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD of $BACKEND_ENV_FILE"
}

# c_ready: the gated probe passes for the superadmin of BACKEND_ENV_FILE.
c_ready() {
  _bs_routers
  _bs_probe
}

# c_delete: nothing on the host to remove. The projects and the superadmin's grants stay in the backend's database (the
# backend keeps its volume); the next `codeminion-stand up bootstrap` keeps them.
c_delete() {
  say "bootstrap: nothing to remove on the host (the projects and grants stay in the backend)"
}
