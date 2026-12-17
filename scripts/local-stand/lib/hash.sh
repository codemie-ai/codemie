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

# Input hash of a component (AR-5): sha256 over its directory, the values of its INPUTS (a name whose X_REF has a
# paired X_SRC is resolved to the commit of that ref in X_SRC), the contents of its EXTERNAL_FILES, the working tree of
# each SYNC_SOURCES directory (shipped as it is on disk, see _source_marker), and the hashes of the components it NEEDS. The hash of the last applied state is stored in $STAND_HOME/hashes/<name>. Bash 3.2.

# _sha256: sha256 hex of stdin.
_sha256() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | cut -d' ' -f1
  else
    sha256sum | cut -d' ' -f1
  fi
}

# _hash_tree <dir>: one line per file, "<relative path> <content sha>", sorted by path.
_hash_tree() {
  local dir=$1 f
  (
    cd "$dir" || exit 1
    find . -type f | LC_ALL=C sort | while IFS= read -r f; do
      printf '%s %s\n' "$f" "$(_sha256 <"$f")"
    done
  )
}

# _expand_vars <text>: replaces ${NAME} with the shell variable's value (a missing name is an error).
_expand_vars() {
  local s=$1 name
  while [[ "$s" =~ \$\{([A-Za-z_][A-Za-z0-9_]*)\} ]]; do
    name=${BASH_REMATCH[1]}
    [[ -n "${!name+x}" ]] || die "EXTERNAL_FILES names \${$name} that is not set"
    s=${s/\$\{$name\}/${!name}}
  done
  printf '%s' "$s"
}

# _resolve_input <name>: the value of an INPUTS variable; a git ref is resolved to its commit in the paired source
# (BACKEND_REF with BACKEND_SRC; an empty ref means HEAD).
_resolve_input() {
  local name=$1 value=${!1:-} src_name src
  if [[ "$name" == *_REF ]]; then
    src_name=${name%_REF}_SRC
    src=${!src_name:-}
    if [[ -n "$src" ]]; then
      git -C "$src" rev-parse --verify --quiet "${value:-HEAD}^{commit}" ||
        die "$name='$value' is not a git ref in $src_name=$src"
      return 0
    fi
  fi
  printf '%s\n' "$value"
}

# _source_marker <dir> <subdir>: what platform_sync ships of <dir>/<subdir>, the working tree: in a git checkout the
# subdirectory's committed tree at HEAD (by content: a commit elsewhere leaves it equal), the diff of the tracked files
# against it and the content of the untracked ones (ignored files are not counted); elsewhere every file's content.
_source_marker() {
  local src=$1 sub=$2 f
  [[ -d "$src/$sub" ]] || {
    printf 'absent\n'
    return 0
  }
  if git -C "$src" rev-parse --git-dir >/dev/null 2>&1; then
    {
      git -C "$src" ls-tree HEAD -- "$sub" 2>/dev/null || true
      git -C "$src" diff --binary HEAD -- "$sub" 2>/dev/null || true
      git -C "$src" ls-files -o --exclude-standard -z -- "$sub" 2>/dev/null |
        while IFS= read -r -d '' f; do printf '%s %s\n' "$f" "$(_sha256 <"$src/$f")"; done
    } | _sha256
  else
    _hash_tree "$src/$sub" | _sha256
  fi
}

# _hash_profile: the profile whose NEEDS graph is hashed.
_hash_profile() { printf '%s' "${STAND_PROFILE:-default}"; }

