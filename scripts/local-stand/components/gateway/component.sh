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


# gateway: Gateway API CRDs, the agentgateway helm releases, the shared Gateway, its route policies, E5 extAuth and
# the gateway NetworkPolicy. Steps of c_apply, each safe to run again:
#   namespaces  the namespaces the routes live in (idempotent)
#   gatewayapi  Gateway API standard-install.yaml at GATEWAY_API_VERSION, server-side apply
#   crds        helm release agentgateway-crds at AGENTGATEWAY_VERSION (helm upgrade -i)
#   controller  helm release agentgateway at AGENTGATEWAY_VERSION, AGENTGATEWAY_CONTROLLER_REPLICAS replicas
#   ca          ConfigMap $CA_CONFIGMAP (the ate-idp CA, from the live ClusterTrustBundle) in the gateway and LLM
#               namespaces; needs Substrate to be up
#   gateway     the Gateway $GATEWAY_NAME, waited for until Programmed
#   routes      route-policies.yaml, the A-int catch-all route, e5-extauth.yaml, all over stdin
#   policy      the gateway NetworkPolicy, the file of the runtime source (deploy/substrate/networkpolicy-gateway.yaml),
#               which the entrypoint syncs into the tooling environment (SYNC_SOURCES)
# Helm and kubectl use the stand's kubeconfig (the platform exports it); no context is named.

NEEDS="pki"
KIND=cluster
HOST_TOOLS=""
INPUTS="GATEWAY_API_VERSION AGENTGATEWAY_VERSION AGENTGATEWAY_CONTROLLER_REPLICAS GW_UPSTREAMS GW_PRIVATE_EGRESS
GATEWAY_NS GATEWAY_NAME GITLAB_NS AINT_PORT ALLM_PORT GW_OPERATOR_PORT AINT_AUDIENCE ALLM_AUDIENCE ATE_IDP_HOST
CA_CONFIGMAP E5_HOST BACKEND_E5_PORT LLM_ROUTE_NS RUNTIME_SRC RUNTIME_REF"
EXTERNAL_FILES='${RUNTIME_SRC}/deploy/substrate/networkpolicy-gateway.yaml'
# <VAR>:<subdir>: ${VAR}/<subdir> is copied next to the component's own synced directory, as
# $STAND_STATE_DIR/src/source-<VAR>-<subdir> (see source_dest in the entrypoint)
SYNC_SOURCES="RUNTIME_SRC:deploy/substrate"
READY_TIMEOUT=1200

_GW_CHART_BASE=oci://cr.agentgateway.dev/charts
_GW_CA_SIGNER=servicedns.podcert.ate.dev/identity
_GW_CA_LABEL=podcert.ate.dev/canarying=live
_GW_APPLY=(kubectl apply --server-side --force-conflicts --field-manager=codemie-local-stand -f -)
_GW_DIFF=(kubectl diff --server-side --force-conflicts --field-manager=codemie-local-stand -f -)

_gw_manifest() { printf '%s/manifests/%s' "$COMPONENT_DIR" "$1"; }
_gw_policy_file() { printf '%s/src/source-RUNTIME_SRC-deploy-substrate/networkpolicy-gateway.yaml' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}"; }

# _gw_retry <seconds> <cmd...>: rerun with doubling backoff (capped at 15 s) until it succeeds; only network fetches
# go through it (a failed `helm --wait` is not retried: helm's own --timeout bounds it).
_gw_retry() {
  local limit=$1 start=$SECONDS delay=1 left
  shift
  while :; do
    left=$((limit - (SECONDS - start)))
    if ((left > 0)) && timeout -k 10 "$left" "$@"; then return 0; fi
    if ((SECONDS - start + delay >= limit)); then
      printf 'gateway: gave up after %ss: %s\n' "$limit" "$*" >&2
      return 1
    fi
    sleep "$delay"
    delay=$((delay * 2))
    ((delay <= 15)) || delay=15
  done
}

# --- rendered documents ---

