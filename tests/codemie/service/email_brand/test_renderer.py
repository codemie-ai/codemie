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

import re
from pathlib import Path
from unittest.mock import patch

import jinja2
import pytest

import codemie
from codemie.service.email_brand import render, reset_email_brand_cache
from codemie.service.email_brand.renderer import _REQUIRED

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
VENDOR = ("codemie", "epam", "ai/run")

BRANDED = """
identity:
  productName: Acme
email:
  senderName: Acme Mailer
  signature: "Cheers, {productName} crew"
  palette:
    primary: "#123abc"
    primaryText: "#fefefe"
    text: "#222222"
    background: "#eeeeee"
    surface: "#fafafa"
  images:
    logo: logo.png
  messages:
    verification: {subject: "Acme verify", heading: "Hello Acme", intro: "Branded intro", buttonLabel: "Go", footer: "Branded foot"}
    password_reset: {subject: "Acme reset", heading: "Reset Acme", intro: "Branded reset", buttonLabel: "Go", footer: "Branded foot"}
    budget_soft_limit: {subject: "Acme soft", heading: "Soft Acme", intro: "Branded soft", buttonLabel: "Go", footer: "Branded foot"}
    budget_stopped: {subject: "Stopped {projectName} / {costCenterName}", heading: "Halt", intro: "Branded stopped {projectName}"}
    budget_restored: {subject: "Back {projectName}", heading: "Back", intro: "Branded restored {projectName}"}
"""

SIBLINGS = [
    type(
        "S", (), {"category": "llm", "budget_name": "n1", "soft_budget": 5.0, "max_budget": 10.0, "triggered": True}
    )(),
    type(
        "S",
        (),
        {"category": "embedding", "budget_name": "n2", "soft_budget": 1.5, "max_budget": 3.0, "triggered": False},
    )(),
]

DATA = {
    "verification": {"verifyUrl": "https://x.example/verify-email?token=abc", "userName": "u"},
    "password_reset": {"resetUrl": "https://x.example/reset-password?token=abc"},
    "budget_soft_limit": {
        "budget_name": "Budget1",
        "budget_id": "b1",
        "current_spend": 85.0,
        "soft_limit": 80.0,
        "admin_link": "https://x.example/budgets",
        "project_name": "Proj",
        "budget_category": "llm",
        "sibling_budgets": SIBLINGS,
    },
    "budget_stopped": {"projectName": "Proj", "cause": "cost_center", "costCenterName": "CC1"},
    "budget_restored": {"projectName": "Proj", "costCenterName": None},
}
IDS = list(DATA)


@pytest.fixture
def default_brand(tmp_path, monkeypatch):
    (tmp_path / "none.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(tmp_path))
    reset_email_brand_cache()
    yield tmp_path
    reset_email_brand_cache()


@pytest.fixture
def branded(tmp_path, monkeypatch):
    (tmp_path / "logo.png").write_bytes(PNG)
    (tmp_path / "brand.yaml").write_text(BRANDED, encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "brand.yaml"))
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(tmp_path))
    reset_email_brand_cache()
    yield tmp_path
    reset_email_brand_cache()


def use_brand(tmp_path, monkeypatch, text: str):
    (tmp_path / "brand.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "brand.yaml"))
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(tmp_path))
    reset_email_brand_cache()


@pytest.mark.parametrize("mid", IDS)
def test_default_render_is_neutral(default_brand, mid):
    out = render(mid, DATA[mid])
    low = (out.subject + out.html).lower()
    for word in VENDOR:
        assert word not in low
    assert "Platform" in out.html or mid.startswith("budget_s")
    assert "The Platform Team" in out.html
    assert "<img" not in out.html
    assert out.inline_images == []
    assert not re.search(r"""src=["']https?:""", out.html)
    assert "background-image" not in out.html


def test_default_verification_has_url_and_product(default_brand):
    out = render("verification", DATA["verification"])
    assert "Platform" in out.subject
    assert DATA["verification"]["verifyUrl"] in out.html


@pytest.mark.parametrize("mid", IDS)
def test_branded_render(branded, mid):
    out = render(mid, DATA[mid])
    assert "#123ABC" in out.html
    assert "#FEFEFE" in out.html
    assert "cid:brand-logo" in out.html
    assert len(out.inline_images) == 1
    assert out.inline_images[0].cid == "brand-logo"
    assert out.inline_images[0].data == PNG
    assert "Cheers, Acme crew" in out.html
    assert "Branded" in out.html or mid.startswith("budget_s") and "Halt" in out.html or "Back" in out.html
    assert not re.search(r"""src=["']https?:""", out.html)
    assert "Platform" not in out.html
    assert "Verify Email Address" not in out.html


def test_branded_subjects(branded):
    assert render("verification", DATA["verification"]).subject == "Acme verify"
    assert render("budget_soft_limit", DATA["budget_soft_limit"]).subject == "Acme soft: Proj / llm"
    assert render("budget_stopped", DATA["budget_stopped"]).subject == "Stopped Proj / CC1"
    assert render("budget_restored", DATA["budget_restored"]).subject == "Back Proj"


