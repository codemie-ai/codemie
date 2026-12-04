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

"""Brand-aware label for generic chat thoughts."""

import yaml

from codemie.configs import logger
from codemie.service.email_brand.loader import DEFAULTS_PATH, brand_config_path, get_email_brand

LEGACY_GENERIC_THOUGHTS_LABEL = "CodeMie Thoughts"

_default_product_name: str | None = None


def _packaged_product_name() -> str:
    global _default_product_name  # noqa: PLW0603 - lazy cache of the packaged default product name
    if _default_product_name is None:
        data = yaml.safe_load(DEFAULTS_PATH.read_text(encoding="utf-8")) or {}
        _default_product_name = str(data["identity"]["productName"])
    return _default_product_name


def is_brand_label(tool_name: str, generic_label: str) -> bool:
    """True when tool_name is the branded generic label, which is stored exactly as written (no title-casing).

    The default label stays title-cased ("Codemie Thoughts"): the UI matches that stored string.
    """
    return tool_name == generic_label and generic_label != LEGACY_GENERIC_THOUGHTS_LABEL


def generic_thoughts_label() -> str:
    """Return "{productName} Thoughts" when a brand file names the product; else "CodeMie Thoughts". Never raises."""
    try:
        if not brand_config_path().is_file():
            return LEGACY_GENERIC_THOUGHTS_LABEL
        product_name = (get_email_brand().product_name or "").strip()
        if not product_name or product_name == _packaged_product_name():
            return LEGACY_GENERIC_THOUGHTS_LABEL
        return f"{product_name} Thoughts"
    except Exception as e:
        logger.warning(f"Cannot resolve brand thoughts label, using default: {e}")
        return LEGACY_GENERIC_THOUGHTS_LABEL
