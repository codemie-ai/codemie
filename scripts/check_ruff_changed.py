#!/usr/bin/env python3
# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Strict ruff on the Python files a branch changes, new issues only (EPMCDME-16990).

`make ruff` (the repository config) covers the whole tree. This check adds the stricter rule families below, but only
for what a merge request changes, so old code does not have to be cleaned up first:

    python scripts/check_ruff_changed.py                       # the working tree vs its merge base with origin/main
    python scripts/check_ruff_changed.py --base main
    python scripts/check_ruff_changed.py --merge-base <sha>    # a known merge base (CI: the MR diff base)
    python scripts/check_ruff_changed.py --pinned-ruff-version # the ruff version poetry.lock pins

- Files: Python files added, modified or renamed between the merge base and the working tree (git diff), except
  `tests/` and `test/` (S101, PLR2004 and the like are noise in tests).
- Rules: `ruff check --select STRICT_SELECT` with the rest of the repository ruff config (per-file-ignores, exclude,
  mccabe and pylint limits). The merge base is linted with its own config, exported from git into a temporary
  directory.
- Reverts: when the branch reverts a target-branch commit (`git revert`'s "This reverts commit <sha>", or GitLab's
  `Revert "<title>"` matched by subject), the changed files as they were just before that commit are a second
  baseline: an issue the restored code had is not new, even when the file is edited further (EPMCDME-18442).
  CI checks out a shallow clone; when the reverted commit is not in it, the script fetches more history first. Only
  when that fetch fails are the issues in files the revert changes printed without failing the check; issues in other
  files still fail. In a full or deepened clone a revert whose commit is not in the target branch's history excuses
  nothing.
- New issue: an issue at the head beyond the number of issues with the same rule and message the same file (or the
  file it was renamed from) had at the merge base. Line numbers are not compared, they shift with every edit.
The ruff executable comes from RUFF_BIN or PATH (`poetry run` puts the locked one on PATH); a version other than the
one poetry.lock pins is reported, results may then differ.
Exit code 0 = no new issue, 1 = new issues (all printed as path:line:col: rule message), 2 = usage, git or ruff error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

STRICT_SELECT = "C901,B,SIM,PL,RET,ARG,PTH,UP,S"
STRICT_SKIP = ("tests/", "test/")
CONFIG_FILES = ("pyproject.toml", "ruff.toml", ".ruff.toml")
REVERT_SEARCH_DEPTH = 500
_REVERT_SHA = re.compile(r"^This reverts commit ([0-9a-f]{7,40})", re.MULTILINE)
_REVERT_TITLE = re.compile(r'^Revert "(.+)"\s*$')
_LOCK_RUFF = re.compile(r'^name = "ruff"\s*\nversion = "([0-9][0-9A-Za-z.+-]*)"', re.MULTILINE)
_VERSION = re.compile(r"(\d+\.\d+\.\d+)")

Issue = dict[str, Any]


def out(line: str) -> None:
    sys.stdout.write(f"{line}\n")


def _exe(name: str, env_var: str) -> str | None:
    return os.environ.get(env_var) or shutil.which(name)


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )


def git(root: Path, *args: str) -> str:
    exe = _exe("git", "GIT_BIN")
    if not exe:
        raise RuntimeError("git not found")
    r = _run([exe, *args], root)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def changed_python_files(root: Path, merge_base: str) -> list[tuple[str, str]]:
    """(path at the merge base, path now) of Python files added, modified or renamed since merge_base, without
    tests. A new file has no base path: ("", path)."""
    fields = git(root, "diff", "--name-status", "-z", "-M", "--diff-filter=ACMR", merge_base, "--").split("\0")
    pairs = []
    i = 0
    while i < len(fields) - 1 and fields[i]:
        status = fields[i]
        if status[:1] in "RC":
            old, new = fields[i + 1], fields[i + 2]
            i += 3
        else:
            old, new = ("" if status == "A" else fields[i + 1]), fields[i + 1]
            i += 2
        if new.endswith(".py") and not new.startswith(STRICT_SKIP):
            pairs.append((old if status[:1] != "C" else "", new))
    return pairs