# _gw_integration_route: templates/integration-route.yaml with one exact match per GW_UPSTREAMS entry and per
# x-codemie-tls value.
_gw_matches() {
  local u
  for u in $GW_UPSTREAMS; do
    printf '    - {path: {type: PathPrefix, value: /i/}, headers: [{name: x-codemie-tls, value: "%s"}, {name: x-codemie-upstream, value: "%s"}]}\n' "$1" "$u"
  done
}
_gw_integration_route() {
  local GW_MATCHES_TLS GW_MATCHES_PLAIN
  # A rule with no match defaults to PathPrefix "/": an empty allowlist would route every request to the forward proxy.
  [[ -n "${GW_UPSTREAMS//[[:space:]]/}" ]] ||
    die "gateway: GW_UPSTREAMS is empty; the integration route would match every request (set at least one upstream)"
  GW_MATCHES_TLS=$(_gw_matches true)
  GW_MATCHES_PLAIN=$(_gw_matches false)
  render_manifest "$COMPONENT_DIR/templates/integration-route.yaml"
}

# _gw_private_egress: one egress rule (port 443) per GW_PRIVATE_EGRESS CIDR; empty without any.
_gw_private_egress() {
  local c
  for c in $GW_PRIVATE_EGRESS; do
    printf '  - to: [{ipBlock: {cidr: %s}}]\n    ports: [{protocol: TCP, port: 443}]\n' "$c"
  done
}
_gw_policy_manifest() (
  local source template
  source=$(_gw_policy_file)
  [[ -r "$source" ]] ||
    die "the gateway NetworkPolicy $source is not in the tooling environment (RUNTIME_SRC=${RUNTIME_SRC:-unset} was not synced)"
  template=$(mktemp) || exit 1
  trap 'rm -f "$template"' EXIT
  # Older runtime checkouts include a separate egress rule for the retired LLM stub.
  awk '
    function flush() {
      if (!stub) printf "%s", rule
      rule = ""; stub = 0; egress = 0
    }
    /^  - / || /^[^[:space:]]/ { flush() }
    /^  - to:/ { egress = 1 }
    egress {
      rule = rule $0 "\n"
      if ($0 ~ /podSelector:.*app: llm-stub[},]/) stub = 1
      next
    }
    { print }
    END { flush() }
  ' "$source" >"$template" || exit 1
  PRIVATE_EGRESS_RULES=$(_gw_private_egress) render_manifest "$template"
)

# _gw_routes_manifest: the documents of the routes step, one stream.
_gw_routes_manifest() {
  render_manifest "$(_gw_manifest route-policies.yaml)"
  printf -- '---\n'
  _gw_integration_route
  printf -- '---\n'
  render_manifest "$(_gw_manifest e5-extauth.yaml)"
}

# --- namespaces ---
_gw_namespaces() {
  local ns
  for ns in "$GATEWAY_NS" "$GITLAB_NS" "$LLM_ROUTE_NS"; do
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  done
}

# --- Gateway API CRDs and the helm releases ---
_gw_gatewayapi() {
  _gw_retry "$GATEWAY_DOWNLOAD_TIMEOUT" kubectl apply --server-side \
    -f "https://github.com/kubernetes-sigs/gateway-api/releases/download/$GATEWAY_API_VERSION/standard-install.yaml"
}
_gw_gatewayapi_ok() {
  [[ "$(kubectl get crd gateways.gateway.networking.k8s.io \
    -o jsonpath='{.metadata.annotations.gateway\.networking\.k8s\.io/bundle-version}' 2>/dev/null)" == "$GATEWAY_API_VERSION" ]]
}

