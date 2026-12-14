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

import errno
import os
import resource
import subprocess
import sys
from pathlib import Path

import pytest

from codemie_tools.data_management.code_executor.filesystem_policy import (
    DENIAL_MARKER,
    extract_denial_events,
)
from codemie_tools.data_management.code_executor.sandbox_guard import build_guarded_python_script

_COVERAGE_ENV_VARS = frozenset(
    {
        "COVERAGE_PROCESS_START",
        "COVERAGE_FILE",
        "COVERAGE_RUN",
        "COV_CORE_SOURCE",
        "COV_CORE_CONFIG",
        "COV_CORE_DATAFILE",
    }
)


def _real_uid_of(pid_dir: Path) -> int:
    """Real UID of a process; RLIMIT_NPROC counts by real UID, which /proc/<pid> ownership (effective) can differ from."""
    for line in (pid_dir / "status").read_text().splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[1])
    raise OSError(f"no Uid line in {pid_dir}/status")


def _user_thread_count(proc: Path = Path("/proc")) -> int | None:
    """Threads owned by this user's real UID, or None where the platform cannot report it.

    RLIMIT_NPROC caps the real UID's threads, not just its processes, so counting
    /proc/<pid> entries alone (one per process) undercounts a host running few
    processes with many threads each. Only threads visible in this ``/proc`` are counted: load from
    another PID namespace or WSL distro that shares the UID still counts against the limit but is not seen here.
    """
    if not proc.is_dir():
        return None
    uid = os.getuid()
    count = 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if _real_uid_of(entry) != uid:
                continue
            count += sum(1 for _ in (entry / "task").iterdir())
        except (OSError, ValueError):  # the process exited while we were counting it
            continue
    return count


# Threads the sandbox itself still needs: its interpreter, numpy's import and the pytest worker's own
# subprocess helpers (OpenBLAS is already held to one thread by the tests). Skipping only at the limit
# would let a host at soft-1 start the sandbox and fail on the first extra pthread_create.
_SANDBOX_THREAD_MARGIN = 8


def _thread_headroom_skip_reason(threads: int | None, soft: int) -> str | None:
    """Why the numpy sandbox tests cannot run, or None when they can.

    ``soft`` below zero is an unlimited RLIMIT_NPROC; ``threads`` None means the count is unreadable.
    Both never skip. The comparison is ``>=`` against ``soft - _SANDBOX_THREAD_MARGIN``: the sandbox
    needs that many more threads, so inside the margin the next ``pthread_create`` already fails.
    """
    if soft < 0 or threads is None or threads + _SANDBOX_THREAD_MARGIN < soft:
        return None
    return (
        f"this user runs {threads} threads, within {_SANDBOX_THREAD_MARGIN} of the host RLIMIT_NPROC "
        f"soft limit of {soft}, so numpy cannot start a thread inside the sandbox"
    )


def _skip_when_spawn_refused(exc: BlockingIOError) -> None:
    """Skip when the kernel refused to start the sandbox child because the user is out of task slots.

    ``_user_thread_count`` only sees this PID namespace; tasks of the same real UID outside it still count
    against RLIMIT_NPROC, so the fast-path guard can pass and the spawn itself fail with EAGAIN. Only that
    refusal skips: any other error, and any failure of a child that did start, still surfaces.
    """
    if exc.errno != errno.EAGAIN:
        raise exc
    pytest.skip(
        "the kernel refused to start the sandbox (EAGAIN): this user is out of task slots under the host "
        f"RLIMIT_NPROC, including tasks this /proc cannot see ({exc})"
    )


@pytest.fixture
def thread_headroom() -> None:
    """Skip when the host's RLIMIT_NPROC soft limit is finite and this user's threads are within the sandbox margin of it.

    The guarded tests pass that same soft limit to the sandbox, so at or above it every
    ``pthread_create`` inside the sandbox fails with EAGAIN, OpenBLAS aborts numpy's import, and the
    interpreter dies on SIGINT before a single filesystem decision is made - the assertion would
    report the host's thread count, not the policy under test. An unlimited soft limit never skips.
    The count is taken when the test starts, not at collection, so threads other xdist workers have
    started by then are included. Load invisible to this ``/proc`` is not counted (see ``_user_thread_count``),
    so this check is only the fast path: the guarded tests also skip when the sandbox launch itself is
    refused with EAGAIN (see ``_skip_when_spawn_refused``).
    """
    reason = _thread_headroom_skip_reason(_user_thread_count(), resource.getrlimit(resource.RLIMIT_NPROC)[0])
    if reason:
        pytest.skip(reason)


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _COVERAGE_ENV_VARS}


