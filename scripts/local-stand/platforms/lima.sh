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

# Platform "lima": one Lima VM ($STAND_VM, vz, nested virtualisation) with docker, kubectl, helm and Go, and a kind
# cluster inside it (platforms/lib/kind.sh). The verbs and capabilities are in platforms/CONTRACT.md. Sourced by
# `stand`; every verb only prints what it would do when STAND_PRINT=1. Every limactl call names $STAND_VM: the stand
# never lists, stops or deletes another VM.
#
# The two state locations:
#   STAND_STATE_DIR   tooling-environment state, here INSIDE the VM (default /var/lib/codemie-local-stand, mode 700):
#                     secrets/, the superadmin password, WORKER_IMAGE, the stand's kubeconfig, synced sources (src/).
#                     Never copied to the host.
#   $STAND_HOME/state host state (e.g. routers.env written by `doctor`, read by `bootstrap` on the host).
#   $STAND_HOME/lima-backend-port  the BACKEND_PORT lima.yaml forwarded when the VM was created (fixed from then on).
#
# Port forwarding: lima.yaml (rendered into $STAND_HOME/lima.yaml before `limactl create`, because BACKEND_PORT is
# substituted) forwards only guest 127.0.0.1:$BACKEND_PORT to the Mac's 127.0.0.1:$BACKEND_PORT and ignores every other
# guest port. platform_forward therefore runs `kubectl port-forward --address 127.0.0.1` INSIDE the VM (the kubeconfig
# lives there) on that port, supervised by a restart loop on the host.

: "${STAND_VM:=codemie-local-stand}"
: "${STAND_CPUS:=8}"
: "${STAND_MEMORY_GIB:=24}"
: "${STAND_DISK_GIB:=120}"
: "${STAND_STATE_DIR:=/var/lib/codemie-local-stand}"
: "${CLUSTER_ARCH:=arm64}" # lima.yaml is aarch64 only
: "${KIND_CLUSTER_NAME:=$STAND_VM}"
: "${LIMA_START_TIMEOUT:=1800}"
: "${LIMA_STATUS_TIMEOUT:=30}"
: "${LIMA_FORWARD_RESTART_DELAY:=2}"
# 1: move lima0's default route above eth0's metric so downloads leave through Lima's usernet; 0: leave the routes.
: "${STAND_PREFER_USERNET:=1}"

LIMA_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/kind.sh
source "$LIMA_DIR/lib/kind.sh"

# --- seam: the only places limactl runs a script --------------------------------------------------------------

# _lima_sh: the script on stdin runs in bash inside the VM. With STAND_PRINT=1 the command and script are printed.
_lima_sh() {
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf "+ limactl shell %s bash -s <<'SCRIPT'\n" "$STAND_VM"
    cat
    printf 'SCRIPT\n'
    return 0
  fi
  limactl shell "$STAND_VM" bash -s
}

# _lima_exec_env: the exports of the exec contract (design "(b)").
_lima_exec_env() {
  printf 'export STAND_STATE_DIR=%q\n' "$STAND_STATE_DIR"
  printf 'export KUBECONFIG=%q\n' "$STAND_STATE_DIR/kubeconfig"
  printf 'export REGISTRY=%q\n' "$(kind_registry)"
  printf 'export CLUSTER_ARCH=%q\n' "$CLUSTER_ARCH"
  printf 'export SUBSTRATE_INSTALL_ENV=%q\n' "$(kind_install_env)"
  printf 'export GODEBUG=tlsmlkem=0\n'
  # shellcheck disable=SC2016 # expands in the VM
  printf '%s\n' 'export PATH="$PATH:/usr/local/go/bin:$HOME/go/bin"'
}

# _lima_vm_status: the VM's Lima status (Running, Stopped, ...); empty when it does not exist.
_lima_vm_status() {
  limactl list --format '{{.Status}}' "$STAND_VM" 2>/dev/null | head -n 1 || true
}

_lima_cluster_answers() { kind_status_script | platform_exec >/dev/null 2>&1; }

# --- capabilities record --------------------------------------------------------------------------------------

