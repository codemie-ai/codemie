#!/usr/bin/env python3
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

"""Benchmark of bounded encoding detection and of shared converted text (EPMCDME-16938).

It prints a Markdown report to paste into the MR. It gates nothing and is not part of the pytest run.

    poetry run python scripts/benchmark_encoding_detection.py            # full sizes (a few minutes)
    poetry run python scripts/benchmark_encoding_detection.py --quick    # small sizes, a smoke test

Sections: detection on a dense Windows-1251 file, the ASCII offset scan, setup time of four subagent children
with and without the shared holder (converted files and CSV apart), and peak memory of shared text against
per-child copies. The cache storage is a real FileSystemRepository in a temporary directory.
Progress goes to stderr and the Markdown report goes to stdout.
"""

from __future__ import annotations

import argparse
import contextlib
import gc
import logging
import platform
import random
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

MIB = 1024 * 1024
SECONDS_PRECISION_LIMIT = 10  # below this many seconds, show milliseconds
CHILDREN = 4
SENTENCES = (
    "Съешь же ещё этих мягких французских булок, да выпей чаю.",
    "Широкая электрификация южных губерний даст мощный толчок подъёму сельского хозяйства.",
    "В чащах юга жил бы цитрус? Да, но фальшивый экземпляр.",
    "Эй, жлоб! Где туз? Прячь юных съёмщиц в шкаф.",
    "Любя, съешь щипцы, вздохнёт мэр, кайф жгуч.",
    "Объём заказа вырос на двенадцать процентов по сравнению с прошлым кварталом.",
    "Отчёт о проделанной работе передан руководителю проекта на согласование.",
    "Система хранит файлы пользователей и кэширует результат преобразования в формат markdown.",
)
LATIN_TEXT = "Café über the bridge, naïve résumé façade. "


def err(line: str) -> None:
    sys.stderr.write(f"{line}\n")
    sys.stderr.flush()


def out(line: str = "") -> None:
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def table(headers: list[str], rows: list[list[str]]) -> None:
    out("| " + " | ".join(headers) + " |")
    out("|" + "|".join(["---"] * len(headers)) + "|")
    for row in rows:
        out("| " + " | ".join(row) + " |")
    out()


def seconds(value: float) -> str:
    return f"{value:.3f}" if value < SECONDS_PRECISION_LIMIT else f"{value:.1f}"


def mib(value: float) -> str:
    return f"{value / MIB:.1f}"


def timed(fn: Callable[[], object]) -> tuple[float, object]:
    start = time.perf_counter()
    result = fn()
    return time.perf_counter() - start, result


def median_time(fn: Callable[[], object], repeat: int) -> tuple[float, object]:
    times: list[float] = []
    result: object = None
    for _ in range(repeat):
        elapsed, result = timed(fn)
        times.append(elapsed)
    return statistics.median(times), result


def load_deps() -> SimpleNamespace:
    """Import the application modules. Their import prints log lines to stdout, so it goes to stderr."""
    with contextlib.redirect_stdout(sys.stderr):
        import chardet

        from codemie.configs import config
        from codemie.repository.file_system_repository import FileSystemRepository
        from codemie.service.file_service import markdown_cache_service as mcs
        from codemie.service.file_service.decoded_csv import get_decoded_csv
        from codemie.service.file_service.shared_file_text import SharedFileText
        from codemie_tools.base.file_object import _DETECT_WINDOW, FileObject, decode_text_bytes

        try:
            import charset_normalizer
        except ImportError:
            charset_normalizer = None
    logging.disable(logging.ERROR)
    return SimpleNamespace(
        chardet=chardet,
        charset_normalizer=charset_normalizer,
        config=config,
        FileSystemRepository=FileSystemRepository,
        mcs=mcs,
        get_decoded_csv=get_decoded_csv,
        SharedFileText=SharedFileText,
        FileObject=FileObject,
        decode_text_bytes=decode_text_bytes,
        window=_DETECT_WINDOW,
    )


def build_cp1251(size: int) -> bytes:
    """Dense Windows-1251 text of exactly `size` bytes: every sentence is Cyrillic."""
    rng = random.Random(16938)  # noqa: S311 - fixed seed for a repeatable fixture, not security
    block = bytearray()
    while len(block) < MIB:
        block += (rng.choice(SENTENCES) + " ").encode("cp1251")
    repeats = size // len(block) + 1
    return bytes((bytes(block) * repeats)[:size])


