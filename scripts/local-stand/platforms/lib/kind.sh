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

# What every kind-based platform shares. Sourced by a platform file on the host; every kind_*_script function only
# PRINTS a bash script, which the platform runs in its tooling environment (where docker, kind's nodes and the
# stand's kubeconfig live) with the exec environment of the contract (KUBECONFIG, STAND_STATE_DIR, REGISTRY, ...).
# The cluster's kubeconfig is $STAND_STATE_DIR/kubeconfig: KUBECONFIG points there before kind writes it, so no
# command of the stand reads or writes the tooling environment user's default kubeconfig.

: "${KIND_CLUSTER_NAME:=codemie-local-stand}"
: "${KIND_REGISTRY_PORT:=5001}"
: "${SUBSTRATE_REPO:=https://github.com/agent-substrate/substrate.git}"
: "${SUBSTRATE_TAG:=v1.0.0}"
# The Kubernetes minor versions the stand accepts. Substrate's own create-kind-cluster.sh takes the kind default node image
# (v1.37 at v1.0.0 time) and documents v1.36+, so the upper bound follows it; podCertificate needs 1.34+.
: "${K8S_MIN_VERSION:=1.34}"
: "${K8S_MAX_VERSION:=1.37}"
# The netcheck probe's image (agnhost: `netexec` serves, `connect` dials), pinned by digest.
: "${NETCHECK_IMAGE:=registry.k8s.io/e2e-test-images/agnhost:2.53@sha256:99c6b4bb4a1e1df3f0b3752168c89358794d02258ebebc26bf21c29399011a85}"
: "${KIND_DOWNLOAD_TIMEOUT:=600}"
: "${KIND_PROBE_TIMEOUT:=120}"

kind_registry() { printf 'localhost:%s' "$KIND_REGISTRY_PORT"; }

# kind_install_env: SUBSTRATE_INSTALL_ENV for kind, the KEY=value lines the substrate component exports to
# Substrate's installer.
kind_install_env() {
  printf 'ATE_INSTALL_KIND=true\nKIND_CLUSTER_NAME=%s\nKO_DOCKER_REPO=%s' "$KIND_CLUSTER_NAME" "$(kind_registry)"
}

# kind_cluster_script: the substrate checkout at SUBSTRATE_TAG (for hack/create-kind-cluster.sh), the cluster with its
# registry when absent, the tlsmlkem drop-in on every node, the private kubeconfig. Prints "cluster-created" when it
# created the cluster and, last, "cluster-id <control-plane container id>" (a new id means a changed cluster).
kind_cluster_script() {
  cat <<SCRIPT
set -eu
export PATH="\$PATH:/usr/local/go/bin:\$HOME/go/bin"
export GODEBUG=tlsmlkem=0 ATE_INSTALL_KIND=true
SRC="\$STAND_STATE_DIR/substrate" LABEL='io.x-k8s.kind.cluster=$KIND_CLUSTER_NAME'
REPO='$SUBSTRATE_REPO' TAG='$SUBSTRATE_TAG' LIMIT=$KIND_DOWNLOAD_TIMEOUT
CLUSTER='$KIND_CLUSTER_NAME' REGISTRY_PORT='$KIND_REGISTRY_PORT'
SCRIPT
  cat <<'SCRIPT'
umask 077
if [ "$(git -C "$SRC" describe --tags 2>/dev/null)" != "$TAG" ]; then
  start=$SECONDS delay=1
  while :; do
    rm -rf "$SRC"
    if git clone --depth 1 --branch "$TAG" "$REPO" "$SRC"; then break; fi
    if [ $((SECONDS - start + delay)) -ge "$LIMIT" ]; then
      echo "git clone of $REPO at $TAG failed after ${LIMIT}s" >&2
      exit 1
    fi
    sleep $delay
    delay=$((delay * 2))
    [ $delay -le 15 ] || delay=15
  done
fi
if [ -z "$(docker ps -aq --filter "label=$LABEL")" ]; then
  (cd "$SRC" && KIND_CLUSTER_NAME="$CLUSTER" KIND_REGISTRY_PORT="$REGISTRY_PORT" hack/create-kind-cluster.sh) >&2
  echo cluster-created
fi
for n in $(docker ps --filter "label=$LABEL" --format '{{.Names}}'); do
  docker exec "$n" grep -qs tlsmlkem=0 /etc/systemd/system/containerd.service.d/godebug.conf && continue
  docker exec "$n" bash -c 'mkdir -p /etc/systemd/system/containerd.service.d; printf "[Service]\nEnvironment=GODEBUG=tlsmlkem=0\n" > /etc/systemd/system/containerd.service.d/godebug.conf; systemctl daemon-reload; systemctl restart containerd'
done
if [ ! -s "$KUBECONFIG" ] && command -v kind >/dev/null 2>&1; then
  kind get kubeconfig --name "$CLUSTER" >"$KUBECONFIG"
fi
[ ! -f "$KUBECONFIG" ] || chmod 600 "$KUBECONFIG"
echo "cluster-id $(docker ps -aq --no-trunc --filter "label=$LABEL" --filter 'label=io.x-k8s.kind.role=control-plane' | head -n 1)"
SCRIPT
}

