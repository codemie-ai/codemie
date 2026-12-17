# Local stand with CodeMinions: design

Status: proposed (EPMCDME-17754), revised after architecture review AR-1..AR-10. Owner: backend repository.

## Problem

A CodeMie stand with CodeMinions needs three repositories (backend, UI, `codeminions-runtime`) and a platform that
runs sandboxes as microVMs (Agent Substrate on Kubernetes) behind an integration gateway (agentgateway). Today only
people who built the feature can bring one up. The S0/S1 stand scripts lived in `codeminions-runtime/deploy/stand`
(removed from the S1 branch in `61b1fdc`); they are tied to one Lima VM with kind inside it, the backend is deployed by
a separate `deploy.sh` with four manual sub-commands, and the UI is not covered at all.

Goal: anyone with an Apple-silicon Mac (M3 or newer) brings up the full stand (UI → backend → sandbox → agent turn)
with one command, and the tooling is layered so that a minikube or other Kubernetes adapter is one new file plus the
answers to the open questions below.

Non-goals: a production recipe; a minikube adapter now; the S0 acceptance suite (it stays in the runtime history; the
NetworkPolicy enforcement probe it held moves into the platform's capability check); a GitLab deployment in the default profile.

Relation to `docker-compose.yml`: compose runs the backend on the host without CodeMinions (PostgreSQL, Elasticsearch,
Keycloak, LiteLLM). The stand is the full CodeMinions stack. They share no ports and no state and can run at once.

## Why the backend runs inside the cluster

The Substrate router admits callers by SPIFFE id from a pod certificate (`podidentity.podcert.ate.dev`), and the
gateway's E5 extAuth calls the backend's internal listener in-cluster. A backend on the Mac has neither, so the backend
is a cluster workload on every platform. PostgreSQL runs next to it. The UI is a host process (Vite dev server) that
proxies `/api` to the backend through a forwarded port, so the UI needs no image.

The backend uses `RETRIEVAL_BACKEND=none` and `IDP_PROVIDER=local` (users and passwords in PostgreSQL). It forwards
model requests to the configured LiteLLM endpoint. A session starts without repositories (`repositories` defaults to
`[]`), so GitLab is optional.

## Where it lives

`scripts/local-stand/` in the backend repository, with `make codeminion-stand ARGS=<command>` as the entry. The backend is the hub
(it calls the sandbox, the UI calls it) and its deployment settings change with its code. To keep those two in step
(AR-9) the backend source defaults to the stand's own checkout at `main` (the ref carrying the
CodeMinions S1 routes; `load_config` sets both defaults for every command); when `BACKEND_REF` names another ref,
`doctor` checks every env name the backend manifest sets against `src/codemie/configs/` of that ref and names the
missing ones.

The runtime repository keeps owning the sandbox image (`make image`, `make image-smoke`) and the Substrate objects in
`deploy/substrate/` (WorkerPool, ActorTemplate, EgressPolicy, NetworkPolicies). The stand reads both from a runtime
checkout, so there is one source for each. The UI repository is used as is (`npm ci`, `vite`).

Ported from `deploy/stand` into the backend repository (stand-only, not product): `base.Dockerfile`,
the gateway and route manifests, `e5-extauth.yaml`, `budgets-config.yaml`, `lima.yaml`.

## Layers

```
            stand (entrypoint)    doctor | up | status | logs | info | down
                  │  config, dependency order, input hashes, lock, host processes, errors
      ┌───────────┴─────────────────────┐
 (a) components/                        (b) platforms/<name>.sh  (+ platforms/lib/kind.sh)
     names.env (every shared name)          capability contract + verbs:
     <name>/component.sh, manifests/        doctor, up, status, down, exec, sync,
     platform-neutral: kubectl, helm,       fetch, forward, stop_forwards
     docker, git, go in the tooling env     lima.sh now: Lima VM + kind + registry
```

### (a) Components: what the stand is made of

**Shared names.** `components/names.env` defines, once, every name more than one component uses: namespaces, service
accounts and SPIFFE ids, the gateway's host, listener ports and audiences, the backend's ports, the E5 host, Secret
names, `SUBSTRATE_TAG`, `AGENTGATEWAY_VERSION`, image repositories. A component's own `defaults.env` holds only its
private tunables. Every value is `: "${VAR:=default}"`, so the environment overrides it.

**Component directory** `components/<name>/`:

- `component.sh` declares `NEEDS` (components it depends on), `KIND` (`cluster` or `host`), `HOST_TOOLS`, `INPUTS`
  (variable names that form its input hash), `DESTRUCTIVE_APPLY` (1 when re-applying deletes live sessions), and the
  functions `c_apply` (idempotent), `c_ready` (a probe, exit 0 when it works), `c_delete`, and optionally `c_logs`
  (which workloads `logs` shows).