# _gw_release <release> <chart> [helm args...]: recover a release an interrupted helm left pending, fetch the chart
# (retried: a network fetch), then one helm upgrade -i --wait from the fetched chart.
_gw_release() {
  local rel=$1 chart=$2 d st
  shift 2
  d=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$d'" RETURN
  st=$(helm status "$rel" --namespace "$GATEWAY_NS" -o json 2>/dev/null |
    python3 -I -c 'import json, sys; print(json.load(sys.stdin)["info"]["status"])' 2>/dev/null || true)
  case "$st" in
    pending-install) helm uninstall "$rel" --namespace "$GATEWAY_NS" --wait --timeout "${GATEWAY_INSTALL_TIMEOUT}s" ;;
    pending-*) helm rollback "$rel" --namespace "$GATEWAY_NS" --wait --timeout "${GATEWAY_INSTALL_TIMEOUT}s" ;;
  esac
  _gw_retry "$GATEWAY_DOWNLOAD_TIMEOUT" helm pull "$_GW_CHART_BASE/$chart" --version "$AGENTGATEWAY_VERSION" -d "$d"
  timeout -k 10 $((GATEWAY_INSTALL_TIMEOUT + 60)) helm upgrade -i "$rel" "$d/$chart"-*.tgz \
    --namespace "$GATEWAY_NS" --create-namespace "$@" --wait --timeout "${GATEWAY_INSTALL_TIMEOUT}s"
}
# _gw_release_ok <release> <chart>: the release is deployed at the pinned chart version.
_gw_release_ok() {
  helm list --namespace "$GATEWAY_NS" -a --filter "^$1\$" -o json 2>/dev/null | python3 -I -c '
import json, sys
chart, version = sys.argv[1:3]
bare = version[1:] if version.startswith("v") else version
try:
    rows = json.load(sys.stdin) or []
except ValueError:
    rows = []
ok = rows and rows[0].get("chart") in (chart + "-" + bare, chart + "-v" + bare) and rows[0].get("status") == "deployed"
sys.exit(0 if ok else 1)
' "$2" "$AGENTGATEWAY_VERSION"
}

# --- the ate-idp CA ---
# _gw_ca_bundle: the trust bundles of signer $_GW_CA_SIGNER from the live ClusterTrustBundles, sorted by name, joined.
_gw_ca_bundle() {
  kubectl get clustertrustbundles -l "$_GW_CA_LABEL" -o json | python3 -I -c '
import json, sys
signer = sys.argv[1]
items = [i for i in json.load(sys.stdin).get("items", []) if (i.get("spec") or {}).get("signerName") == signer]
items.sort(key=lambda i: (i.get("metadata") or {}).get("name", ""))
b = "\n".join(i["spec"].get("trustBundle", "").strip() for i in items).strip()
if not b:
    sys.exit(1)
print(b)
' "$_GW_CA_SIGNER"
}
_gw_ca() {
  local tmp ns
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  _gw_ca_bundle >"$tmp/ca.crt" ||
    die "no ClusterTrustBundle of signer $_GW_CA_SIGNER labelled $_GW_CA_LABEL; is Substrate up? (codeminion-stand up substrate)"
  say "gateway: ate-idp CA $(grep -c BEGIN "$tmp/ca.crt") certificate(s)"
  for ns in "$GATEWAY_NS" "$LLM_ROUTE_NS"; do
    kubectl -n "$ns" create configmap "$CA_CONFIGMAP" --from-file=ca.crt="$tmp/ca.crt" --dry-run=client -o yaml |
      kubectl apply -f - >/dev/null
  done
}
_gw_ca_ok() {
  local want ns live
  want=$(_gw_ca_bundle 2>/dev/null) || return 1
  for ns in "$GATEWAY_NS" "$LLM_ROUTE_NS"; do
    live=$(kubectl -n "$ns" get configmap "$CA_CONFIGMAP" -o jsonpath='{.data.ca\.crt}' 2>/dev/null) || return 1
    [[ "$(printf '%s' "$live" | sed -e 's/[[:space:]]*$//')" == "$(printf '%s' "$want" | sed -e 's/[[:space:]]*$//')" ]] ||
      return 1
  done
}

