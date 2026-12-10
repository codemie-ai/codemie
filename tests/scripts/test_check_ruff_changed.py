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

"""Tests for scripts/check_ruff_changed.py (EPMCDME-16990)."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_ruff_changed.py"
_spec = importlib.util.spec_from_file_location("check_ruff_changed", SCRIPT)
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)

PYPROJECT = '[tool.ruff]\nline-length = 120\n\n[tool.ruff.lint.per-file-ignores]\n"legacy/*" = ["S"]\n'
# S324 (insecure hash) is in the strict set and not in a default ruff config
OLD_ISSUE = 'import hashlib\n\n\ndef digest(data):\n    return hashlib.md5(data).hexdigest()\n'
CLEAN = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _git(repo: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false", *args]
    return subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True).stdout


def _write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repo whose `main` has one file with a strict-rule issue; the test branches off it as `feature`."""
    if shutil.which("ruff") is None or shutil.which("git") is None:
        pytest.skip("ruff and git must be on PATH")
    monkeypatch.delenv("RUFF_BIN", raising=False)
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, "pyproject.toml", PYPROJECT)
    _write(tmp_path, "src/old.py", OLD_ISSUE)
    _write(tmp_path, "src/clean.py", CLEAN)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


def _check(repo: Path) -> int:
    return chk.main(["--root", str(repo), "--base", "main"])


def test_a_new_issue_in_a_changed_file_fails_with_file_line_and_rule(repo, capsys):
    _write(repo, "src/clean.py", CLEAN + "\n\ndef run(cmd):\n    return eval(cmd)\n")
    _git(repo, "commit", "-qam", "eval")
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "src/clean.py:6:12: S307" in out
    assert out.startswith("strict ruff: 1 new issue in this MR's changed Python files")


def test_an_issue_the_file_had_at_the_merge_base_does_not_fail_even_when_it_moves(repo, capsys):
    _write(repo, "src/old.py", '"""Docstring added above, the old issue moves down."""\n\n' + OLD_ISSUE)
    _git(repo, "commit", "-qam", "touch old")
    assert _check(repo) == 0
    out = capsys.readouterr().out
    assert out.startswith("strict ruff: no new issue")
    assert "1 issue(s) these files already had at the merge base are not counted" in out


def test_a_second_copy_of_an_existing_issue_counts_as_new(repo, capsys):
    _write(repo, "src/old.py", OLD_ISSUE + "\n\ndef digest2(data):\n    return hashlib.md5(data).digest()\n")
    _git(repo, "commit", "-qam", "copy")
    assert _check(repo) == 1
    assert "src/old.py:9:12: S324" in capsys.readouterr().out


def test_a_renamed_file_keeps_its_old_issues(repo):
    _git(repo, "mv", "src/old.py", "src/renamed.py")
    _git(repo, "commit", "-qm", "rename")
    assert _check(repo) == 0


def test_a_new_file_is_checked_and_uncommitted_edits_count(repo, capsys):
    _write(repo, "src/new.py", "import subprocess\n\n\ndef run(cmd):\n    return subprocess.call(cmd, shell=True)\n")
    _git(repo, "add", "src/new.py")  # staged, not committed: the working tree is what is checked
    assert _check(repo) == 1
    assert "src/new.py:5:12: S602" in capsys.readouterr().out