def build_cp1251_csv(size: int) -> bytes:
    rng = random.Random(16938)  # noqa: S311
    rows = bytearray(b"id;name;comment\r\n")
    index = 0
    while len(rows) < size:
        index += 1
        rows += f"{index};{rng.choice(SENTENCES)[:20]};{rng.choice(SENTENCES)}\r\n".encode("cp1251")
    return bytes(rows[:size])


def build_pdf(pages: int, lines_per_page: int = 40) -> bytes:
    """A minimal valid PDF with plain Helvetica text lines. No dependency is needed."""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    page_ids: list[int] = []
    for page in range(pages):
        lines = [
            f"BT /F1 10 Tf 40 {780 - 18 * n} Td (Page {page} line {n}: quarterly report text for the benchmark) Tj ET"
            for n in range(lines_per_page)
        ]
        stream = "\n".join(lines).encode("ascii")
        content_id = len(objects) + 2
        page_ids.append(len(objects) + 1)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("ascii")
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode("ascii")
    body = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
    xref_at = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii")
    for offset in offsets:
        body += f"{offset:010d} 00000 n \n".encode("ascii")
    body += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii")
    return bytes(body)


# ---------------------------------------------------------------- detection


def section_detection(deps: SimpleNamespace, size: int, repeat: int) -> None:
    err(f"detection: building {size / MIB:.0f} MiB Windows-1251 fixture")
    data = build_cp1251(size)
    window = data[: deps.window]
    out("## 1. Detection on a dense Windows-1251 file")
    out()
    out(f"Fixture: {len(data) / MIB:.1f} MiB of Cyrillic text in Windows-1251, window {deps.window // MIB} MiB.")
    out()
    rows: list[list[str]] = []

    def detect(buf: bytes) -> str:
        return str((deps.chardet.detect(buf) or {}).get("encoding"))

    err("detection: chardet.detect on the whole buffer (slow on the full size)")
    elapsed, enc = timed(lambda: detect(data))
    rows.append(["`chardet.detect`, whole buffer (old behaviour)", seconds(elapsed), f"{enc}"])
    err("detection: decode_text_bytes on the whole buffer")
    elapsed, text = median_time(lambda: deps.decode_text_bytes(data), repeat)
    rows.append(["`decode_text_bytes`, whole buffer (new)", seconds(elapsed), f"{len(text)} chars"])  # type: ignore[arg-type]
    elapsed, enc = median_time(lambda: detect(window), repeat)
    rows.append(["`chardet.detect`, one 1 MiB window alone", seconds(elapsed), f"{enc}"])

    def four_threads() -> float:
        barrier = threading.Barrier(CHILDREN)

        def work() -> None:
            barrier.wait()
            detect(window)

        threads = [threading.Thread(target=work) for _ in range(CHILDREN)]
        start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return time.perf_counter() - start

    wall = statistics.median(four_threads() for _ in range(repeat))
    rows.append(
        [
            f"`chardet.detect`, 1 MiB window, {CHILDREN} threads at once (wall time)",
            seconds(wall),
            "pure Python, GIL bound",
        ]
    )
    if deps.charset_normalizer is None:
        rows.append(["`charset_normalizer.from_bytes`, whole buffer", "n/a", "not importable"])
    else:
        err("detection: charset_normalizer.from_bytes on the whole buffer")

        def normalizer() -> str:
            best = deps.charset_normalizer.from_bytes(data).best()
            return str(best.encoding) if best else "None"

        elapsed, enc = timed(normalizer)
        rows.append(["`charset_normalizer.from_bytes`, whole buffer", seconds(elapsed), f"{enc}"])
    table(["Step", "Seconds", "Note"], rows)


# ---------------------------------------------------------------- ASCII offset scan

_NON_ASCII = re.compile(rb"[\x80-\xff]")


def ascii_scan_offset(data: bytes) -> int:
    try:
        data.decode("ascii")
    except UnicodeDecodeError as error:
        return error.start
    return -1


def regex_scan_offset(data: bytes) -> int:
    found = _NON_ASCII.search(data)
    return found.start() if found else -1


