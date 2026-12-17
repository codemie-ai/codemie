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

# Strict manifest renderer (envsubst is not on macOS). Sourced by the entrypoint.

# render_manifest <file>: print the manifest template with every ${NAME} replaced by the value of the shell
# variable NAME (names.env + every component's defaults.env + exported state values such as WORKER_IMAGE; a set
# but empty variable is a valid value). `$${` is a literal `${` (shell inside a ConfigMap). A ${NAME} naming an
# unset variable fails the render naming the file and every such NAME; nothing is written to stdout in that
# case, so nothing reaches kubectl half-rendered. A value is inserted once, never expanded again.
render_manifest() {
  local _rm_f=${1:-} _rm_rest _rm_out="" _rm_name _rm_missing=""
  local _rm_re='\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)\}'
  [[ -n "$_rm_f" && -r "$_rm_f" ]] || die "render_manifest: cannot read '$_rm_f'"
  _rm_rest=$(<"$_rm_f") || die "render_manifest: cannot read $_rm_f"
  while [[ "$_rm_rest" =~ $_rm_re ]]; do
    _rm_out+=${_rm_rest%%"${BASH_REMATCH[0]}"*}
    _rm_rest=${_rm_rest#*"${BASH_REMATCH[0]}"}
    _rm_name=${BASH_REMATCH[1]}
    if [[ -z "$_rm_name" ]]; then
      _rm_out+='${'
    elif [[ -n "${!_rm_name+x}" ]]; then
      _rm_out+=${!_rm_name}
    else
      case " $_rm_missing " in
        *" $_rm_name "*) ;;
        *) _rm_missing+=${_rm_missing:+ }$_rm_name ;;
      esac
    fi
  done
  _rm_out+=$_rm_rest
  [[ -z "$_rm_missing" ]] || die "render_manifest: $_rm_f names \${NAME} that is not set: $_rm_missing"
  printf '%s\n' "$_rm_out"
}