# --- the Gateway ---
_gw_gateway() {
  render_manifest "$(_gw_manifest gateway.yaml)" | "${_GW_APPLY[@]}" >/dev/null
  kubectl -n "$GATEWAY_NS" wait --for=condition=Programmed "gateway/$GATEWAY_NAME" --timeout="${GATEWAY_ROLLOUT_TIMEOUT}s"
}
# _gw_gateway_ok: Programmed, and its data-plane Service (found by the gateway-name label) is named like GW_HOST's
# first label and carries the A-int, A-llm and operator ports.
_gw_gateway_ok() {
  [[ "$(kubectl -n "$GATEWAY_NS" get gateway "$GATEWAY_NAME" \
    -o jsonpath='{.status.conditions[?(@.type=="Programmed")].status}' 2>/dev/null)" == True ]] || return 1
  kubectl -n "$GATEWAY_NS" get svc -l "gateway.networking.k8s.io/gateway-name=$GATEWAY_NAME" -o json 2>/dev/null |
    python3 -I -c '
import json, sys
name, ports = sys.argv[1], {int(p) for p in sys.argv[2:]}
try:
    items = json.load(sys.stdin).get("items") or []
except ValueError:
    items = []
ok = any(i["metadata"]["name"] == name and ports <= {p.get("port") for p in i["spec"].get("ports") or []} for i in items)
sys.exit(0 if ok else 1)
' "${GW_HOST%%.*}" "$AINT_PORT" "$ALLM_PORT" "$GW_OPERATOR_PORT"
}

# _gw_same <manifest-producing-function>: the live objects equal the manifest (kubectl diff exits 0).
_gw_same() { "$1" | "${_GW_DIFF[@]}" >/dev/null 2>&1; }

c_apply() {
  _gw_namespaces
  _gw_gatewayapi
  _gw_release agentgateway-crds agentgateway-crds
  _gw_release agentgateway agentgateway --set controller.replicaCount="$AGENTGATEWAY_CONTROLLER_REPLICAS"
  _gw_ca
  _gw_gateway
  _gw_routes_manifest | "${_GW_APPLY[@]}" >/dev/null
  _gw_policy_manifest | "${_GW_APPLY[@]}" >/dev/null
  say "gateway: ready"
}

# c_ready: one chain, so the first check that fails is the answer on any bash (errexit skips a failed [[ ]] in 3.2).
c_ready() {
  _gw_gatewayapi_ok &&
    _gw_release_ok agentgateway-crds agentgateway-crds &&
    _gw_release_ok agentgateway agentgateway &&
    [[ "$(kubectl -n "$GATEWAY_NS" get deploy agentgateway -o jsonpath='{.spec.replicas} {.status.readyReplicas}' 2>/dev/null)" == "$AGENTGATEWAY_CONTROLLER_REPLICAS $AGENTGATEWAY_CONTROLLER_REPLICAS" ]] &&
    _gw_ca_ok &&
    _gw_gateway_ok &&
    _gw_same _gw_routes_manifest &&
    _gw_same _gw_policy_manifest
}

# The cluster is the platform's: this removes what the component installed. Gateway API CRDs and the namespaces stay
# (other components' objects live there).
c_delete() {
  _gw_policy_manifest 2>/dev/null | kubectl delete --ignore-not-found -f - >/dev/null 2>&1 || true
  _gw_routes_manifest | kubectl delete --ignore-not-found -f - >/dev/null 2>&1 || true
  kubectl -n "$GATEWAY_NS" delete gateway "$GATEWAY_NAME" --ignore-not-found >/dev/null
  kubectl -n "$GATEWAY_NS" delete configmap "$CA_CONFIGMAP" --ignore-not-found >/dev/null
  kubectl -n "$LLM_ROUTE_NS" delete configmap "$CA_CONFIGMAP" --ignore-not-found >/dev/null
  helm uninstall agentgateway --namespace "$GATEWAY_NS" --ignore-not-found --wait >/dev/null 2>&1 || true
  helm uninstall agentgateway-crds --namespace "$GATEWAY_NS" --ignore-not-found --wait >/dev/null 2>&1 || true
}