# kind_capabilities_script: one line "<name> <ok|fail> <detail>" per capability of design "(b)" except the
# NetworkPolicy probe (kind_netcheck_script). Reads only.
kind_capabilities_script() {
  cat <<SCRIPT
CLUSTER='$KIND_CLUSTER_NAME' REGISTRY_PORT='$KIND_REGISTRY_PORT' MIN='$K8S_MIN_VERSION' MAX='$K8S_MAX_VERSION'
SCRIPT
  cat <<'SCRIPT'
LABEL="io.x-k8s.kind.cluster=$CLUSTER"
minor() { printf '%s' "$1" | sed -n 's/^v\{0,1\}1\.\([0-9]*\).*/\1/p'; }
v=$(kubectl version -o json 2>/dev/null | jq -r '.serverVersion.gitVersion // empty' 2>/dev/null || true)
m=$(minor "$v")
if [ -z "$m" ]; then
  echo "kubernetes fail no answer from the API server"
elif [ "$m" -lt "$(minor "$MIN")" ] || [ "$m" -gt "$(minor "$MAX")" ]; then
  echo "kubernetes fail $v outside $MIN..$MAX"
else
  echo "kubernetes ok $v"
fi
res=$(kubectl api-resources --api-group=certificates.k8s.io -o name 2>/dev/null || true)
case "$res" in
  *podcertificaterequests.certificates.k8s.io*) echo "podcertificate ok" ;;
  *) echo "podcertificate fail podCertificate API (podcertificaterequests) not served" ;;
esac
case "$res" in
  *clustertrustbundles.certificates.k8s.io*) echo "clustertrustbundle ok" ;;
  *) echo "clustertrustbundle fail ClusterTrustBundle API not served" ;;
esac
nokvm=
test -c /dev/kvm || nokvm="tooling environment"
for n in $(docker ps --filter "label=$LABEL" --format '{{.Names}}'); do
  docker exec "$n" test -c /dev/kvm || nokvm="$nokvm${nokvm:+, }node $n"
done
if [ -z "$nokvm" ]; then echo "kvm ok"; else echo "kvm fail /dev/kvm missing on $nokvm"; fi
if [ "$(docker inspect -f '{{.State.Running}}' kind-registry 2>/dev/null)" = true ] &&
  curl -fsS -o /dev/null "http://localhost:$REGISTRY_PORT/v2/"; then
  echo "registry ok localhost:$REGISTRY_PORT"
else
  echo "registry fail localhost:$REGISTRY_PORT not answering"
fi
if [ ! -s "$KUBECONFIG" ]; then
  echo "kubeconfig fail $KUBECONFIG missing"
elif [ "$(stat -c %a "$KUBECONFIG")" != 600 ]; then
  echo "kubeconfig fail $KUBECONFIG mode $(stat -c %a "$KUBECONFIG"), want 600"
