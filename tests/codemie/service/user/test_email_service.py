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

from pathlib import Path
from unittest.mock import ANY, AsyncMock, patch

import pytest

from codemie.service.email_brand import reset_email_brand_cache
from codemie.service.email_service import EmailService, email_service

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture(autouse=True)
def neutral_brand(tmp_path, monkeypatch):
    """Default brand (no file) unless a test writes brand.yaml itself."""
    (tmp_path / "brand.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(tmp_path / "brand.yaml"))
    monkeypatch.setenv("BRAND_ASSETS_DIR", str(tmp_path))
    reset_email_brand_cache()
    yield tmp_path
    reset_email_brand_cache()


def write_brand(tmp_path, text: str):
    (tmp_path / "brand.yaml").write_text(text, encoding="utf-8")
    reset_email_brand_cache()


class TestEmailService:
    """Test suite for EmailService - SMTP email operations"""

    @pytest.fixture
    def service(self):
        """Create EmailService instance for testing"""
        return EmailService()

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.aiosmtplib.send", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    async def test_send_email_success(self, mock_config, mock_aiosmtplib_send, service):
        """Test that send_email successfully sends via SMTP"""
        # Arrange
        mock_config.EMAIL_FROM_NAME = "Env Sender"
        mock_config.EMAIL_FROM_ADDRESS = "noreply@codemie.com"
        mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
        mock_config.EMAIL_SMTP_PORT = 587
        mock_config.EMAIL_SMTP_USERNAME = "smtp_user"
        mock_config.EMAIL_SMTP_PASSWORD = "smtp_pass"
        mock_config.EMAIL_USE_TLS = True

        to = "recipient@example.com"
        subject = "Test Subject"
        html_body = "<p>Test email body</p>"

        mock_aiosmtplib_send.return_value = None

        # Act
        result = await service.send_email(to, subject, html_body)

        # Assert
        assert result is True
        mock_aiosmtplib_send.assert_called_once()

        # Verify message structure
        call_args = mock_aiosmtplib_send.call_args
        message = call_args[0][0]
        assert message["To"] == to
        assert message["Subject"] == subject
        assert message["From"] == "Env Sender <noreply@codemie.com>"
        assert not message.is_multipart()

        # Verify SMTP parameters
        assert call_args[1]["hostname"] == "smtp.example.com"
        assert call_args[1]["port"] == 587
        assert call_args[1]["username"] == "smtp_user"
        assert call_args[1]["password"] == "smtp_pass"
        assert call_args[1]["start_tls"] is True
        assert call_args[1]["timeout"] == 10

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.aiosmtplib.send", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    async def test_send_email_smtp_failure_raises(self, mock_config, mock_aiosmtplib_send, service):
        """Test that send_email propagates SMTP exceptions"""
        # Arrange
        mock_config.EMAIL_FROM_NAME = "Env Sender"
        mock_config.EMAIL_FROM_ADDRESS = "noreply@codemie.com"
        mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
        mock_config.EMAIL_SMTP_PORT = 587
        mock_config.EMAIL_SMTP_USERNAME = "smtp_user"
        mock_config.EMAIL_SMTP_PASSWORD = "smtp_pass"
        mock_config.EMAIL_USE_TLS = True

        mock_aiosmtplib_send.side_effect = Exception("SMTP connection failed")

        # Act & Assert
        with pytest.raises(Exception) as exc_info:
            await service.send_email("fail@example.com", "Subject", "<p>Body</p>")

        assert "SMTP connection failed" in str(exc_info.value)

    @pytest.mark.asyncio
    @patch.object(EmailService, "send_email", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    async def test_send_verification_email_builds_url(self, mock_config, mock_send_email, service):
        """Test that send_verification_email constructs correct verification URL"""
        # Arrange
        mock_config.FRONTEND_URL = "https://codemie.example.com"
        email = "verify@example.com"
        token = "verification-token-123"
        mock_send_email.return_value = True

        # Act
        result = await service.send_verification_email(email, token)

        # Assert
        assert result is True
        mock_send_email.assert_called_once()

        call_args = mock_send_email.call_args
        assert call_args[0][0] == email
        assert call_args[0][1] == "Verify your Platform account"

        html_body = call_args[0][2]
        expected_url = f"https://codemie.example.com/verify-email?token={token}"
        assert expected_url in html_body
        assert "Verify Email Address" in html_body

    @pytest.mark.asyncio
    @patch.object(EmailService, "send_email", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    async def test_send_verification_email_delegates_to_send_email(self, mock_config, mock_send_email, service):
        """Test that send_verification_email delegates to send_email"""
        # Arrange
        mock_config.FRONTEND_URL = "https://codemie.example.com"
        email = "delegate@example.com"
        token = "token-456"
        mock_send_email.return_value = True

        # Act
        result = await service.send_verification_email(email, token)

        # Assert
        assert result is True
        mock_send_email.assert_called_once_with(email, "Verify your Platform account", ANY, inline_images=[])

    @pytest.mark.asyncio
    @patch.object(EmailService, "send_email", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    async def test_send_password_reset_email_success(self, mock_config, mock_send_email, service):
        """Test that send_password_reset_email sends reset email"""
        # Arrange
        mock_config.FRONTEND_URL = "https://codemie.example.com"
        email = "reset@example.com"
        token = "reset-token-789"
        mock_send_email.return_value = True

        # Act
        await service.send_password_reset_email(email, token)

        # Assert
        mock_send_email.assert_called_once()

        call_args = mock_send_email.call_args
        assert call_args[0][0] == email
        assert call_args[0][1] == "Reset your Platform password"

        html_body = call_args[0][2]
        expected_url = f"https://codemie.example.com/reset-password?token={token}"
        assert expected_url in html_body
        assert "Reset Password" in html_body
        assert "Security Notice" in html_body

    @pytest.mark.asyncio
    @patch.object(EmailService, "send_email", new_callable=AsyncMock)
    @patch("codemie.service.email_service.config")
    @patch("codemie.service.email_service.logger")
    async def test_send_password_reset_email_swallows_exception(
        self, mock_logger, mock_config, mock_send_email, service
    ):
        """Test that send_password_reset_email catches exceptions (fail-safe for privacy)"""
        # Arrange
        mock_config.FRONTEND_URL = "https://codemie.example.com"
        email = "failsafe@example.com"
        token = "token-fail"
        mock_send_email.side_effect = Exception("SMTP error")

        # Act - should not raise
        await service.send_password_reset_email(email, token)

        # Assert
        mock_logger.warning.assert_called_once()
        call_args = mock_logger.warning.call_args[0][0]
        assert "Failed to send password reset email" in call_args

    @patch("codemie.service.email_service.config")
    def test_is_configured_true(self, mock_config, service):
        """Test that is_configured returns True when SMTP is configured"""
        # Arrange
        mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
        mock_config.EMAIL_FROM_ADDRESS = "noreply@codemie.com"

        # Act
        result = service.is_configured()

        # Assert
        assert result is True

    @patch("codemie.service.email_service.config")
    def test_is_configured_false_missing_host(self, mock_config, service):
        """Test that is_configured returns False when SMTP host is missing"""
        # Arrange
        mock_config.EMAIL_SMTP_HOST = None
        mock_config.EMAIL_FROM_ADDRESS = "noreply@codemie.com"

        # Act
        result = service.is_configured()

        # Assert
        assert result is False

    @patch("codemie.service.email_service.config")
    def test_is_configured_false_missing_from(self, mock_config, service):
        """Test that is_configured returns False when FROM address is missing"""
        # Arrange
        mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
        mock_config.EMAIL_FROM_ADDRESS = None

        # Act
        result = service.is_configured()

        # Assert
        assert result is False

    @patch("codemie.service.email_service.config")
    def test_is_configured_false_empty_strings(self, mock_config, service):
        """Test that is_configured returns False for empty strings"""
        # Arrange
        mock_config.EMAIL_SMTP_HOST = ""
        mock_config.EMAIL_FROM_ADDRESS = ""

        # Act
        result = service.is_configured()

        # Assert
        assert result is False


class TestEmailServiceSingleton:
    """Test the email_service singleton instance"""

    def test_singleton_instance_exists(self):
        """Test that email_service singleton is properly initialized"""
        # Assert
        assert email_service is not None
        assert isinstance(email_service, EmailService)

    @patch("codemie.service.email_service.config")
    def test_singleton_is_configured(self, mock_config):
        """Test that singleton can check configuration"""
        # Arrange
        mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
        mock_config.EMAIL_FROM_ADDRESS = "noreply@codemie.com"

        # Act
        result = email_service.is_configured()

        # Assert
        assert result is True


class TestBudgetSoftLimitNotificationEmail:
    """EPMCDME-13959: budget soft-limit email notification."""

    @pytest.mark.asyncio
    async def test_send_budget_soft_limit_notification_calls_send_email(self):
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            ok = await svc.send_budget_soft_limit_notification(
                email="owner@example.com",
                budget_name="Platform",
                budget_id="platform",
                current_spend=85.0,
                soft_limit=80.0,
            )

        assert ok is True
        m.assert_awaited_once()
        # Positional args: (to, subject, html_body)
        call_args, _ = m.call_args
        to, subject, body = call_args
        assert to == "owner@example.com"
        assert "Platform" in subject
        assert "soft limit" in subject.lower()
        assert "platform" in body
        assert "85" in body
        assert "80" in body

    @pytest.mark.asyncio
    async def test_send_budget_soft_limit_notification_propagates_smtp_errors(self):
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(side_effect=RuntimeError("smtp down"))):
            with pytest.raises(RuntimeError):
                await svc.send_budget_soft_limit_notification(
                    email="owner@example.com",
                    budget_name="Platform",
                    budget_id="platform",
                    current_spend=85.0,
                    soft_limit=80.0,
                )

    @pytest.mark.asyncio
    async def test_html_special_chars_in_budget_name_are_escaped(self):
        """CR-003: admin-controlled budget_name must be HTML-escaped in the email body."""
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_budget_soft_limit_notification(
                email="owner@example.com",
                budget_name="</p><script>alert(1)</script><p>",
                budget_id="platform",
                current_spend=85.0,
                soft_limit=80.0,
            )
        (_, _, body), _ = m.call_args
        # Raw payload must NOT appear in the body.
        assert "<script>alert(1)</script>" not in body
        # Escaped form MUST appear.
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body

    @pytest.mark.asyncio
    async def test_html_special_chars_in_budget_id_are_escaped(self):
        """CR-003: budget_id is also admin-controlled — must be escaped in the body."""
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_budget_soft_limit_notification(
                email="owner@example.com",
                budget_name="Platform",
                budget_id="p<x>",
                current_spend=85.0,
                soft_limit=80.0,
            )
        (_, _, body), _ = m.call_args
        assert "p<x>" not in body
        assert "p&lt;x&gt;" in body

    @pytest.mark.asyncio
    async def test_crlf_in_budget_name_is_stripped_from_subject(self):
        """CR-004: CR/LF must be stripped from the Subject header to prevent MIME header smuggling."""
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_budget_soft_limit_notification(
                email="owner@example.com",
                budget_name="Attack\r\nBcc: attacker@evil.com",
                budget_id="platform",
                current_spend=85.0,
                soft_limit=80.0,
            )
        (_, subject, _), _ = m.call_args
        assert "\r" not in subject
        assert "\n" not in subject


def _smtp_config(mock_config, env_name=""):
    mock_config.EMAIL_FROM_NAME = env_name
    mock_config.EMAIL_FROM_ADDRESS = "noreply@example.com"
    mock_config.EMAIL_SMTP_HOST = "smtp.example.com"
    mock_config.EMAIL_SMTP_PORT = 587
    mock_config.EMAIL_SMTP_USERNAME = "u"
    mock_config.EMAIL_SMTP_PASSWORD = "p"
    mock_config.EMAIL_USE_TLS = True
    mock_config.FRONTEND_URL = "https://app.example.com"


async def _sent_message(mock_config, env_name, coro_factory):
    _smtp_config(mock_config, env_name)
    with patch("codemie.service.email_service.aiosmtplib.send", new_callable=AsyncMock) as send:
        await coro_factory()
    send.assert_awaited_once()
    return send.call_args[0][0]


class TestSenderPrecedence:
    """AC5: brand senderName > non-empty EMAIL_FROM_NAME > default."""

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_brand_wins_over_env(self, mock_config, neutral_brand):
        write_brand(neutral_brand, "email:\n  senderName: Brand Sender\n")
        msg = await _sent_message(mock_config, "Env", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>"))
        assert msg["From"] == "Brand Sender <noreply@example.com>"

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_env_wins_over_default(self, mock_config):
        msg = await _sent_message(mock_config, "Env", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>"))
        assert msg["From"] == "Env <noreply@example.com>"

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_default_when_nothing_set(self, mock_config):
        msg = await _sent_message(mock_config, "", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>"))
        assert msg["From"] == "Platform Notifications <noreply@example.com>"

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_whitespace_env_falls_back(self, mock_config):
        msg = await _sent_message(mock_config, "   ", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>"))
        assert msg["From"].startswith("Platform Notifications <")

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_from_display_name_with_comma_is_quoted(self, mock_config):
        msg = await _sent_message(mock_config, "Acme, Inc", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>"))
        assert len(msg["From"].addresses) == 1
        assert msg["From"].addresses[0].display_name == "Acme, Inc"

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_from_crlf_stripped(self, mock_config):
        msg = await _sent_message(
            mock_config, "Env\r\nBcc: evil@x.com", lambda: EmailService().send_email("a@b.c", "S", "<p>x</p>")
        )
        assert "\r" not in msg["From"] and "\n" not in msg["From"]
        assert msg["Bcc"] is None


class TestInlineImages:
    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_branded_message_is_related_and_cid_matches(self, mock_config, neutral_brand):
        (neutral_brand / "logo.png").write_bytes(PNG)
        write_brand(neutral_brand, "email:\n  images:\n    logo: logo.png\n")
        msg = await _sent_message(mock_config, "", lambda: EmailService().send_verification_email("a@b.c", "tok"))
        assert msg.get_content_type() == "multipart/related"
        html_part = msg.get_body(preferencelist=("html",))
        assert "cid:brand-logo" in html_part.get_content()
        cids = [p["Content-ID"] for p in msg.iter_attachments()]
        assert cids == ["<brand-logo>"]
        assert next(msg.iter_attachments()).get_content_type() == "image/png"

    @pytest.mark.asyncio
    @patch("codemie.service.email_service.config")
    async def test_no_logo_is_single_part(self, mock_config):
        msg = await _sent_message(mock_config, "", lambda: EmailService().send_verification_email("a@b.c", "tok"))
        assert not msg.is_multipart()
        assert "<img" not in msg.get_content()


class TestBrandedSends:
    @pytest.mark.asyncio
    async def test_budget_stopped_branded_subject(self, neutral_brand):
        write_brand(
            neutral_brand,
            'email:\n  messages:\n    budget_stopped:\n      subject: "Halted {projectName} ({costCenterName})"\n',
        )
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_budget_stopped_email("a@b.c", "Proj", "cost_center", "CC")
        (to, subject, body), kwargs = m.call_args
        assert (to, subject) == ("a@b.c", "Halted Proj (CC)")
        assert "CC" in body
        assert kwargs["inline_images"] == []

    @pytest.mark.asyncio
    async def test_budget_restored_default_subject_and_error_propagates(self):
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_budget_restored_email("a@b.c", "Proj")
        assert m.call_args[0][1] == "Project budget restored: Proj"
        with patch.object(svc, "send_email", new=AsyncMock(side_effect=RuntimeError("down"))):
            with pytest.raises(RuntimeError):
                await svc.send_budget_restored_email("a@b.c", "Proj")
            with pytest.raises(RuntimeError):
                await svc.send_budget_stopped_email("a@b.c", "Proj", "project")

    @pytest.mark.asyncio
    async def test_no_vendor_strings_in_default_emails(self):
        svc = EmailService()
        with patch.object(svc, "send_email", new=AsyncMock(return_value=True)) as m:
            await svc.send_verification_email("a@b.c", "t")
            await svc.send_password_reset_email("a@b.c", "t")
            await svc.send_budget_soft_limit_notification("a@b.c", "B", "b", 2.0, 1.0)
        for call in m.call_args_list:
            text = (call[0][1] + call[0][2]).lower()
            for word in ("codemie", "epam", "ai/run", "github.com"):
                assert word not in text


def test_public_signatures_unchanged():
    import inspect

    assert list(inspect.signature(EmailService.send_verification_email).parameters) == ["self", "email", "token"]
    assert list(inspect.signature(EmailService.send_password_reset_email).parameters) == ["self", "email", "token"]
    assert list(inspect.signature(EmailService.send_budget_soft_limit_notification).parameters) == [
        "self",
        "email",
        "budget_name",
        "budget_id",
        "current_spend",
        "soft_limit",
        "project_name",
        "budget_category",
        "sibling_budgets",
    ]


def test_email_service_module_has_no_vendor_literals():
    import codemie.service.email_service as mod

    src = Path(mod.__file__).read_text(encoding="utf-8").lower()
    for word in ("codemie <", "epam ai", "github.com", "#4f46e5"):
        assert word not in src
