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

# Component ordering of the local stand: a profile lists the enabled components (STAND_COMPONENTS), each
# components/<name>/component.sh declares NEEDS (components or roles) and optionally PROVIDES (a role). A NEEDS entry
# that is not an enabled component is a role and resolves to its single enabled provider. Bash 3.2 compatible.

# _profile_components <profile>: the enabled component names of a profile, in profile order.
_profile_components() {
  local profile=$1 file="${STAND_PROFILES_DIR:-$STAND_ROOT/profiles}/$1.env" list c
  [[ -f "$file" ]] || die "unknown profile '$profile': no $file"
  list=$(
    unset STAND_COMPONENTS
    # shellcheck disable=SC1090
    source "$file"
    printf '%s' "${STAND_COMPONENTS:-}"
  )
  for c in $list; do
    [[ -f "${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}/$c/component.sh" ]] ||
      die "profile '$profile' enables '$c', but there is no component directory for it"
  done
  printf '%s\n' "$list"
}

# _component_decl <name> <NEEDS|PROVIDES>: a component's declaration, read by sourcing component.sh in a subshell.
_component_decl() {
  (
    NEEDS= PROVIDES=
    # shellcheck disable=SC1090
    source "${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}/$1/component.sh"
    printf '%s' "${!2:-}"
  )
}

# _providers_of <role> <names...>: those of the named components that PROVIDE the role.
_providers_of() {
  local role=$1 c out=
  shift
  for c in "$@"; do
    [[ " $(_component_decl "$c" PROVIDES) " == *" $role "* ]] && out="$out $c"
  done
  printf '%s\n' "${out# }"
}

# _resolve_need <need> <component> <enabled...>: the enabled component a NEEDS entry stands for.
_resolve_need() {
  local need=$1 owner=$2 c providers available=
  shift 2
  for c in "$@"; do
    [[ "$c" == "$need" ]] && {
      printf '%s\n' "$need"
      return 0
    }
  done
  providers=$(_providers_of "$need" "$@")
  case "$providers" in
    "")
      for c in "${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}"/*/component.sh; do
        c=${c%/component.sh}
        c=${c##*/}
        [[ " $(_component_decl "$c" PROVIDES) " == *" $need "* ]] && available="$available $c"
      done
      if [[ -n "$available" ]]; then
        die "$owner needs role '$need': no enabled component provides it (available, not enabled:$available)"
      fi
      die "$owner needs '$need': it is neither an enabled component nor a role with an enabled provider"
      ;;
    *" "*) die "$owner needs role '$need': several enabled components provide it ($providers), exactly one is allowed" ;;
  esac
  printf '%s\n' "$providers"
}

# resolve_role <profile> <role>: the one enabled component that provides the role.
resolve_role() {
  local enabled
  enabled=$(_profile_components "$1") || exit 1
  # shellcheck disable=SC2086
  _resolve_need "$2" "profile '$1'" $enabled
}

# order_components <profile>: the enabled components, one per line, dependencies first (stable: independent
# components keep the profile's order). Fails on a cycle or an unresolvable NEEDS. Components on disk but not in the
# profile are never listed: see orphaned_components.
order_components() {
  local enabled names=() deps=() i n need dep emitted=" " progress ready remaining out=() cyc
  enabled=$(_profile_components "$1") || exit 1
  # shellcheck disable=SC2206
  names=($enabled)
  for n in ${names[@]+"${names[@]}"}; do
    dep=
    for need in $(_component_decl "$n" NEEDS); do
      dep="$dep $(_resolve_need "$need" "$n" ${names[@]+"${names[@]}"})"
    done
    deps+=("$dep")
  done
  progress=1
  while ((progress)); do
    progress=0
    i=0
    for n in ${names[@]+"${names[@]}"}; do
      if [[ "$emitted" != *" $n "* ]]; then
        ready=1
        for dep in ${deps[$i]}; do
          [[ "$emitted" == *" $dep "* ]] || ready=0
        done
        if ((ready)); then
          emitted="$emitted$n "
          out+=("$n")
          progress=1
          break
        fi
      fi
      i=$((i + 1))
    done
  done
  if ((${#out[@]} < ${#names[@]})); then
    # what is left is the cycle plus what hangs off it; drop what nothing left depends on to name the cycle itself
    remaining=
    for n in ${names[@]+"${names[@]}"}; do
      [[ "$emitted" == *" $n "* ]] || remaining="$remaining $n"
    done
    progress=1
    while ((progress)); do
      progress=0
      for n in $remaining; do
        cyc=0
        i=0
        for dep in ${names[@]+"${names[@]}"}; do
          if [[ " $remaining " == *" $dep "* && "$dep" != "$n" && " ${deps[$i]} " == *" $n "* ]]; then cyc=1; fi
          i=$((i + 1))
        done
        if ((!cyc)); then
          remaining=" $remaining "
          remaining=${remaining/ $n / }
          progress=1
        fi
      done
    done
    die "dependency cycle in profile '$1' between:$remaining"
  fi
  printf '%s\n' ${out[@]+"${out[@]}"}
}

# orphaned_components <profile>: components that exist on disk but are not in the profile, one per line. They are
# reported by `status` and never scheduled for delete: only the profile's components are ever applied or deleted.
orphaned_components() {
  local enabled c
  enabled=" $(_profile_components "$1") " || exit 1
  for c in "${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}"/*/component.sh; do
    [[ -f "$c" ]] || continue
    c=${c%/component.sh}
    c=${c##*/}
    [[ "$enabled" == *" $c "* ]] || printf '%s\n' "$c"
  done
}
