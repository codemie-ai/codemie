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

# Component "substrate": the Substrate control plane at SUBSTRATE_TAG, the kubectl-ate plugin, the Substrate demo pool
# (the sandbox component takes its worker image from it), the router ingress allowlist and the router NetworkPolicy.
# It runs in the tooling environment with the stand's KUBECONFIG, so kubectl needs no context.
#
# The Substrate checkout at $STAND_STATE_DIR/substrate is placed by the platform (at SUBSTRATE_TAG) when it creates the
# cluster; this component only uses it. The installer's environment (what makes it install on this cluster and push
# images to its registry) is the platform's: SUBSTRATE_INSTALL_ENV, KEY=value lines, exported here untouched.
#
# Steps of c_apply, each safe to run again:
#   assets       kata-static-substrate (guest kernel and rootfs), kata-static (virtiofsd) and cloud-hypervisor fetched
#                with curl (the installer's downloader has no timeout), checked against the pinned sha256, unpacked
#                to bin/microvm-assets/arm64 of the checkout as the installer of SUBSTRATE_TAG does
#   modules      the Go module cache of the checkout filled with `go mod download all`, retried with backoff
#   deploy       `ate-setup deploy ate-system` (not idempotent: skipped while a stamp of the same inputs exists and
#                every Deployment is Available); it gets only the stand's own client id as its ingress allowlist
#   kvm          every node advertises a non-zero ate.dev/kvm capacity (device plugin of atelet, after the deploy)
#   kubectl-ate  go install of the plugin
#   demo         `ate-setup deploy demo`; the demo WorkerPool's worker image is written to $STAND_STATE_DIR/WORKER_IMAGE
#   allowlist    the router's --ingress-allowed-spiffe-ids set to the stand's client id, ROUTER_INGRESS_IDS and the
#                backend's SPIFFE id; the rollout waited for (the router reads the flag only at start)
#   routerpolicy the atenet-router NetworkPolicy narrowed to ate-system and the backend's pod label, over stdin
# The allowlist and the policy come last so that a re-applied demo cannot undo them.

NEEDS="pki"
KIND=cluster
HOST_TOOLS=""
INPUTS="SUBSTRATE_TAG SUBSTRATE_KATA_VERSION SUBSTRATE_KATA_SHA256 SUBSTRATE_KATA_SUBSTRATE_SHA256
SUBSTRATE_CLOUD_HYPERVISOR_VERSION
SUBSTRATE_CLOUD_HYPERVISOR_SHA256 SUBSTRATE_ASSETS_BASE_URL SUBSTRATE_DEMO_NS SUBSTRATE_DEMO_TEMPLATE
ROUTER_CLIENT_ID ROUTER_INGRESS_IDS BACKEND_SPIFFE_ID ROUTER_CLIENT_LABEL BACKEND_NS"
# the install is not idempotent: a changed input over a ready control plane asks first
DESTRUCTIVE_APPLY=1
READY_TIMEOUT=1800

_SB_NS=ate-system
_SB_ROUTER=atenet-router
_SB_ROUTER_FLAG=--ingress-allowed-spiffe-ids

_sb_dir() { printf '%s/substrate' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}"; }
_sb_assets_dir() { printf '%s/bin/microvm-assets/arm64' "$(_sb_dir)"; }
_sb_policy_manifest() { printf '%s/manifests/networkpolicy-router.yaml' "$COMPONENT_DIR"; }

# _sb_env: the installer's environment from the platform, one KEY=value per line, exported.
_sb_env() {
  local line
  while IFS= read -r line; do
    [[ -z "$line" ]] || export "$line"
  done <<<"${SUBSTRATE_INSTALL_ENV:-}"
  export GODEBUG=tlsmlkem=0
  export PATH="$PATH:/usr/local/go/bin:$HOME/go/bin"
}

