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

from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from typing import Literal, Optional

import aiosmtplib

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.service.email_brand import InlineImage, get_email_brand, render


@dataclass
class BudgetCategorySnapshot:
    """One category's budget info included in a soft-limit notification email."""

    category: str
    budget_name: str
    soft_budget: float
    max_budget: float
    triggered: bool = False


def _single_line(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ")


class EmailService:
    """Email service for sending verification, password reset and budget emails"""

    @staticmethod
    def _resolve_sender_name() -> str:
        """Brand senderName > non-empty EMAIL_FROM_NAME > packaged default."""
        brand = get_email_brand()
        if brand.sender_name_explicit:
            return brand.sender_name
        env_name = config.EMAIL_FROM_NAME
        if isinstance(env_name, str) and env_name.strip():
            return env_name
        return brand.sender_name

    async def send_email(
        self,
        to: str,
        subject: str,
        html_body: str,
        inline_images: Optional[list[InlineImage]] = None,
    ) -> bool:
        """Send email via SMTP with TLS

        Args:
            to: Recipient email address
            subject: Email subject
            html_body: HTML email body
            inline_images: Optional CID images attached as multipart/related parts

        Returns:
            True if email sent successfully

        Raises:
            Exception: On SMTP failure (caller should handle)
        """
        message = EmailMessage()
        message["From"] = formataddr((_single_line(self._resolve_sender_name()), config.EMAIL_FROM_ADDRESS))
        message["To"] = to
        message["Subject"] = subject
        message.set_content(html_body, subtype="html")
        for image in inline_images or []:
            maintype, subtype = image.mime.split("/", 1)
            message.add_related(image.data, maintype, subtype, cid=f"<{image.cid}>")

        try:
            await aiosmtplib.send(
                message,
                hostname=config.EMAIL_SMTP_HOST,
                port=config.EMAIL_SMTP_PORT,
                username=config.EMAIL_SMTP_USERNAME,
                password=config.EMAIL_SMTP_PASSWORD,
                start_tls=config.EMAIL_USE_TLS,  # STARTTLS for port 587
                timeout=10,  # 10 second timeout
            )
            logger.info("Email sent successfully to recipient")  # Don't log email address
            return True
        except Exception as e:
            logger.error(f"Failed to send email: {e}", exc_info=True)
            raise  # Let caller handle failure

    async def _send_rendered(self, to: str, message_id: str, data: dict) -> bool:
        rendered = render(message_id, data)
        return await self.send_email(to, rendered.subject, rendered.html, inline_images=rendered.inline_images)

    async def send_verification_email(self, email: str, token: str) -> bool:
        """Send email verification link

        Args:
            email: Recipient email address
            token: Verification token (raw, not hashed)

        Returns:
            True if sent successfully

        Raises:
            Exception: On SMTP failure (fail-closed for registration)
        """
        verification_url = f"{config.FRONTEND_URL}/verify-email?token={token}"
        return await self._send_rendered(email, "verification", {"verifyUrl": verification_url})

    async def send_password_reset_email(self, email: str, token: str) -> None:
        """Send password reset link (fail-safe for privacy)

        Args:
            email: Recipient email address
            token: Reset token (raw, not hashed)

        Note:
            Never raises exceptions to prevent email enumeration.
            Failures are caught and logged silently.
        """
        try:
            reset_url = f"{config.FRONTEND_URL}/reset-password?token={token}"
            await self._send_rendered(email, "password_reset", {"resetUrl": reset_url})
        except Exception as e:
            # Fail-safe: don't reveal whether email exists
            logger.warning(f"Failed to send password reset email: {e}", exc_info=True)

    async def send_budget_stopped_email(
        self,
        to: str,
        project_name: str,
        cause: Literal["project", "cost_center"],
        cost_center_name: Optional[str] = None,
    ) -> bool:
        """Tell a project admin that the project budget was stopped. Propagates send errors."""
        data = {"projectName": project_name, "cause": cause, "costCenterName": cost_center_name}
        return await self._send_rendered(to, "budget_stopped", data)

    async def send_budget_restored_email(
        self,
        to: str,
        project_name: str,
        cost_center_name: Optional[str] = None,
    ) -> bool:
        """Tell a project admin that the project budget was restored. Propagates send errors."""
        data = {"projectName": project_name, "costCenterName": cost_center_name}
        return await self._send_rendered(to, "budget_restored", data)

    @staticmethod
    def _build_admin_link(project_name: Optional[str]) -> str:
        """Build the CTA URL: project page if known, otherwise generic budgets list."""
        if project_name:
            from urllib.parse import quote

            return f"{config.FRONTEND_URL}/settings/administration/projects/{quote(project_name, safe='')}"
        return f"{config.FRONTEND_URL}/settings/administration/budgets"

    async def send_budget_soft_limit_notification(
        self,
        email: str,
        budget_name: str,
        budget_id: str,
        current_spend: float,
        soft_limit: float,
        project_name: Optional[str] = None,
        budget_category: Optional[str] = None,
        sibling_budgets: Optional[list[BudgetCategorySnapshot]] = None,
    ) -> bool:
        """Send soft-limit reached notification (EPMCDME-13959).

        Caller is expected to catch exceptions; see budget_notification_service.

        Admin-controlled fields are HTML-escaped by the template engine (CR-003)
        and stripped of CR/LF in the Subject header by the renderer (CR-004).
        """
        data = {
            "budget_name": budget_name,
            "budget_id": budget_id,
            "current_spend": current_spend,
            "soft_limit": soft_limit,
            "admin_link": self._build_admin_link(project_name),
            "project_name": project_name,
            "budget_category": budget_category,
            "sibling_budgets": sibling_budgets or [],
        }
        return await self._send_rendered(email, "budget_soft_limit", data)

    def is_configured(self) -> bool:
        """Check if email service is configured

        Returns:
            True if SMTP settings are configured
        """
        return bool(config.EMAIL_SMTP_HOST and config.EMAIL_FROM_ADDRESS)


# Singleton instance
email_service = EmailService()
