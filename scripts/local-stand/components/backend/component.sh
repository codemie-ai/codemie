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

# backend: the real CodeMie backend with its PostgreSQL, ported from deploy/stand/backend of codeminions-runtime
# (README "The real backend" recipe, deploy.sh `apply`). Everything is built in the tooling environment, next to the
# registry; nothing is built on the host. Steps of c_apply, each safe to run again:
#   secrets   reuse the PKI Secrets and apply the LiteLLM settings and the superadmin (SUPERADMIN_EMAIL,
#             SUPERADMIN_PASSWORD) staged from BACKEND_ENV_FILE; the backend creates that superadmin at start
#   images    base.Dockerfile builds codemie/codemie-base-python:<BACKEND_PYTHON_VERSION>-stand-debian-{builder,runtime}
#             for the cluster's architecture; then the backend's own Dockerfile builds unchanged from the `git archive`
#             of BACKEND_SRC at BACKEND_REF (committed content only; shipped by the stand as src/archive-BACKEND_SRC,
#             SYNC_ARCHIVES). The codemie-enterprise package comes from the source `doctor` found (enterprise_source,
#             lib/doctor.sh, run on the host by host_exports): Google credentials go to the build as the BuildKit secret
#             google_credentials (INSTALL_ENTERPRISE=true); a wheel (CODEMIE_ENTERPRISE_WHEEL or the Poetry cache) is
#             installed as one more layer over an INSTALL_ENTERPRISE=false build. The file reaches the tooling
#             environment through SYNC_FILES (src/file-ENTERPRISE_FILE/file), never through argv or a terminal.
#   push      the image is pushed to $REGISTRY and referred to by digest ($STAND_STATE_DIR/BACKEND_IMAGE)
#   apply     the budgets ConfigMap, PostgreSQL and the backend (manifests/), server-side; the pod carries a hash of
#             the Secrets and budgets it reads, so a changed LLM Secret rolls it
#   policy    the backend's SPIFFE id as editor of atespace $ATESPACE (never global)
#   rollout   PostgreSQL and the backend become available; then, when STAND_USER_PREFIX is set (a shared LiteLLM),
#             every stand username gets the prefix (the username is the LiteLLM customer id)
# CODEMINIONS_USER_LIVE_MAX is STAND_WORKERS - 1 (at least 1), computed here before rendering.

# The rest of BACKEND_ENV_FILE goes to the backend as well (BACKEND_ENV_PASSTHROUGH=0 stops that), except the names
# matching BACKEND_ENV_EXCLUDE (shell globs): the process environment of the Mac, and settings that would break
# routing in the cluster. A setting the manifest sets itself wins over the file (a container's env beats envFrom).
: "${BACKEND_ENV_PASSTHROUGH:=1}"
: "${BACKEND_ENV_EXCLUDE:=PATH HOME PWD OLDPWD SHELL USER LOGNAME TMPDIR HOSTNAME LANG LC_* PYTHON* VIRTUAL_ENV KUBECONFIG LD_* DYLD_* API_ROOT_PATH HOST PORT UVICORN_* WORKERS ENV}"
: "${SECRET_BACKEND_ENV:=backend-env}"

# The Substrate release the backend declares to its CodeMinions adapter. The adapter accepts only v1.0.x, whatever
# release the stand installs (SUBSTRATE_TAG), so this is its own setting.
: "${BACKEND_SUBSTRATE_DECLARED:=v1.0.0}"

