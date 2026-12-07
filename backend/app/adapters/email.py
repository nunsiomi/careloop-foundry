"""Email provider adapter (SMTP: a Gmail app password or Brevo; mockable).

Email is CareLoop's only channel for reminders and sign-in codes. EMAIL_PROVIDER=console prints messages
instead of sending them, for local runs and the Foundry build.
"""

import asyncio
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from app.adapters import SendResult

log = logging.getLogger("careloop.email")

# Invented domains of the sample facility (app/seed.py). Mail to them is printed, never sent: it would bounce
# back into the sending inbox, or reach a stranger if the domain is ever registered. Real users are unaffected.
SAMPLE_DOMAINS = {"kestrelmail.ng", "kestrelgeneral.ng"}


def email_provider() -> str:
    """'smtp' when SMTP is configured, otherwise 'console'. EMAIL_PROVIDER overrides."""
    chosen = (os.getenv("EMAIL_PROVIDER") or "").strip().lower()
    if chosen:
        return chosen
    return "smtp" if os.getenv("SMTP_HOST") else "console"


def sender() -> tuple[str, str]:
    """(name, address) from EMAIL_FROM. Tolerates a missing <...>: "CareLoop you@gmail.com" works too."""
    raw = (os.getenv("EMAIL_FROM") or "").strip()
    name, address = parseaddr(raw)
    if " " in address or "@" not in address:  # "CareLoop you@gmail.com" parses as one odd address
        words = raw.replace("<", " ").replace(">", " ").split()
        address = next((word for word in words if "@" in word), "")
        name = " ".join(word for word in words if word != address)
    return (name or "CareLoop", address or os.getenv("SMTP_USER") or "no-reply@careloop.app")


def _message(to: str, subject: str, text: str) -> EmailMessage:
    message = EmailMessage()
    name, address = sender()
    message["From"] = f"{name} <{address}>"
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain="careloop.app")
    message.set_content(text)
    return message


def _send_smtp(message: EmailMessage) -> None:
    host = os.environ["SMTP_HOST"]
    port = int(os.getenv("SMTP_PORT") or 587)
    user, password = os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=15)
    with server:
        if port != 465:
            server.starttls(context=context)
        if user:
            server.login(user, password or "")
        server.send_message(message)


async def send_email(to: str, subject: str, text: str) -> SendResult:
    """Send one plain-text email. Never raises: failures come back as SendResult(ok=False)."""
    message = _message(to, subject, text)
    provider = email_provider()
    if to.rsplit("@", 1)[-1].strip().lower() in SAMPLE_DOMAINS:
        log.info("Email (not sent, sample address) to %s: %s\n%s", to, subject, text)
        return SendResult(ok=True, provider_id=message["Message-ID"])
    if provider == "console":
        log.info("Email (not sent, EMAIL_PROVIDER=console) to %s: %s\n%s", to, subject, text)
        return SendResult(ok=True, provider_id=message["Message-ID"])
    if provider == "smtp":
        result = await _smtp_result(message)
    else:
        result = SendResult(ok=False, error=f"Unknown EMAIL_PROVIDER {provider!r}")
    if not result.ok:
        log.error("Email to %s (%s) failed via %s: %s", to, subject, provider, result.error)
    return result


async def _smtp_result(message: EmailMessage) -> SendResult:
    try:
        await asyncio.to_thread(_send_smtp, message)
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as error:
        return SendResult(ok=False, error=f"Address refused: {error}")
    except smtplib.SMTPAuthenticationError:
        return SendResult(ok=False, error="The email account rejected the SMTP user or password")
    except (smtplib.SMTPException, OSError) as error:  # dropped connection, timeout, server busy
        return SendResult(ok=False, error=f"Email not sent: {error!r}", retryable=True)
    return SendResult(ok=True, provider_id=message["Message-ID"])