# _sb_ids <ids...>: each argument may hold several ids separated by commas, spaces or newlines. Prints the normalised
# set: the spiffe:// prefix removed, one per line, sorted, unique.
_sb_ids() {
  printf '%s\n' "$@" | tr ',[:blank:]' '\n' | sed -e '/^$/d' -e 's#^spiffe://##' | LC_ALL=C sort -u
}
# _sb_flag_ids: the allowlist the router must carry, as the flag value (spiffe:// prefixed, comma-separated).
_sb_flag_ids() {
  _sb_ids "$ROUTER_CLIENT_ID" "$ROUTER_INGRESS_IDS" "$BACKEND_SPIFFE_ID" | sed 's#^#spiffe://#' | paste -sd, -
}

# _sb_retry <seconds> <cmd...>: rerun with doubling backoff (capped at 15 s) until it succeeds; each attempt is
# bounded by the time left.
_sb_retry() {
  local limit=$1 start=$SECONDS delay=1 left
  shift
  while :; do
    left=$((limit - (SECONDS - start)))
    if ((left > 0)) && timeout -k 10 "$left" "$@"; then return 0; fi
    if ((SECONDS - start + delay >= limit)); then
      printf 'substrate: gave up after %ss: %s\n' "$limit" "$*" >&2
      return 1
    fi
    sleep "$delay"
    delay=$((delay * 2))
    ((delay <= 15)) || delay=15
  done
}

# --- assets ---
_sb_assets_marker() {
  printf 'arch=arm64\nkata=%s\ncloud-hypervisor=%s\n' "$SUBSTRATE_KATA_VERSION" "$SUBSTRATE_CLOUD_HYPERVISOR_VERSION"
}
_sb_assets_ok() {
  [[ "$(cat "$(_sb_assets_dir)/.asset-versions" 2>/dev/null || true)" == "$(_sb_assets_marker)" ]]
}

# _sb_fetch <url> <name> <sha256>: download into the cache and verify; sets _sb_file to the cached file. The cache name
# is keyed by the URL, so a file from another mirror (or a partial one) is never resumed or reused for this one.
_sb_fetch() {
  local url=$1 name=$2 sum=$3 key
  key=$(printf '%s' "$url" | sha256sum | cut -c1-12)
  _sb_file="$name.$key"
  if [[ -f "$_sb_file" ]] && echo "$sum  $_sb_file" | sha256sum -c - >/dev/null 2>&1; then return 0; fi
  timeout -k 10 "$SUBSTRATE_LARGE_DOWNLOAD_TIMEOUT" curl -fL --retry 20 --retry-all-errors --speed-limit 10000 \
    --speed-time 30 -C - -o "$_sb_file" "$url" ||
    die "download of $url failed or stalled within ${SUBSTRATE_LARGE_DOWNLOAD_TIMEOUT}s"
  echo "$sum  $_sb_file" | sha256sum -c - >/dev/null 2>&1 || {
    rm -f "$_sb_file"
    die "checksum mismatch for $url: expected sha256 $sum"
  }
}