def test_default_budget_subjects(default_brand):
    assert render("budget_stopped", DATA["budget_stopped"]).subject == "Project budget stopped: Proj"
    assert render("budget_restored", DATA["budget_restored"]).subject == "Project budget restored: Proj"
    sub = render("budget_soft_limit", {**DATA["budget_soft_limit"], "project_name": None, "budget_category": None})
    assert sub.subject == "Platform budget soft limit reached: Budget1"


def test_missing_token_value_renders_empty(branded):
    out = render("budget_stopped", {"projectName": "Proj", "cause": "project"})
    assert out.subject == "Stopped Proj / "


def test_data_values_are_escaped(default_brand):
    out = render("budget_stopped", {"projectName": "<b>x</b>", "cause": "project"})
    assert "&lt;b&gt;x&lt;/b&gt;" in out.html
    assert "<b>x</b>" not in out.html
    out = render("budget_restored", {"projectName": "P", "costCenterName": "<i>c</i>"})
    assert "<i>c</i>" not in out.html
    assert "&lt;i&gt;c&lt;/i&gt;" in out.html


def test_soft_limit_rows_and_escape(default_brand):
    data = {**DATA["budget_soft_limit"], "budget_name": "<script>alert(1)</script>"}
    out = render("budget_soft_limit", data)
    assert "<script>" not in out.html
    assert "&lt;script&gt;" in out.html
    assert "SOFT LIMIT" in out.html
    assert "Llm" in out.html and "Embedding" in out.html
    assert "$13" in out.html  # total budget
    assert "$85" in out.html and "$80" in out.html


def test_crlf_stripped_from_subject(default_brand, tmp_path, monkeypatch):
    out = render("budget_stopped", {"projectName": "P\r\nBcc: evil@x", "cause": "project"})
    assert "\r" not in out.subject and "\n" not in out.subject
    out = render(
        "budget_soft_limit", {**DATA["budget_soft_limit"], "project_name": "P\r\nBcc: e", "budget_category": "c"}
    )
    assert "\r" not in out.subject and "\n" not in out.subject
    out = render("budget_soft_limit", {**DATA["budget_soft_limit"], "project_name": None, "budget_name": "A\r\nBcc: e"})
    assert "\r" not in out.subject and "\n" not in out.subject


def test_brand_crlf_stripped_from_subject(tmp_path, monkeypatch):
    use_brand(
        tmp_path,
        monkeypatch,
        'email:\n  messages:\n    verification:\n      subject: "Hi\\r\\nBcc: evil@x.com"\n',
    )
    out = render("verification", DATA["verification"])
    assert "\r" not in out.subject and "\n" not in out.subject
    reset_email_brand_cache()


def test_brand_markup_is_escaped(tmp_path, monkeypatch):
    use_brand(
        tmp_path,
        monkeypatch,
        'identity:\n  productName: "<script>x</script>"\nemail:\n  messages:\n    verification:\n'
        '      intro: "<script>alert(1)</script>"\n      footer: "<img src=x>"\n',
    )
    out = render("verification", DATA["verification"])
    assert "<script>" not in out.html
    assert "<img" not in out.html
    assert "&lt;script&gt;" in out.html
    reset_email_brand_cache()


def test_unknown_id_and_missing_data(default_brand):
    with pytest.raises(ValueError):
        render("nope", {})
    with pytest.raises(ValueError):
        render("verification", {})


def test_all_ids_covered():
    assert set(IDS) == set(_REQUIRED)


class TestPackaging:
    def test_template_files_present(self):
        root = Path(codemie.__file__).parent / "templates" / "email"
        names = {p.name for p in root.iterdir()}
        assert "defaults.yaml" in names
        assert "base.html.j2" in names
        for mid in IDS:
            assert f"{mid}.html.j2" in names

    def test_pyproject_includes_templates(self):
        pyproject = Path(codemie.__file__).parents[2] / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        assert '"src/codemie/templates/email/**/*"' in text
        assert (Path(codemie.__file__).parents[2] / "src/codemie/templates/email/defaults.yaml").is_file()


def test_validate_templates_neutral_brand(default_brand):
    from codemie.service.email_brand import get_email_brand, validate_templates

    validate_templates(get_email_brand())


def test_validate_templates_branded_brand(branded):
    from codemie.service.email_brand import get_email_brand, validate_templates

    validate_templates(get_email_brand())


def test_validate_templates_does_not_send_mail(default_brand):
    from codemie.service.email_brand import get_email_brand, validate_templates

    with patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl:
        validate_templates(get_email_brand())
    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


def test_validate_templates_names_message_with_missing_field(default_brand, monkeypatch):
    import codemie.service.email_brand.renderer as renderer
    from codemie.service.email_brand import BrandConfigError, get_email_brand, validate_templates

    real_loader = renderer._env.loader
    templates = {n: real_loader.get_source(renderer._env, n)[0] for n in real_loader.list_templates()}
    templates["budget_stopped.html.j2"] = "{{ d.fieldTheBrandLacks }}"
    monkeypatch.setattr(renderer._env, "loader", jinja2.DictLoader(templates))
    renderer._env.cache.clear()

    with pytest.raises(BrandConfigError) as exc:
        validate_templates(get_email_brand())
    assert "budget_stopped" in str(exc.value)
    assert "fieldTheBrandLacks" in str(exc.value)
    renderer._env.cache.clear()
