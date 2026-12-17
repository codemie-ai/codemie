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

# Per-stand lock: one `stand` mutates a stand at a time. Sourced by `stand`, never executed.

# The lock is the directory $STAND_HOME/lock, created with mkdir (atomic). Its pid file holds the pid of the
# process that took it. A lock whose pid is dead is stale and taken over. A missing or empty pid file is what
# another process shows between its mkdir and its pid write, so it counts as busy until the lock directory is
# older than a minute (a process that died in between); then it is stale too.
# Test-only seam: STAND_LOCK_TAKEOVER_HOOK, when set, is evaluated between removing a stale lock and re-creating
# it, so a test can make another process win the race.
lock_take() {
  local dir="$STAND_HOME/lock" holder=""
  local name="${STAND_NAME:-local-stand}"
  mkdir -p "$STAND_HOME"
  if ! mkdir "$dir" 2>/dev/null; then
    holder=$(cat "$dir/pid" 2>/dev/null || true)
    if [[ -n "$holder" ]] && kill -0 "$holder" 2>/dev/null; then
      die "stand busy: $name locked by pid $holder"
    fi
    if [[ -z "$holder" && -z "$(find "$dir" -maxdepth 0 -mmin +1 2>/dev/null)" ]]; then
      die "stand busy: $name lock is being taken by another process"
    fi
    rm -rf "$dir"
    if [[ -n "${STAND_LOCK_TAKEOVER_HOOK:-}" ]]; then
      eval "$STAND_LOCK_TAKEOVER_HOOK"
    fi
    mkdir "$dir" 2>/dev/null || die "stand busy: $name lock taken during takeover"
  fi
  printf '%s\n' "$$" >"$dir/pid"
  trap lock_release EXIT
}

# lock_release: remove the lock only when its pid file holds our pid. Runs on EXIT once lock_take succeeded.
lock_release() {
  local dir="$STAND_HOME/lock"
  if [[ "$(cat "$dir/pid" 2>/dev/null || true)" == "$$" ]]; then
    rm -rf "$dir"
  fi
}