_sb_assets() {
  if _sb_assets_ok; then
    say "substrate: microVM assets already in place"
    return 0
  fi
  local out dl base kata_url sub_url ch_url kata sub ch
  out=$(_sb_assets_dir)
  dl="$STAND_STATE_DIR/dl"
  base="$SUBSTRATE_ASSETS_BASE_URL/kata-containers/kata-containers/releases/download/$SUBSTRATE_KATA_VERSION"
  kata_url="$base/kata-static-$SUBSTRATE_KATA_VERSION-arm64.tar.zst"
  sub_url="$base/kata-static-substrate-$SUBSTRATE_KATA_VERSION-arm64.tar.zst"
  ch_url="$SUBSTRATE_ASSETS_BASE_URL/cloud-hypervisor/cloud-hypervisor/releases/download/$SUBSTRATE_CLOUD_HYPERVISOR_VERSION/cloud-hypervisor-static-aarch64"
  mkdir -p "$dl"
  (
    cd "$dl" || exit 1
    _sb_fetch "$sub_url" "kata-substrate-$SUBSTRATE_KATA_VERSION.tar.zst" "$SUBSTRATE_KATA_SUBSTRATE_SHA256"
    sub="$dl/$_sb_file"
    _sb_fetch "$kata_url" "kata-$SUBSTRATE_KATA_VERSION.tar.zst" "$SUBSTRATE_KATA_SHA256"
    kata="$dl/$_sb_file"
    _sb_fetch "$ch_url" "cloud-hypervisor-$SUBSTRATE_CLOUD_HYPERVISOR_VERSION" "$SUBSTRATE_CLOUD_HYPERVISOR_SHA256"
    ch="$dl/$_sb_file"
    command -v zstd >/dev/null || sudo apt-get install -y -qq zstd >/dev/null
    rm -rf x && mkdir x
    tar --zstd -xf "$sub" -C x ./opt/kata/share/kata-containers
    tar --zstd -xf "$kata" -C x ./opt/kata/libexec/virtiofsd
    rm -rf "$out" && mkdir -p "$out"
    cp -L x/opt/kata/share/kata-containers/vmlinux.container "$out/vmlinux"
    cp -L x/opt/kata/share/kata-containers/kata-containers-substrate.img "$out/rootfs.img"
    install -m 0755 x/opt/kata/libexec/virtiofsd "$out/virtiofsd"
    install -m 0755 "$ch" "$out/cloud-hypervisor"
    chmod 0644 "$out/vmlinux" "$out/rootfs.img"
    _sb_assets_marker >"$out/.asset-versions"
  )
}

# --- modules ---
_sb_modules() {
  (
    cd "$(_sb_dir)"
    _sb_retry "$SUBSTRATE_DOWNLOAD_TIMEOUT" go mod download all
  ) || die "go mod download all in $(_sb_dir) failed within ${SUBSTRATE_DOWNLOAD_TIMEOUT}s"
}

# --- deploy ---
_sb_stamp() { printf '%s/substrate-deployed' "$STAND_STATE_DIR"; }
_sb_stamp_value() {
  printf '%s %s %s\n' "$SUBSTRATE_TAG" "$SUBSTRATE_KATA_VERSION" "$SUBSTRATE_CLOUD_HYPERVISOR_VERSION"
}
_sb_control_plane_available() {
  local d
  kubectl get ns "$_SB_NS" >/dev/null 2>&1 || return 1
  d=$(kubectl -n "$_SB_NS" get deploy -o name 2>/dev/null) || return 1
  [[ -n "$d" ]] || return 1
  kubectl -n "$_SB_NS" wait --for=condition=Available deploy --all --timeout=1s >/dev/null 2>&1
}
_sb_deploy() {
  if [[ "$(cat "$(_sb_stamp)" 2>/dev/null || true)" == "$(_sb_stamp_value)" ]] && _sb_control_plane_available; then
    say "substrate: control plane already installed at $SUBSTRATE_TAG"
    return 0
  fi
  _sb_assets_ok || die "microVM assets do not match the pinned versions; run codeminion-stand up substrate again"
  say "substrate: installing the control plane at $SUBSTRATE_TAG (this takes a while)"
  (
    cd "$(_sb_dir)" || exit 1
    timeout -k 10 "$SUBSTRATE_INSTALL_TIMEOUT" go run ./cmd/ate-setup deploy ate-system \
      "$_SB_ROUTER_FLAG=$ROUTER_CLIENT_ID" --credential-provider='{"name":"k8s.io"}'
  )
  _sb_stamp_value >"$(_sb_stamp)"
}

# --- kvm ---
# _sb_kvm_why: names the nodes lacking ate.dev/kvm capacity on stdout; returns 0 only when every node has it.
_sb_kvm_why() {
  local json
  json=$(kubectl get nodes -o json 2>/dev/null) || {
    echo "cannot read the nodes of the cluster"
    return 1
  }
  printf '%s\n' "$json" | python3 -I -c '
import json, sys
try:
    items = json.load(sys.stdin).get("items", [])
except (ValueError, AttributeError):
    print("node list is not valid JSON"); sys.exit(1)
if not items:
    print("no nodes in the cluster"); sys.exit(1)
bad = []
for n in items:
    v = ((n.get("status") or {}).get("capacity") or {}).get("ate.dev/kvm")
    try:
        ok = v is not None and int(v) > 0
    except ValueError:
        ok = False
    if not ok:
        bad.append("node %s lacks ate.dev/kvm capacity" % (n.get("metadata") or {}).get("name", "?"))
if bad:
    print("; ".join(bad)); sys.exit(1)
'
}
_sb_kvm() {
  local start=$SECONDS why=""
  while :; do
    why=$(_sb_kvm_why) && return 0
    ((SECONDS - start < SUBSTRATE_ROLLOUT_TIMEOUT)) || die "$why (after ${SUBSTRATE_ROLLOUT_TIMEOUT}s)"
    sleep 5
  done
}