NEEDS="pki gateway substrate"
KIND=cluster
HOST_TOOLS="git python3"
EXTERNAL_FILES='${BACKEND_ENV_FILE}'
INPUTS="BACKEND_SRC BACKEND_REF BACKEND_PYTHON_VERSION BACKEND_IMAGE_REPO BACKEND_POSTGRES_IMAGE BACKEND_POSTGRES_STORAGE
BACKEND_BUDGETS_CONFIGMAP BACKEND_IDLE_S BACKEND_RECONCILE_S STAND_WORKERS STAND_USER_PREFIX
BACKEND_NS BACKEND_SA BACKEND_SERVICE BACKEND_SERVICE_PORT BACKEND_E5_PORT BACKEND_SPIFFE_ID ROUTER_CLIENT_LABEL
ATESPACE TEMPLATE_NAME GW_HOST AINT_PORT ALLM_PORT ATE_IDP_HOST E5_HOST BACKEND_SUBSTRATE_DECLARED BACKEND_ENV_PASSTHROUGH BACKEND_ENV_EXCLUDE SECRET_BACKEND_ENV SECRET_BACKEND_DB
SECRET_BACKEND_ADMIN SECRET_BACKEND_JWT SECRET_BACKEND_E5_LISTENER SECRET_BACKEND_LITELLM"
# the committed tree of BACKEND_SRC at BACKEND_REF, without the directories its .dockerignore keeps out of a build
SYNC_ARCHIVES="BACKEND_SRC:BACKEND_REF:tests,docs,scripts,notebooks,utils"
# the enterprise package's file (a wheel or a credentials file), from host_exports; optional: none found ships nothing
SYNC_FILES="ENTERPRISE_FILE?"
DESTRUCTIVE_APPLY=0
READY_TIMEOUT=1800

_be_apply() { kubectl apply --server-side --force-conflicts --field-manager=codemie-local-stand -f - >/dev/null; }
_be_state() { printf '%s/%s' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}" "$1"; }
_be_archive() { _be_state src/archive-BACKEND_SRC; }
_be_enterprise_file() { _be_state src/file-ENTERPRISE_FILE/file; }
# The backend image before the enterprise wheel layer. The wheel layer names it by this local tag: BuildKit reads a
# bare "FROM sha256:<id>" as an image on docker.io and fails to pull it.
_be_pre_enterprise_tag() { printf 'codemie-local-stand/backend-pre-enterprise:build'; }
_be_base_tag() { printf 'codemie/codemie-base-python:%s-stand-debian-%s' "$BACKEND_PYTHON_VERSION" "$1"; }
_be_path() { export PATH="$PATH:/usr/local/go/bin:$HOME/go/bin"; } # kubectl-ate is go-installed
_be_sha() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi
}

# host_exports: runs on the host before the script ships. The commit of BACKEND_REF, and the enterprise package's
# source as doctor finds it (enterprise_source of lib/doctor.sh): ENTERPRISE_SOURCE wheel | gcloud | none, the host
# path ENTERPRISE_FILE that SYNC_FILES ships, and the wheel's file name (pip needs it).
host_exports() {
  local commit ent_type pin path
  if commit=$(git -C "${BACKEND_SRC:-.}" rev-parse --verify --quiet "${BACKEND_REF:-HEAD}^{commit}" 2>/dev/null); then
    printf 'BACKEND_COMMIT=%s\n' "$commit"
  elif [[ "${STAND_PRINT:-0}" == 1 ]]; then
    printf 'BACKEND_COMMIT=unresolved\n'
  else
    die "backend: BACKEND_REF='${BACKEND_REF:-}' is not a git ref in BACKEND_SRC='${BACKEND_SRC:-}'"
  fi
  if declare -F enterprise_source >/dev/null &&
    read -r ent_type pin path < <(enterprise_source "${BACKEND_SRC:-}" "${BACKEND_REF:-HEAD}"); then
    [[ "$ent_type" == cache ]] && ent_type=wheel
    printf 'ENTERPRISE_SOURCE=%s\nENTERPRISE_FILE=%s\n' "$ent_type" "$path"
    if [[ "$ent_type" == wheel ]]; then printf 'ENTERPRISE_WHEEL_NAME=%s\n' "${path##*/}"; fi
  else
    printf 'ENTERPRISE_SOURCE=none\nENTERPRISE_FILE=\n'
  fi
}

