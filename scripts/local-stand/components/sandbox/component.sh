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

# sandbox: the session-host image of the runtime source, the atespace, the WorkerPool and the ActorTemplate that
# runs the image. The whole runtime checkout (RUNTIME_SRC) is copied into the tooling environment (SYNC_SOURCES), so
# the image is built there, next to the registry; nothing is built or moved on the host. Steps of c_apply, each safe
# to run again:
#   image     the runtime's image target builds the image, its smoke target runs it (the ID it recorded in
#             build/image-smoke.id is the image that was tested), then the image is tagged, pushed to $REGISTRY and the
#             registry's manifest is checked to be that image. Its digest reference goes to
#             $STAND_STATE_DIR/SANDBOX_IMAGE.
#   atespace  the atespace $ATESPACE
#   pool      deploy/substrate/workerpool.yaml of the runtime source on the worker image the substrate component
#             recorded in $STAND_STATE_DIR/WORKER_IMAGE, applied server-side
#   template  deploy/substrate/actor-template.yaml on the image by digest. Templates are immutable: the template's
#             actors, then the template, are deleted and the template is created again; its golden snapshot is waited
#             for. That ends live sessions, hence DESTRUCTIVE_APPLY.
#   policy    deploy/substrate/egress-policy.yaml rendered with the stand's names into $STAND_STATE_DIR/EGRESS_POLICY
#             (the actors the backend creates carry it; it is created together with an actor, never alone)
# The ate-idp CA the gateway trusts is the gateway component's ca step. IMAGE_VERSION is computed on the host
# (host_exports), because the synced copy has no git history.

NEEDS="substrate"
KIND=cluster
HOST_TOOLS=""
# RUNTIME_REF is resolved to a commit by the hash; the three manifests count by content, so a local edit of one is a
# changed input even when the commit is the same.
INPUTS="RUNTIME_SRC RUNTIME_REF SANDBOX_IMAGE_REPO ATESPACE TEMPLATE_NAME WORKER_POOL ACTOR_NS STAND_WORKERS SESSION_PORT
GW_HOST AINT_PORT ALLM_PORT AINT_AUDIENCE ALLM_AUDIENCE"
EXTERNAL_FILES='${RUNTIME_SRC}/deploy/substrate/workerpool.yaml ${RUNTIME_SRC}/deploy/substrate/actor-template.yaml ${RUNTIME_SRC}/deploy/substrate/egress-policy.yaml'
# <VAR>:<subdir>: ${VAR}/<subdir> is copied to $STAND_STATE_DIR/src/source-<VAR>; here the whole checkout
SYNC_SOURCES="RUNTIME_SRC:."
DESTRUCTIVE_APPLY=1
READY_TIMEOUT=2400

_SBX_APPLY=(kubectl apply --server-side --force-conflicts --field-manager=codemie-local-stand -f -)
_SBX_DIFF=(kubectl diff --server-side --force-conflicts --field-manager=codemie-local-stand -f -)
_SBX_ACCEPT='application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json'

# host_exports: runs on the host before the script ships. IMAGE_VERSION is what `git describe` says of the checkout;
# printing needs no checkout.
host_exports() {
  local v
  if v=$(git -C "${RUNTIME_SRC:-}" describe --tags --always --dirty 2>/dev/null) && [[ -n "$v" ]]; then
    printf 'IMAGE_VERSION=%s\n' "$v"
  elif [[ "${STAND_PRINT:-0}" == 1 ]]; then
    printf 'IMAGE_VERSION=unresolved\n'
  else
    die "sandbox: cannot run git describe in RUNTIME_SRC='${RUNTIME_SRC:-}' (is it a git checkout?)"
  fi
}

_sbx_src() { printf '%s/src/source-RUNTIME_SRC' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}"; }
_sbx_manifest() { printf '%s/deploy/substrate/%s.yaml' "$(_sbx_src)" "$1"; }
_sbx_state() { printf '%s/%s' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}" "$1"; }

# _sbx_file <name>: the first line of a state file written by an earlier step or component; dies naming the way to
# produce it.
_sbx_file() {
  local f v
  f=$(_sbx_state "$1")
  [[ -s "$f" ]] || die "sandbox: $f is missing; run $2"
  v=$(head -n 1 "$f")
  printf '%s\n' "$v"
}
_sbx_worker_image() { _sbx_file WORKER_IMAGE "codeminion-stand up substrate"; }
_sbx_image_ref() { _sbx_file SANDBOX_IMAGE "codeminion-stand up sandbox"; }

