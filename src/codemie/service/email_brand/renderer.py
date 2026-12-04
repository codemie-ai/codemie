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


"""Jinja2 renderer for platform emails. Brand values are data, never template source."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import jinja2

from codemie.service.email_brand.loader import TEMPLATES_DIR, get_email_brand
from codemie.service.email_brand.models import BrandConfigError, EmailBrand, substitute_tokens

LOGO_CID = "brand-logo"
_SHORT_MONEY_PLACES = 2

# message id -> data keys that must be supplied; optional keys default to None.
_REQUIRED: dict[str, tuple[str, ...]] = {
    "verification": ("verifyUrl",),
    "password_reset": ("resetUrl",),
    "budget_soft_limit": ("budget_name", "budget_id", "current_spend", "soft_limit", "admin_link"),
    "budget_stopped": ("projectName", "cause"),
    "budget_restored": ("projectName",),
}
_OPTIONAL: dict[str, tuple[str, ...]] = {
    "verification": ("userName",),
    "password_reset": ("userName",),
    "budget_soft_limit": ("project_name", "budget_category", "sibling_budgets"),
    "budget_stopped": ("costCenterName",),
    "budget_restored": ("costCenterName",),
}


@dataclass(frozen=True)
class InlineImage:
    cid: str
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    html: str
    inline_images: list[InlineImage]


def _single_line(value: Any) -> str:
    """Strip CR/LF so a value cannot add headers (same rule as the budget subject)."""
    return str(value if value is not None else "").replace("\r", " ").replace("\n", " ")


def _money(value: float, places: int = 4) -> str:
    if places == _SHORT_MONEY_PLACES:
        return f"${value:,.2f}"
    return f"${value:,.4f}".rstrip("0").rstrip(".")


_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=True,
    undefined=jinja2.StrictUndefined,
)
_env.filters["money"] = _money


def _soft_limit_suffix(data: dict[str, Any]) -> str:
    if data.get("project_name") and data.get("budget_category"):
        return f"{_single_line(data['project_name'])} / {_single_line(data['budget_category'])}"
    return _single_line(data["budget_name"])


def render(message_id: str, data: dict[str, Any]) -> RenderedEmail:
    """Render one message id with the cached brand and the supplied dynamic data."""
    return _render_with_brand(get_email_brand(), message_id, data)


def _render_with_brand(brand: EmailBrand, message_id: str, data: dict[str, Any]) -> RenderedEmail:
    if message_id not in _REQUIRED:
        raise ValueError(f"Unknown email message id: {message_id}")
    missing = [k for k in _REQUIRED[message_id] if k not in data]
    if missing:
        raise ValueError(f"Missing data for email {message_id}: {', '.join(missing)}")

    context_data = {k: data.get(k) for k in _OPTIONAL[message_id]}
    context_data.update(data)

    tokens = {
        "productName": brand.product_name,
        "projectName": _single_line(data.get("projectName")),
        "costCenterName": _single_line(data.get("costCenterName")),
    }
    message = {k: substitute_tokens(v, tokens) for k, v in brand.messages[message_id].items()}

    subject = _single_line(message["subject"])
    if message_id == "budget_soft_limit":
        subject = f"{subject}: {_soft_limit_suffix(context_data)}"

    html = _env.get_template(f"{message_id}.html.j2").render(
        m=message,
        d=context_data,
        palette=brand.palette,
        signature=brand.signature,
        product_name=brand.product_name,
        has_logo=brand.logo is not None,
    )
    images = [InlineImage(cid=LOGO_CID, mime=brand.logo.mime, data=brand.logo.data)] if brand.logo else []
    return RenderedEmail(subject=subject, html=html, inline_images=images)


_SAMPLE_PROJECT_NAME = "Sample Project"


def _sample_siblings() -> list[Any]:
    return [
        SimpleNamespace(category="llm", budget_name="sample-llm", soft_budget=5.0, max_budget=10.0, triggered=True),
        SimpleNamespace(
            category="embedding", budget_name="sample-embedding", soft_budget=1.5, max_budget=3.0, triggered=False
        ),
    ]


def _sample_data() -> dict[str, dict[str, Any]]:
    """One sample data dict per message id, shaped like the data the EmailService methods pass."""
    return {
        "verification": {"verifyUrl": "https://example.invalid/verify-email?token=sample", "userName": "Sample User"},
        "password_reset": {
            "resetUrl": "https://example.invalid/reset-password?token=sample",
            "userName": "Sample User",
        },
        "budget_soft_limit": {
            "budget_name": "sample-budget",
            "budget_id": "sample-id",
            "current_spend": 85.0,
            "soft_limit": 80.0,
            "admin_link": "https://example.invalid/budgets",
            "project_name": _SAMPLE_PROJECT_NAME,
            "budget_category": "llm",
            "sibling_budgets": _sample_siblings(),
        },
        "budget_stopped": {"projectName": _SAMPLE_PROJECT_NAME, "cause": "cost_center", "costCenterName": "Sample CC"},
        "budget_restored": {"projectName": _SAMPLE_PROJECT_NAME, "costCenterName": "Sample CC"},
    }


def validate_templates(brand: EmailBrand) -> None:
    """Render every message once with sample data; raise BrandConfigError naming the failing message id.

    Pure rendering: no mail is sent and no network is used.
    """
    samples = _sample_data()
    for message_id in _REQUIRED:
        try:
            _render_with_brand(brand, message_id, samples[message_id])
        except Exception as e:
            raise BrandConfigError(f"email.messages.{message_id}: template cannot be rendered: {e}") from e