def test_tests_non_python_files_and_per_file_ignores_are_skipped(repo, capsys):
    _write(repo, "tests/test_x.py", "def test_x():\n    assert eval('1') == 1\n")
    _write(repo, "legacy/run.py", "def run(cmd):\n    return eval(cmd)\n")
    _write(repo, "notes.md", "eval\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "skipped")
    assert _check(repo) == 0
    assert "1 changed Python file(s) checked" in capsys.readouterr().out  # legacy/run.py; tests/ is not even counted


def test_no_changed_python_file_passes(repo, capsys):
    assert _check(repo) == 0
    assert "no changed Python file" in capsys.readouterr().out


def test_an_unknown_base_is_a_usage_error(repo):
    assert chk.main(["--root", str(repo), "--base", "no-such-branch"]) == 2


def test_merge_base_option_skips_computing_it(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, "src/clean.py", CLEAN + "\n\ndef run(cmd):\n    return eval(cmd)\n")
    _git(repo, "commit", "-qam", "eval")
    assert chk.main(["--root", str(repo), "--base", "no-such-branch", "--merge-base", base]) == 1


def test_pinned_ruff_version_is_read_from_poetry_lock(tmp_path, capsys):
    lock = '[[package]]\nname = "ruff"\nversion = "0.5.7"\ndescription = "x"\n'
    (tmp_path / "poetry.lock").write_text(lock, encoding="utf-8")
    assert chk.main(["--root", str(tmp_path), "--pinned-ruff-version"]) == 0
    assert capsys.readouterr().out.strip() == "0.5.7"
    (tmp_path / "poetry.lock").write_text("", encoding="utf-8")
    assert chk.main(["--root", str(tmp_path), "--pinned-ruff-version"]) == 2


def test_new_issues_matches_by_rule_and_message_not_line():
    def issue(path, code, row, message="m"):
        return {"_path": path, "code": code, "message": message, "location": {"row": row}}

    base = [issue("a.py", "S1", 1), issue("old.py", "S2", 3)]
    head = [issue("a.py", "S1", 10), issue("a.py", "S1", 20), issue("new.py", "S2", 3), issue("a.py", "S3", 1)]
    found = chk.new_issues(base, head, {"old.py": "new.py"})
    assert [(i["_path"], i["code"], i["location"]["row"]) for i in found] == [("a.py", "S3", 1), ("a.py", "S1", 20)]


def test_a_fixable_issue_shows_the_rule_link_and_the_fix_command(repo, capsys):
    """codemie !4867 (2026-11-16): the author could not tell what the check wanted. Each new issue names its rule's page
    and, when ruff can fix it, the exact command."""
    _write(repo, "src/clean.py", CLEAN + "\n\ndef has(d: dict, k: str) -> bool:\n    return k in d.keys()\n")
    _git(repo, "commit", "-qam", "keys()")
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "src/clean.py:6:12: SIM118" in out
    assert "https://docs.astral.sh/ruff/rules/" in out
    assert "ruff check --select SIM118 --fix src/clean.py" in out
    assert "How to fix:" in out and "# noqa: <rule>" in out


def test_the_failure_says_why_old_issues_do_not_count(repo, capsys):
    _write(repo, "src/old.py", OLD_ISSUE + "\n\ndef run(cmd):\n    return eval(cmd)\n")
    _git(repo, "commit", "-qam", "eval next to an old issue")
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "1 issue(s) these files already had at the merge base are not counted" in out
    assert "a line this MR edits" in out


# RET504 is in the strict set; main had it, then a later main commit rewrote the function (EPMCDME-18442)
BEFORE = "def total(items):\n    result = sum(items)\n    return result\n"
AFTER = "def total(items, factor=1):\n    return sum(items) * factor\n"


def _main_rewrites_then_branch(repo: Path, branch: str) -> None:
    _git(repo, "checkout", "-q", "main")
    _write(repo, "src/total.py", BEFORE)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "total")
    _write(repo, "src/total.py", AFTER)
    _git(repo, "commit", "-qam", "rewrite total")
    _git(repo, "checkout", "-q", "-b", branch)


def test_a_gitlab_revert_does_not_count_the_issues_it_restores(repo, capsys):
    """codemie !5088 (2026-12-07): a GitLab revert ("Revert "<title>"", "This reverts merge request !4528", no commit
    sha; main squashes) put back `tools_info = ...; return tools_info` and RET504 failed the MR. The reverted commit is
    found by its title on the target branch; the file before it is a baseline too."""
    _main_rewrites_then_branch(repo, "revert")
    _write(repo, "src/total.py", BEFORE)
    _git(repo, "commit", "-qam", 'Revert "rewrite total"\n\nThis reverts merge request !4528')
    assert _check(repo) == 0
    out = capsys.readouterr().out
    assert "this branch reverts" in out and "(rewrite total)" in out


def test_a_git_revert_edited_further_keeps_restored_issues_old_and_new_ones_new(repo, capsys):
    _main_rewrites_then_branch(repo, "revert-and-edit")
    _git(repo, "revert", "--no-edit", "main")
    _write(repo, "src/total.py", BEFORE + "\n\ndef run(cmd):\n    return eval(cmd)\n")
    _git(repo, "commit", "-qam", "add run")
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "S307" in out
    assert "RET504" not in out


def test_an_older_version_that_is_not_the_reverted_one_does_not_count(repo, capsys):
    """Only the code just before the reverted commit is a baseline, not any version the file ever had."""
    _main_rewrites_then_branch(repo, "old-version")
    _write(repo, "src/total.py", BEFORE)
    _git(repo, "commit", "-qam", "back to the old total")
    assert _check(repo) == 1
    assert "src/total.py:3:12: RET504" in capsys.readouterr().out


