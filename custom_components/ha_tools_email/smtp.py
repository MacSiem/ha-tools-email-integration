"""SMTP transport and message helpers."""

from __future__ import annotations

from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
import re
import smtplib
import ssl
from typing import Callable

FALLBACK_MESSAGE_DOMAIN = "localhost"
_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")


def smtp_failure(error, key: str):
    """Mark an error with its meaning; its own text may be private and is not shown."""
    error.smtp_key = key
    return error


def _header_line(value: str) -> str:
    """One header line: a line break in a subject never starts another header."""
    return re.sub(r" {2,}", " ", _CONTROL.sub(" ", value)).strip() if _CONTROL.search(value) else value


def _check_address(value: str) -> None:
    """Refuse what SMTP cannot carry before connecting, without repeating it."""
    if _CONTROL.search(value) or not sender_address(value).isascii():
        raise smtp_failure(ValueError("An email address contains unsupported characters"),
                           "smtp_address_characters")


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
    for address in (sender, *recipients):
        _check_address(address)
    msg = MIMEMultipart("alternative")
    msg["From"] = format_sender(sender)
    msg["To"] = ", ".join(format_sender(item) for item in recipients)
    msg["Subject"] = _header_line(text(subject))
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = make_msgid(domain=sender_domain(sender))
    msg.attach(MIMEText(text(body), "plain", "utf-8"))
    if html:
        msg.attach(MIMEText(text(html), "html", "utf-8"))
    return msg


def deliver(smtp, username: str, password: str, sender: str, recipients: list[str], message: str):
    """Log in only when a username is configured; otherwise send without AUTH."""
    if username:
        if not (username.isascii() and password.isascii()):
            # smtplib encodes both as ASCII; its error would quote a password character.
            raise smtp_failure(ValueError("The SMTP login contains unsupported characters"),
                               "smtp_login_characters")
        try:
            smtp.login(username, password)
        except smtplib.SMTPAuthenticationError:
            raise
        except OSError as error:  # SMTPException is an OSError too
            offered = not isinstance(error, smtplib.SMTPException) or isinstance(
                error, smtplib.SMTPServerDisconnected)
            raise smtp_failure(error, "smtp_not_connected" if offered else "smtp_login_not_offered")
    # Only from DATA on can the server have the message. sendmail calls smtp.data().
    data = getattr(smtp, "data", None)
    started = [data is None]  # unknown client: assume the worst
    if data is not None:
        def begin(content):
            started[0] = True
            return data(content)
        smtp.data = begin
    try:
        return smtp.sendmail(sender_address(sender), recipients, message)
    except OSError as error:
        # An answer from the server is a refusal; a lost connection is not an answer.
        if not isinstance(error, smtplib.SMTPException) or isinstance(error, smtplib.SMTPServerDisconnected):
            smtp_failure(error, "smtp_outcome_unknown" if started[0] else "smtp_not_sent")
        raise


def open_smtp_connection(
    server: str,
    port: int,
    encryption: str,
    ssl_context: ssl.SSLContext,
) -> smtplib.SMTP | smtplib.SMTP_SSL:
    """Open an SMTP connection with certificate verification when TLS is used.

    Every failure here is before the message, so it is marked as not sent.
    """
    smtp = None
    securing = encryption == "ssl"
    try:
        if encryption == "ssl":
            smtp = smtplib.SMTP_SSL(server, port, timeout=30, context=ssl_context)
        else:
            smtp = smtplib.SMTP(server, port, timeout=30)
        smtp.ehlo()
        if encryption == "starttls":
            securing = True
            smtp.starttls(context=ssl_context)
            securing = False
            smtp.ehlo()
    except OSError as error:  # SMTPException is an OSError too
        if smtp is not None:
            smtp.close()
        tls = isinstance(error, ssl.SSLError) or (
            securing and isinstance(error, smtplib.SMTPException)
            and not isinstance(error, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)))
        raise smtp_failure(error, "smtp_tls_failed" if tls else "smtp_not_connected")
    return smtp