# _lima_record: read "<name> <result> [detail]" lines on stdin and write them to $STAND_HOME/capabilities as
# "<name> <result> <unix time> [detail]", replacing an older line of the same name.
_lima_record() {
  local f="$STAND_HOME/capabilities" now name result detail tmp
  mkdir -p "$STAND_HOME"
  now=$(date +%s)
  tmp="$f.tmp.$$"
  if [[ -f "$f" ]]; then cp "$f" "$tmp"; else : >"$tmp"; fi
  while read -r name result detail; do
    [[ -n "$name" && -n "$result" ]] || continue
    awk -v n="$name" '$1 != n' "$tmp" >"$tmp.2"
    mv "$tmp.2" "$tmp"
    printf '%s %s %s%s\n' "$name" "$result" "$now" "${detail:+ $detail}" >>"$tmp"
  done
  mv "$tmp" "$f"
}

# _lima_cap <name> <field 2..>: a field of the recorded capability line (2 result, 3 time, 4 first detail word).
_lima_cap() {
  [[ -f "$STAND_HOME/capabilities" ]] || return 0
  awk -v n="$1" -v i="$2" '$1 == n { print $i; exit }' "$STAND_HOME/capabilities"
}

# --- VM provisioning (ported from the S0 stand's vm step) -----------------------------------------------------

_lima_port_file() { printf '%s/lima-backend-port' "$STAND_HOME"; }

# _lima_check_port: lima.yaml's port forward is fixed when the VM is created, so an existing VM forwards only the
# BACKEND_PORT it was created with; another one would never reach the Mac.
_lima_check_port() {
  local recorded
  recorded=$(cat "$(_lima_port_file)" 2>/dev/null || true)
  [[ -z "$recorded" || "$recorded" == "$BACKEND_PORT" ]] ||
    die "lima: VM $STAND_VM forwards port $recorded to the Mac (the BACKEND_PORT it was created with), not BACKEND_PORT=$BACKEND_PORT; set BACKEND_PORT=$recorded, or recreate the VM: codeminion-stand down, then codeminion-stand up"
}

_lima_render_yaml() {
  mkdir -p "$STAND_HOME"
  render_manifest "$LIMA_DIR/lima.yaml" >"$STAND_HOME/lima.yaml.tmp"
  mv "$STAND_HOME/lima.yaml.tmp" "$STAND_HOME/lima.yaml"
}

# _lima_provision_script: after `limactl start`: the provision scripts finished, the state dir (700, the VM user's),
# the default route via usernet, shmem transparent huge pages (microVM guest RAM), /dev/kvm present.
_lima_provision_script() {
  cat <<SCRIPT
set -eu
STATE=$(printf '%q' "$STAND_STATE_DIR") PREFER_USERNET=$STAND_PREFER_USERNET
SCRIPT
  cat <<'SCRIPT'
sudo cloud-init status --wait >/dev/null 2>&1 || true
sudo mkdir -p "$STATE"
sudo chown "$(id -u):$(id -g)" "$STATE"
chmod 700 "$STATE"
if [ "$PREFER_USERNET" = 1 ]; then
  # Long GitHub transfers over vzNAT (lima0) die midway; over Lima's usernet (eth0) they succeed. lima0 keeps its
  # route at a metric above eth0's (a networkd drop-in keeps it across DHCP renewals).
  sudo mkdir -p /etc/systemd/network/10-netplan-lima0.network.d
  printf '[DHCPv4]\nRouteMetric=300\n' | sudo tee /etc/systemd/network/10-netplan-lima0.network.d/50-stand-metric.conf >/dev/null
  sudo networkctl reload
  field() { awk -v k="$1" '{ for (i = 1; i < NF; i++) if ($i == k) { print $(i + 1); exit } }'; }
  eth0=$(ip -4 route show default dev eth0 | head -n 1)
  if [ -n "$eth0" ]; then
    eth0_metric=$(printf '%s\n' "$eth0" | field metric)
    eth0_metric=${eth0_metric:-0}
    ip -4 route show default dev lima0 | while read -r line; do
      gw=$(printf '%s\n' "$line" | field via)
      metric=$(printf '%s\n' "$line" | field metric)
      metric=${metric:-0}
      [ -n "$gw" ] && [ "$metric" -le "$eth0_metric" ] || continue
      new=$((eth0_metric + 100))
      [ "$new" -ge 300 ] || new=300
      sudo ip route replace default via "$gw" dev lima0 metric "$new"
      sudo ip route del default via "$gw" dev lima0 metric "$metric"
    done
  fi
fi
printf 'w /sys/kernel/mm/transparent_hugepage/shmem_enabled - - - - advise\n' |
  sudo tee /etc/tmpfiles.d/50-stand-shmem-thp.conf >/dev/null
echo advise | sudo tee /sys/kernel/mm/transparent_hugepage/shmem_enabled >/dev/null
test -c /dev/kvm || { echo "/dev/kvm missing in the VM: nested virtualisation not available" >&2; exit 1; }
SCRIPT
}

