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

import threading
from unittest.mock import patch

from codemie_tools.base.file_object import FileObject

from codemie.service.file_service.decoded_csv import get_decoded_csv
from codemie.service.file_service.shared_file_text import SharedFileText


def _run_threads(count, target):
    barrier = threading.Barrier(count)
    results = [None] * count
    errors = []

    def worker(index):
        barrier.wait()
        try:
            results[index] = target()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return results, errors


class TestGetDecodedCsv:
    def test_decodes_once_for_four_threads(self):
        shared = SharedFileText()
        csv = FileObject(name="d.csv", content=b"a,b\n1,2\n", mime_type="text/csv", owner="u1")
        other = FileObject(name="r.pdf", content=b"%PDF", mime_type="application/pdf", owner="u1")

        with patch.object(FileObject, "to_string_content", return_value="a,b\n1,2\n") as decode:
            results, errors = _run_threads(4, lambda: get_decoded_csv([csv, other], shared=shared))

        assert errors == []
        assert results == [{"d.csv": "a,b\n1,2\n"}] * 4
        assert decode.call_count == 1

    def test_without_holder_decodes_per_call(self):
        csv = FileObject(name="d.csv", content=b"a,b\n", mime_type="text/csv", owner="u1")

        assert get_decoded_csv([csv]) == {"d.csv": "a,b\n"}

    def test_csv_extension_with_another_mime_is_decoded_and_shared(self):
        shared = SharedFileText()
        csv = FileObject(name="Data.CSV", content=b"a,b\n", mime_type="application/vnd.ms-excel", owner="u1")

        with patch.object(FileObject, "to_string_content", return_value="a,b\n") as decode:
            first = get_decoded_csv([csv], shared=shared)
            second = get_decoded_csv([csv], shared=shared)

        assert first == second == {"Data.CSV": "a,b\n"}
        assert decode.call_count == 1

    def test_non_csv_file_is_skipped(self):
        pdf = FileObject(name="r.pdf", content=b"%PDF", mime_type="application/pdf", owner="u1")

        assert get_decoded_csv([pdf]) == {}

    def test_selection_follows_is_csv_file(self):
        from codemie_tools.file_analysis.csv.tools import is_csv_file

        files = [
            FileObject(name="a.csv", content=b"x", mime_type="text/csv", owner="u1"),
            FileObject(name="B.CSV", content=b"x", mime_type="application/vnd.ms-excel", owner="u1"),
            FileObject(name="c.bin", content=b"x", mime_type="text/csv", owner="u1"),
            FileObject(name="d.txt", content=b"x", mime_type="text/plain", owner="u1"),
        ]

        assert set(get_decoded_csv(files)) == {f.name for f in files if is_csv_file(f)} == {"a.csv", "B.CSV", "c.bin"}
