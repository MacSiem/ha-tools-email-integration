"""What the person sees after an attempt, and one message for one press.

SMTP replies can repeat an address, an account or a server name, so their text
is never shown or logged; each kind of failure has its own translated sentence.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import smtplib
import ssl

from .const import DOMAIN

DOUBLE_PRESS_SECONDS = 1.0

MESSAGES = {
    "smtp_not_configured": "SMTP is not set up. Open Settings \u2192 Devices & services \u2192 HA Tools Email \u2192 Configure.",
    "smtp_no_recipient": "No recipient was given and no default recipient is saved.",
    "smtp_secret_unavailable": "The SMTP password could not be read from secrets.yaml. Check the file and the key chosen in Configure.",
    "smtp_auth_failed": "The mail server rejected the username or password. The message was not sent.",
    "smtp_login_not_offered": "The mail server does not offer login on this connection. Check the port and encryption. The message was not sent.",
    "smtp_login_characters": "The SMTP username or password contains characters that cannot be used for this login. Use an app password without accented letters.",
    "smtp_address_characters": "A sender or recipient address contains characters that cannot be used in an email address.",
    "smtp_recipients_refused": "The mail server refused every recipient. The message was not sent.",
    "smtp_partly_accepted": "The mail server accepted the message for some recipients only. Sending again would repeat it for them.",
    "smtp_tls_failed": "A secure connection to the mail server could not be made. Check the port, encryption and certificate. The message was not sent.",
    "smtp_not_connected": "Could not connect to the mail server. The message was not sent.",
    "smtp_not_sent": "Sending failed before the message was handed to the mail server. The message was not sent.",
    "smtp_outcome_unknown": "The connection was lost while sending. The message may have been sent; check the inbox before sending again.",
    "smtp_refused": "The mail server refused the message.",
    "attempt_unavailable": "The report was not sent. Check the report status.",
}


def failure_key(error: BaseException) -> str | None:
    """Kind of a transport failure, or None when the error is not from sending mail."""
    marked = getattr(error, "smtp_key", None)
    if marked is not None:
        return marked
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return "smtp_auth_failed"
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return "smtp_recipients_refused"
    if isinstance(error, ssl.SSLError):
        return "smtp_tls_failed"
    if isinstance(error, UnicodeError) or (
            isinstance(error, smtplib.SMTPException) and not isinstance(error, smtplib.SMTPServerDisconnected)):
        return "smtp_refused"
    if isinstance(error, OSError):
        # SMTP and preparation errors before DATA are marked where they happen.
        return "smtp_outcome_unknown"
    return None


def user_error(key: str, *, kind=None):
    """Translated error; the English text is for logs and older clients."""
    if kind is None:
        from homeassistant.exceptions import HomeAssistantError as kind
    return kind(MESSAGES[key], translation_domain=DOMAIN, translation_key=key)


def action_error(error: Exception, fallback: str | None = None):
    """Error for the caller of an action, a button or a command."""
    from homeassistant.exceptions import HomeAssistantError
    if isinstance(error, HomeAssistantError):
        return error
    key = failure_key(error) or fallback
    # Other errors are raised by this integration and hold no private text.
    return user_error(key) if key is not None else HomeAssistantError(str(error))


@asynccontextmanager
async def clear_errors():
    """Raise a readable error instead of a transport exception and its traceback."""
    try:
        yield
    except Exception as error:  # noqa: BLE001 - every kind is translated or passed on
        raise action_error(error) from None


async def async_send_once(bucket, key, action):
    """Run ``action`` once for a double tap or a held key.

    The same request within a second of the last one, or while the first one is still being
    sent, gets the answer of the first one. A later request sends again.
    """
    loop = asyncio.get_running_loop()
    recent = bucket.setdefault("recent_sends", {})
    for old, (started, done) in tuple(recent.items()):
        if done.done() and loop.time() - started >= DOUBLE_PRESS_SECONDS:
            del recent[old]
    if key in recent:
        answer = recent[key][1]
        recent[key] = (loop.time(), answer)  # A key held for longer keeps joining.
        return await asyncio.shield(answer)
    answer = loop.create_future()
    recent[key] = (loop.time(), answer)
    try:
        result = await action()
    except BaseException as error:
        answer.set_exception(error if isinstance(error, Exception) else user_error("smtp_outcome_unknown"))
        answer.exception()  # Without a second caller nobody reads it.
        raise
    answer.set_result(result)
    return result
