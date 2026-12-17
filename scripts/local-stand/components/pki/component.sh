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

# pki: every generated secret of the stand, made once in $STAND_STATE_DIR/secrets (directory 700, files 600) in the
# tooling environment, then synced to Secrets in every namespace that reads them:
#   db.password,
#   jwt-private.pem / jwt-public.pem,
#   e5-ca.{crt,key}, e5-server.{crt,key} (the backend's E5 listener), e5-client.{crt,key} (the gateway's client).
# A value reaches kubectl only as a file (--from-file) or on stdin, never as an argument, and is never printed: the
# only identification printed is an 8-hex fingerprint. c_delete removes the Secrets and keeps the files (the
# database volume keeps the password); the platform's `down` removes the state dir with everything else.

NEEDS=""
KIND=cluster
HOST_TOOLS=""
INPUTS="BACKEND_NS BACKEND_SERVICE E5_HOST GATEWAY_NS LLM_ROUTE_NS PKI_CERT_DAYS PKI_GATEWAY_CLIENT_CN
SECRET_BACKEND_DB SECRET_BACKEND_JWT SECRET_BACKEND_E5_LISTENER
SECRET_E5_GATEWAY_CLIENT"
DESTRUCTIVE_APPLY=0

_pki_dir() { printf '%s/secrets' "${STAND_STATE_DIR:?STAND_STATE_DIR is not set}"; }

# _pki_ssl <openssl args...>: openssl with its chatter hidden; on failure its message (never a secret) on stderr.
_pki_ssl() {
  local err
  if ! err=$(openssl "$@" 2>&1 >/dev/null); then
    printf 'pki: openssl %s failed: %s\n' "$1" "$err" >&2
    return 1
  fi
}

# _pki_rand <file>: 24 random bytes as hex, without a newline (a Secret keeps it), written once.
_pki_rand() {
  [[ -s "$1" ]] && return 0
  openssl rand -hex 24 | tr -d '\n' >"$1.tmp"
  mv "$1.tmp" "$1"
}

# _pki_leaf <name> <cn> <extensions>: a P-256 key and a certificate signed by the E5 CA, written once.
_pki_leaf() {
  local name=$1 cn=$2 ext=$3
  [[ -s "$name.crt" && -s "$name.key" ]] && return 0
  _pki_ssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout "$name.key" -out "$name.csr" -subj "/CN=$cn"
  printf '%b' "$ext" >"$name.ext"
  _pki_ssl x509 -req -in "$name.csr" -CA e5-ca.crt -CAkey e5-ca.key -CAcreateserial -days "$PKI_CERT_DAYS" \
    -extfile "$name.ext" -out "$name.crt.tmp"
  mv "$name.crt.tmp" "$name.crt"
  rm -f "$name.csr"
}

# _pki_fingerprint <file>: the first 8 hex digits of the file's sha256.
_pki_fingerprint() {
  openssl dgst -sha256 -r "$1" | cut -c1-8
}

_pki_generate() {
  umask 077
  mkdir -p "$(_pki_dir)"
  chmod 700 "$(_pki_dir)"
  cd "$(_pki_dir)" || return 1
  _pki_rand db.password
  if [[ ! -s jwt-private.pem || ! -s jwt-public.pem ]]; then
    _pki_ssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out jwt-private.pem.tmp
    _pki_ssl pkey -in jwt-private.pem.tmp -pubout -out jwt-public.pem
    mv jwt-private.pem.tmp jwt-private.pem
  fi
  # one stand CA signs the listener's server certificate and the gateway's client certificate; a new CA re-signs both
  if [[ ! -s e5-ca.crt || ! -s e5-ca.key ]]; then
    _pki_ssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout e5-ca.key -out e5-ca.crt.tmp \
      -days "$PKI_CERT_DAYS" -subj '/CN=codemie-stand-e5-ca' \
      -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
    mv e5-ca.crt.tmp e5-ca.crt
    rm -f e5-server.crt e5-client.crt
  fi
  _pki_leaf e5-server "$E5_HOST" "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:$E5_HOST,DNS:$BACKEND_SERVICE.$BACKEND_NS.svc,DNS:$BACKEND_SERVICE.$BACKEND_NS\n"
  _pki_leaf e5-client "$PKI_GATEWAY_CLIENT_CN" "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n"
  cat e5-server.crt e5-server.key >e5-server.bundle.pem
}

# _pki_namespaces: every namespace that reads a pki Secret, each once.
_pki_namespaces() {
  printf '%s\n' "$BACKEND_NS" "$GATEWAY_NS" "$LLM_ROUTE_NS" | awk '!seen[$0]++'
}

# _pki_client_namespaces: the namespaces of the gateway's client certificate (E5 on a-int, the A-llm route's backend).
_pki_client_namespaces() {
  printf '%s\n' "$GATEWAY_NS" "$LLM_ROUTE_NS" | awk '!seen[$0]++'
}

# _pki_put: apply the Secret manifest read from stdin.
_pki_put() { kubectl apply --server-side --force-conflicts -f - >/dev/null; }

c_apply() {
  local ns
  _pki_generate
  for ns in $(_pki_namespaces); do
    kubectl create namespace "$ns" --dry-run=client -o yaml | _pki_put
  done
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_DB" --from-file=password=db.password --dry-run=client -o yaml | _pki_put
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_JWT" --from-file=private.pem=jwt-private.pem --from-file=public.pem=jwt-public.pem --dry-run=client -o yaml | _pki_put
  kubectl -n "$BACKEND_NS" create secret generic "$SECRET_BACKEND_E5_LISTENER" --from-file=bundle.pem=e5-server.bundle.pem --from-file=client-ca.crt=e5-ca.crt --dry-run=client -o yaml | _pki_put
  for ns in $(_pki_client_namespaces); do
    kubectl -n "$ns" create secret generic "$SECRET_E5_GATEWAY_CLIENT" --type=kubernetes.io/tls --from-file=tls.crt=e5-client.crt --from-file=tls.key=e5-client.key --from-file=ca.crt=e5-ca.crt --dry-run=client -o yaml | _pki_put
  done
  say "pki: Secrets in place (E5 CA $(_pki_fingerprint e5-ca.crt), JWT key $(_pki_fingerprint jwt-public.pem); values never printed)"
}

c_ready() {
  local ns
  kubectl -n "$BACKEND_NS" get secret "$SECRET_BACKEND_DB" "$SECRET_BACKEND_JWT" \
    "$SECRET_BACKEND_E5_LISTENER" >/dev/null
  for ns in $(_pki_client_namespaces); do kubectl -n "$ns" get secret "$SECRET_E5_GATEWAY_CLIENT" >/dev/null; done
}

c_delete() {
  local ns
  kubectl -n "$BACKEND_NS" delete secret "$SECRET_BACKEND_DB" "$SECRET_BACKEND_JWT" \
    "$SECRET_BACKEND_E5_LISTENER" --ignore-not-found >/dev/null
  for ns in $(_pki_client_namespaces); do
    kubectl -n "$ns" delete secret "$SECRET_E5_GATEWAY_CLIENT" --ignore-not-found >/dev/null
  done
}