# --- kubectl-ate and demo ---
_sb_kubectl_ate() {
  (
    cd "$(_sb_dir)" || exit 1
    timeout -k 10 "$SUBSTRATE_INSTALL_TIMEOUT" go install ./cmd/kubectl-ate
  )
}
_sb_demo() {
  say "substrate: installing the demo pool $SUBSTRATE_DEMO_TEMPLATE"
  (
    cd "$(_sb_dir)" || exit 1
    timeout -k 10 "$SUBSTRATE_INSTALL_TIMEOUT" go run ./cmd/ate-setup deploy demo "$SUBSTRATE_DEMO_TEMPLATE"
  )
}
# _sb_worker_image: the worker image of the demo WorkerPool, empty when it cannot be read.
_sb_worker_image() {
  kubectl -n "$SUBSTRATE_DEMO_NS" get workerpool "$SUBSTRATE_DEMO_TEMPLATE" -o jsonpath='{.spec.workerImage}' 2>/dev/null || true
}
# The sandbox component reads this file: the WorkerPool of the sandbox takes its worker image from the demo pool.
_sb_write_worker_image() {
  local image
  image=$(_sb_worker_image)
  [[ -n "$image" ]] || die "no workerImage on WorkerPool $SUBSTRATE_DEMO_NS/$SUBSTRATE_DEMO_TEMPLATE"
  printf '%s\n' "$image" >"$STAND_STATE_DIR/WORKER_IMAGE.tmp"
  mv "$STAND_STATE_DIR/WORKER_IMAGE.tmp" "$STAND_STATE_DIR/WORKER_IMAGE"
}