def section_offset_scan(size: int, repeat: int) -> None:
    out(f"## 2. ASCII offset scan on Python {platform.python_version()}")
    out()
    out(f"Buffer {size / MIB:.0f} MiB. The first non-ASCII byte sits at the given position.")
    out()
    rows: list[list[str]] = []
    for label, position in (("start", 0), ("middle", size // 2), ("end", size - 1)):
        data = b"a" * position + b"\xe0" + b"a" * (size - position - 1)
        t_ascii, found = median_time(lambda d=data: ascii_scan_offset(d), repeat)
        t_regex, found_regex = median_time(lambda d=data: regex_scan_offset(d), repeat)
        assert found == found_regex == position  # noqa: S101 - benchmark self-check
        rows.append([label, seconds(t_ascii * 1000), seconds(t_regex * 1000)])
    table(["First non-ASCII byte at", '`decode("ascii")` ms', "regex `[\\x80-\\xff]` ms"], rows)


# ---------------------------------------------------------------- 4-child setup


class CountingRepo:
    """FileSystemRepository wrapper that counts reads and writes, like the counting double in the unit tests."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.reads = 0
        self.writes = 0
        self._lock = threading.Lock()

    def read_file(self, file_name, owner, mime_type=None):
        with self._lock:
            self.reads += 1
        return self.inner.read_file(file_name=file_name, owner=owner, mime_type=mime_type)

    def write_file(self, name, mime_type, owner, content=None):
        with self._lock:
            self.writes += 1
        return self.inner.write_file(name=name, mime_type=mime_type, owner=owner, content=content)


class FixedFactory:
    def __init__(self, repo) -> None:
        self.repo = repo

    def get_current_repository(self):
        return self.repo


def run_children(count: int, target: Callable[[], object]) -> float:
    """Wall time of `count` threads that start together and run `target`."""
    barrier = threading.Barrier(count)
    errors: list[BaseException] = []

    def worker() -> None:
        barrier.wait()
        try:
            target()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(count)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - start
    if errors:
        raise errors[0]
    return elapsed


def converted_setup(  # noqa: PLR0913 - one benchmark row needs all of these inputs
    deps: SimpleNamespace, label: str, file_name: str, mime_type: str, content, storage_dir: str, repeat: int
) -> list[list[str]]:
    """Rows for one file: warm and cold cache, with and without the holder."""
    owner = "bench-owner"
    inner = deps.FileSystemRepository()
    repo = CountingRepo(inner)
    service = deps.mcs.MarkdownCacheService()
    converts = [0]
    real_convert = deps.mcs.convert_file_to_markdown

    def counting_convert(*args, **kwargs):
        converts[0] += 1
        return real_convert(*args, **kwargs)

    def make_file() -> object:
        return deps.FileObject(name=file_name, mime_type=mime_type, owner=owner, content=content)

    rows: list[list[str]] = []
    with (
        patch.object(deps.mcs, "FileRepositoryFactory", lambda: FixedFactory(repo)),
        patch.object(deps.mcs, "convert_file_to_markdown", counting_convert),
    ):
        for cache_state in ("cold", "warm"):
            for holder in (False, True):
                times: list[float] = []
                for _ in range(repeat):
                    if cache_state == "cold":
                        shutil.rmtree(f"{storage_dir}/{owner}", ignore_errors=True)
                    else:
                        service.get_or_convert(make_file(), repo=repo)  # fill the cache
                    repo.reads = repo.writes = converts[0] = 0
                    shared = deps.SharedFileText() if holder else None
                    files = [[make_file()] for _ in range(CHILDREN)]
                    index = iter(range(CHILDREN))
                    lock = threading.Lock()

                    def child(files=files, index=index, lock=lock, shared=shared) -> None:
                        with lock:
                            mine = files[next(index)]
                        service.get_preconverted(mine, shared=shared)

                    times.append(run_children(CHILDREN, child))
                rows.append(
                    [
                        label,
                        cache_state,
                        "with holder" if holder else "without holder",
                        seconds(statistics.median(times)),
                        str(repo.reads),
                        str(converts[0]),
                        str(repo.writes),
                    ]
                )
    return rows


def section_setup(deps: SimpleNamespace, text_size: int, pdf_pages: int, csv_size: int, repeat: int) -> None:  # noqa: PLR0915 - one linear benchmark section
    storage_dir = tempfile.mkdtemp(prefix="bench-files-")
    old_dir = deps.config.FILES_STORAGE_DIR
    deps.config.FILES_STORAGE_DIR = storage_dir
    try:
        out(f"## 3. Setup time of {CHILDREN} subagent children")
        out()
        out(
            "Cache storage: `FileSystemRepository` (real files in a temporary directory). "
            "It returns `str` for `text/*` and `bytes` for other types, so both content shapes "
            "are shown for plain text. "
            f"Seconds are the median wall time of {CHILDREN} threads that call `get_preconverted` for one file, "
            f"over {repeat} run(s). Counts are from the last run."
        )
        out()
        out("### 3a. Converted to markdown (plain text and PDF)")
        out()
        text_bytes = build_cp1251(text_size)
        pdf = build_pdf(pdf_pages)
        rows: list[list[str]] = []
        err("setup: plain text, bytes content")
        rows += converted_setup(
            deps,
            f"plain text {text_size / MIB:.0f} MiB cp1251, bytes content",
            "notes.txt",
            "text/plain",
            text_bytes,
            storage_dir,
            repeat,
        )
        err("setup: plain text, str content")
        rows += converted_setup(
            deps,
            f"plain text {text_size / MIB:.0f} MiB, str content (filesystem shape)",
            "notes.txt",
            "text/plain",
            text_bytes.decode("cp1251"),
            storage_dir,
            repeat,
        )
        err("setup: PDF")
        rows += converted_setup(
            deps, f"PDF, {pdf_pages} generated pages", "report.pdf", "application/pdf", pdf, storage_dir, repeat
        )
        table(["File", "Cache", "Holder", "Seconds", "Cache reads", "Conversions", "Cache writes"], rows)
        out(
            f"PDF source: a minimal PDF written by this script ({pdf_pages} pages, 40 Helvetica lines each, "
            f"{len(pdf) / 1024:.0f} KiB), converted by the real MarkItDown path. "
            "Real PDFs with images or tables cost more."
        )
        out()
        out(
            "The cp1251 plain text converts fast because MarkItDown reads a charset hint from its first 4 KiB, "
            "so the bounded decode ladder is not reached. The ladder cost shows in the CSV rows. "
            "The `str` rows hold UTF-8 text after `bytes_content()`, which also skips detection."
        )
        out()
        out("### 3b. CSV (decode only, no cache)")
        out()
        out(
            "CSV skips the markdown cache. Each child decodes the raw file; "
            "`pd.read_csv` stays per child and is not measured. "
            f"Seconds are the median wall time of {CHILDREN} threads that call `get_decoded_csv`, over {repeat} run(s)."
        )
        out()
        csv_bytes = build_cp1251_csv(csv_size)
        csv_rows: list[list[str]] = []
        for shape, content in (
            ("bytes content", csv_bytes),
            ("str content (filesystem shape)", csv_bytes.decode("cp1251")),
        ):
            for holder in (False, True):
                decodes = [0]
                real_decode = deps.FileObject.to_string_content

                def counting_decode(file_content, decodes=decodes, real_decode=real_decode):
                    decodes[0] += 1
                    return real_decode(file_content)

                times = []
                with patch.object(deps.FileObject, "to_string_content", staticmethod(counting_decode)):
                    for _ in range(repeat):
                        decodes[0] = 0
                        shared = deps.SharedFileText() if holder else None
                        files = [
                            [
                                deps.FileObject(
                                    name="data.csv", mime_type="text/csv", owner="bench-owner", content=content
                                )
                            ]
                            for _ in range(CHILDREN)
                        ]
                        counter = iter(range(CHILDREN))
                        lock = threading.Lock()

                        def child(files=files, counter=counter, lock=lock, shared=shared) -> None:
                            with lock:
                                mine = files[next(counter)]
                            deps.get_decoded_csv(mine, shared=shared)

                        times.append(run_children(CHILDREN, child))
                csv_rows.append(
                    [
                        f"CSV {csv_size / MIB:.0f} MiB cp1251, {shape}",
                        "with holder" if holder else "without holder",
                        seconds(statistics.median(times)),
                        str(decodes[0]),
                    ]
                )
        table(["File", "Holder", "Seconds", "Decodes"], csv_rows)
        out("`str` content needs no decode (`to_string_content` returns it as is), so the holder saves nothing there.")
        out()
    finally:
        deps.config.FILES_STORAGE_DIR = old_dir
        shutil.rmtree(storage_dir, ignore_errors=True)


# ---------------------------------------------------------------- memory


class CachedRepo:
    """Repository double: every read returns the same cached markdown bytes. Writes are ignored."""

    def __init__(self, deps: SimpleNamespace, payload: bytes) -> None:
        self.deps = deps
        self.payload = payload

    def read_file(self, file_name, owner, mime_type=None):  # noqa: ARG002 - matches the repository signature
        return self.deps.FileObject(
            name=file_name, mime_type="application/octet-stream", owner=owner, content=self.payload
        )

    def write_file(self, name, mime_type, owner, content=None):  # noqa: ARG002 - matches the repository signature
        return None


def peak_for(deps: SimpleNamespace, path: str, text: str, holder: bool) -> tuple[float, float]:
    """Return (peak bytes, bytes held at the end) while CHILDREN children hold their setup text."""
    raw = text.encode("utf-8")
    gc.collect()
    tracemalloc.start()
    try:
        raw_copies = [bytes(bytearray(raw)) for _ in range(CHILDREN)]  # every child loads its own raw file
        repo = CachedRepo(deps, raw)
        shared = deps.SharedFileText() if holder else None
        service = deps.mcs.MarkdownCacheService()
        kept: list[dict[str, str]] = []
        tracemalloc.reset_peak()
        with patch.object(deps.mcs, "FileRepositoryFactory", lambda: FixedFactory(repo)):
            for index in range(CHILDREN):
                if path == "markdown":
                    fo = deps.FileObject(
                        name="notes.txt", mime_type="text/plain", owner="bench-owner", content=raw_copies[index]
                    )
                    kept.append(service.get_preconverted([fo], shared=shared))
                else:
                    fo = deps.FileObject(
                        name="data.csv", mime_type="text/csv", owner="bench-owner", content=raw_copies[index]
                    )
                    kept.append(deps.get_decoded_csv([fo], shared=shared))
        current, peak = tracemalloc.get_traced_memory()
        del kept, raw_copies
        return float(peak), float(current)
    finally:
        tracemalloc.stop()


def section_memory(deps: SimpleNamespace, chars: int) -> None:
    out("## 4. Peak memory of shared text against per-child copies")
    out()
    out(
        f"{CHILDREN} children hold their setup text at the same time. The text has {chars / MIB:.0f} Mi characters. "
        "Raw bytes count: every child holds its own raw copy in both columns, and the cache read bytes (warm cache, "
        "`markdown` path) stay referenced by the repository double. Peak is the `tracemalloc` peak. "
        "A 4-byte character makes Python store the whole string at 4 bytes per character."
    )
    out()
    base = (LATIN_TEXT * (chars // len(LATIN_TEXT) + 1))[: chars - 1]
    kinds = (("Latin-only (1 byte per character)", base + "x"), ("with one 4-byte character", base + "\U0001f600"))
    rows: list[list[str]] = []
    for label, text in kinds:
        for path in ("markdown", "csv"):
            err(f"memory: {label}, {path}")
            separate, _ = peak_for(deps, path, text, holder=False)
            shared_peak, _ = peak_for(deps, path, text, holder=True)
            rows.append(
                [
                    label,
                    "converted (warm cache)" if path == "markdown" else "CSV decode",
                    f"{len(text.encode('utf-8')) / MIB:.1f}",
                    mib(sys.getsizeof(text)),
                    mib(separate),
                    mib(shared_peak),
                    f"{separate / shared_peak:.2f}x",
                ]
            )
    table(
        [
            "Text",
            "Path",
            "Raw MiB (per child)",
            "str MiB (one copy)",
            "Peak MiB, per-child copies",
            "Peak MiB, shared",
            "Ratio",
        ],
        rows,
    )


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quick", action="store_true", help="small sizes for a smoke test (seconds, not minutes)")
    ap.add_argument("--repeat", type=int, default=3, help="runs per timing, the median is reported (default: 3)")
    args = ap.parse_args(argv)

    if args.quick:
        det_size, scan_size, text_size, pdf_pages, csv_size, mem_chars = 8 * MIB, 16 * MIB, MIB, 10, 2 * MIB, MIB
    else:
        det_size, scan_size, text_size, pdf_pages, csv_size, mem_chars = (
            67 * MIB,
            67 * MIB,
            8 * MIB,
            200,
            16 * MIB,
            67 * MIB,
        )

    deps = load_deps()
    out("# Encoding detection and shared file text benchmark (EPMCDME-16938)")
    out()
    out(
        f"Python {platform.python_version()} on {platform.system()} {platform.machine()}, "
        f"chardet {deps.chardet.__version__}, "
        f"charset_normalizer {getattr(deps.charset_normalizer, '__version__', 'n/a')}. "
        f"Mode: {'quick (small sizes, numbers are not comparable)' if args.quick else 'full'}."
    )
    out()
    section_detection(deps, det_size, args.repeat)
    section_offset_scan(scan_size, max(args.repeat, 5))
    section_setup(deps, text_size, pdf_pages, csv_size, args.repeat)
    section_memory(deps, mem_chars)
    return 0


if __name__ == "__main__":
    sys.exit(main())