# component_hash <name>: prints the input hash.
component_hash() {
  local name=$1 dir="${STAND_COMPONENTS_DIR:-$STAND_ROOT/components}/$1" decl inputs external needs sources enabled
  local var item path need dep material value hdep
  [[ -f "$dir/component.sh" ]] || die "component_hash: no component '$name'"
  decl=$(
    INPUTS= EXTERNAL_FILES= NEEDS= SYNC_SOURCES=
    # shellcheck disable=SC1090,SC1091
    source "$dir/component.sh"
    # a declaration may wrap over several lines; the four values are read back one per line
    printf '%s\n%s\n%s\n%s\n' "${INPUTS//$'\n'/ }" "${EXTERNAL_FILES//$'\n'/ }" "${NEEDS//$'\n'/ }" \
      "${SYNC_SOURCES//$'\n'/ }"
  )
  inputs=$(printf '%s\n' "$decl" | sed -n 1p)
  external=$(printf '%s\n' "$decl" | sed -n 2p)
  needs=$(printf '%s\n' "$decl" | sed -n 3p)
  sources=$(printf '%s\n' "$decl" | sed -n 4p)
  enabled=$(_profile_components "$(_hash_profile)") || exit 1
  material=$(
    printf 'dir\n'
    _hash_tree "$dir"
    printf 'inputs\n'
    for var in $inputs; do
      value=$(_resolve_input "$var") || exit 1
      printf '%s=%s\n' "$var" "$value"
    done
    printf 'external\n'
    for item in $external; do
      item=$(_expand_vars "$item")
      if [[ -f "$item" ]]; then
        printf '%s %s\n' "$item" "$(_sha256 <"$item")"
        continue
      fi
      local matched=0
      # shellcheck disable=SC2086
      for path in $item; do
        [[ -f "$path" ]] || continue
        matched=1
        printf '%s %s\n' "$path" "$(_sha256 <"$path")"
      done
      ((matched)) || die "EXTERNAL_FILES entry '$item' of $name matches no file"
    done
    printf 'sources\n'
    for item in $sources; do
      var=${item%%:*}
      [[ -n "${!var:-}" ]] || continue
      printf '%s %s\n' "$item" "$(_source_marker "${!var}" "${item#*:}")"
    done
    printf 'needs\n'
    for need in $needs; do
      # shellcheck disable=SC2086
      dep=$(_resolve_need "$need" "$name" $enabled) || exit 1
      hdep=$(component_hash "$dep") || exit 1
      printf '%s %s\n' "$dep" "$hdep"
    done
  ) || exit 1
  printf '%s\n' "$material" | _sha256
}

# stored_hash <name>: the hash of the last applied state, empty when none.
stored_hash() {
  local f="$STAND_HOME/hashes/$1"
  [[ -f "$f" ]] && cat "$f" || true
}

# store_hash <name> <hash>
store_hash() {
  mkdir -p "$STAND_HOME/hashes"
  printf '%s\n' "$2" >"$STAND_HOME/hashes/$1"
}

# forget_hash <name>: a deleted component has no applied state.
forget_hash() { rm -f "$STAND_HOME/hashes/$1"; }

# hash_unchanged <name> [hash]: success when the stored hash equals the current (or the given) input hash.
hash_unchanged() {
  local cur=${2:-} old
  [[ -n "$cur" ]] || cur=$(component_hash "$1") || return 1
  old=$(stored_hash "$1")
  [[ -n "$old" && "$old" == "$cur" ]]
}

# warn_dirty_sources: warns on stderr for a dirty git working tree of RUNTIME_SRC or BACKEND_SRC (RUN-5). The backend
# ships a `git archive` of BACKEND_REF, so its uncommitted changes are not deployed; the sandbox builds the runtime's
# working tree (SYNC_SOURCES, counted in its hash), so they are.
warn_dirty_sources() {
  local var src
  for var in RUNTIME_SRC BACKEND_SRC; do
    src=${!var:-}
    [[ -n "$src" ]] || continue
    git -C "$src" rev-parse --git-dir >/dev/null 2>&1 || continue
    [[ -n "$(git -C "$src" status --porcelain 2>/dev/null)" ]] || continue
    if [[ "$var" == RUNTIME_SRC ]]; then
      printf 'warning: uncommitted changes in %s are deployed as they are on disk (the sandbox builds the working tree, not RUNTIME_REF)\n' "$src" >&2
    else
      printf 'warning: uncommitted changes in %s are not deployed (the backend ships a git archive of BACKEND_REF; commit or stash)\n' "$src" >&2
    fi
  done
}
