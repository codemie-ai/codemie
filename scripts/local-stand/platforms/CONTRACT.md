# Platform contract

A platform is one file `platforms/<name>.sh`, sourced by `stand` (`STAND_PLATFORM`, default `lima`). It gives the
components a cluster and a tooling environment; components never name the platform (no `limactl`, `kind`,
`minikube` in a component). Source: `docs/local-stand/design.md`, section "(b) Platform adapter".

## State locations

- `STAND_STATE_DIR`: tooling-environment state. On Lima it is inside the VM (`/var/lib/codemie-local-stand`, mode 700);
  on a host-tooling platform it would be `$STAND_HOME/state` with mode 700. It holds `secrets/`, the superadmin
  password, `WORKER_IMAGE`, the stand's kubeconfig and the synced sources (`src/<name>`). Nothing in it is copied to
  the host.
- `$STAND_HOME/state`: host state, e.g. `routers.env` written by `doctor` and read by `bootstrap` on the host.
- `$STAND_HOME/capabilities`: capability records, one line `<name> <result> <unix-time> [detail]`, written by
  `platform_up`, read by `status`.
- `$STAND_HOME/pids/forward-<host-port>.pid`: the supervisor of a forward.

## Capabilities

`platform_up` checks them and records each in `$STAND_HOME/capabilities`; `doctor`/`status` report them:

| Name | Holds when |
| --- | --- |
| `kubernetes` | the API server's version is in the range `SUBSTRATE_TAG` supports (`K8S_MIN_VERSION..K8S_MAX_VERSION`) |
| `podcertificate` | the `podCertificate` projected-volume API (`podcertificaterequests.certificates.k8s.io`) is served |
| `clustertrustbundle` | the `ClusterTrustBundle` API is served |
| `kvm` | `/dev/kvm` exists in the tooling environment and on every node |
| `registry` | `REGISTRY` answers: the tooling environment pushes to it, the cluster pulls from it |
| `kubeconfig` | the stand's own kubeconfig (`$STAND_STATE_DIR/kubeconfig`, mode 600) selects the stand's cluster; the user's default kubeconfig is never read or changed |
| `networkpolicy` | the two-pod probe: an allowed pod connects, a refused one does not. Run only when the cluster was created or changed (or has no passing record) |
| `cluster` | informational: the cluster's identity, so a changed cluster re-runs the probe |

## Verbs

All idempotent. With `STAND_PRINT=1` every verb that changes something only prints what it would do.

| Verb | Contract |
| --- | --- |
| `platform_doctor` | host prerequisites; one line per problem with the fix; non-zero on any |
| `platform_up` | tooling environment and cluster exist and every capability holds |
| `platform_status` | one line: `ready`, `stopped`, `absent` or `broken: <why>`; never starts anything |
| `platform_down` | removes everything the platform made and nothing else (asks unless `STAND_YES=1`) |
| `platform_exec` | runs a bash script read from stdin in the tooling environment with `KUBECONFIG` (the stand's), `STAND_STATE_DIR`, `REGISTRY`, `CLUSTER_ARCH` and `SUBSTRATE_INSTALL_ENV` (opaque `KEY=value` lines the substrate component exports to Substrate's installer) set |
| `platform_sync <host-dir> <name>` | the directory's content is at `$STAND_STATE_DIR/src/<name>` in the tooling environment |
| `platform_fetch <state-path> <host-path>` | copies a file from the state dir to the host, written 0600, never through a terminal |
| `platform_forward <ns> <svc> <port> <host-port>` | the service answers on `127.0.0.1:<host-port>` on the host, supervised (restarted when the pod changes), pid recorded, until `platform_stop_forwards` |
| `platform_stop_forwards` | stops them |

## Lima (`lima.sh`)

One VM `STAND_VM` (`vz`, nested virtualisation, `mounts: []`) with docker, kubectl, helm and Go; a kind cluster inside
it through `lib/kind.sh` (Substrate's `hack/create-kind-cluster.sh` at `SUBSTRATE_TAG`, the registry on
`KIND_REGISTRY_PORT`, the tlsmlkem drop-in, `SUBSTRATE_INSTALL_ENV` = `ATE_INSTALL_KIND=true`, `KIND_CLUSTER_NAME`,
`KO_DOCKER_REPO`). Choices:

- `lima.yaml` is a template rendered with `render_manifest` into `$STAND_HOME/lima.yaml` before `limactl create`: it
  forwards only `BACKEND_PORT` (guest `127.0.0.1` to the Mac's `127.0.0.1`), then ignores every other guest port.
- `exec` is `limactl shell <vm> bash -s`.
- `sync` streams a tar of the directory's working tree (not `git archive` of `HEAD`, so uncommitted component edits,
  which count in the input hash, reach the VM); `.git` is left out.
- `forward` runs `kubectl port-forward --address 127.0.0.1` inside the VM (the kubeconfig is there) on the forwarded
  port, in a restart loop on the host whose pid is recorded.