def _revert_targets(root: Path, merge_base: str) -> tuple[list[str], list[str]]:
    """(shas, titles) the branch's own commits name as reverted: `git revert` writes "This reverts commit <sha>." A
    GitLab revert writes `Revert "<title>"` and "This reverts merge request !N" with no sha."""
    shas, titles = [], []
    for raw in git(root, "log", "--format=%B%x00", f"{merge_base}..HEAD").split("\0"):
        body = raw.strip()
        if not body:
            continue
        by_sha = _REVERT_SHA.findall(body)
        shas += by_sha
        title = _REVERT_TITLE.match(body.splitlines()[0])
        if title and not by_sha:
            titles.append(title.group(1))
    return shas, titles


def _revert_files(root: Path, merge_base: str) -> set[str]:
    """Files the branch's own revert commits change."""
    files: set[str] = set()
    for sha in git(root, "log", "--format=%H", f"{merge_base}..HEAD").split():
        body = git(root, "log", "-1", "--format=%B", sha).strip()
        if body and (_REVERT_SHA.search(body) or _REVERT_TITLE.match(body.splitlines()[0])):
            files.update(git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines())
    files.discard("")
    return files


def _resolve_reverts(
    root: Path, merge_base: str, shas: list[str], titles: list[str]
) -> tuple[list[tuple[str, str]], list[str]]:
    """(found (sha, subject), unresolved shas or titles). Main squashes, so a GitLab revert's commit is the latest one
    on the target branch with that subject (codemie !5088)."""
    shas, titles = list(shas), list(titles)
    if titles:
        for line in git(root, "log", "--format=%H%x00%s", f"-n{REVERT_SEARCH_DEPTH}", merge_base).splitlines():
            sha, _, subject = line.partition("\0")
            if subject in titles:
                shas.append(sha)
                titles.remove(subject)
    found, unresolved = [], [f'"{t}"' for t in titles]
    for sha in dict.fromkeys(shas):
        try:
            full = git(root, "rev-parse", "--verify", f"{sha}^{{commit}}").strip()
            git(root, "rev-parse", "--verify", f"{full}^")
        except RuntimeError:
            unresolved.append(sha)
            continue
        try:
            # only a commit of the target branch's history is a baseline; a revert of the branch's own commit or of
            # another branch restores nothing main had
            git(root, "merge-base", "--is-ancestor", full, merge_base)
        except RuntimeError:
            continue
        found.append((full, git(root, "log", "-1", "--format=%s", full).strip()))
    return found, unresolved