# --- verbs ----------------------------------------------------------------------------------------------------

platform_doctor() {
  local bad=0 v os
  if ! command -v limactl >/dev/null 2>&1; then
    printf 'platform: limactl not found; fix: brew install lima\n'
    bad=1
  else
    v=$(limactl --version 2>/dev/null | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p')
    if [[ -n "$v" && "${v%%.*}" -lt 1 ]]; then
      printf 'platform: limactl %s is too old (nested virtualisation needs Lima 1.0+); fix: brew upgrade lima\n' "$v"
      bad=1
    fi
  fi
  if [[ "$(uname -s)" != Darwin ]]; then
    printf 'platform: the lima platform needs macOS on Apple silicon; fix: run the stand on a Mac\n'
    bad=1
  else
    if [[ "$(uname -m)" != arm64 ]]; then
      printf 'platform: %s host; fix: the VM image is aarch64, use an Apple silicon Mac\n' "$(uname -m)"
      bad=1
    fi
    os=$(sw_vers -productVersion 2>/dev/null || echo 0)
    if [[ "${os%%.*}" -lt 15 ]]; then
      printf 'platform: macOS %s; fix: upgrade to macOS 15+ (nested virtualisation for /dev/kvm)\n' "$os"
      bad=1
    fi
  fi
  return "$bad"
}

_lima_up_print() {
  printf '+ render %s > %s\n' "$LIMA_DIR/lima.yaml" "$STAND_HOME/lima.yaml"
  printf '# when the VM is absent:\n'
  printf '+ limactl create --name=%s --tty=false --cpus %s --memory %s --disk %s %s\n' "$STAND_VM" \
    "$STAND_CPUS" "$STAND_MEMORY_GIB" "$STAND_DISK_GIB" "$STAND_HOME/lima.yaml"
  printf '# when the VM is not running:\n'
  printf '+ limactl start --tty=false --timeout %ss %s\n' "$LIMA_START_TIMEOUT" "$STAND_VM"
  _lima_provision_script | _lima_sh
  kind_cluster_script | platform_exec
  kind_capabilities_script | platform_exec
  printf '# when the cluster was created or changed:\n'
  kind_netcheck_script | platform_exec
  printf '+ record capabilities in %s\n' "$STAND_HOME/capabilities"
}

platform_up() {
  local st out id created=0 name result detail failed=
  if [[ "$STAND_PRINT" == 1 ]]; then
    _lima_up_print
    return 0
  fi
  need limactl
  st=$(_lima_vm_status)
  if [[ -z "$st" ]]; then
    say "lima: create VM $STAND_VM"
    _lima_render_yaml
    limactl create --name="$STAND_VM" --tty=false --cpus "$STAND_CPUS" --memory "$STAND_MEMORY_GIB" \
      --disk "$STAND_DISK_GIB" "$STAND_HOME/lima.yaml" || die "lima: limactl create $STAND_VM failed"
    printf '%s\n' "$BACKEND_PORT" >"$(_lima_port_file)"
  else
    _lima_check_port
  fi
  if [[ "$st" != Running ]]; then
    say "lima: start VM $STAND_VM (first start provisions it)"
    limactl start --tty=false --timeout "${LIMA_START_TIMEOUT}s" "$STAND_VM" ||
      die "lima: limactl start $STAND_VM failed"
  fi
  _lima_provision_script | _lima_sh || die "lima: provisioning VM $STAND_VM failed"
  say "lima: cluster $KIND_CLUSTER_NAME"
  out=$(kind_cluster_script | platform_exec) || die "lima: cluster $KIND_CLUSTER_NAME could not be created"
  [[ "$out" == *cluster-created* ]] && created=1
  id=$(printf '%s\n' "$out" | sed -n 's/^cluster-id //p' | tail -n 1)
  if [[ "$id" != "$(_lima_cap cluster 4)" ]]; then created=1; fi
  { kind_capabilities_script | platform_exec || true; } | _lima_record
  printf 'cluster ok %s\n' "${id:-unknown}" | _lima_record
  # The NetworkPolicy probe runs only when the cluster was created or changed (or has no passing record).
  if ((created)) || [[ "$(_lima_cap networkpolicy 2)" != ok ]]; then
    say "lima: NetworkPolicy probe"
    { kind_netcheck_script | platform_exec || true; } | { grep '^networkpolicy ' || true; } | tail -n 1 | _lima_record
  fi
  while read -r name result _ detail; do
    [[ "$result" == ok ]] || failed="$failed; $name: ${detail:-no detail}"
  done <"$STAND_HOME/capabilities"
  for name in kubernetes podcertificate clustertrustbundle kvm registry kubeconfig networkpolicy; do
    [[ -n "$(_lima_cap "$name" 2)" ]] || failed="$failed; $name: not checked"
  done
  [[ -z "$failed" ]] || die "lima: capabilities do not hold${failed#;}. Records: $STAND_HOME/capabilities; to recreate the VM and cluster: codeminion-stand down, then codeminion-stand up"
  say "lima: VM $STAND_VM and cluster $KIND_CLUSTER_NAME ready"
}

platform_status() {
  local st
  if ! command -v limactl >/dev/null 2>&1; then
    printf 'broken: limactl not installed\n'
    return 0
  fi
  st=$(_lima_vm_status)
  case "$st" in
    "") printf 'absent\n' ;;
    Stopped) printf 'stopped\n' ;;
    Running)
      if STAND_PRINT=0 bounded "$LIMA_STATUS_TIMEOUT" _lima_cluster_answers 2>/dev/null; then
        printf 'ready\n'
      else
        printf 'broken: VM running, cluster %s not answering\n' "$KIND_CLUSTER_NAME"
      fi
      ;;
    *) printf 'broken: VM status %s\n' "$st" ;;
  esac
}