elif [ "$(kubectl config current-context 2>/dev/null)" != "kind-$CLUSTER" ]; then
  echo "kubeconfig fail current context is not kind-$CLUSTER"
else
  echo "kubeconfig ok $KUBECONFIG"
fi
SCRIPT
}

# kind_netcheck_script: the two-pod NetworkPolicy probe (ported from the S0 stand's runtime/netcheck, made self-contained
# so it runs before any component): a throwaway namespace with an agnhost server behind a NetworkPolicy that admits
# only pods labelled stand-netcheck/allowed=true; the labelled pod must connect, the unlabelled one must be refused
# (TIMEOUT or REFUSED). A trap deletes the namespace. Prints "networkpolicy <ok|fail> <detail>" as its last line.
kind_netcheck_script() {
  cat <<SCRIPT
IMG='$NETCHECK_IMAGE' LIMIT=$KIND_PROBE_TIMEOUT
SCRIPT
  cat <<'SCRIPT'
NS=stand-netcheck CONNECT=5
K=kubectl
result() { echo "networkpolicy $*"; exit 0; }
cleanup() { $K delete namespace "$NS" --ignore-not-found --wait=false >/dev/null 2>&1 || true; }
trap cleanup EXIT
timeout -k 10 "$LIMIT" $K delete namespace "$NS" --ignore-not-found >/dev/null 2>&1 || true
$K create namespace "$NS" >/dev/null || result fail cannot create namespace $NS
# The "default" ServiceAccount appears a moment after the namespace; a pod created before it is refused.
sa_deadline=$((SECONDS + 60))
until $K -n "$NS" get serviceaccount default >/dev/null 2>&1; do
  [ $SECONDS -lt $sa_deadline ] || result fail the default service account did not appear in $NS
  sleep 1
done
$K apply -n "$NS" -f - >/dev/null <<'YAML' || result fail cannot apply the probe NetworkPolicy
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: only-allowed
spec:
  podSelector:
    matchLabels:
      app: server
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              stand-netcheck/allowed: "true"
YAML
$K -n "$NS" run server --image="$IMG" --image-pull-policy=IfNotPresent --labels=app=server \
  -- netexec --http-port=8080 >/dev/null || result fail cannot start the server pod
$K -n "$NS" wait --for=condition=Ready pod/server --timeout="${LIMIT}s" >/dev/null 2>&1 ||
  result fail server pod not ready within ${LIMIT}s
ip=$($K -n "$NS" get pod server -o jsonpath='{.status.podIP}')
start() {
  $K -n "$NS" run "$1" --image="$IMG" --image-pull-policy=IfNotPresent --restart=Never --labels="$2" \
    -- connect "$ip:8080" --timeout="${CONNECT}s" >/dev/null
}
start allowed stand-netcheck/allowed=true || result fail cannot start the allowed pod
start refused app=client || result fail cannot start the refused pod
end=$((SECONDS + LIMIT))
finished() {
  while :; do
    p=$($K -n "$NS" get pod "$1" -o jsonpath='{.status.phase}' 2>/dev/null || true)
    case "$p" in Succeeded | Failed) echo "$p"; return 0 ;; esac
    [ "$SECONDS" -lt "$end" ] || { echo "phase-${p:-none}"; return 0; }
    sleep 1
  done
}
logs() { $K -n "$NS" logs "$1" 2>/dev/null | tail -n 3 | tr '\n' ' '; }
p=$(finished allowed)
[ "$p" = Succeeded ] || result fail the allowed pod cannot connect: $p $(logs allowed)
p=$(finished refused)
[ "$p" != Succeeded ] || result fail NetworkPolicy not enforced: the unlabelled pod connected
case "$(logs refused)" in
  *TIMEOUT* | *REFUSED*) result ok enforced ;;
  *) result fail inconclusive: the refused pod ended $p: $(logs refused) ;;
esac
SCRIPT
}

# kind_status_script: read-only; exits 0 when the cluster's API server answers /readyz.
kind_status_script() {
  printf '%s\n' 'kubectl get --raw=/readyz --request-timeout=10s >/dev/null 2>&1'
}