def _run_guarded_in_workspace(
    workspace_root: Path,
    customer_code: str,
    *,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    script = build_guarded_python_script(customer_code, workspace_root=str(workspace_root))
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd or workspace_root,
        env=_clean_env(),
        text=True,
        capture_output=True,
        check=False,
    )


def _run_guarded(tmp_path: Path, customer_code: str) -> subprocess.CompletedProcess[str]:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    return _run_guarded_in_workspace(workspace_root, customer_code)


def _run_guarded_as_file_in_workspace(
    workspace_root: Path,
    customer_code: str,
    *,
    max_threads: int = 64,
    extra_env: dict[str, str] | None = None,
    skip_on_spawn_refused: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Mirror production invocation: the guarded script is written to a file
    inside the workspace root and executed as `python <file>`, matching
    batch_job_runner.py writing script.py into workdir and running it there.
    """
    script = build_guarded_python_script(customer_code, workspace_root=str(workspace_root), max_threads=max_threads)
    script_path = workspace_root / "script.py"
    script_path.write_text(script)
    env = _clean_env()
    if extra_env:
        env = {**env, **extra_env}
    try:
        return subprocess.run(
            [sys.executable, str(script_path)],
            cwd=workspace_root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
    except BlockingIOError as exc:
        if not skip_on_spawn_refused:
            raise
        _skip_when_spawn_refused(exc)
        raise  # unreachable: the helper skips or raises


def test_guard_allows_relative_write_inside_workspace(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from pathlib import Path\nPath('ok.txt').write_text('done')\nprint(Path('ok.txt').read_text())",
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "done"


def test_guard_denies_absolute_paths(tmp_path: Path) -> None:
    result = _run_guarded(tmp_path, "open('/etc/passwd').read()")

    assert result.returncode == 1
    assert "Filesystem access denied" in result.stderr
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_absolute_path_inside_workspace(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_in_workspace(
        workspace_root,
        f"open({str(workspace_root / 'inside.txt')!r}, 'w').write('denied')",
    )

    assert result.returncode == 1
    assert not (workspace_root / "inside.txt").exists()
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_traversal_escape(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret.txt").write_text("secret")

    result = _run_guarded(tmp_path, "open('../other/secret.txt').read()")

    assert result.returncode == 1
    assert "Filesystem access denied" in result.stderr


def test_guard_denies_sibling_workspace_prefix_confusion(tmp_path: Path) -> None:
    workspace_root = tmp_path / "session-1"
    workspace_root.mkdir()
    sibling = tmp_path / "session-1-evil"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("secret")

    result = _run_guarded_in_workspace(
        workspace_root,
        "open('../session-1-evil/secret.txt').read()",
    )

    assert result.returncode == 1
    assert "secret" not in result.stdout


def test_guard_denies_boundary_crossing_rename(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from pathlib import Path\nPath('a.txt').write_text('x')\nPath('a.txt').rename('../escape.txt')",
    )

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_boundary_crossing_copy(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from pathlib import Path\n"
        "import shutil\n"
        "Path('a.txt').write_text('x')\n"
        "shutil.copyfile('a.txt', '../escape.txt')",
    )

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_symlink_escape(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (workspace_root / "escape").symlink_to(outside, target_is_directory=True)

    result = _run_guarded_in_workspace(workspace_root, "open('escape/secret.txt').read()")

    assert result.returncode == 1
    assert "secret" not in result.stdout


def test_guard_denies_proc_fd_magic_link_escape(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    (workspace_root / "stdin-link").symlink_to("/proc/self/fd/0")

    result = _run_guarded_in_workspace(workspace_root, "import os\nos.readlink('stdin-link')")

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_ctypes_dlopen_escape(tmp_path: Path) -> None:
    # dlopen(None) is now allowed (RTLD_DEFAULT, required by numpy/pandas),
    # but dlsym (symbol lookup) is still denied, so the exploit is blocked.
    result = _run_guarded(
        tmp_path,
        "import ctypes\nctypes.CDLL(None).printf(b'pwned')\n",
    )

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_allows_ctypes_dlopen_none_for_installed_libraries(tmp_path: Path) -> None:
    # ctypes.dlopen(None) is used by numpy/pandas during C extension init to
    # obtain the RTLD_DEFAULT handle — no external file is loaded. It must be
    # allowed so that installed scientific libraries can be imported.
    result = _run_guarded(
        tmp_path,
        "import ctypes\nlib = ctypes.CDLL(None)\nprint('dlopen_none_ok')\n",
    )

    assert result.returncode == 0
    assert "dlopen_none_ok" in result.stdout


def test_guard_lstat_reports_symlink_without_resolving_target(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    (workspace_root / "in-workspace-link").symlink_to("/etc/passwd")

    result = _run_guarded_in_workspace(
        workspace_root,
        "import os\nprint(os.path.islink('in-workspace-link'))\nprint(os.lstat('in-workspace-link').st_size)\n",
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "True"
    assert lines[1] == str(len("/etc/passwd"))


def test_guard_readlink_denies_only_actual_symlinks(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from pathlib import Path\n"
        "import os\n"
        "Path('regular.txt').write_text('data')\n"
        "try:\n"
        "    os.readlink('regular.txt')\n"
        "    print('escaped')\n"
        "except OSError as exc:\n"
        "    print(type(exc).__name__)\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OSError"
    assert DENIAL_MARKER not in result.stderr


@pytest.mark.parametrize(
    ("api_name", "customer_code"),
    [
        ("listdir", "import os\nos.listdir('/etc')"),
        ("scandir", "import os\nlist(os.scandir('/etc'))"),
        ("stat", "import os\nos.stat('/etc/passwd')"),
        ("lstat", "import os\nos.lstat('/etc/passwd')"),
        ("access", "import os\nos.access('/etc/passwd', os.R_OK)"),
        ("readlink", "import os\nos.readlink('/proc/self/fd/0')"),
    ],
)
def test_guard_denies_required_inspection_apis(
    tmp_path: Path,
    api_name: str,
    customer_code: str,
) -> None:
    result = _run_guarded(tmp_path, customer_code)

    assert result.returncode == 1, api_name
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_posix_chdir_escape_before_relative_open(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import posix\nposix.chdir('/etc')\nprint(open('hosts').readline())",
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert DENIAL_MARKER in result.stderr


def test_guard_denies_fchdir(tmp_path: Path) -> None:
    result = _run_guarded(tmp_path, "import os\nos.fchdir(0)")

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_resolves_relative_file_operations_against_fixed_workspace(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_in_workspace(
        workspace_root,
        "import os\nos.mkdir('nested')\nos.chdir('nested')\nopen('root.txt', 'w').write('root')",
    )

    assert result.returncode == 0, result.stderr
    assert (workspace_root / "root.txt").read_text() == "root"
    assert not (workspace_root / "nested" / "root.txt").exists()


def test_guard_supports_bytes_and_custom_pathlike_inputs(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import os\n"
        "class BytesPath:\n"
        "    def __fspath__(self):\n"
        "        return b'bytes.txt'\n"
        "open(BytesPath(), 'wb').write(b'ok')\n"
        "print(open(b'bytes.txt', 'rb').read().decode())",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


@pytest.mark.parametrize(
    "customer_code",
    [
        "open(b'\\xff', 'w')",
        "open('bad\\x00path', 'w')",
    ],
)
def test_guard_denies_malformed_or_unsupported_paths(tmp_path: Path, customer_code: str) -> None:
    result = _run_guarded(tmp_path, customer_code)

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_allows_integer_fd_open(tmp_path: Path) -> None:
    # io.open(fd, ...) wraps an already-open file descriptor — no path to validate.
    # This is required by matplotlib's font loader and other libraries that use FD-based I/O.
    result = _run_guarded(
        tmp_path,
        "import io, os\n"
        "fd = os.open('allowed.txt', os.O_CREAT | os.O_WRONLY, 0o644)\n"
        "f = io.open(fd, 'w')\n"
        "f.write('fd-write')\n"
        "f.close()\n"
        "print(open('allowed.txt').read())\n",
    )

    assert result.returncode == 0
    assert "fd-write" in result.stdout


def test_guard_allows_os_stat_on_fd(tmp_path: Path) -> None:
    # os.stat(fd) is fstat() — safe metadata query on an already-open descriptor.
    result = _run_guarded(
        tmp_path,
        "import os\n"
        "fd = os.open('probe.txt', os.O_CREAT | os.O_WRONLY, 0o644)\n"
        "st = os.stat(fd)\n"
        "os.close(fd)\n"
        "print('ok', st.st_size)\n",
    )

    assert result.returncode == 0
    assert "ok" in result.stdout


def test_guard_allows_nested_directories_and_default_tempfiles(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_in_workspace(
        workspace_root,
        "from pathlib import Path\n"
        "import tempfile\n"
        "Path('a/b').mkdir(parents=True)\n"
        "Path('a/b/value.txt').write_text('nested')\n"
        "with tempfile.NamedTemporaryFile(mode='w', delete=False) as handle:\n"
        "    handle.write('temporary')\n"
        "    print(handle.name)\n",
    )

    assert result.returncode == 0, result.stderr
    temp_path = Path(result.stdout.strip())
    assert (workspace_root / "a/b/value.txt").read_text() == "nested"
    assert temp_path.is_relative_to(workspace_root)
    assert temp_path.read_text() == "temporary"


def test_guard_allows_workspace_module_imports(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    (workspace_root / "helper.py").write_text("VALUE = 7\n")
    script = build_guarded_python_script("import helper\nprint(helper.VALUE)", workspace_root=str(workspace_root))

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=workspace_root,
        env=_clean_env(),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "7"


def test_guard_allows_normal_import_but_denies_direct_open_of_import_file(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import fractions\nprint(fractions.Fraction(1, 2))\nopen(fractions.__file__).read()",
    )

    assert result.returncode == 1
    assert result.stdout.strip() == "1/2"
    assert DENIAL_MARKER in result.stderr


def test_guard_allows_stdlib_imports_when_script_runs_from_file_in_workspace(tmp_path: Path) -> None:
    """Regression test for production invocation: batch_job_runner.py writes the
    guarded script to script.py inside the workspace and runs `python script.py`,
    unlike the -c invocation used by the other tests in this file. Running the
    guard's own top-level script frame from inside the workspace must not cause
    stdlib imports to be misclassified as workspace-module imports.
    """
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_as_file_in_workspace(
        workspace_root,
        "import csv\nimport fractions\nprint(fractions.Fraction(1, 2))\nopen(fractions.__file__).read()",
    )

    assert result.returncode == 1
    assert result.stdout.strip() == "1/2"
    assert DENIAL_MARKER in result.stderr


def test_guard_allows_stdlib_imports_via_file_invocation_with_frozen_importlib(tmp_path: Path) -> None:
    """Regression test: _frozen_importlib_external (not importlib._bootstrap_external) is
    the actual __name__ of frozen importlib frames. _is_import_context must recognise both
    forms so that the first import of any stdlib or site-packages module is not denied when
    the guarded script is run as a file (script.py) inside the workspace.
    """
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_as_file_in_workspace(
        workspace_root,
        "import csv\nimport fractions\nimport json\nprint('ok')",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert DENIAL_MARKER not in result.stderr


def test_guard_allows_installed_library_to_read_its_own_package_data(tmp_path: Path) -> None:
    """Regression test: installed package code that reads its own data files (not via
    importlib but via ordinary open/os.stat at an absolute path inside site-packages)
    must be allowed. The guard should recognise that the first non-guard caller frame
    originates from within _INTERNAL_IMPORT_PREFIXES and permit read-only access.
    """
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_as_file_in_workspace(
        workspace_root,
        "\n".join(
            [
                "import importlib.metadata",
                "dists = list(importlib.metadata.distributions())",
                "assert len(dists) > 0",
                "print('ok')",
            ]
        ),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert DENIAL_MARKER not in result.stderr


def test_guard_denies_customer_open_from_imported_module_body(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    (workspace_root / "probe.py").write_text(
        "import fractions\nopen(fractions.__file__).read()\n",
    )

    result = _run_guarded_in_workspace(workspace_root, "import probe")

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


@pytest.mark.parametrize(
    "database",
    [
        "file:/tmp/outside.db?mode=rwc",
        "file:%2Ftmp%2Foutside.db?mode=rwc",
        "file:../outside.db?mode=rwc",
        "file://server/share.db?mode=rwc",
    ],
)
def test_guard_denies_sqlite_file_uri_escapes(tmp_path: Path, database: str) -> None:
    result = _run_guarded(
        tmp_path,
        f"import sqlite3\nsqlite3.connect({database!r}, uri=True).close()",
    )

    assert result.returncode == 1
    assert DENIAL_MARKER in result.stderr


def test_guard_allows_sqlite_memory_and_relative_workspace_database(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    result = _run_guarded_in_workspace(
        workspace_root,
        "import os\n"
        "import sqlite3\n"
        "sqlite3.connect(':memory:').close()\n"
        "os.mkdir('nested')\n"
        "os.chdir('nested')\n"
        "sqlite3.connect('file:data.db?mode=rwc', uri=True).close()\n",
    )

    assert result.returncode == 0, result.stderr
    assert (workspace_root / "data.db").exists()
    assert not (workspace_root / "nested" / "data.db").exists()


def test_guard_forces_safe_lxml_parser_defaults_blocking_xxe(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "root = etree.fromstring(xml)\n"
        "print('root:', root.text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "root: None" in result.stdout


def test_guard_forces_safe_lxml_parser_defaults_ignores_caller_unsafe_kwargs(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "parser = etree.XMLParser(resolve_entities=True, load_dtd=True, no_network=False)\n"
        "root = etree.fromstring(xml, parser=parser)\n"
        "print('root:', root.text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "root: None" in result.stdout


def test_guard_forces_safe_lxml_parser_defaults_accepts_positional_parser(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import io\n"
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "parser = etree.XMLParser(resolve_entities=True, load_dtd=True, no_network=False)\n"
        "root = etree.fromstring(xml, parser)\n"
        "tree = etree.parse(io.BytesIO(xml), parser)\n"
        "print('root:', root.text)\n"
        "print('tree:', tree.getroot().text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "root: None" in result.stdout
    assert "tree: None" in result.stdout


def test_guard_forces_safe_lxml_parser_defaults_blocks_type_bypass(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "real_cls = type(etree.XMLParser())\n"
        "unsafe = real_cls(resolve_entities=True, load_dtd=True, no_network=False, huge_tree=True)\n"
        "root = etree.fromstring(xml, unsafe)\n"
        "print('root:', root.text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "root: None" in result.stdout


def test_guard_forces_safe_lxml_parser_defaults_handles_unhashable_parser_arg(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "class Unhashable(dict):\n"
        "    pass\n"
        "root = etree.fromstring(xml, parser=Unhashable())\n"
        "print('root:', root.text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "root: None" in result.stdout


def test_guard_forces_safe_lxml_iterparse_defaults_blocking_xxe(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import io\n"
        "from lxml import etree\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "texts = []\n"
        "for _, elem in etree.iterparse(io.BytesIO(xml), load_dtd=True, resolve_entities=True):\n"
        "    texts.append(elem.text)\n"
        "print('texts:', texts)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "texts: [None]" in result.stdout


def test_guard_lxml_iterparse_supports_subclass_and_isinstance(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import io\n"
        "from lxml import etree\n"
        "it = etree.iterparse(io.BytesIO(b'<r><a>1</a></r>'))\n"
        "print('isinstance:', isinstance(it, etree.iterparse), [el.tag for _, el in it])\n"
        "class Y(etree.iterparse):\n"
        "    pass\n"
        "xml = b'<?xml version=\"1.0\"?>"
        "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>"
        "<r>&x;</r>'\n"
        "texts = [el.text for _, el in Y(io.BytesIO(xml), load_dtd=True, resolve_entities=True)]\n"
        "print('texts:', texts)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "isinstance: True ['a', 'r']" in result.stdout
    assert "texts: [None]" in result.stdout


_XXE_XML_LINE = (
    "xml = b'<?xml version=\"1.0\"?>" "<!DOCTYPE r [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>" "<r>&x;</r>'\n"
)


def test_guard_lxml_xmlparser_supports_subclass_and_isinstance(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "class X(etree.XMLParser):\n"
        "    pass\n"
        "print(\n"
        "    isinstance(etree.XMLParser(), etree.XMLParser),\n"
        "    isinstance(X(), etree.XMLParser),\n"
        "    etree.fromstring(b'<r>ok</r>', X()).text,\n"
        ")\n",
    )

    assert result.returncode == 0, result.stderr
    assert "True True ok" in result.stdout


def test_guard_lxml_unhashable_xmlparser_subclass_constructs_and_blocks_xxe(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "class P(etree.XMLParser):\n"
        "    def __eq__(self, other):\n"
        "        return False\n"
        "p = P(remove_blank_text=True)\n" + _XXE_XML_LINE + "print('ok:', etree.fromstring(b'<r>ok</r>', p).text)\n"
        "print('blank:', etree.fromstring(b'<r>  <a/>  </r>', p).text)\n"
        "print('xxe:', etree.fromstring(xml, p).text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "ok: ok" in result.stdout
    assert "blank: None" in result.stdout
    assert "xxe: None" in result.stdout


def test_guard_lxml_raw_base_subclass_spoofing_eq_and_hash_is_not_trusted(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import io\n"
        "from lxml import etree\n"
        "tracked = etree.XMLParser()\n"
        "class Spoof(etree.XMLParser.__bases__[0]):\n"
        "    def __eq__(self, other):\n"
        "        return True\n"
        "    def __hash__(self):\n"
        "        return hash(tracked)\n"
        "spoof = Spoof(resolve_entities=True, load_dtd=True, no_network=False, huge_tree=True)\n"
        + _XXE_XML_LINE
        + "print('fromstring:', etree.fromstring(xml, spoof).text)\n"
        "print('XML:', etree.XML(xml, spoof).text)\n"
        "print('parse:', etree.parse(io.BytesIO(xml), spoof).getroot().text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "fromstring: None" in result.stdout
    assert "XML: None" in result.stdout
    assert "parse: None" in result.stdout


def test_guard_lxml_html_imports(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n" "import lxml.html\n" "print(issubclass(lxml.html.XHTMLParser, etree.XMLParser))\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"


def test_guard_lxml_fonttools_style_subclass_is_tracked_and_blocks_xxe(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "from lxml import etree\n"
        "_XMLParser = etree.XMLParser\n"
        "class XMLParser(_XMLParser):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        kwargs.setdefault('resolve_entities', False)\n"
        "        super().__init__(*args, **kwargs)\n"
        "p = XMLParser(remove_blank_text=True)\n" + _XXE_XML_LINE + "print('xxe:', etree.fromstring(xml, p).text)\n"
        "print('blank:', etree.fromstring(b'<r>  <a/>  </r>', p).text)\n"
        "import fontTools.misc.etree\n"
        "print('fonttools: ok')\n",
    )

    assert result.returncode == 0, result.stderr
    assert "xxe: None" in result.stdout
    assert "blank: None" in result.stdout
    assert "fonttools: ok" in result.stdout


def test_guard_lxml_unsafe_user_subclass_and_raw_base_blocked(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "import io\n"
        "from lxml import etree\n"
        "class Unsafe(etree.XMLParser):\n"
        "    def __init__(self):\n"
        "        super().__init__(resolve_entities=True, load_dtd=True, no_network=False, huge_tree=True)\n"
        + _XXE_XML_LINE
        + "print('subclass:', etree.XML(xml, Unsafe()).text)\n"
        "raw = etree.XMLParser.__bases__[0](resolve_entities=True, load_dtd=True, no_network=False)\n"
        "print('raw:', etree.parse(io.BytesIO(xml), raw).getroot().text)\n",
    )

    assert result.returncode == 0, result.stderr
    assert "subclass: None" in result.stdout
    assert "raw: None" in result.stdout


@pytest.mark.usefixtures("thread_headroom")
def test_guard_matplotlib_writes_single_and_multipage_pdf(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    result = _run_guarded_as_file_in_workspace(
        workspace_root,
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "from matplotlib.backends.backend_pdf import PdfPages\n"
        "fig, ax = plt.subplots()\n"
        "ax.plot([1, 2, 3], [4, 5, 6])\n"
        "ax.set_title('single')\n"
        "fig.savefig('one.pdf', format='pdf')\n"
        "with PdfPages('multi.pdf') as pdf:\n"
        "    for page in range(3):\n"
        "        fig, ax = plt.subplots()\n"
        "        ax.plot([0, page], [page, 0])\n"
        "        ax.set_title(f'page {page}')\n"
        "        pdf.savefig(fig)\n"
        "        plt.close(fig)\n"
        "print('saved')\n",
        max_threads=resource.getrlimit(resource.RLIMIT_NPROC)[0],
        extra_env={"OPENBLAS_NUM_THREADS": "1"},
        skip_on_spawn_refused=True,
    )

    assert result.returncode == 0, result.stderr
    assert (workspace_root / "one.pdf").stat().st_size > 0
    assert (workspace_root / "multi.pdf").stat().st_size > 0


def test_guard_neutralizes_billion_laughs_entity_expansion(tmp_path: Path) -> None:
    payload = (
        "from lxml import etree\n"
        "xml = b'''<?xml version=\"1.0\"?>\n"
        "<!DOCTYPE lolz [\n"
        " <!ENTITY a \"lol\">\n"
        " <!ENTITY b \"&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;\">\n"
        " <!ENTITY c \"&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;\">\n"
        " <!ENTITY d \"&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;\">\n"
        "]>\n"
        "<lolz>&d;</lolz>'''\n"
        "try:\n"
        "    root = etree.fromstring(xml)\n"
        "    print('expansion_len', len(root.text or ''))\n"
        "except etree.XMLSyntaxError as exc:\n"
        "    print('blocked', exc)\n"
    )
    result = _run_guarded(tmp_path, payload)

    assert result.returncode == 0, result.stderr
    # Either libxml2 raises (huge_tree=False triggers its entity-expansion
    # limit) or the entity is left unexpanded -- both are safe outcomes.
    # A fully-expanded payload of this shape would be tens of thousands of
    # characters; assert it never reaches anywhere close to that.
    if "expansion_len" in result.stdout:
        length = int(result.stdout.strip().split()[-1])
        assert length < 1000


def test_caught_denial_still_emits_single_marker(tmp_path: Path) -> None:
    result = _run_guarded(
        tmp_path,
        "try:\n    open('/etc/passwd')\nexcept PermissionError:\n    print('caught')\n",
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "caught"
    assert result.stderr.count(DENIAL_MARKER) == 1


def test_unhandled_denial_uses_exact_stable_customer_message_once(tmp_path: Path) -> None:
    result = _run_guarded(tmp_path, "open('/etc/passwd')")

    assert result.returncode == 1
    assert result.stderr.count(DENIAL_MARKER) == 1
    assert result.stderr.count("Filesystem access denied: path is outside the execution workspace") == 1


def test_guard_allows_relative_makedirs_for_output_directories(tmp_path: Path) -> None:
    """os.makedirs with a relative path must succeed — used by matplotlib and
    customer code to create output subdirectories within the workspace."""
    result = _run_guarded(
        tmp_path,
        "import os\nos.makedirs('output/charts', exist_ok=True)\nprint('ok')\n",
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
    assert DENIAL_MARKER not in result.stderr


def test_guard_sets_mplconfigdir_to_workspace_relative_path(tmp_path: Path) -> None:
    """install_guard sets MPLCONFIGDIR to a relative path so matplotlib can
    create its config dir inside the workspace without hitting an absolute-path
    denial."""
    result = _run_guarded(
        tmp_path,
        "import os\n"
        "mpldir = os.environ.get('MPLCONFIGDIR', '')\n"
        "print('relative' if not os.path.isabs(mpldir) else 'absolute')\n",
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "relative"
    assert DENIAL_MARKER not in result.stderr


@pytest.mark.usefixtures("thread_headroom")
def test_guard_allows_matplotlib_png_generation(tmp_path: Path) -> None:
    """matplotlib.pyplot.savefig must complete without filesystem denials when
    MPLCONFIGDIR resolves to an absolute path inside the workspace.  Subprocess
    denials for font-discovery tools (fc-list, system_profiler) are expected
    and must not prevent the chart from being saved."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = _run_guarded_as_file_in_workspace(
        workspace,
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3], [4, 5, 6])\n"
        "plt.savefig('chart.png')\n"
        "print('saved')\n",
        # Use the system's RLIMIT_NPROC so the sandbox doesn't reduce threads below
        # the environment's existing process count, which would crash OpenBLAS/matplotlib.
        max_threads=resource.getrlimit(resource.RLIMIT_NPROC)[0],
        extra_env={"OPENBLAS_NUM_THREADS": "1"},
        skip_on_spawn_refused=True,
    )
    assert result.returncode == 0
    assert "saved" in result.stdout
    fs_denials = [
        d for d in extract_denial_events(result.stderr) if d.get("reason") != "process_creation_not_supported"
    ]
    assert fs_denials == [], f"Unexpected filesystem denials: {fs_denials}"


