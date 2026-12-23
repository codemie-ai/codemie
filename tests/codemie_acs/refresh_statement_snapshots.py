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

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from statement_snapshots import (
    MANIFEST_PATH,
    SNAPSHOT_DIR,
    expected_golden,
    expected_manifest,
    manifest_text,
    revision_of,
    snapshot_file_text,
)
from statement_texts import statement_texts

from codemie_acs.service import rule_revision


def refresh(directory: Path = SNAPSHOT_DIR) -> None:
    texts = statement_texts()
    golden = expected_golden(texts)
    directory.mkdir(parents=True, exist_ok=True)
    for path in directory.glob("*.sql"):
        if path.stem not in golden:
            path.unlink()
    for key, sql in golden.items():
        (directory / f"{key}.sql").write_text(snapshot_file_text(sql))
    (directory / MANIFEST_PATH.name).write_text(manifest_text(expected_manifest(texts)))
    revision_path = Path(rule_revision.__file__)
    revision_path.write_text(revision_path.read_text().replace(rule_revision.RULE_REVISION, revision_of(texts)))


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Refresh the statement snapshots, or print one statement.")
    parser.add_argument("--dump", metavar="KEY", help="print the full SQL of any one statement")
    options = parser.parse_args(arguments)
    if options.dump is None:
        refresh()
        return
    texts = statement_texts()
    if options.dump not in texts:
        parser.error(f"no statement {options.dump}")
    sys.stdout.write(f"{texts[options.dump]}\n")


if __name__ == "__main__":
    main()