- `defaults.env`, `manifests/*.yaml`.

**Strict renderer.** Manifests are rendered with every variable of `names.env` plus the component's `defaults.env`.
An unknown `${NAME}` fails the render naming the file and variable; a literal `${` (shell inside a ConfigMap) is
written `$${`. Nothing reaches kubectl half-rendered.

**Order.** `up` orders components by `NEEDS` (topological sort); the profile only says which components are on.

**Two kinds:**

- **cluster**: `c_apply` runs as a script through the platform's `exec` verb, inside the tooling environment (contract
  below). A cluster component never calls `limactl`, `kind`, `minikube` or the host's docker; a test greps for it.
- **host**: runs on the Mac and reaches the cluster only through `forward` and `fetch`.

**Components of the default profile:**

| Component | Kind | Needs | Product |
| --- | --- | --- | --- |
| `pki` | cluster | — | every generated secret (database, JWT pair, E5 CA with server and gateway-client certs) made once in `$STAND_STATE_DIR/secrets` (mode 600) and synced to Secrets in every namespace that reads them |
| `substrate` | cluster | `pki` | Substrate at `SUBSTRATE_TAG` installed with the platform's `SUBSTRATE_INSTALL_ENV`; the Substrate demo pool (the WorkerPool's worker image comes from it, AR-8), exported as `WORKER_IMAGE` in the state dir; `kubectl ate`; router ingress allowlist with the backend's SPIFFE id; router NetworkPolicy. `DESTRUCTIVE_APPLY=1` |
| `gateway` | cluster | `pki` | Gateway API CRDs, agentgateway (helm), Gateway `integrations` with A-int and A-llm, route policies, E5 extAuth, gateway NetworkPolicy |
| `sandbox` | cluster | `substrate` | sandbox image from the runtime checkout (`make image`, then `make image-smoke`, then push; `IMAGE_VERSION` passed from the host), referred to by digest; atespace, WorkerPool, `session-host` ActorTemplate from `runtime/deploy/substrate/`. `DESTRUCTIVE_APPLY=1` (template replacement deletes actors) |
| `backend` | cluster | `pki`, `gateway`, `substrate` | base images for the cluster's architecture, backend image from `git archive` of `BACKEND_SRC@BACKEND_REF`, PostgreSQL, Deployment and Services. The backend applies its LiteLLM Secret and its superadmin Secret (`SUPERADMIN_EMAIL`, `SUPERADMIN_PASSWORD`) from the backend dotenv file. `CODEMINIONS_USER_LIVE_MAX` defaults to the pool's workers minus one |
| `bootstrap` | host | `backend` | through the backend forward: superadmin login (the superadmin of the backend dotenv file, the stand's only user), the projects, a CodeMinions-enabled project and the superadmin's grants. No credentials file: the UI login is the one in the dotenv file |
| `ui` | host | `backend` | Vite on `127.0.0.1:$UI_PORT --strictPort` proxying `/api` to the forwarded backend; `UI_MODE=in-place` (default: the person's own UI checkout, hot reload) or `worktree` (a detached worktree of `UI_SRC@UI_REF` under the stand home; no hot reload of the person's files) |

Opt-in components, chosen in a profile the same way:

| Component | Replaces / adds | Product |
| --- | --- | --- |
| `gitlab` | adds | GitLab CE, users and token, gateway route (profile `with-gitlab`) |

### (b) Platform adapter: where it runs

A platform is one file `platforms/<name>.sh`. It provides a cluster with these **capabilities**, which `platform_up`
checks and `doctor`/`status` report (AR-1):

- Kubernetes in the version range `SUBSTRATE_TAG` supports, with the pod-certificate (`podCertificate` projected
  volume) and `ClusterTrustBundle` APIs the backend's volumes use;
- `/dev/kvm` on the nodes;
- a network plugin that enforces NetworkPolicy, proved by a probe (two throwaway pods, one allowed and one refused; the
  S0 stand's `runtime/netcheck`);
- `REGISTRY`: the tooling environment pushes to it and the cluster pulls from it;
- a kubeconfig private to the stand (`$STAND_HOME/kubeconfig` or in the tooling environment); the stand never reads or
  changes `~/.kube/config`, so no command reaches another cluster.

And these **verbs** (all idempotent):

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

Secrets location by platform: on Lima the state dir is inside the VM; on a host-tooling platform it is
`$STAND_HOME/state` with mode 700.

**`platforms/lib/kind.sh`** holds what any kind-based platform shares: creating the cluster with Substrate's
`hack/create-kind-cluster.sh` at `SUBSTRATE_TAG` (from `names.env`), the registry, the tlsmlkem drop-in, and the
`SUBSTRATE_INSTALL_ENV` for kind (`ATE_INSTALL_KIND=true`, `KIND_CLUSTER_NAME`, `KO_DOCKER_REPO`).

**`platforms/lima.sh`** (now): one Lima VM (`vz`, nested virtualisation) with docker, kubectl, helm and Go, plus
`lib/kind.sh` inside it. `exec` is `limactl shell`. `sync` streams a `git archive` over `limactl shell`. Port
forwarding is explicit (AR-4): `lima.yaml` forwards only the backend forward's port to the Mac's `127.0.0.1` and
ignores every other guest port, so the VM's registry (5001) and anything else it listens on never claim a Mac port.

**`platforms/minikube.sh`** (later, not built): `minikube start` with a kvm-capable driver and a registry, `exec` on
the host with the stand's kubeconfig, its own `SUBSTRATE_INSTALL_ENV`. It rests on open questions 1 and 2.

### (c) Entrypoint

`scripts/local-stand/codeminion-stand <command>`:

| Command | Does |
| --- | --- |
| `doctor` | platform and component prerequisites, port availability (a port held by this stand's own recorded process is fine; any other holder is named), source checkouts, enterprise package source, host memory against the VM size plus running Lima VMs |
| `up [component...]` | `doctor`, `platform_up`, then components in `NEEDS` order: skip when `c_ready` and the input hash is unchanged, else `c_apply` and wait for `c_ready` within its deadline. A component with `DESTRUCTIVE_APPLY=1` that would re-apply asks first unless `STAND_YES=1`. Forwards and host processes start after their cluster components. Prints the UI URL and the credentials file path |
| `status` | platform line, capability lines, one line per component (`ready`, `changed`, `not ready`, `absent`), a `forwards:` line |
| `logs <component> [-f]` | cluster: `kubectl logs` of the workloads `c_logs` names; host: its log file |
| `info` | URLs, where the login is (the backend dotenv file), sources with resolved commits |
| `down [component...]` | no arguments: host processes, forwards, `platform_down`; with names: `c_delete` of those (backend deletes the actors before the E5 policy) |

`up` and `down` take an exclusive per-stand lock (`$STAND_HOME/lock`); a dead holder's lock is taken over.

**Input hash** (AR-5): `sha256` over the component directory, the values of its `INPUTS` with every git ref resolved
to its commit (and a dirty-tree marker for in-place sources), the external files it renders (runtime
`deploy/substrate/*`), and the hashes of the components it `NEEDS`. A changed dependency therefore re-applies its
dependants. Pushed images are referred to by digest.

Configuration comes from, in order: `names.env` and component defaults, the profile, `~/.codemie-local-stand/codeminion-stand.env`
(optional, host-only, may hold `BACKEND_ENV_FILE=` and paths, never committed), the environment.

Errors: every failure names the component, the step, what was last observed (pod phase, last log line, with secret
values never in the observed text) and the command that continues (`codeminion-stand up <component>`).

## Secrets

Nothing secret is committed or printed. `pki` generates them in the state dir and syncs Secrets. The host gets no secret file. The backend takes its settings from `BACKEND_ENV_FILE`, which defaults to `$BACKEND_SRC/.env`: the LiteLLM and superadmin keys go into their own Secrets, every other key into one `backend-env` Secret read as environment variables (the stand's own settings in the manifest win; `BACKEND_ENV_EXCLUDE` leaves names out, `BACKEND_ENV_PASSTHROUGH=0` turns it off). The UI login is that superadmin. The
`codemie-enterprise` package (the E5 listener needs it) is taken, in order, from `CODEMIE_ENTERPRISE_WHEEL`, the
host's Poetry cache for the version `pyproject.toml` pins (a pure-Python `py3-none-any` wheel), or Google credentials
in `GOOGLE_APPLICATION_CREDENTIALS` as a BuildKit secret; `doctor` says which it found.

## Ports and coexistence

Defaults avoid common developer ports: backend forward `28080`, UI `25173`; both bind `127.0.0.1` only. The Lima VM
is `codemie-local-stand` (`STAND_NAME`); the stand never touches another VM or cluster.

## Timings

First `up`: one to a few hours, bound by downloads and the Substrate build (to be measured). Second `up` on a running
stand: under a minute. `up` after a Mac restart: minutes.

## Open questions

1. Does Substrate's installer (`ate-setup deploy` at `SUBSTRATE_TAG`) install on a cluster kind did not create, and
   what does `hack/create-kind-cluster.sh` enable (pod-certificate feature gates, CNI)? Answer before minikube.
2. Does minikube, at the Kubernetes version Substrate needs, offer the pod-certificate and ClusterTrustBundle volume
   sources?
3. For the runtime owners: can `deploy/substrate/workerpool.yaml` take a `${WORKER_IMAGE}` placeholder, so the stand
   no longer needs the Substrate demo pool?