@pytest.mark.usefixtures("thread_headroom")
def test_guard_allows_openpyxl_to_save_workbook(tmp_path: Path) -> None:
    """openpyxl uses NamedTemporaryFile (absolute path in WORKSPACE_TMP) during
    save and removes it in an atexit handler.  It also calls mimetypes which
    probes /etc/mime.types with a read-only open.  Neither should produce denial
    markers or crash the process."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = _run_guarded_as_file_in_workspace(
        workspace,
        "import openpyxl\n"
        "wb = openpyxl.Workbook()\n"
        "ws = wb.active\n"
        "ws['A1'] = 'test'\n"
        "wb.save('out.xlsx')\n"
        "print('saved')\n",
        max_threads=resource.getrlimit(resource.RLIMIT_NPROC)[0],
        extra_env={"OPENBLAS_NUM_THREADS": "1"},
        skip_on_spawn_refused=True,
    )
    assert result.returncode == 0
    assert "saved" in result.stdout
    assert DENIAL_MARKER not in result.stderr


def _run_guarded_with_limits(
    workspace_root: Path,
    customer_code: str,
    *,
    max_threads: int = 64,
    max_open_files: int = 256,
) -> subprocess.CompletedProcess[str]:
    script = build_guarded_python_script(
        customer_code,
        workspace_root=str(workspace_root),
        max_threads=max_threads,
        max_open_files=max_open_files,
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=workspace_root,
        env=_clean_env(),
        text=True,
        capture_output=True,
        check=False,
    )


def test_prelude_enforces_thread_limit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = _run_guarded_with_limits(
        workspace,
        "import resource; soft, hard = resource.getrlimit(resource.RLIMIT_NPROC); print(soft)",
        max_threads=16,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "16"


def test_prelude_enforces_open_files_limit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = _run_guarded_with_limits(
        workspace,
        "import resource; soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE); print(soft)",
        max_open_files=48,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "48"


def test_prelude_uses_default_limits_without_explicit_params(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = _run_guarded_in_workspace(
        workspace,
        "import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[0])",
    )
    assert result.returncode == 0
    assert int(result.stdout.strip()) == 64


def test_prelude_clamps_soft_limit_when_hard_ceiling_is_lower(tmp_path: Path) -> None:
    """If the container's pre-existing hard RLIMIT_NPROC is below the configured cap,
    setrlimit((soft, hard)) must not raise ValueError for soft > hard; the effective
    soft limit should be clamped to the lower hard ceiling instead of silently
    leaving the original (uncapped) limit in place."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guarded_script = build_guarded_python_script(
        "import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[0])",
        workspace_root=str(workspace),
        max_threads=256,
    )
    wrapper_script = (
        "import resource\n"
        "_soft, _hard = resource.getrlimit(resource.RLIMIT_NPROC)\n"
        "_capped_soft = 100 if _soft < 0 else min(100, _soft)\n"
        "resource.setrlimit(resource.RLIMIT_NPROC, (_capped_soft, 100))\n"
        f"exec({guarded_script!r})\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", wrapper_script],
        cwd=workspace,
        env=_clean_env(),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) == 100


