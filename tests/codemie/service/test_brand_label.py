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

from pathlib import Path
from unittest.mock import patch

import pytest

from codemie.service import brand_label
from codemie.service.brand_label import LEGACY_GENERIC_THOUGHTS_LABEL, generic_thoughts_label
from codemie.service.email_brand.loader import reset_email_brand_cache


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_email_brand_cache()
    yield
    reset_email_brand_cache()


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "brand.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_no_brand_file_returns_legacy_label(monkeypatch, tmp_path):
    monkeypatch.delenv("BRAND_CONFIG_PATH", raising=False)
    missing = tmp_path / "missing.yaml"
    with patch("codemie.service.brand_label.brand_config_path", return_value=missing):
        assert generic_thoughts_label() == "CodeMie Thoughts"
    assert LEGACY_GENERIC_THOUGHTS_LABEL == "CodeMie Thoughts"
    assert brand_label.LEGACY_GENERIC_THOUGHTS_LABEL


def test_valid_brand_file_uses_product_name(monkeypatch, tmp_path):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(_write(tmp_path, "identity:\n  productName: Acme\n")))
    assert generic_thoughts_label() == "Acme Thoughts"


@pytest.mark.parametrize("content", ["identity: [unclosed", "identity:\n  productName: Acme\nbogus: 1\n"])
def test_invalid_brand_file_returns_legacy_label(monkeypatch, tmp_path, content):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(_write(tmp_path, content)))
    assert generic_thoughts_label() == "CodeMie Thoughts"


def test_loader_failure_returns_legacy_label(monkeypatch, tmp_path):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(_write(tmp_path, "identity:\n  productName: Acme\n")))
    with patch("codemie.service.brand_label.get_email_brand", side_effect=Exception("boom")):
        assert generic_thoughts_label() == "CodeMie Thoughts"


def test_brand_file_without_product_name_returns_legacy_label(monkeypatch, tmp_path):
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(_write(tmp_path, "links:\n  docs: https://example.com\n")))
    assert generic_thoughts_label() == "CodeMie Thoughts"
