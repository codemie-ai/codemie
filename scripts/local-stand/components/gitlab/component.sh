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

# gitlab (opt-in, profile with-gitlab): a throwaway GitLab CE in namespace $GITLAB_NS behind $GITLAB_PATH on the
# operator listener of the shared Gateway. Steps of c_apply, each safe to run again:
#   image    gitlab/gitlab-ce:$GITLAB_TAG is pulled in the tooling environment and pushed to $REGISTRY (skipped when
#            the registry has the tag)
#   secrets  root password in $STAND_STATE_DIR/secrets/gitlab-root.password (generated once) and Secret gitlab-omnibus,
#            built from a 0600 file
#   deploy   manifests/gitlab.yaml; the pod carries an 8-hex fingerprint of the omnibus config, so a new config rolls
#            the pod; GitLab answers /-/readiness
#   pat      root PAT codemie-sts in $STAND_STATE_DIR/secrets/gitlab-pat.token, renewed when it is missing, revoked,
#            expiring today or later than the lifetime allows, or the lifetime setting changed
#   users    alice and bob, created through the API
#   gateway  GitLab answers through the Gateway: $GITLAB_PATH-/readiness, else $GITLAB_PATH/api/v4/user with the PAT
# GitLab data is an emptyDir: after a pod restart the PAT and the users are gone and the next up re-creates them (the
# PAT gets a new value; consumers re-read the file). Generated values are never printed (at most an 8-hex
# fingerprint) and reach kubectl only as a file or on stdin, never as an argument.

NEEDS="pki gateway"
KIND=cluster
HOST_TOOLS=""
INPUTS="GITLAB_NS GITLAB_TAG GITLAB_PATH GITLAB_PAT_DAYS GITLAB_READY_TIMEOUT GATEWAY_NS GATEWAY_NAME GW_OPERATOR_PORT"
DESTRUCTIVE_APPLY=0
READY_TIMEOUT=2400

_GL_PAT_NAME=codemie-sts
_GL_USERS="alice bob"

_gl_secrets() { printf '%s/secrets' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}"; }
_gl_root_file() { printf '%s/gitlab-root.password' "$(_gl_secrets)"; }
_gl_pat_file() { printf '%s/gitlab-pat.token' "$(_gl_secrets)"; }
_gl_days_file() { printf '%s/gitlab-pat.days' "$(_gl_secrets)"; }
_gl_local() { printf 'http://127.0.0.1%s' "${GITLAB_PATH%/}"; }
_gl_k() { kubectl -n "$GITLAB_NS" "$@"; }

