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

from unittest.mock import patch

import pytest

from codemie.service.email_brand import loader
from codemie.service.email_brand import (
    BrandConfigError,
    get_email_brand,
    load_email_brand,
    reset_email_brand_cache,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPG = b"\xff\xd8\xff\xe0" + b"0" * 32
GIF = b"GIF89a" + b"0" * 32


@pytest.fixture(autouse=True)
def brand_env(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "brand.yaml"))
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(assets))
    reset_email_brand_cache()
    yield tmp_path
    reset_email_brand_cache()


def write_brand(tmp_path, text: str):
    (tmp_path / "brand.yaml").write_text(text, encoding="utf-8")


def assert_error(tmp_path, text: str, path: str):
    write_brand(tmp_path, text)
    with pytest.raises(BrandConfigError) as exc:
        load_email_brand()
    assert path in str(exc.value)


def test_explicit_missing_path_raises(brand_env):
    with pytest.raises(BrandConfigError) as exc:
        load_email_brand()
    assert str(brand_env / "brand.yaml") in str(exc.value)


def test_explicit_path_that_is_a_directory_raises(brand_env):
    (brand_env / "brand.yaml").mkdir()
    with pytest.raises(BrandConfigError) as exc:
        load_email_brand()
    assert "brand.yaml" in str(exc.value)


def test_unknown_root_key_raises(brand_env):
    assert_error(brand_env, "emial:\n  senderName: X\n", "<root>.emial")


def test_default_path_missing_logs_info_and_uses_defaults(brand_env, monkeypatch):
    monkeypatch.delenv("BRAND_CONFIG_PATH")
    monkeypatch.setattr(loader, "DEFAULT_CONFIG_PATH", str(brand_env / "absent.yaml"))
    with patch.object(loader, "logger") as log:
        brand = load_email_brand()
    assert brand.product_name == "Platform"
    assert "No brand file found" in log.info.call_args.args[0]


def test_default_path_present_is_used_and_logged(brand_env, monkeypatch):
    default = brand_env / "default.yaml"
    default.write_text("identity:\n  productName: Acme\n", encoding="utf-8")
    monkeypatch.delenv("BRAND_CONFIG_PATH")
    monkeypatch.setattr(loader, "DEFAULT_CONFIG_PATH", str(default))
    with patch.object(loader, "logger") as log:
        brand = load_email_brand()
    assert brand.product_name == "Acme"
    assert str(default) in log.info.call_args.args[0]


def test_empty_path_variable_uses_the_default_path(brand_env, monkeypatch):
    default = brand_env / "default.yaml"
    default.write_text("identity:\n  productName: Acme\n", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", "")
    monkeypatch.setattr(loader, "DEFAULT_CONFIG_PATH", str(default))

    assert str(loader.brand_config_path()) == str(default)
    assert load_email_brand().product_name == "Acme"


def test_unquoted_hex_colour_raises(brand_env):
    assert_error(brand_env, "email:\n  palette:\n    primary: #FF0000\n", "email.palette.primary")


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("email:\n  senderName:\n", "email.senderName"),
        ("email:\n  signature:\n", "email.signature"),
        ("email:\n  images:\n    logo:\n", "email.images.logo"),
        ("identity:\n  productName:\n", "identity.productName"),
        ("email:\n  messages:\n    verification:\n      subject:\n", "email.messages.verification.subject"),
    ],
)
def test_key_present_but_empty_raises_with_its_path(brand_env, text, path):
    assert_error(brand_env, text, path)


def test_missing_file_returns_defaults(brand_env):
    write_brand(brand_env, "")
    brand = load_email_brand()
    assert brand.product_name == "Platform"
    assert brand.sender_name == "Platform Notifications"
    assert brand.signature == "The Platform Team"
    assert brand.logo is None
    assert set(brand.messages) == {
        "verification",
        "password_reset",
        "budget_soft_limit",
        "budget_stopped",
        "budget_restored",
    }
    assert set(brand.palette) == {"primary", "primaryText", "text", "background", "surface"}


def test_empty_file_returns_defaults(brand_env):
    write_brand(brand_env, "")
    assert load_email_brand() == load_email_brand()
    assert load_email_brand().product_name == "Platform"


def test_partial_file_deep_merges_per_leaf(brand_env):
    write_brand(
        brand_env,
        """
identity:
  productName: Acme
email:
  palette:
    primary: "#abcdef"
  messages:
    verification:
      heading: "Hi {productName}"
""",
    )
    brand = load_email_brand()
    assert brand.product_name == "Acme"
    assert brand.signature == "The Acme Team"
    assert brand.palette["primary"] == "#ABCDEF"
    assert brand.palette["text"] == "#333333"
    assert brand.messages["verification"]["heading"] == "Hi {productName}"
    assert brand.messages["verification"]["buttonLabel"] == "Verify Email Address"


def test_links_key_ignored(brand_env):
    write_brand(brand_env, "links:\n  whatever: [1, 2]\n")
    assert load_email_brand().product_name == "Platform"


def test_bad_yaml(brand_env):
    assert_error(brand_env, "email: [unclosed", "brand file")