@pytest.mark.parametrize(
    ("threads", "soft", "skips"),
    [
        (10, 100, False),
        (91, 100, False),
        (92, 100, True),
        (99, 100, True),
        (100, 100, True),
        (150, 100, True),
        (500, -1, False),
        (None, 100, False),
    ],
    ids=["below", "just-below-margin", "at-margin", "just-below-limit", "at-limit", "above", "unlimited", "unreadable"],
)
def test_thread_headroom_skip_reason(threads: int | None, soft: int, skips: bool) -> None:
    reason = _thread_headroom_skip_reason(threads, soft)

    if not skips:
        assert reason is None
        return
    assert reason is not None
    assert f"{threads} threads" in reason
    assert f"soft limit of {soft}" in reason


def _fake_process(proc: Path, pid: int, uid: int, threads: int) -> None:
    pid_dir = proc / str(pid)
    (pid_dir / "task").mkdir(parents=True)
    for tid in range(threads):
        (pid_dir / "task" / str(pid + tid)).mkdir()
    (pid_dir / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")


def test_user_thread_count_counts_only_own_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    _fake_process(tmp_path, 10, uid=1000, threads=3)
    _fake_process(tmp_path, 20, uid=1000, threads=5)
    _fake_process(tmp_path, 30, uid=0, threads=40)
    (tmp_path / "self").mkdir()

    assert _user_thread_count(tmp_path) == 8


def test_user_thread_count_skips_process_that_exited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    _fake_process(tmp_path, 10, uid=1000, threads=2)
    (tmp_path / "20").mkdir()

    assert _user_thread_count(tmp_path) == 2


def test_user_thread_count_is_none_without_proc(tmp_path: Path) -> None:
    assert _user_thread_count(tmp_path / "missing") is None


def _refuse_spawn(err: int):
    def run(*_args, **_kwargs):
        raise BlockingIOError(err, os.strerror(err))

    return run


def test_refused_spawn_skips_a_guarded_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _refuse_spawn(errno.EAGAIN))
    with pytest.raises(pytest.skip.Exception, match="EAGAIN"):
        _run_guarded_as_file_in_workspace(tmp_path, "print(1)", skip_on_spawn_refused=True)


def test_refused_spawn_still_fails_an_unguarded_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _refuse_spawn(errno.EAGAIN))
    with pytest.raises(BlockingIOError):
        _run_guarded_as_file_in_workspace(tmp_path, "print(1)")


def test_other_spawn_errors_are_not_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _refuse_spawn(errno.EACCES))
    with pytest.raises(BlockingIOError):
        _run_guarded_as_file_in_workspace(tmp_path, "print(1)", skip_on_spawn_refused=True)