platform_down() {
  local answer=
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf '+ limactl delete --force %s\n' "$STAND_VM"
    printf '+ rm -f %s %s %s\n' "$STAND_HOME/capabilities" "$STAND_HOME/lima.yaml" "$(_lima_port_file)"
    return 0
  fi
  if ! command -v limactl >/dev/null 2>&1 || [[ -z "$(_lima_vm_status)" ]]; then
    say "lima: VM $STAND_VM absent"
    rm -f "$STAND_HOME/capabilities" "$(_lima_port_file)"
    return 0
  fi
  if [[ "${STAND_YES:-0}" != 1 ]]; then
    if [[ -t 0 ]]; then
      printf 'Delete VM %s (its cluster and every secret in it)? [y/N] ' "$STAND_VM" >&2
      read -r answer || answer=
    fi
    case "$answer" in
      y | Y | yes | YES) ;;
      *) die "VM $STAND_VM not deleted; re-run with STAND_YES=1 to delete it without asking" ;;
    esac
  fi
  say "lima: delete VM $STAND_VM"
  limactl delete --force "$STAND_VM" || die "lima: limactl delete $STAND_VM failed"
  rm -f "$STAND_HOME/capabilities" "$STAND_HOME/lima.yaml" "$(_lima_port_file)"
}

# platform_exec: the bash script on stdin runs in the VM with the contract's environment.
platform_exec() {
  { _lima_exec_env; cat; } | _lima_sh
}

