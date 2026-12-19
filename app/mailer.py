# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plain SMTP email sending."""

import logging
import smtplib
import ssl
from email.message import EmailMessage

from .config import settings

log = logging.getLogger(__name__)


def parse_recipients(value: str) -> list[str]:
    parts = value.replace(";", ",").replace("\n", ",").split(",")
    return [p.strip() for p in parts if p.strip()]


class MailNotConfigured(Exception):
    pass


def deliver(to: list[str], subject: str, body: str) -> None:
    """Send an email, raising on failure (the outbox records the error and retries)."""
    if not settings.smtp_enabled:
        raise MailNotConfigured("SMTP is not configured")
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    if settings.smtp_ssl:
        server = smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            timeout=20,
            context=ssl.create_default_context(),
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
    with server:
        if settings.smtp_starttls and not settings.smtp_ssl:
            server.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(msg)
    log.info("Sent '%s' to %s", subject, to)


def send_mail(to: list[str], subject: str, body: str) -> bool:
    """Send an email right away (e.g. the settings page's test email). Returns True on success. Never raises."""
    if not to:
        return False
    try:
        deliver(to, subject, body)
        return True
    except MailNotConfigured:
        log.info("SMTP not configured – would have sent '%s' to %s", subject, to)
        return False
    except Exception:  # noqa: BLE001 – callers only need to know whether it worked
        log.exception("Failed to send email '%s' to %s", subject, to)
        return False