def test_non_mapping_root(brand_env):
    assert_error(brand_env, "- a\n- b\n", "brand file")


def test_non_string_type(brand_env):
    assert_error(brand_env, "identity:\n  productName: 5\n", "identity.productName")


def test_non_mapping_section(brand_env):
    assert_error(brand_env, "email: text\n", "email")


def test_bad_hex(brand_env):
    assert_error(brand_env, "email:\n  palette:\n    primary: red\n", "email.palette.primary")


def test_unknown_key_under_email(brand_env):
    assert_error(brand_env, "email:\n  sendername: x\n", "email.sendername")


def test_unknown_key_under_identity(brand_env):
    assert_error(brand_env, "identity:\n  name: x\n", "identity.name")


def test_unknown_palette_role(brand_env):
    assert_error(brand_env, 'email:\n  palette:\n    accent: "#000000"\n', "email.palette.accent")


def test_unknown_message_id(brand_env):
    assert_error(brand_env, "email:\n  messages:\n    welcome:\n      subject: x\n", "email.messages.welcome")


def test_unknown_message_field(brand_env):
    assert_error(
        brand_env,
        "email:\n  messages:\n    budget_stopped:\n      buttonLabel: x\n",
        "email.messages.budget_stopped.buttonLabel",
    )


def test_unknown_token(brand_env):
    assert_error(
        brand_env,
        'email:\n  messages:\n    verification:\n      heading: "Hi {nope}"\n',
        "email.messages.verification.heading",
    )


def test_token_not_allowed_for_message(brand_env):
    assert_error(
        brand_env,
        'email:\n  messages:\n    verification:\n      subject: "Hi {costCenterName}"\n',
        "email.messages.verification.subject",
    )


def test_token_not_allowed_for_field(brand_env):
    assert_error(
        brand_env,
        'email:\n  messages:\n    budget_stopped:\n      heading: "Stopped {projectName}"\n',
        "email.messages.budget_stopped.heading",
    )


def test_cost_center_token_only_for_stopped(brand_env):
    assert_error(
        brand_env,
        'email:\n  messages:\n    budget_restored:\n      intro: "{costCenterName}"\n',
        "email.messages.budget_restored.intro",
    )
    write_brand(brand_env, 'email:\n  messages:\n    budget_stopped:\n      intro: "{projectName} {costCenterName}"\n')
    assert load_email_brand().messages["budget_stopped"]["intro"] == "{projectName} {costCenterName}"


def test_unknown_token_in_signature(brand_env):
    assert_error(brand_env, 'email:\n  signature: "{projectName}"\n', "email.signature")


def test_logo_loaded(brand_env):
    (brand_env / "assets" / "logo.png").write_bytes(PNG)
    write_brand(brand_env, "email:\n  images:\n    logo: logo.png\n")
    logo = load_email_brand().logo
    assert logo.file_name == "logo.png"
    assert logo.mime == "image/png"
    assert logo.data == PNG


@pytest.mark.parametrize(
    ("name", "data", "mime"),
    [("a.jpg", JPG, "image/jpeg"), ("a.jpeg", JPG, "image/jpeg"), ("a.gif", GIF, "image/gif")],
)
def test_logo_other_types(brand_env, name, data, mime):
    (brand_env / "assets" / name).write_bytes(data)
    write_brand(brand_env, f"email:\n  images:\n    logo: {name}\n")
    assert load_email_brand().logo.mime == mime


def test_logo_missing(brand_env):
    assert_error(brand_env, "email:\n  images:\n    logo: nope.png\n", "email.images.logo")


@pytest.mark.parametrize("name", ["sub/logo.png", "../logo.png", "..", "a\\\\b.png"])
def test_logo_path_not_allowed(brand_env, name):
    assert_error(brand_env, f'email:\n  images:\n    logo: "{name}"\n', "email.images.logo")


def test_logo_bad_extension(brand_env):
    (brand_env / "assets" / "logo.svg").write_bytes(b"<svg/>")
    assert_error(brand_env, "email:\n  images:\n    logo: logo.svg\n", "email.images.logo")


def test_logo_magic_mismatch(brand_env):
    (brand_env / "assets" / "logo.png").write_bytes(JPG)
    assert_error(brand_env, "email:\n  images:\n    logo: logo.png\n", "email.images.logo")


def test_logo_too_large(brand_env):
    (brand_env / "assets" / "logo.png").write_bytes(PNG + b"0" * (256 * 1024 - len(PNG) + 1))
    assert_error(brand_env, "email:\n  images:\n    logo: logo.png\n", "email.images.logo")


def test_logo_at_limit_ok(brand_env):
    (brand_env / "assets" / "logo.png").write_bytes(PNG + b"0" * (256 * 1024 - len(PNG)))
    write_brand(brand_env, "email:\n  images:\n    logo: logo.png\n")
    assert len(load_email_brand().logo.data) == 256 * 1024


def test_get_email_brand_caches_until_reset(brand_env):
    write_brand(brand_env, "")
    first = get_email_brand()
    write_brand(brand_env, "identity:\n  productName: Changed\n")
    assert get_email_brand() is first
    reset_email_brand_cache()
    assert get_email_brand().product_name == "Changed"