# platform_sync <host-dir> <name>: the directory's working-tree content (not a `git archive` of HEAD: a component's
# uncommitted edits count in its input hash, so they must reach the VM too; .git is left out) replaces
# $STAND_STATE_DIR/src/<name>.
platform_sync() {
  local dir=$1 name=$2 dst script
  [[ -d "$dir" ]] || die "platform_sync: no directory $dir"
  [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "platform_sync: bad name '$name'"
  dst="$STAND_STATE_DIR/src/$name"
  script=$(printf 'set -e; d=%q; rm -rf "$d.new"; mkdir -p "$d.new"; tar -xf - -C "$d.new"; rm -rf "$d"; mv "$d.new" "$d"' "$dst")
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf '+ tar -C %s -cf - . | limactl shell %s sh -c %q\n' "$dir" "$STAND_VM" "$script"
    return 0
  fi
  COPYFILE_DISABLE=1 tar -C "$dir" --exclude=.git -cf - . | limactl shell "$STAND_VM" sh -c "$script" ||
    die "platform_sync: copying $dir to $dst in VM $STAND_VM failed"
}

# platform_fetch <state-path> <host-path>: a file of the state dir (relative to it, or absolute under it) written to
# the host with mode 0600; the content goes from limactl straight into the file, never through a terminal.
platform_fetch() {
  local src=$1 dst=$2 tmp
  [[ "$src" == /* ]] || src="$STAND_STATE_DIR/$src"
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf '+ limactl shell %s bash -s (cat %s) > %s (mode 600)\n' "$STAND_VM" "$src" "$dst"
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  tmp="$dst.tmp.$$"
  if ! (umask 077 && printf 'cat -- %q\n' "$src" | limactl shell "$STAND_VM" bash -s >"$tmp"); then
    rm -f "$tmp"
    die "platform_fetch: cannot read $src in VM $STAND_VM"
  fi
  chmod 600 "$tmp"
  mv "$tmp" "$dst"
}

# _lima_forward_loop <script>: run the port-forward script in the VM; restart it whenever it ends (pod replaced,
# VM restarted, connection lost) until this loop is stopped.
_lima_forward_loop() {
  trap 'exit 0' TERM INT
  while :; do
    printf '%s\n' "$1" | limactl shell "$STAND_VM" bash -s || true
    sleep "$LIMA_FORWARD_RESTART_DELAY"
  done
}

# platform_forward <ns> <svc> <port> <host-port>
platform_forward() {
  local ns=$1 svc=$2 port=$3 hport=$4 pidf pid cmd script
  pidf="$STAND_HOME/pids/forward-$hport.pid"
  cmd="kubectl port-forward --address 127.0.0.1 -n $ns svc/$svc $hport:$port"
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf '+ supervise (restart loop, pid in %s): limactl shell %s bash -s: %s\n' "$pidf" "$STAND_VM" "$cmd"
    return 0
  fi
  mkdir -p "$STAND_HOME/pids" "$STAND_HOME/logs"
  pid=$(cat "$pidf" 2>/dev/null || true)
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  script="$(_lima_exec_env)
pkill -f $(printf '%q' "kubectl port-forward --address 127.0.0.1 -n $ns svc/$svc $hport:") || true
exec $cmd"
  _lima_forward_loop "$script" </dev/null >>"$STAND_HOME/logs/forward-$hport.log" 2>&1 &
  printf '%s\n' "$!" >"$pidf"
  say "forward: 127.0.0.1:$hport -> $ns/svc/$svc:$port"
}

platform_stop_forwards() {
  local f pid
  if [[ "$STAND_PRINT" == 1 ]]; then
    printf '+ stop the forwards of %s\n' "$STAND_HOME/pids/forward-*.pid"
    return 0
  fi
  for f in "$STAND_HOME"/pids/forward-*.pid; do
    [[ -f "$f" ]] || continue
    pid=$(cat "$f" 2>/dev/null || true)
    [[ -z "$pid" ]] || _kill_tree "$pid"
    rm -f "$f"
  done
  if command -v limactl >/dev/null 2>&1 && [[ "$(_lima_vm_status)" == Running ]]; then
    printf '%s\n' "pkill -f 'kubectl port-forward --address 127.0.0.1' || true" | _lima_sh >/dev/null 2>&1 || true
  fi
}