# Read only the LiteLLM and superadmin settings from the host dotenv file. Never source it or ship the full file.
_be_env_parser() {
  dotenv_py
  cat <<'PY'
import os

import fnmatch

src, dst, passthrough, exclude = sys.argv[1:5]
want = {
    "url": ["LITE_LLM_URL"],
    "app_key": ["LITE_LLM_APP_KEY", "LITE_LLM_PROXY_APP_KEY"],
    "proxy_app_key": ["LITE_LLM_PROXY_APP_KEY"],
    "master_key": ["LITE_LLM_MASTER_KEY"],
    "tags": ["LITE_LLM_TAGS_HEADER_VALUE"],
    "superadmin_email": ["SUPERADMIN_EMAIL"],
    "superadmin_password": ["SUPERADMIN_PASSWORD"],
    "password_min_length": ["PASSWORD_MIN_LENGTH"],
}
allowed = {key for keys in want.values() for key in keys}
env = read_dotenv("backend", src, allowed)
values = {name: next((env[k] for k in keys if env.get(k)), "") for name, keys in want.items()}
missing = [n for n, v in values.items() if not v and n not in ("tags", "proxy_app_key", "password_min_length")]
if missing:
    names = [" or ".join(want[name]) for name in missing]
    sys.stderr.write("backend: BACKEND_ENV_FILE has no value for: %s\n" % ", ".join(names))
    sys.exit(3)
values["tags"] = values["tags"] or "default"
values["password_min_length"] = values["password_min_length"] or "12"  # the backend's own default
if not values["password_min_length"].isdigit():
    sys.stderr.write("backend: PASSWORD_MIN_LENGTH in BACKEND_ENV_FILE is not a number\n")
    sys.exit(3)
for name, v in values.items():
    fd = os.open(os.path.join(dst, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(v)
# every other setting of the file, one file per name (Secret keys); the names are printed, never the values
rest = {}
if passthrough != "0":
    patterns = exclude.split()
    for key, v in read_dotenv("backend", src, None).items():
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and key not in allowed and not any(
            fnmatch.fnmatchcase(key, pat) for pat in patterns
        ):
            rest[key] = v
os.mkdir(os.path.join(dst, "env"), 0o700)
for key, v in rest.items():
    fd = os.open(os.path.join(dst, "env", key), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(v)
sys.stderr.write("backend: %d more settings of BACKEND_ENV_FILE go to the backend\n" % len(rest))
PY
}

host_prepare_apply() (
  local tmp
  [[ "${STAND_USER_PREFIX:-}" =~ ^[A-Za-z0-9_-]+$ ]] ||
    die "backend: STAND_USER_PREFIX must be nonempty and contain only letters, digits, - and _"
  umask 077
  tmp=$(mktemp -d) || die "backend: cannot stage the settings of BACKEND_ENV_FILE"
  trap 'rm -rf "$tmp"' EXIT
  python3 -I -c "$(_be_env_parser)" "$BACKEND_ENV_FILE" "$tmp" "$BACKEND_ENV_PASSTHROUGH" "$BACKEND_ENV_EXCLUDE" || exit 1
  platform_sync "$tmp" backend-env
)

# _be_apply_env_secrets: the LiteLLM Secret and the superadmin Secret (email, password, minimum password length) from the staged settings.
_be_apply_env_secrets() (
  local dir
  dir=$(_be_state src/backend-env)
  trap 'rm -rf "$dir"' EXIT
  [[ -s "$dir/url" && -s "$dir/superadmin_email" && -s "$dir/superadmin_password" ]] ||
    die "backend: the staged settings of BACKEND_ENV_FILE are missing"
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_LITELLM" \
    --from-file=url="$dir/url" --from-file=app_key="$dir/app_key" \
    --from-file=proxy_app_key="$dir/proxy_app_key" --from-file=master_key="$dir/master_key" \
    --from-file=tags="$dir/tags" --dry-run=client -o yaml | _be_apply
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_ADMIN" \
    --from-file=email="$dir/superadmin_email" --from-file=password="$dir/superadmin_password" \
    --from-file=min_length="$dir/password_min_length" \
    --dry-run=client -o yaml | _be_apply
  # the rest of the file: one key per file of $dir/env
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_ENV" --from-file="$dir/env" \
    --dry-run=client -o yaml | _be_apply
)

# --- images ---
# _be_build_images: builds the base images and the backend image; prints the backend image ID (build output goes to
# stderr).
_be_build_images() {
  local ctx t tmp id name w args
  ctx=$(_be_archive)
  [[ -f "$ctx/Dockerfile" ]] || die "backend: no Dockerfile in $ctx (BACKEND_SRC was not shipped); run codeminion-stand up backend"
  case "${ENTERPRISE_SOURCE:-none}" in
    wheel | gcloud) ;;
    *) die "backend: no source for the codemie-enterprise package; run codeminion-stand doctor" ;;
  esac
  [[ -s "$(_be_enterprise_file)" ]] || die "backend: $(_be_enterprise_file) is missing; run codeminion-stand up backend"
  export DOCKER_BUILDKIT=1
  for t in builder runtime; do
    bounded "$BACKEND_BUILD_TIMEOUT" docker build --platform "linux/$CLUSTER_ARCH" -f "$COMPONENT_DIR/base.Dockerfile" \
      --target "$t" -t "$(_be_base_tag "$t")" "$COMPONENT_DIR" >&2
  done
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  args=(docker build --platform "linux/$CLUSTER_ARCH" --build-arg "PYTHON_VERSION=$BACKEND_PYTHON_VERSION-stand"
    --label "org.opencontainers.image.revision=${BACKEND_COMMIT:-unknown}" --iidfile "$tmp/iid"
    -t "$(_be_pre_enterprise_tag)")
  if [[ "$ENTERPRISE_SOURCE" == gcloud ]]; then
    args+=(--build-arg INSTALL_ENTERPRISE=true --secret "id=google_credentials,src=$(_be_enterprise_file)")
  else
    args+=(--build-arg INSTALL_ENTERPRISE=false)
  fi
  bounded "$BACKEND_BUILD_TIMEOUT" "${args[@]}" "$ctx" >&2
  id=$(cat "$tmp/iid")
  if [[ "$ENTERPRISE_SOURCE" == wheel ]]; then
    name=${ENTERPRISE_WHEEL_NAME:-}
    [[ "$name" =~ ^[A-Za-z0-9_.+-]+\.whl$ ]] || die "backend: ENTERPRISE_WHEEL_NAME='$name' is not a wheel file name"
    w="$tmp/wheel-ctx"
    mkdir "$w"
    cp "$(_be_enterprise_file)" "$w/$name"
    printf 'FROM %s\nUSER root\nCOPY %s /tmp/enterprise/\nRUN "$VIRTUAL_ENV/bin/python" -m pip install --no-cache-dir /tmp/enterprise/%s && rm -rf /tmp/enterprise\nUSER codemie\n' \
      "$(_be_pre_enterprise_tag)" "$name" "$name" >"$w/Dockerfile"
    bounded "$BACKEND_BUILD_TIMEOUT" docker build --platform "linux/$CLUSTER_ARCH" --iidfile "$tmp/iid" "$w" >&2
    id=$(cat "$tmp/iid")
  fi
  [[ "$id" =~ ^sha256:[0-9a-f]{64}$ ]] || die "backend: the build recorded no image ID ('$id')"
  printf '%s\n' "$id"
}

# _be_push <image id>: tag, push (retried), and record the registry's digest reference in $STAND_STATE_DIR/BACKEND_IMAGE.
_be_push() {
  local id=$1 tag tmp digest i ok=0
  tag="id-${id:7:12}"
  docker tag "$id" "$REGISTRY/$BACKEND_IMAGE_REPO:$tag"
  for i in 1 2 3 4 5; do
    if bounded "$BACKEND_PUSH_TIMEOUT" docker push -q "$REGISTRY/$BACKEND_IMAGE_REPO:$tag" >/dev/null; then
      ok=1
      break
    fi
    sleep $((i * 3))
  done
  ((ok)) || die "backend: pushing $REGISTRY/$BACKEND_IMAGE_REPO:$tag failed"
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  curl -sf -m 30 -D "$tmp/h" -o "$tmp/m" \
    -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' \
    "http://$REGISTRY/v2/$BACKEND_IMAGE_REPO/manifests/$tag" || die "backend: no manifest for the pushed image"
  digest=$(tr -d '\r' <"$tmp/h" | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: *//p' | tail -n 1)
  [[ -n "$digest" ]] || digest="sha256:$(_be_sha <"$tmp/m")"
  printf '%s\n' "$REGISTRY/$BACKEND_IMAGE_REPO@$digest" >"$(_be_state BACKEND_IMAGE).tmp"
  mv "$(_be_state BACKEND_IMAGE).tmp" "$(_be_state BACKEND_IMAGE)"
  say "backend: pushed $REGISTRY/$BACKEND_IMAGE_REPO@$digest (commit ${BACKEND_COMMIT:-unknown})"
}

_be_image_ref() {
  local f
  f=$(_be_state BACKEND_IMAGE)
  [[ -s "$f" ]] || die "backend: $f is missing; run codeminion-stand up backend"
  head -n 1 "$f"
}

# --- manifests ---
# _be_live_max: the per-user cap of live sessions, the pool's workers minus one, at least 1.
_be_live_max() {
  local n=$((STAND_WORKERS - 1))
  ((n >= 1)) || n=1
  printf '%s' "$n"
}

# _be_manifest <config sha>: the backend's manifest on the pushed image.
_be_manifest() {
  local ref max
  ref=$(_be_image_ref)
  max=$(_be_live_max)
  BACKEND_IMAGE_REF=$ref CODEMINIONS_USER_LIVE_MAX_VALUE=$max CONFIG_SHA256=${1:?config sha} \
    render_manifest "$COMPONENT_DIR/manifests/backend.yaml"
}
_be_postgres_manifest() { render_manifest "$COMPONENT_DIR/manifests/postgres.yaml"; }

_be_require_secrets() {
  kubectl -n "$BACKEND_NS" get secret "$SECRET_BACKEND_DB" "$SECRET_BACKEND_JWT" \
    "$SECRET_BACKEND_E5_LISTENER" >/dev/null 2>&1 || die "backend: the pki Secrets are missing in $BACKEND_NS; run codeminion-stand up pki"
}

# _be_config_sha: a hash of the Secrets and the budgets the pod reads (only the hash is used; no value is printed).
_be_config_sha() {
  local s
  {
    for s in "$SECRET_BACKEND_DB" "$SECRET_BACKEND_ADMIN" "$SECRET_BACKEND_JWT" "$SECRET_BACKEND_E5_LISTENER" \
      "$SECRET_BACKEND_LITELLM" "$SECRET_BACKEND_ENV"; do
      kubectl -n "$BACKEND_NS" get secret "$s" -o jsonpath='{.data}'
      printf '\n'
    done
    cat "$COMPONENT_DIR/budgets-config.yaml"
  } | _be_sha
}

# --- access policy ---
_be_access_policy_ok() {
  kubectl ate get access-policy -a "$ATESPACE" -o yaml 2>/dev/null | grep -qF "$BACKEND_SPIFFE_ID"
}
# _be_access_policy: the backend's SPIFFE id as editor of atespace $ATESPACE only (never global).
_be_access_policy() {
  local tmp
  _be_access_policy_ok && return 0
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  printf 'bindings:\n- role: editor\n  members: [user:%s]\n' "$BACKEND_SPIFFE_ID" >"$tmp/policy.yaml"
  kubectl ate create access-policy -a "$ATESPACE" -f "$tmp/policy.yaml" 2>"$tmp/err" ||
    grep -qi 'already exists' "$tmp/err" || {
    cat "$tmp/err" >&2
    die "backend: access policy of $ATESPACE for $BACKEND_SPIFFE_ID could not be created"
  }
}

# _be_prefix_users: with STAND_USER_PREFIX set (a shared LiteLLM), every stand username gets it; logins go by email.
_be_prefix_users() {
  local p=${STAND_USER_PREFIX:-}
  [[ -n "$p" ]] || return 0
  [[ "$p" =~ ^[A-Za-z0-9_-]+$ ]] || die "backend: STAND_USER_PREFIX='$p' may hold only letters, digits, - and _"
  kubectl -n "$BACKEND_NS" exec -i deploy/postgres -- psql -U codemie -d codemie -Atq -c \
    "UPDATE codemie.users SET username = '$p' || username WHERE left(username, length('$p')) <> '$p'" >/dev/null
  say "backend: stand usernames prefixed $p (the LiteLLM customer ids)"
}

c_apply() {
  local id sha
  _be_path
  _be_apply_env_secrets
  _be_require_secrets
  id=$(_be_build_images)
  _be_push "$id"
  kubectl -n "$BACKEND_NS" create configmap "$BACKEND_BUDGETS_CONFIGMAP" \
    --from-file=budgets-config.yaml="$COMPONENT_DIR/budgets-config.yaml" --dry-run=client -o yaml | _be_apply
  sha=$(_be_config_sha)
  _be_postgres_manifest | _be_apply
  _be_manifest "$sha" | _be_apply
  _be_access_policy
  kubectl -n "$BACKEND_NS" rollout status deploy/postgres --timeout="${BACKEND_ROLLOUT_TIMEOUT}s"
  kubectl -n "$BACKEND_NS" rollout status "deploy/$BACKEND_SA" --timeout="${BACKEND_ROLLOUT_TIMEOUT}s"
  _be_prefix_users
  say "backend: ready"
}

# c_ready: the backend runs the recorded image and is ready, PostgreSQL is ready, the access policy is in place.
c_ready() {
  local ref live
  _be_path
  [[ -s "$(_be_state BACKEND_IMAGE)" ]] || return 1
  ref=$(_be_image_ref)
  live=$(kubectl -n "$BACKEND_NS" get deploy "$BACKEND_SA" \
    -o jsonpath='{.spec.template.spec.containers[0].image} {.status.readyReplicas}')
  [[ "$live" == "$ref 1" ]] || return 1
  [[ "$(kubectl -n "$BACKEND_NS" get deploy postgres -o jsonpath='{.status.readyReplicas}')" == 1 ]] || return 1
  kubectl -n "$BACKEND_NS" get secret "$SECRET_BACKEND_LITELLM" >/dev/null || return 1
  _be_access_policy_ok
}

# _be_actors_py: the actors of template argv[1] other than argv[2] (the template's uid names its golden actor), from
# the actor list JSON on stdin: the sessions the backend created.
_be_actors_py() {
  cat <<'PY'
import json, sys
t, uid = sys.argv[1:3]
try:
    actors = json.load(sys.stdin).get("actors", [])
except ValueError:
    actors = []
for a in actors:
    n = (a.get("metadata") or {}).get("name")
    if (a.get("actorTemplate") or {}).get("name") == t and n and n != uid:
        print(n)
PY
}
_be_template_uid() {
  kubectl ate get actor-template "$TEMPLATE_NAME" -a "$ATESPACE" -o json 2>/dev/null |
    python3 -I -c 'import json, sys; print(json.load(sys.stdin)["metadata"]["uid"])' 2>/dev/null || true
}
_be_actors() {
  kubectl ate get actors -a "$ATESPACE" -o json 2>/dev/null | python3 -I -c "$(_be_actors_py)" "$TEMPLATE_NAME" "$1"
}

# c_delete: the backend first stops (no new sessions), then its sessions (actors) are deleted while its access policy
# still stands, then the policy, then the workloads. The PostgreSQL volume and the namespace stay (the pki password
# outlives them too); the platform's `down` removes everything.
c_delete() {
  local uid a left end
  _be_path
  kubectl -n "$BACKEND_NS" scale deploy "$BACKEND_SA" --replicas=0 >/dev/null 2>&1 || true
  uid=$(_be_template_uid)
  if [[ -z "$uid" ]]; then
    # without the uid the template's golden actor cannot be told from its sessions: keep every actor
    printf 'backend: the actor template uid is unknown; the template'"'"'s actors are left in place\n' >&2
  else
    for a in $(_be_actors "$uid"); do kubectl ate delete actor "$a" -a "$ATESPACE" >/dev/null 2>&1 || true; done
    end=$((SECONDS + BACKEND_DELETE_TIMEOUT))
    while left=$(_be_actors "$uid") && [[ -n "$left" ]]; do
      if ((SECONDS >= end)); then
        printf 'backend: actors still listed after %ss: %s\n' "$BACKEND_DELETE_TIMEOUT" "$(echo $left)" >&2
        break
      fi
      sleep 2
    done
  fi
  kubectl ate delete access-policy -a "$ATESPACE" >/dev/null 2>&1 || true
  kubectl -n "$BACKEND_NS" delete deploy "$BACKEND_SA" postgres --ignore-not-found
  kubectl -n "$BACKEND_NS" delete service "$BACKEND_SERVICE" postgres --ignore-not-found
  kubectl -n "$BACKEND_NS" delete configmap "$BACKEND_BUDGETS_CONFIGMAP" --ignore-not-found
  kubectl -n "$BACKEND_NS" delete serviceaccount "$BACKEND_SA" --ignore-not-found
  kubectl -n "$BACKEND_NS" delete secret "$SECRET_BACKEND_LITELLM" "$SECRET_BACKEND_ADMIN" "$SECRET_BACKEND_ENV" --ignore-not-found >/dev/null
  rm -f "$(_be_state BACKEND_IMAGE)"
}

c_logs() {
  printf '%s deploy/%s\n' "$BACKEND_NS" "$BACKEND_SA"
  printf '%s deploy/postgres\n' "$BACKEND_NS"
}