# --- dates: ISO YYYY-MM-DD, pure bash arithmetic (no GNU/BSD `date` differences) ---
# _gl_days <date>: days since 1970-01-01 (civil-from-days, proleptic Gregorian).
_gl_days() {
  local y=$((10#${1:0:4})) m=$((10#${1:5:2})) d=$((10#${1:8:2})) era yoe doy
  ((m <= 2)) && y=$((y - 1))
  era=$((y / 400))
  yoe=$((y - era * 400))
  doy=$(((153 * ((m + 9) % 12) + 2) / 5 + d - 1))
  echo $((era * 146097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719468))
}
# _gl_ymd <days>: the date <days> after 1970-01-01.
_gl_ymd() {
  local z=$(($1 + 719468)) era doe yoe y doy mp d m
  era=$((z / 146097))
  doe=$((z - era * 146097))
  yoe=$(((doe - doe / 1460 + doe / 36524 - doe / 146096) / 365))
  y=$((yoe + era * 400))
  doy=$((doe - (365 * yoe + yoe / 4 - yoe / 100)))
  mp=$(((5 * doy + 2) / 153))
  d=$((doy - (153 * mp + 2) / 5 + 1))
  if ((mp < 10)); then m=$((mp + 3)); else m=$((mp - 9)); fi
  ((m <= 2)) && y=$((y + 1))
  printf '%04d-%02d-%02d\n' "$y" "$m" "$d"
}
# gl_date_add <date> <days>
gl_date_add() { _gl_ymd $(($(_gl_days "$1") + $2)); }
# _gl_today: today in UTC; STAND_TODAY overrides it (tests).
_gl_today() { printf '%s\n' "${STAND_TODAY:-$(date -u +%Y-%m-%d)}"; }

# pat_action <expires_at|none> <revoked> <now> <lifetime_days> [<recorded_lifetime_days>]
# renew: no token, revoked, expiring today or earlier, expiring later than now + lifetime, or the lifetime differs
# from the recorded one (a longer lifetime is not caught by the expiry rules); else keep.
pat_action() {
  local exp=$1 revoked=$2 now=$3 life=$4 recorded=${5:-} e n
  if [[ -n "$recorded" && "$recorded" != "$life" ]] || [[ "$revoked" != false ]] ||
    [[ ! "$exp" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    echo renew
    return 0
  fi
  e=$(_gl_days "$exp")
  n=$(_gl_days "$now")
  if ((e <= n || e > n + life)); then echo renew; else echo keep; fi
}

_gl_check_settings() {
  if ! [[ "$GITLAB_PAT_DAYS" =~ ^[0-9]{1,3}$ ]] || ((10#$GITLAB_PAT_DAYS < 1 || 10#$GITLAB_PAT_DAYS > 365)); then
    die "gitlab: GITLAB_PAT_DAYS must be a whole number of days from 1 to 365, got '$GITLAB_PAT_DAYS'"
  fi
}

# _gl_retry <seconds> <cmd...>: rerun with doubling backoff (capped at 15 s) until it succeeds; each attempt is
# bounded by what is left of the budget.
_gl_retry() {
  local limit=$1 start=$SECONDS delay=1 left
  shift
  while :; do
    left=$((limit - (SECONDS - start)))
    if ((left > 0)) && bounded "$left" "$@"; then return 0; fi
    if ((SECONDS - start + delay >= limit)); then
      printf 'gitlab: gave up after %ss: %s\n' "$limit" "$*" >&2
      return 1
    fi
    sleep "$delay"
    delay=$((delay * 2))
    ((delay <= 15)) || delay=15
  done
}

# --- image ---
_gl_image() {
  local src="gitlab/gitlab-ce:$GITLAB_TAG" dst="$REGISTRY/gitlab-ce:$GITLAB_TAG"
  if curl -fsS -m "$GITLAB_CURL_MAX" "http://$REGISTRY/v2/gitlab-ce/tags/list" 2>/dev/null | grep -q "\"$GITLAB_TAG\""; then
    say "gitlab: image $dst is in the registry"
    return 0
  fi
  _gl_retry "$GITLAB_PULL_TIMEOUT" docker pull "$src"
  docker tag "$src" "$dst"
  _gl_retry "$GITLAB_PULL_TIMEOUT" docker push "$dst"
}

# --- secrets ---
# _gl_omnibus_rb: the omnibus config, the root password expanded from its file.
_gl_omnibus_rb() {
  cat <<RB
external_url 'http://gitlab.$GITLAB_NS.svc.cluster.local${GITLAB_PATH%/}'
gitlab_rails['initial_root_password'] = '$(cat "$(_gl_root_file)")'
gitlab_rails['gitlab_shell_ssh_port'] = 22
puma['worker_processes'] = 2
sidekiq['concurrency'] = 5
prometheus_monitoring['enable'] = false
registry['enable'] = false
gitlab_pages['enable'] = false
gitlab_kas['enable'] = false
gitlab_rails['usage_ping_enabled'] = false
gitlab_rails['gitlab_default_projects_features_container_registry'] = false
nginx['listen_port'] = 80
RB
}
# _gl_omnibus_fp: the first 8 hex digits of the sha256 of the omnibus config (what the pod annotation carries).
_gl_omnibus_fp() { _gl_omnibus_rb | openssl dgst -sha256 -r | cut -c1-8; }

_gl_secrets_step() {
  local f tmp
  umask 077
  mkdir -p "$(_gl_secrets)"
  chmod 700 "$(_gl_secrets)"
  f=$(_gl_root_file)
  if [[ ! -s "$f" ]]; then
    openssl rand -hex 20 | tr -d '\n' >"$f.tmp"
    mv "$f.tmp" "$f"
  fi
  chmod 600 "$f"
  kubectl create namespace "$GITLAB_NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  _gl_omnibus_rb >"$tmp/config"
  _gl_k create secret generic gitlab-omnibus --from-file=config="$tmp/config" --dry-run=client -o yaml |
    _gl_k apply -f - >/dev/null
  say "gitlab: root password in $f, config fingerprint $(_gl_omnibus_fp)"
}

# --- deploy ---
_gl_readiness_code() {
  _gl_k exec deploy/gitlab -- curl -s -m "$GITLAB_CURL_MAX" -o /dev/null -w '%{http_code}' "$(_gl_local)/-/readiness" 2>/dev/null || true
}
_gl_diag() {
  echo "gitlab not ready after ${GITLAB_READY_TIMEOUT}s" >&2
  _gl_k get pod -l app=gitlab -o jsonpath='{range .items[*]}{.metadata.name} phase={.status.phase} restarts={.status.containerStatuses[0].restartCount}{"\n"}{end}' >&2 || true
  echo "last log line: $(_gl_k logs deploy/gitlab --tail=1 2>/dev/null || true)" >&2
}
_gl_deploy() {
  local start=$SECONDS
  SECRET_SHA256=$(_gl_omnibus_fp) render_manifest "$COMPONENT_DIR/manifests/gitlab.yaml" |
    kubectl apply --server-side --force-conflicts --field-manager=codemie-local-stand -f - >/dev/null
  _gl_k rollout status deploy/gitlab --timeout="${GITLAB_READY_TIMEOUT}s" || { _gl_diag; return 1; }
  until [[ "$(_gl_readiness_code)" == 200 ]]; do
    ((SECONDS - start < GITLAB_READY_TIMEOUT)) || { _gl_diag; return 1; }
    sleep 15
  done
  say "gitlab: ready after $((SECONDS - start)) s"
}
_gl_deploy_ok() {
  local live
  _gl_k get httproute gitlab >/dev/null 2>&1 || return 1
  live=$(_gl_k get deploy gitlab -o jsonpath='{.spec.template.metadata.annotations.codeminions\.dev/omnibus-secret-sha256}' 2>/dev/null) || return 1
  [[ -n "$live" && "$live" == "$(_gl_omnibus_fp)" ]] || return 1
  [[ "$(_gl_readiness_code)" == 200 ]]
}

# --- pat ---
# _gl_api <curl args...>: curl inside the GitLab pod with the PAT header read from stdin (never on a command line).
_gl_api() {
  printf 'PRIVATE-TOKEN: %s\n' "$(cat "$(_gl_pat_file)")" | _gl_k exec -i deploy/gitlab -- curl -s -m "$GITLAB_CURL_MAX" -H @- "$@"
}
# _gl_pat_query: "<expires_at|none> <revoked>" of the stored token as GitLab sees it; "?" when GitLab does not answer.
_gl_pat_query() {
  local out
  [[ -s "$(_gl_pat_file)" ]] || { echo "none false"; return 0; }
  out=$(_gl_api "$(_gl_local)/api/v4/personal_access_tokens/self") || { echo '?'; return 0; }
  printf '%s' "$out" | python3 -I -c '
import json, sys
try:
    t = json.load(sys.stdin)
except ValueError:
    print("?")
    sys.exit()
if not isinstance(t, dict) or "expires_at" not in t:
    print("none false")
else:
    print(t.get("expires_at") or "none", "true" if t.get("revoked") or not t.get("active", True) else "false")
'
}
# _gl_pat_due: 0 when the token must be renewed (GitLab not answering counts as due).
_gl_pat_due() {
  local w e rv recorded
  w=$(_gl_pat_query)
  recorded=$(head -n 1 "$(_gl_days_file)" 2>/dev/null | tr -d '[:space:]' || true)
  [[ -n "$w" && "$w" != '?' ]] || return 0
  read -r e rv <<<"$w"
  [[ "$(pat_action "$e" "${rv:-false}" "$(_gl_today)" "$GITLAB_PAT_DAYS" "$recorded")" != keep ]]
}
# _gl_pat_create <expires_at>: revoke every active codemie-sts token of root and create one with a fresh value. The
# value goes to GitLab on the stdin of the runner; errors are redacted.
_gl_pat_create() {
  local new
  umask 077
  new="$(_gl_pat_file).new"
  printf 'glpat-%s' "$(openssl rand -hex 16)" >"$new"
  {
    printf "u = User.find_by_username('root')\n"
    printf "u.personal_access_tokens.where(name: '%s', revoked: false).each(&:revoke!)\n" "$_GL_PAT_NAME"
    printf "t = u.personal_access_tokens.build(name: '%s', scopes: ['api', 'sudo', 'admin_mode'], expires_at: Date.parse('%s'))\n" "$_GL_PAT_NAME" "$1"
    printf "t.set_token('%s')\n" "$(cat "$new")"
    printf 't.save!\n'
  } | _gl_k exec -i deploy/gitlab -- gitlab-rails runner - 2>&1 >/dev/null | sed 's/glpat-[[:alnum:]_-]*/glpat-[redacted]/g' >&2
  mv "$new" "$(_gl_pat_file)"
  printf '%s\n' "$GITLAB_PAT_DAYS" >"$(_gl_days_file)"
  say "gitlab: PAT $_GL_PAT_NAME renewed, expires $1, in $(_gl_pat_file), fingerprint $(openssl dgst -sha256 -r "$(_gl_pat_file)" | cut -c1-8)"
}
_gl_pat() {
  if _gl_pat_due; then
    _gl_pat_create "$(gl_date_add "$(_gl_today)" "$GITLAB_PAT_DAYS")"
  else
    say "gitlab: keeping PAT $_GL_PAT_NAME"
  fi
}
_gl_pat_ok() { ! _gl_pat_due; }

# --- users ---
_gl_user_exists() { _gl_api "$(_gl_local)/api/v4/users?username=$1" | grep -q '"username"'; }
_gl_users() {
  local u code
  for u in $_GL_USERS; do
    if _gl_user_exists "$u"; then
      say "gitlab: user $u exists"
      continue
    fi
    code=$(_gl_api -o /dev/null -w '%{http_code}' -X POST "$(_gl_local)/api/v4/users" -d "username=$u" -d "name=$u" \
      -d "email=$u@stand.local" -d force_random_password=true -d skip_confirmation=true)
    [[ "$code" == 201 ]] || die "gitlab: create user $u: HTTP $code"
    say "gitlab: created user $u"
  done
}
_gl_users_ok() {
  local u
  [[ -s "$(_gl_pat_file)" ]] || return 1
  for u in $_GL_USERS; do _gl_user_exists "$u" || return 1; done
}

# --- gateway ---
# _gl_gateway_ok: port-forward the Gateway; $GITLAB_PATH-/readiness answers 200 -> ok. GitLab answers health checks
# only to its monitoring allowlist (loopback), which is not widened: when the readiness check is refused through the
# Gateway, $GITLAB_PATH/api/v4/user with the PAT answering 200 counts. The proxy Service is the one the controller
# labels gateway.networking.k8s.io/gateway-name=$GATEWAY_NAME.
_gl_gateway_ok() {
  local svc pf end c gw="http://127.0.0.1:$GITLAB_PF_PORT${GITLAB_PATH%/}"
  svc=$(kubectl -n "$GATEWAY_NS" get svc -l "gateway.networking.k8s.io/gateway-name=$GATEWAY_NAME" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
  [[ -n "$svc" ]] || return 1
  kubectl -n "$GATEWAY_NS" port-forward "svc/$svc" "$GITLAB_PF_PORT:$GW_OPERATOR_PORT" </dev/null >/dev/null 2>&1 &
  pf=$!
  end=$((SECONDS + GITLAB_PROBE_TIMEOUT))
  until curl -s -m 2 -o /dev/null "http://127.0.0.1:$GITLAB_PF_PORT/"; do
    if ((SECONDS >= end)); then
      kill "$pf" 2>/dev/null || true
      return 1
    fi
    sleep 1
  done
  c=$(curl -s -m "$GITLAB_CURL_MAX" -o /dev/null -w '%{http_code}' "$gw/-/readiness" || true)
  if [[ "$c" != 200 && -s "$(_gl_pat_file)" ]]; then
    c=$(printf 'PRIVATE-TOKEN: %s\n' "$(cat "$(_gl_pat_file)")" | curl -s -m "$GITLAB_CURL_MAX" -o /dev/null -w '%{http_code}' -H @- "$gw/api/v4/user" || true)
  fi
  kill "$pf" 2>/dev/null || true
  [[ "$c" == 200 ]]
}

c_apply() {
  _gl_check_settings
  _gl_image
  _gl_secrets_step
  _gl_deploy
  _gl_pat
  _gl_users
  _gl_gateway_ok || die "gitlab: GitLab does not answer through the Gateway $GATEWAY_NS/$GATEWAY_NAME at ${GITLAB_PATH}"
  say "gitlab: ready"
}

c_ready() {
  _gl_check_settings
  [[ -s "$(_gl_root_file)" ]] || return 1
  _gl_deploy_ok
  _gl_pat_ok
  _gl_users_ok
  _gl_gateway_ok
}

# The namespace is the gateway component's, the image stays in the registry, the root password stays (generated once);
# the token is useless without the pod's data, so it goes.
c_delete() {
  _gl_k delete httproute gitlab --ignore-not-found >/dev/null
  _gl_k delete deploy gitlab --ignore-not-found >/dev/null
  _gl_k delete service gitlab --ignore-not-found >/dev/null
  _gl_k delete secret gitlab-omnibus --ignore-not-found >/dev/null
  rm -f "$(_gl_pat_file)" "$(_gl_pat_file).new" "$(_gl_days_file)"
}

c_logs() { printf '%s deploy/gitlab\n' "$GITLAB_NS"; }