# --- rendered documents ---
_sbx_pool_manifest() {
  local w
  w=$(_sbx_worker_image)
  WORKER_IMAGE=$w render_manifest "$(_sbx_manifest workerpool)" | sed "s#@WORKER_IMAGE@#$w#g"
}
# _sbx_template_body: the template on the image by digest, without comment lines.
_sbx_template_body() {
  local ref
  ref=$(_sbx_image_ref)
  RUNTIME_IMAGE=$ref render_manifest "$(_sbx_manifest actor-template)" | sed '/^[[:space:]]*#/d;/^$/d'
}
_sbx_egress_policy() { render_manifest "$(_sbx_manifest egress-policy)" | sed '/^[[:space:]]*#/d;/^$/d'; }

# _sbx_retry <seconds> <cmd...>: rerun with doubling backoff (capped at 15 s) until it succeeds.
_sbx_retry() {
  local limit=$1 start=$SECONDS delay=1 left
  shift
  while :; do
    left=$((limit - (SECONDS - start)))
    if ((left > 0)) && timeout -k 10 "$left" "$@"; then return 0; fi
    if ((SECONDS - start + delay >= limit)); then
      printf 'sandbox: gave up after %ss: %s\n' "$limit" "$*" >&2
      return 1
    fi
    sleep "$delay"
    delay=$((delay * 2))
    ((delay <= 15)) || delay=15
  done
}

# --- image ---
# _sbx_registry_py: exits 0 when argv[1] (the image ID) or argv[2] (the manifest digest) is the manifest on stdin's
# digest or its config digest; 1 naming both when neither is; 2 when stdin is not a manifest.
_sbx_registry_py() {
  cat <<'PY'
import json, sys
want, digest = sys.argv[1:3]
try:
    m = json.load(sys.stdin)
except ValueError:
    sys.exit(2)
if not isinstance(m, dict):
    sys.exit(2)
cfg = (m.get("config") or {}).get("digest")
if want in (digest, cfg):
    sys.exit(0)
sys.stderr.write("registry image %s (config %s) is not the smoke-tested image %s\n" % (digest, cfg, want))
sys.exit(1)
PY
}

