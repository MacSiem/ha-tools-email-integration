"""SMTP transport and message helpers."""

from __future__ import annotations

from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
import smtplib
import ssl
from typing import Callable

FALLBACK_MESSAGE_DOMAIN = "localhost"


def smtp_is_configured(cfg: dict) -> bool:
    """A server and a sender (the username by default); a login is optional,
    but a username needs a password."""
    server = str(cfg.get("server") or "").strip()
    username = str(cfg.get("username") or "").strip()
    password = str(cfg.get("password") or "")
    sender = str(cfg.get("sender") or "").strip() or username
    return bool(server and sender and (not username or password))


def sender_domain(sender: str) -> str:
    """Domain of the sender address, used for Message-ID; never the SMTP host."""
    address = parseaddr(sender or "")[1]
    domain = address.rpartition("@")[2].strip().strip(".").lower() if "@" in address else ""
    if not domain or any(ch.isspace() or ch in "<>[]\\\"" for ch in domain):
        return FALLBACK_MESSAGE_DOMAIN
    return domain


def sender_address(sender: str) -> str:
    """Bare address for the SMTP envelope (MAIL FROM)."""
    return parseaddr(sender or "")[1] or str(sender or "").strip()


def format_sender(sender: str) -> str:
    """From header value: a display name is encoded on its own, never the address."""
    name, address = parseaddr(sender or "")
    if not address:
        return str(sender or "").strip()
    return formataddr((name, address), charset="utf-8") if name else address


def build_message(
    sender: str,
    recipients: list[str],
    subject: str,
    body: str,
    html: str | None,
    *,
    now: datetime,
    text: Callable[[str], str] = lambda value: value,
) -> MIMEMultipart:
    """multipart/alternative with Date (RFC 5322, given zone) and a unique Message-ID."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Message date must carry its time zone")
    msg = MIMEMultipart("alternative")
    msg["From"] = format_sender(sender)
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = text(subject)
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = make_msgid(domain=sender_domain(sender))
    msg.attach(MIMEText(text(body), "plain", "utf-8"))
    if html:
        msg.attach(MIMEText(text(html), "html", "utf-8"))
    return msg


def deliver(smtp, username: str, password: str, sender: str, recipients: list[str], message: str):
    """Log in only when a username is configured; otherwise send without AUTH."""
    if username:
        smtp.login(username, password)
    return smtp.sendmail(sender_address(sender), recipients, message)


def open_smtp_connection(
    server: str,
    port: int,
    encryption: str,
    ssl_context: ssl.SSLContext,
) -> smtplib.SMTP | smtplib.SMTP_SSL:
    """Open an SMTP connection with certificate verification when TLS is used."""
    if encryption == "ssl":
        smtp: smtplib.SMTP | smtplib.SMTP_SSL = smtplib.SMTP_SSL(
            server, port, timeout=30, context=ssl_context
        )
    else:
        smtp = smtplib.SMTP(server, port, timeout=30)

    smtp.ehlo()
    if encryption == "starttls":
        smtp.starttls(context=ssl_context)
        smtp.ehlo()
    return smtp