def _is_shallow(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-shallow-repository").strip() == "true"
    except RuntimeError:
        return False


def reverted_commits(root: Path, merge_base: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(sha, subject) of the target-branch commits the branch's own commits revert, and the reverts whose commit this
    clone does not have. A shallow clone (CI) may stop above the reverted commit (codemie !5114: 11 commits below the
    merge base), so it is deepened once before giving up."""
    shas, titles = _revert_targets(root, merge_base)
    found, unresolved = _resolve_reverts(root, merge_base, shas, titles)
    if not unresolved or not _is_shallow(root):
        # a full clone that lacks the commit: the revert names nothing on the target branch, so nothing is excused
        return found, []
    depth = git(root, "rev-list", "--count", "HEAD").strip()
    try:
        # exits 0 without fetching anything when the clone has no remote, so the depth is compared too
        git(root, "fetch", "--quiet", f"--deepen={REVERT_SEARCH_DEPTH}")
    except RuntimeError as exc:
        sys.stderr.write(f"strict ruff: could not fetch more history to find a reverted commit: {exc}\n")
        return found, unresolved
    if git(root, "rev-list", "--count", "HEAD").strip() == depth:
        sys.stderr.write("strict ruff: fetching more history to find a reverted commit got no new commits\n")
        return found, unresolved
    found, _ = _resolve_reverts(root, merge_base, shas, titles)
    return found, []


def pinned_ruff_version(lock_text: str) -> str | None:
    m = _LOCK_RUFF.search(lock_text)
    return m.group(1) if m else None


def ruff_version(ruff: str, root: Path) -> str | None:
    m = _VERSION.search(_run([ruff, "--version"], root).stdout or "")
    return m.group(1) if m else None


def run_ruff(ruff: str, cwd: Path, files: list[str]) -> list[Issue]:
    """Strict-rule issues of the files (relative to cwd) that exist, each with `_path` relative to cwd."""
    present = [f for f in files if (cwd / f).is_file()]
    if not present:
        return []
    argv = [ruff, "check", "--no-cache", "--force-exclude", "--exit-zero", "--output-format", "json"]
    r = _run([*argv, "--select", STRICT_SELECT, *present], cwd)
    if r.returncode != 0:
        raise RuntimeError(f"ruff exited {r.returncode}: {(r.stderr or r.stdout).strip()[:500]}")
    issues = json.loads(r.stdout or "[]")
    for issue in issues:
        name = Path(issue.get("filename") or "")
        try:
            issue["_path"] = name.resolve().relative_to(cwd.resolve()).as_posix()
        except ValueError:
            issue["_path"] = name.as_posix()
    return issues


def export(root: Path, rev: str, paths: list[str], dest: Path) -> None:
    """Write the version of each path at rev under dest; paths that do not exist at rev are skipped."""
    existing = set(git(root, "ls-tree", "-r", "--name-only", rev, "--", *paths).splitlines())
    for path in paths:
        if path in existing:
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(git(root, "show", f"{rev}:{path}"), encoding="utf-8", newline="")


def _key(issue: Issue, path: str) -> tuple[str, str, str]:
    return path, issue.get("code") or "?", issue.get("message") or ""


def new_issues(
    base: list[Issue], head: list[Issue], renamed: dict[str, str], other_bases: list[list[Issue]] | None = None
) -> list[Issue]:
    """Head issues beyond the count of the same (file, rule, message) at the merge base, in head order.

    `renamed` maps a base path to its head path, so a renamed file keeps its old issues. `other_bases` are more
    baselines (the code before a reverted commit, same paths as `base`): a key may appear as often as in the baseline
    that has it most often."""
    budget = Counter(_key(i, renamed.get(i["_path"], i["_path"])) for i in base)
    for other in other_bases or []:
        budget |= Counter(_key(i, renamed.get(i["_path"], i["_path"])) for i in other)
    seen: Counter = Counter()
    found = []
    for issue in sorted(head, key=lambda i: (i["_path"], (i.get("location") or {}).get("row") or 0)):
        key = _key(issue, issue["_path"])
        seen[key] += 1
        if seen[key] > budget[key]:
            found.append(issue)
    return found


def describe(issue: Issue) -> str:
    loc = issue.get("location") or {}
    return f"{issue['_path']}:{loc.get('row')}:{loc.get('column')}: {issue.get('code')} {issue.get('message')}"


def hints(issue: Issue) -> list[str]:
    """How to fix one issue: the rule's page and, when ruff can fix it, the exact command."""
    lines = []
    if issue.get("url"):
        lines.append(f"rule: {issue['url']}")
    if issue.get("fix"):
        lines.append(f"auto-fix: poetry run ruff check --select {issue.get('code')} --fix {issue['_path']}")
    return lines


def report(found: list[Issue], files: int, head_count: int, merge_base: str) -> list[str]:
    """What the check prints: the verdict first, one block per new issue with how to fix it, then why only new issues
    count (codemie !4867, 2026-11-16: "129 issue(s) now, 129 at the merge base, 1 new" read as 129 problems)."""
    old = head_count - len(found)
    scope = (
        f"{files} changed Python file(s) checked against the merge base {merge_base[:12]}; "
        f"{old} issue(s) these files already had at the merge base are not counted"
    )
    if not files:
        return ["strict ruff: no changed Python file, nothing to check"]
    if not found:
        return [f"strict ruff: no new issue ({scope})"]
    noun = "issue" if len(found) == 1 else "issues"
    lines = [
        f"strict ruff: {len(found)} new {noun} in this MR's changed Python files ({STRICT_SELECT}); "
        "fix before merging:"
    ]
    for issue in found:
        lines.append(f"  {describe(issue)}")
        lines.extend(f"      {h}" for h in hints(issue))
    lines += [
        "How to fix: change the code each issue points to (or run its auto-fix command), then push. If a rule does not "
        "fit the case, add `# noqa: <rule>  # <reason>` at the end of that line.",
        f"Why only these: the strict rules apply to what this MR adds or changes; {scope}. An issue on a line this MR "
        "edits counts as new when ruff reports it differently there (e.g. a name added to an import that already "
        "broke the rule).",
    ]
    return lines


def _issues_at(root: Path, ruff: str, rev: str, paths: list[str]) -> list[Issue]:
    """Strict-rule issues of the paths as they were at rev, linted with that revision's ruff config."""
    with tempfile.TemporaryDirectory(prefix="ruff-changed-") as tmp:
        export(root, rev, [*CONFIG_FILES, *paths], Path(tmp))
        return run_ruff(ruff, Path(tmp), paths)


def strict_new_issues(
    root: Path, ruff: str, merge_base: str
) -> tuple[list[Issue], int, int, int, list[tuple[str, str]], list[str]]:
    """(new issues, changed files, head issue count, base issue count, reverted commits used as baselines, reverts
    whose commit could not be found)."""
    pairs = changed_python_files(root, merge_base)
    if not pairs:
        return [], 0, 0, 0, [], []
    head = run_ruff(ruff, root, [new for _, new in pairs])
    base_paths = [old for old, _ in pairs if old]
    base = _issues_at(root, ruff, merge_base, base_paths)
    reverted, unresolved = reverted_commits(root, merge_base)
    # the code a revert restores: each changed file as it was just before the reverted commit (an added file under
    # its own path, since a revert re-adds what the commit deleted)
    before_paths = [old or new for old, new in pairs]
    before = [_issues_at(root, ruff, f"{sha}^", before_paths) for sha, _ in reverted]
    renamed = {old: new for old, new in pairs if old and old != new}
    return new_issues(base, head, renamed, before), len(pairs), len(head), len(base), reverted, unresolved


def _version_warning(root: Path, ruff: str) -> None:
    lock = root / "poetry.lock"
    pinned = pinned_ruff_version(lock.read_text(encoding="utf-8")) if lock.is_file() else None
    used = ruff_version(ruff, root)
    if pinned and used != pinned:
        sys.stderr.write(f"warning: ruff {used} is used, poetry.lock pins {pinned}; results may differ in CI\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="repository root (default: the current directory)")
    ap.add_argument("--base", default="origin/main", help="target branch ref (default: origin/main)")
    ap.add_argument("--merge-base", help="merge base commit to compare with, instead of computing it from --base")
    ap.add_argument("--pinned-ruff-version", action="store_true", help="print the ruff version poetry.lock pins")
    a = ap.parse_args(argv)
    root = Path(a.root)
    if a.pinned_ruff_version:
        lock = root / "poetry.lock"
        version = pinned_ruff_version(lock.read_text(encoding="utf-8")) if lock.is_file() else None
        if version:
            out(version)
        return 0 if version else 2
    ruff = _exe("ruff", "RUFF_BIN")
    if not ruff:
        sys.stderr.write("ruff not found: run it with `poetry run` or set RUFF_BIN\n")
        return 2
    try:
        merge_base = a.merge_base or git(root, "merge-base", a.base, "HEAD").strip()
        _version_warning(root, ruff)
        found, files, head_count, _, reverted, unresolved = strict_new_issues(root, ruff, merge_base)
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"cannot run the check: {exc}\n")
        return 2
    for sha, subject in reverted:
        out(f"strict ruff: this branch reverts {sha[:12]} ({subject}); issues the files had before it are not new")
    for line in report(found, files, head_count, merge_base):
        out(line)
    if found and unresolved:
        revert_files = _revert_files(root, merge_base)
        outside = sorted({i["_path"] for i in found if i["_path"] not in revert_files})
        if outside:
            out(
                f"strict ruff: this branch reverts {', '.join(unresolved)}, which this clone cannot find; issues in "
                f"files the revert does not change still fail the check: {', '.join(outside)}"
            )
            return 1
        out(
            f"strict ruff: this branch reverts {', '.join(unresolved)}, which this clone cannot find, so the issues "
            "above, all in files the revert changes, may be code it restores; not failing the check. Review them by "
            "hand."
        )
        return 0
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