_sbx_image() {
  local src id tag tmp digest
  : "${IMAGE_VERSION:?IMAGE_VERSION is not set (computed on the host)}"
  src=$(_sbx_src)
  [[ -f "$src/Makefile" ]] || die "sandbox: no Makefile in $src (RUNTIME_SRC was not synced)"
  rm -f "$src/build/image-smoke.id"
  (
    cd "$src" || exit 1
    timeout -k 10 "$SANDBOX_BUILD_TIMEOUT" make image IMAGE_VERSION="$IMAGE_VERSION"
    timeout -k 10 "$SANDBOX_SMOKE_TIMEOUT" make image-smoke IMAGE_VERSION="$IMAGE_VERSION"
  )
  id=$(head -n 1 "$src/build/image-smoke.id" 2>/dev/null | tr -d '[:space:]' || true)
  [[ "$id" =~ ^sha256:[0-9a-f]{64}$ ]] || die "sandbox: the smoke check recorded no image ID in $src/build/image-smoke.id ('$id')"
  docker image inspect "$id" >/dev/null 2>&1 || die "sandbox: image $id is not in the docker of this environment"
  tag="id-${id:7:12}"
  docker tag "$id" "$REGISTRY/$SANDBOX_IMAGE_REPO:$tag"
  _sbx_retry "$SANDBOX_PUSH_TIMEOUT" docker push -q "$REGISTRY/$SANDBOX_IMAGE_REPO:$tag"
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  _sbx_retry 120 curl -sf -m 30 -D "$tmp/h" -o "$tmp/m" -H "Accept: $_SBX_ACCEPT" \
    "http://$REGISTRY/v2/$SANDBOX_IMAGE_REPO/manifests/$tag"
  digest=$(tr -d '\r' <"$tmp/h" | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: *//p' | tail -n 1)
  [[ -n "$digest" ]] || digest="sha256:$(sha256sum "$tmp/m" | cut -d' ' -f1)"
  python3 -I -c "$(_sbx_registry_py)" "$id" "$digest" <"$tmp/m"
  printf '%s\n' "$REGISTRY/$SANDBOX_IMAGE_REPO@$digest" >"$(_sbx_state SANDBOX_IMAGE).tmp"
  mv "$(_sbx_state SANDBOX_IMAGE).tmp" "$(_sbx_state SANDBOX_IMAGE)"
  say "sandbox: pushed $REGISTRY/$SANDBOX_IMAGE_REPO@$digest (image $id, version $IMAGE_VERSION)"
}
_sbx_image_ok() {
  local ref digest
  ref=$(head -n 1 "$(_sbx_state SANDBOX_IMAGE)" 2>/dev/null) || return 1
  digest=${ref##*@}
  [[ "$ref" == "$REGISTRY/$SANDBOX_IMAGE_REPO@sha256:"* ]] || return 1
  curl -sf -m 10 -o /dev/null -I -H "Accept: $_SBX_ACCEPT" "http://$REGISTRY/v2/$SANDBOX_IMAGE_REPO/manifests/$digest"
}

# --- atespace ---
_sbx_atespace() {
  kubectl ate get atespace "$ATESPACE" >/dev/null 2>&1 || kubectl ate create atespace "$ATESPACE"
}
_sbx_atespace_ok() { kubectl ate get atespace "$ATESPACE" >/dev/null 2>&1; }

# --- pool ---
_sbx_pool() { _sbx_pool_manifest | "${_SBX_APPLY[@]}" >/dev/null; }
_sbx_pool_ok() {
  _sbx_pool_manifest | "${_SBX_DIFF[@]}" >/dev/null 2>&1 || return 1
  [[ "$(kubectl -n "$ACTOR_NS" get workerpool "$WORKER_POOL" -o jsonpath='{.status.readyReplicas}' 2>/dev/null)" == "$STAND_WORKERS" ]]
}

# --- template ---
# _sbx_subset_py: the function sub(want, live): every field of want is in live with the same value (live may carry
# more: server defaults, metadata, status). Lists match item by item; a number matches the string protojson prints
# for an int64.
_sbx_subset_py() {
  cat <<'PY'
def sub(w, l):
    if isinstance(w, dict):
        return isinstance(l, dict) and all(k in l and sub(v, l[k]) for k, v in w.items())
    if isinstance(w, list):
        return isinstance(l, list) and len(w) == len(l) and all(sub(a, b) for a, b in zip(w, l))
    if isinstance(w, int) and not isinstance(w, bool) and isinstance(l, str):
        return str(w) == l
    return w == l
PY
}
# _sbx_template_py: prints the template's state from argv[1] (live JSON), argv[2] (rendered body), argv[3] (seconds
# the golden snapshot may take from creation) and argv[4] (now, default the clock). gone: unlike the rendered one,
# or its golden failed (errorMessage, on stderr) or was not reached in time; ready: its golden tag is set;
# notready: still building, or the input cannot be read.
_sbx_template_py() {
  _sbx_subset_py
  cat <<'PY'
import calendar, json, sys, time
live_s, want_s, limit = sys.argv[1:4]
now = float(sys.argv[4]) if len(sys.argv) > 4 else time.time()
try:
    live = json.loads(live_s)
    want = json.loads(want_s)
except ValueError:
    print("notready")
    sys.exit(0)
gss = (live.get("status") or {}).get("goldenSnapshotStatus") or {}
if not sub(want, live):
    print("gone")
elif gss.get("errorMessage"):
    sys.stderr.write("golden snapshot failed: %s\n" % gss["errorMessage"])
    print("gone")
elif gss.get("goldenTag"):
    print("ready")
else:
    try:
        created = calendar.timegm(time.strptime(live["metadata"]["createTime"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, TypeError, ValueError):
        print("notready")
        sys.exit(0)
    if now - created > float(limit):
        sys.stderr.write("golden snapshot not reached within %ss of creation\n" % limit)
        print("gone")
    else:
        print("notready")
PY
}
# _sbx_template_state <body>: ready, gone or notready for the live template against the body.
_sbx_template_state() {
  local live err
  err=$(mktemp)
  # shellcheck disable=SC2064
  trap "rm -f '$err'" RETURN
  if ! live=$(kubectl ate get actor-template "$TEMPLATE_NAME" -a "$ATESPACE" -o json 2>"$err"); then
    if grep -qiE 'NotFound|not found' "$err"; then echo gone; else echo notready; fi
    return 0
  fi
  python3 -I -c "$(_sbx_template_py)" "$live" "$1" "$SANDBOX_ROLLOUT_TIMEOUT"
}
_sbx_template_ok() {
  local body
  body=$(_sbx_template_body) || return 1
  [[ "$(_sbx_template_state "$body")" == ready ]]
}

# _sbx_actors_py: the names of the actors of template argv[1] other than argv[2] (the template's uid, which names its
# golden actor), from the actor list JSON on stdin.
_sbx_actors_py() {
  cat <<'PY'
import json, sys
t, uid = sys.argv[1:3]
for a in json.load(sys.stdin).get("actors", []):
    n = (a.get("metadata") or {}).get("name")
    if (a.get("actorTemplate") or {}).get("name") == t and n != uid:
        print(n)
PY
}
# _sbx_template_uid: the live template's uid, empty when there is none; fails on any other error.
_sbx_template_uid() {
  local live err
  err=$(mktemp)
  # shellcheck disable=SC2064
  trap "rm -f '$err'" RETURN
  if live=$(kubectl ate get actor-template "$TEMPLATE_NAME" -a "$ATESPACE" -o json 2>"$err"); then
    printf '%s' "$live" | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["metadata"]["uid"])'
  elif ! grep -qiE 'NotFound|not found' "$err"; then
    cat "$err" >&2
    return 1
  fi
}
_sbx_template_actors() {
  kubectl ate get actors -a "$ATESPACE" -o json | python3 -I -c "$(_sbx_actors_py)" "$TEMPLATE_NAME" "$1"
}
# _sbx_template_remove <uid>: the template's actors (found by their template, they carry no labels), waited for until
# none is listed; then the template, waited for until it is not found. Substrate does not refuse deleting a template
# that has actors, and an actor resolves its template by name, so the actors go first.
_sbx_template_remove() {
  local uid=$1 a left end err
  end=$((SECONDS + SANDBOX_ROLLOUT_TIMEOUT))
  for a in $(_sbx_template_actors "$uid"); do kubectl ate delete actor "$a" -a "$ATESPACE"; done
  while :; do
    left=$(_sbx_template_actors "$uid")
    [[ -z "$left" ]] && break
    ((SECONDS < end)) || die "sandbox: actors of $TEMPLATE_NAME still listed after ${SANDBOX_ROLLOUT_TIMEOUT}s: $(echo $left)"
    sleep 2
  done
  [[ -z "$uid" ]] || kubectl ate delete actor-template "$TEMPLATE_NAME" -a "$ATESPACE"
  err=$(mktemp)
  # shellcheck disable=SC2064
  trap "rm -f '$err'" RETURN
  while kubectl ate get actor-template "$TEMPLATE_NAME" -a "$ATESPACE" >/dev/null 2>"$err" || ! grep -qiE 'NotFound|not found' "$err"; do
    ((SECONDS < end)) || die "sandbox: actor template $TEMPLATE_NAME still present after ${SANDBOX_ROLLOUT_TIMEOUT}s"
    sleep 2
  done
}
_sbx_template() {
  local body uid st end
  body=$(_sbx_template_body)
  uid=$(_sbx_template_uid)
  _sbx_template_remove "$uid"
  printf '%s\n' "$body" | kubectl ate create actor-template -f - >/dev/null
  end=$((SECONDS + SANDBOX_ROLLOUT_TIMEOUT + 30))
  while :; do
    st=$(_sbx_template_state "$body")
    case "$st" in
      ready)
        say "sandbox: actor template $ATESPACE/$TEMPLATE_NAME has its golden snapshot"
        return 0
        ;;
      gone) die "sandbox: actor template $ATESPACE/$TEMPLATE_NAME: golden snapshot failed or not reached; the next up replaces it" ;;
    esac
    ((SECONDS < end)) || die "sandbox: actor template $ATESPACE/$TEMPLATE_NAME: no golden snapshot after ${SANDBOX_ROLLOUT_TIMEOUT}s"
    sleep 5
  done
}

# --- egress policy ---
_sbx_policy() {
  _sbx_egress_policy >"$(_sbx_state EGRESS_POLICY).tmp"
  mv "$(_sbx_state EGRESS_POLICY).tmp" "$(_sbx_state EGRESS_POLICY)"
}
_sbx_policy_ok() {
  [[ "$(cat "$(_sbx_state EGRESS_POLICY)" 2>/dev/null)" == "$(_sbx_egress_policy)" ]]
}

c_apply() {
  _sbx_image
  _sbx_atespace
  _sbx_pool
  _sbx_template
  _sbx_policy
  say "sandbox: ready"
}

c_ready() {
  _sbx_image_ok && _sbx_atespace_ok && _sbx_pool_ok && _sbx_template_ok && _sbx_policy_ok
}

# The cluster is the platform's: this removes what the component created in it. The image stays in the registry.
c_delete() {
  local uid
  uid=$(_sbx_template_uid 2>/dev/null || true)
  _sbx_template_remove "$uid" 2>/dev/null || true
  _sbx_pool_manifest 2>/dev/null | kubectl delete --ignore-not-found -f - >/dev/null 2>&1 || true
  kubectl ate delete atespace "$ATESPACE" >/dev/null 2>&1 || true
  rm -f "$(_sbx_state SANDBOX_IMAGE)" "$(_sbx_state EGRESS_POLICY)"
}
