"""Test SMTP handoff semantics without importing Home Assistant."""

from __future__ import annotations

import ast
import email
import email.policy
import logging
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import importlib.util

_spec = importlib.util.spec_from_file_location("send_history_test", Path(__file__).resolve().parents[1] / "custom_components/ha_tools_email/history.py")
_history = importlib.util.module_from_spec(_spec)
if _spec.origin and Path(_spec.origin).is_file():
    _spec.loader.exec_module(_history)


_smtp_spec = importlib.util.spec_from_file_location("send_smtp_test", Path(__file__).resolve().parents[1] / "custom_components/ha_tools_email/smtp.py")
_smtp = importlib.util.module_from_spec(_smtp_spec)
_smtp_spec.loader.exec_module(_smtp)

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/ha_tools_email/__init__.py"
# Home Assistant's configured zone (Europe/Warsaw in winter), not the host clock.
HA_NOW = datetime(2026, 12, 6, 21, 15, 4, tzinfo=timezone(timedelta(hours=1)))


class SendSemanticsTests(unittest.TestCase):
    def _send_function(self, refused, now=HA_NOW):
        module = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(item for item in module.body if isinstance(item, ast.FunctionDef) and item.name == "_send_email")
        fake_smtp = Mock()
        fake_smtp.sendmail.return_value = refused
        namespace = {
            "HomeAssistant": object,
            "PartialSMTPAcceptance": getattr(_history, "PartialSMTPAcceptance", ValueError),
            "_resolve_secret": lambda hass, value: value,
            "build_message": _smtp.build_message,
            "deliver": _smtp.deliver,
            "smtp_is_configured": _smtp.smtp_is_configured,
            "dt_util": SimpleNamespace(now=lambda: now),
            "SETTINGS_HINT": "settings",
            "_LOGGER": logging.getLogger("test-smtp"),
            "open_smtp_connection": lambda *args: fake_smtp,
            "client_context": lambda: object(),
        }
        # Keep the actual MIME implementation and its pure Unicode boundary.
        composer_path = SOURCE.with_name("composer.py")
        composer = ast.parse(composer_path.read_text(encoding="utf-8"))
        text_node = next(item for item in composer.body
                         if isinstance(item, ast.FunctionDef) and item.name == "_mail_text")
        exec(compile(ast.Module(body=[text_node], type_ignores=[]), str(composer_path), "exec"), namespace)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        return namespace["_send_email"], fake_smtp

    def test_all_recipients_accepted_is_successful_handoff(self):
        send, smtp = self._send_function({})
        send(object(), {"server": "smtp.example.com", "username": "user@example.com", "password": "secret"}, "to@example.com", "Subject", "Body")
        smtp.sendmail.assert_called_once()

    def test_partial_refusal_is_not_reported_as_full_success(self):
        send, smtp = self._send_function({"refused@example.com": (550, b"No")})
        with self.assertRaisesRegex(ValueError, "some may already have been accepted") as error:
            send(object(), {"server": "smtp.example.com", "username": "user@example.com", "password": "secret"}, "ok@example.com, refused@example.com", "Subject", "Body")
        self.assertNotIn("refused@example.com", str(error.exception))
        smtp.quit.assert_called_once()


    @staticmethod
    def _sent(smtp):
        envelope, recipients, raw = smtp.sendmail.call_args.args
        return envelope, recipients, email.message_from_string(raw, policy=email.policy.default)

    def test_message_has_rfc5322_date_in_ha_zone_and_unique_message_id(self):
        send, smtp = self._send_function({})
        cfg = {"server": "smtp.example.com", "username": "user@example.com", "password": "secret",
               "sender": "reports@home.example.org"}
        send(object(), cfg, "to@example.com", "Subject", "Body")
        _, _, first = self._sent(smtp)
        send(object(), cfg, "to@example.com", "Subject", "Body")
        _, _, second = self._sent(smtp)
        self.assertEqual("Sun, 06 Dec 2026 21:15:04 +0100", str(first["Date"]))
        self.assertEqual(HA_NOW, first["Date"].datetime)
        self.assertRegex(str(first["Message-ID"]), r"^<[^<>@\s]+@home\.example\.org>$")
        self.assertNotEqual(str(first["Message-ID"]), str(second["Message-ID"]))
        # The SMTP host never appears in the identifier.
        self.assertNotIn("smtp.example.com", str(first["Message-ID"]))

    def test_message_date_requires_a_time_zone(self):
        send, smtp = self._send_function({}, now=datetime(2026, 12, 6, 21, 15))
        with self.assertRaises(ValueError):
            send(object(), {"server": "smtp.example.com", "username": "u@example.com", "password": "p"},
                 "to@example.com", "Subject", "Body")
        smtp.sendmail.assert_not_called()

    def test_empty_username_sends_without_login_on_plain_starttls_and_ssl(self):
        for encryption in ("none", "starttls", "ssl"):
            with self.subTest(encryption=encryption):
                send, smtp = self._send_function({})
                opened = []
                send.__globals__["open_smtp_connection"] = lambda *args: opened.append(args) or smtp
                send(object(), {"server": "relay.lan", "port": 25, "encryption": encryption, "username": "",
                                "password": "", "sender": "ha@home.example.org"},
                     "to@example.com", "Subject", "Body")
                smtp.login.assert_not_called()
                self.assertEqual(encryption, opened[0][2])
                envelope, recipients, message = self._sent(smtp)
                self.assertEqual("ha@home.example.org", envelope)
                self.assertEqual(["to@example.com"], recipients)
                self.assertEqual("ha@home.example.org", str(message["From"]))

    def test_username_still_logs_in(self):
        send, smtp = self._send_function({})
        send(object(), {"server": "smtp.example.com", "username": "user@example.com", "password": "secret"},
             "to@example.com", "Subject", "Body")
        smtp.login.assert_called_once_with("user@example.com", "secret")

    def test_username_without_password_or_sender_without_address_is_not_configured(self):
        for cfg in ({"server": "smtp.example.com", "username": "user@example.com", "password": ""},
                    {"server": "relay.lan", "username": "", "sender": ""},
                    {"server": "", "username": "", "sender": "ha@example.org"}):
            with self.subTest(cfg=cfg):
                send, smtp = self._send_function({})
                with self.assertRaisesRegex(ValueError, "SMTP not configured"):
                    send(object(), cfg, "to@example.com", "Subject", "Body")
                smtp.sendmail.assert_not_called()

    def test_display_name_is_encoded_apart_from_the_address(self):
        send, smtp = self._send_function({})
        send(object(), {"server": "relay.lan", "username": "", "sender": "Dom Łódź <ha@home.example.org>"},
             "to@example.com", "⚡ Raport energii — zużycie", "Treść", "<p>Treść</p>")
        envelope, _, message = self._sent(smtp)
        self.assertEqual("ha@home.example.org", envelope)
        address = message["From"].addresses[0]
        self.assertEqual(("Dom Łódź", "ha", "home.example.org"),
                         (address.display_name, address.username, address.domain))
        self.assertEqual("⚡ Raport energii — zużycie", str(message["Subject"]))
        self.assertEqual("multipart/alternative", message.get_content_type())
        self.assertEqual("1.0", str(message["MIME-Version"]))
        self.assertEqual(["text/plain", "text/html"], [part.get_content_type() for part in message.iter_parts()])


if __name__ == "__main__":
    unittest.main()