# --- router allowlist ---
# _sb_router_ids: the allowlist the router Deployment carries, normalised, one id per line (empty when none).
_sb_router_ids() {
  local json ids
  json=$(kubectl -n "$_SB_NS" get deploy "$_SB_ROUTER" -o json) || return 1
  ids=$(printf '%s\n' "$json" | python3 -I -c '
import json, sys
flag = sys.argv[1]
found = []
for c in json.load(sys.stdin)["spec"]["template"]["spec"]["containers"]:
    if c.get("name") != "atenet-router":
        continue
    args = c.get("args") or []
    for i, a in enumerate(args):
        if a.startswith(flag + "="):
            found.append(a.split("=", 1)[1])
        elif a == flag and i + 1 < len(args):
            found.append(args[i + 1])
print(",".join(found))
' "$_SB_ROUTER_FLAG") || return 1
  _sb_ids "$ids"
}
_sb_allowlist_ok() {
  [[ "$(_sb_router_ids 2>/dev/null | paste -sd, -)" == "$(_sb_ids "$ROUTER_CLIENT_ID" "$ROUTER_INGRESS_IDS" "$BACKEND_SPIFFE_ID" | paste -sd, -)" ]]
}
_sb_allowlist() {
  local ids patch
  if _sb_allowlist_ok && kubectl -n "$_SB_NS" rollout status "deploy/$_SB_ROUTER" --timeout=1s >/dev/null 2>&1; then
    say "substrate: router allowlist already set"
    return 0
  fi
  ids=$(_sb_flag_ids)
  patch=$(kubectl -n "$_SB_NS" get deploy "$_SB_ROUTER" -o json | python3 -I -c '
import json, sys
flag, ids = sys.argv[1], sys.argv[2]
cs = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"]
idx = [i for i, c in enumerate(cs) if c.get("name") == "atenet-router"]
if not idx:
    sys.exit("no atenet-router container in the Deployment")
base = "/spec/template/spec/containers/%d/args" % idx[0]
args = cs[idx[0]].get("args")
ops = []
if args is None:
    ops.append({"op": "add", "path": base, "value": [flag + "=" + ids]})
else:
    for j, a in enumerate(args):
        if a.startswith(flag + "=") or (a == flag and j + 1 == len(args)):
            ops.append({"op": "replace", "path": "%s/%d" % (base, j), "value": flag + "=" + ids})
        elif a == flag:
            ops.append({"op": "replace", "path": "%s/%d" % (base, j + 1), "value": ids})
    if not ops:
        ops.append({"op": "add", "path": base + "/-", "value": flag + "=" + ids})
print(json.dumps(ops))
' "$_SB_ROUTER_FLAG" "$ids")
  kubectl -n "$_SB_NS" patch deploy "$_SB_ROUTER" --type=json -p "$patch"
  timeout -k 10 $((SUBSTRATE_ROLLOUT_TIMEOUT + 30)) kubectl -n "$_SB_NS" rollout status "deploy/$_SB_ROUTER" \
    --timeout="${SUBSTRATE_ROLLOUT_TIMEOUT}s"
  _sb_allowlist_ok || die "router allowlist after the patch is '$(_sb_router_ids | paste -sd, -)', configured '$ids'"
}

# --- router policy ---
# The manifest travels over stdin. Server-side apply with --force-conflicts takes the fields the installer's own
# server-side apply owns, so the ingress list is replaced, not merged.
_sb_router_policy() {
  render_manifest "$(_sb_policy_manifest)" |
    kubectl apply --server-side --force-conflicts --field-manager=codemie-local-stand -f - >/dev/null
}
_sb_router_policy_ok() {
  local live want
  live=$(kubectl -n "$_SB_NS" get networkpolicy "$_SB_ROUTER" -o json 2>/dev/null) || return 1
  want=$(render_manifest "$(_sb_policy_manifest)" | kubectl create --dry-run=client -o json -f - 2>/dev/null) || return 1
  python3 -I -c '
import json, sys
try:
    live, want = (json.loads(a).get("spec") for a in sys.argv[1:3])
except (ValueError, AttributeError):
    sys.exit(2)
sys.exit(0 if live == want else 1)
' "$live" "$want"
}

c_apply() {
  _sb_env
  _sb_assets
  _sb_modules
  _sb_deploy
  _sb_kvm
  _sb_kubectl_ate
  _sb_demo
  _sb_write_worker_image
  _sb_allowlist
  _sb_router_policy
  say "substrate: ready (worker image $(cat "$STAND_STATE_DIR/WORKER_IMAGE"))"
}

# c_ready: one chain, so the first check that fails is the answer on any bash (errexit skips a failed [[ ]] in 3.2).
c_ready() {
  _sb_env
  _sb_assets_ok &&
    _sb_control_plane_available &&
    _sb_kvm_why >/dev/null &&
    kubectl ate --help >/dev/null 2>&1 &&
    [[ -n "$(_sb_worker_image)" && -s "$STAND_STATE_DIR/WORKER_IMAGE" ]] &&
    kubectl ate get actor-templates -a "$SUBSTRATE_DEMO_NS" 2>/dev/null | grep -q "$SUBSTRATE_DEMO_TEMPLATE" &&
    kubectl -n "$_SB_NS" rollout status "deploy/$_SB_ROUTER" --timeout=1s >/dev/null 2>&1 &&
    _sb_allowlist_ok &&
    _sb_router_policy_ok
}

# The cluster is the platform's: this removes what the component installed into it. The microVM assets and the
# state files stay (a later up reuses the downloads).
c_delete() {
  rm -f "$(_sb_stamp)" "$STAND_STATE_DIR/WORKER_IMAGE"
  kubectl delete ns "$SUBSTRATE_DEMO_NS" "$_SB_NS" --ignore-not-found >/dev/null
}