def _revert_under_filler_commits(repo: Path) -> None:
    """main: total, rewrite total, then three more commits; the branch reverts "rewrite total" the GitLab way."""
    _main_rewrites_then_branch(repo, "unused")
    _git(repo, "checkout", "-q", "main")
    for i in range(3):
        _write(repo, f"src/filler_{i}.py", CLEAN)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"filler {i}")
    _git(repo, "checkout", "-q", "-b", "gitlab-revert")
    _write(repo, "src/total.py", BEFORE)
    _git(repo, "commit", "-qam", 'Revert "rewrite total"\n\nThis reverts merge request !5114')


def _shallow_clone(repo: Path, dest: Path, depth: int = 2) -> str:
    """A shallow clone of the revert branch (two commits deep by default), as CI checks it out; returns the merge base with main."""
    _git(
        dest.parent,
        "clone",
        "-q",
        "--no-local",
        "--depth",
        str(depth),
        "--branch",
        "gitlab-revert",
        repo.as_uri(),
        dest.name,
    )
    return _git(repo, "rev-parse", "main").strip()


def test_a_revert_deeper_than_a_shallow_clone_is_found_after_fetching_more_history(repo, tmp_path, capsys):
    """codemie !5114 (2026-12-09): CI's shallow clone stopped above the reverted commit, 11 commits below the merge
    base, so the restored code counted as new. The clone is deepened once to find it."""
    _revert_under_filler_commits(repo)
    clone = tmp_path / "ci"
    merge_base = _shallow_clone(repo, clone)
    assert chk.main(["--root", str(clone), "--merge-base", merge_base]) == 0
    out = capsys.readouterr().out
    assert "this branch reverts" in out and "(rewrite total)" in out


def test_a_revert_the_clone_cannot_find_prints_its_issues_without_failing(repo, tmp_path, capsys):
    _revert_under_filler_commits(repo)
    clone = tmp_path / "ci"
    merge_base = _shallow_clone(repo, clone)
    _git(clone, "remote", "remove", "origin")
    assert chk.main(["--root", str(clone), "--merge-base", merge_base]) == 0
    out = capsys.readouterr().out
    assert "RET504" in out
    assert 'reverts "rewrite total", which this clone cannot find' in out


def test_a_non_revert_branch_in_a_shallow_clone_still_fails_on_new_issues(repo, tmp_path):
    _write(repo, "src/new.py", "def run(cmd):\n    return eval(cmd)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add run")
    _git(repo, "branch", "gitlab-revert")
    clone = tmp_path / "ci"
    merge_base = _shallow_clone(repo, clone)
    assert chk.main(["--root", str(clone), "--merge-base", merge_base]) == 1


def test_a_revert_title_naming_no_target_branch_commit_excuses_nothing(repo, capsys):
    """Only a shallow clone that cannot be deepened lets issues through; in a full clone a `Revert "<title>"` whose
    commit is not on the target branch is not a revert of anything."""
    _write(repo, "src/new.py", "def run(cmd):\n    return eval(cmd)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", 'Revert "a change main never had"\n\nThis reverts merge request !1')
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "S307" in out
    assert "cannot find" not in out


EVAL = "def run(cmd):\n    return eval(cmd)\n"


def test_an_unfound_revert_does_not_excuse_issues_in_files_it_does_not_change(repo, tmp_path, capsys):
    """codemie !5115 review: the cannot-deepen fallback covers only the files the revert changes."""
    _revert_under_filler_commits(repo)
    _write(repo, "src/new.py", EVAL)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add run")
    clone = tmp_path / "ci"
    merge_base = _shallow_clone(repo, clone, depth=3)
    _git(clone, "remote", "remove", "origin")
    assert chk.main(["--root", str(clone), "--merge-base", merge_base]) == 1
    out = capsys.readouterr().out
    assert "issues in files the revert does not change still fail the check: src/new.py" in out


def test_a_sha_revert_of_a_commit_outside_the_target_history_excuses_nothing(repo, capsys):
    """codemie !5115 review: a reverted commit counts as a baseline only when it is in the target branch's history."""
    _git(repo, "checkout", "-q", "-b", "other", "main")
    _write(repo, "src/side.py", EVAL)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "side with eval")
    _write(repo, "src/side.py", CLEAN)
    _git(repo, "commit", "-qam", "side clean")
    off_target = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "feature")
    _write(repo, "src/side.py", EVAL)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f'Revert "side clean"\n\nThis reverts commit {off_target}.')
    assert _check(repo) == 1
    out = capsys.readouterr().out
    assert "S307" in out
    assert "this branch reverts" not in out
