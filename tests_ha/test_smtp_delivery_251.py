"""2.5.1: every way an SMTP conversation can end, against a real local server on 127.0.0.1."""
from __future__ import annotations

import asyncio
import email
import email.policy
import logging
import smtplib
import socket
import ssl
import threading
import time
from unittest.mock import patch

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ha_tools_email.const import DOMAIN
from tests_ha.smtp_stub import SmtpStub, make_certificate
from tests_ha.test_ha_runtime import _options, _setup

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("socket_enabled", "smtp_local_identity")]

USER, PASSWORD = "dom@example.invalid", "CANARY-smtp-5up3r"
TO = "anna@example.invalid"


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    return make_certificate(tmp_path_factory.mktemp("smtp"))


def _config(server, **changes):
    return {"server": "127.0.0.1", "port": server.port, "encryption": "none", "username": USER,
            "password": PASSWORD, "sender": f"Dom Łódź <{USER}>", "default_recipient": TO, **changes}


async def _start(hass, hass_storage, server, *, schedules=(), **changes):
    return await _setup(hass, {"smtp_config": _config(server, **changes), "schedules": list(schedules),
                               "security": {"password_via_options": True}}, hass_storage)


async def _send(hass, **data):
    await hass.services.async_call(DOMAIN, "send", {"to": TO, "subject": "s", "body": "b", **data}, blocking=True)


async def _outcomes(storage):
    return [row["outcome"] for row in (await storage.async_get_attempt_history())["attempts"]]


def _log(caplog):
    """What a user can find in the log; the storage fixture and the recorder's SQL echo are test noise."""
    return "\n".join(record.getMessage() + str(record.exc_info or "") for record in caplog.records
                     if not record.name.startswith(("pytest_", "sqlalchemy", "homeassistant.components.recorder")))


def _message(row):
    return email.message_from_bytes(row["raw"], policy=email.policy.default)


@pytest.mark.parametrize("encryption", ["none", "starttls", "ssl"])
async def test_accepted_message_keeps_polish_text_and_verifies_the_server(
        hass, hass_storage, certificate, encryption, caplog):
    trusted = ssl.create_default_context(cafile=str(certificate))
    with SmtpStub(certificate=None if encryption == "none" else certificate, implicit_tls=encryption == "ssl",
                  login=(USER, PASSWORD)) as server, \
         patch("custom_components.ha_tools_email.client_context", return_value=trusted), \
         caplog.at_level(logging.DEBUG):
        _, storage = await _start(hass, hass_storage, server, encryption=encryption)
        await _send(hass, subject="Zażółć gęślą jaźń ⚡", body="Łódź\n.kropka", html="<p>Źródło</p>")
    assert len(server.messages) == 1
    message = _message(server.messages[0])
    assert (message["Subject"], message["To"]) == ("Zażółć gęślą jaźń ⚡", TO)
    assert message["From"].addresses[0].display_name == "Dom Łódź"
    plain, html = message.iter_parts()
    assert plain.get_content() == "Łódź\n.kropka" and html.get_content() == "<p>Źródło</p>"
    assert await _outcomes(storage) == ["accepted_by_smtp"]
    assert "HA Tools Email" in _log(caplog) and PASSWORD not in _log(caplog)


@pytest.mark.parametrize(("encryption", "offered"), [("starttls", True), ("ssl", True), ("starttls", False)])
async def test_untrusted_or_missing_tls_never_sees_the_login(hass, hass_storage, certificate, encryption, offered):
    with SmtpStub(certificate=certificate if offered else None, implicit_tls=encryption == "ssl",
                  login=(USER, PASSWORD)) as server:
        _, storage = await _start(hass, hass_storage, server, encryption=encryption)
        with pytest.raises(HomeAssistantError) as caught:
            await _send(hass)
    assert caught.value.translation_key == "smtp_tls_failed"
    assert not server.messages and not [row for row in server.commands if row.startswith("AUTH")]
    assert await _outcomes(storage) == ["tls_failed"]


async def test_rejected_login_is_a_clear_error_without_private_text(
        hass, hass_storage, hass_ws_client, caplog):
    with SmtpStub(login=(USER, "other")) as server:
        _, storage = await _start(hass, hass_storage, server)
        client = await hass_ws_client(hass)
        for name, data in (("send", {"subject": "s", "body": "b"}), ("test", {}), ("send_log_digest", {})):
            await client.send_json_auto_id({"type": "call_service", "domain": DOMAIN, "service": name,
                                            "service_data": data})
            error = (await client.receive_json())["error"]
            assert error["translation_key"] == "smtp_auth_failed", (name, error)
        await client.send_json_auto_id({"type": f"{DOMAIN}/send_now", "kind": "log_digest", "cadence": "daily"})
        shown = (await client.receive_json())["error"]
    assert shown["code"] == "send_failed"
    for private in (USER, PASSWORD, "bad login"):
        assert private not in shown["message"] and private not in _log(caplog)
    assert await _outcomes(storage) == ["authentication_failed"] * 4


@pytest.mark.parametrize(("refuse", "key", "outcome", "sent"), [
    ([TO], "smtp_recipients_refused", "recipients_refused", 0),
    (["jan@example.invalid"], "smtp_partly_accepted", "partial_acceptance", 1)])
async def test_refused_recipients(hass, hass_storage, caplog, refuse, key, outcome, sent):
    with SmtpStub(login=(USER, PASSWORD), refuse=refuse) as server:
        _, storage = await _start(hass, hass_storage, server)
        with pytest.raises(HomeAssistantError) as caught:
            await _send(hass, **({"to": f"{TO}, jan@example.invalid"} if sent else {}))
    assert (caught.value.translation_key, len(server.messages)) == (key, sent)
    assert "@example.invalid" not in str(caught.value) + _log(caplog)
    assert await _outcomes(storage) == [outcome]


async def test_connection_lost_after_data_is_unknown_and_sent_once(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD), drop_after_data=True) as server:
        _, storage = await _start(hass, hass_storage, server)
        with pytest.raises(HomeAssistantError) as caught:
            await _send(hass)
        await hass.async_block_till_done()
    assert caught.value.translation_key == "smtp_outcome_unknown"
    assert (server.connections, len(server.messages)) == (1, 1)
    assert await _outcomes(storage) == ["transport_outcome_unknown"]


@pytest.mark.parametrize("silent", [True, False])
async def test_no_server_or_no_answer_means_not_sent(hass, hass_storage, silent):
    real = smtplib.SMTP
    with SmtpStub(silent=True) as server:
        if not silent:
            server.__exit__()
        _, storage = await _start(hass, hass_storage, server)
        with patch.object(smtplib, "SMTP", lambda host, port, timeout: real(host, port, timeout=0.3)), \
             pytest.raises(HomeAssistantError) as caught:
            await _send(hass)
    assert caught.value.translation_key == "smtp_not_connected"
    # Nothing was handed over, so the history must not say that the message may have been sent.
    assert await _outcomes(storage) == ["send_failed"]


async def test_failed_tls_or_greeting_closes_the_socket(hass, hass_storage):
    closed = []
    real = smtplib.SMTP.close
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server, encryption="starttls")
        with patch.object(smtplib.SMTP, "close", lambda self: (closed.append(self), real(self))[1]), \
             pytest.raises(Exception):  # noqa: B017 - the kind of error has its own test
            await _send(hass)
    assert closed


@pytest.mark.parametrize("change", [{"password": "zażółć-CANARY"}, {"default_recipient": "żółw@example.invalid"},
                                    {"sender": "dom@łódź.invalid"}])
async def test_characters_smtplib_cannot_send_are_named_without_showing_them(hass, hass_storage, change, caplog):
    with SmtpStub(login=(USER, PASSWORD)) as server:
        _, storage = await _start(hass, hass_storage, server, **change)
        with pytest.raises(HomeAssistantError) as caught:
            await hass.services.async_call(DOMAIN, "test", {}, blocking=True)
    assert caught.value.translation_key == (
        "smtp_login_characters" if "password" in change else "smtp_address_characters")
    for text in (str(caught.value), _log(caplog)):
        assert "ż" not in text and "\\u017c" not in text and "ł" not in text
    assert not server.messages
    assert await _outcomes(storage) == ["send_failed"]


async def test_line_breaks_in_a_subject_stay_in_the_subject(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server)
        for subject in ("Alarm\nBcc: evil@example.invalid", "Zalanie\r\nBcc: evil@example.invalid\n", "a\x00b\x0bc"):
            await _send(hass, subject=subject)
    messages = [_message(row) for row in server.messages]
    assert [str(row["Subject"]) for row in messages] == [
        "Alarm Bcc: evil@example.invalid", "Zalanie Bcc: evil@example.invalid", "a b c"]
    assert all(row["Bcc"] is None for row in messages)
    assert all(row["to"] == [TO] for row in server.messages)


@pytest.mark.parametrize("field", ["default_recipient", "sender"])
async def test_line_breaks_in_an_address_are_refused_before_connecting(hass, hass_storage, field):
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server, **{field: f"{TO}\nBcc: evil@example.invalid"})
        with pytest.raises(HomeAssistantError) as caught:
            await hass.services.async_call(DOMAIN, "test", {}, blocking=True)
    assert caught.value.translation_key == "smtp_address_characters"
    assert server.connections == 0


async def test_incomplete_settings_are_a_clear_error(hass, hass_storage):
    await _setup(hass)
    for name, data in (("send", {"to": TO, "subject": "s", "body": "b"}), ("test", {}), ("send_log_digest", {"to": TO})):
        with pytest.raises(HomeAssistantError) as caught:
            await hass.services.async_call(DOMAIN, name, data, blocking=True)
        assert caught.value.translation_key == "smtp_not_configured", name


async def test_broken_secrets_file_does_not_show_its_content(hass, hass_storage, caplog):
    path = hass.config.path("secrets.yaml")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("smtp: *CANARY-from-file\n")
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server, password="!secret smtp")
        with pytest.raises(HomeAssistantError) as caught:
            await _send(hass)
    assert "secrets.yaml" in str(caught.value)
    assert "CANARY" not in str(caught.value) + _log(caplog)


async def test_simultaneous_messages_are_each_sent_once(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD), delay=0.05) as server:
        _, storage = await _start(hass, hass_storage, server)
        await asyncio.gather(*(_send(hass, subject=f"Wiadomość {index}") for index in range(12)))
    assert sorted(str(_message(row)["Subject"]) for row in server.messages) == sorted(
        f"Wiadomość {index}" for index in range(12))
    assert await _outcomes(storage) == ["accepted_by_smtp"] * 12


SCHEDULE = {"id": "log-1", "kind": "log_digest", "cadence": "daily", "time": "03:17",
            "enabled": True, "recipients": [TO]}


@pytest.mark.parametrize("pause", [0, 0.07, 0.25, 0.6])
@pytest.mark.parametrize("what", ["test", "send_now", "button", "websocket"])
async def test_second_tap_sends_one_message(hass, hass_storage, hass_ws_client, what, pause):
    with SmtpStub(login=(USER, PASSWORD), delay=0.1) as server:
        entry, storage = await _start(hass, hass_storage, server, schedules=[SCHEDULE])
        client = await hass_ws_client(hass)
        button = next(row.entity_id for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                      if row.domain == "button")
        call = {"test": {"domain": DOMAIN, "service": "test"},
                "send_now": {"domain": DOMAIN, "service": "send_now", "service_data": {"schedule_id": "log-1"}},
                "button": {"domain": "button", "service": "press", "target": {"entity_id": button}}}.get(what)
        request = {"type": "call_service", **call} if call else {
            "type": f"{DOMAIN}/send_now", "kind": "log_digest", "cadence": "daily", "recipients": [TO]}
        await client.send_json_auto_id(request)
        await asyncio.sleep(pause)
        await client.send_json_auto_id(request)
        answers = [await client.receive_json() for _ in range(2)]
        await hass.async_block_till_done()
        assert [row["success"] for row in answers] == [True, True], answers
        assert len(server.messages) == 1
        # A later, intended press sends again.
        await asyncio.sleep(1.1)
        await client.send_json_auto_id(request)
        assert (await client.receive_json())["success"]
        assert len(server.messages) == 2
    assert await _outcomes(storage) == ["accepted_by_smtp"] * 2


FORM = {"server": "127.0.0.1", "encryption": "none", "username": USER, "password": PASSWORD, "sender": USER,
        "send_test": True}


@pytest.mark.parametrize(("options", "changes", "error"), [
    ({"refuse": [TO]}, {}, {"default_recipient": "recipients_refused"}),
    ({"refuse": ["jan@example.invalid"]}, {"default_recipient": f"{TO}, jan@example.invalid"},
     {"default_recipient": "partly_accepted"}),
    ({"drop_after_data": True}, {}, {"base": "outcome_unknown"}),
    ({}, {"password": "zażółć"}, {"password": "login_characters"}),
    ({}, {"default_recipient": "żółw@example.invalid"}, {"default_recipient": "address_characters"})])
async def test_options_test_names_the_real_problem(hass, hass_storage, options, changes, error):
    with SmtpStub(login=(USER, PASSWORD), **options) as server:
        entry, storage = await _setup(hass)
        _, result = await _options(hass, entry, {**FORM, "port": server.port, "default_recipient": TO, **changes})
    assert result["type"] is FlowResultType.FORM and result["errors"] == error
    # Submitting again must not send another test unless it is chosen again.
    marker = next(key for key in result["data_schema"].schema if key.schema == "send_test")
    assert marker.default() is False
    assert (await storage.async_get_smtp_config())["server"] == ""


async def test_key_held_longer_than_a_second_sends_one_message(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server)
        for _ in range(5):
            await hass.services.async_call(DOMAIN, "test", {}, blocking=True)
            await asyncio.sleep(0.4)
        assert len(server.messages) == 1
        await asyncio.sleep(1)
        await hass.services.async_call(DOMAIN, "test", {}, blocking=True)
    assert len(server.messages) == 2


async def test_options_form_submitted_twice_sends_one_test(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD), delay=0.1) as server:
        entry, storage = await _setup(hass)
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        data = {**FORM, "port": server.port, "default_recipient": TO}
        await asyncio.gather(*(hass.config_entries.options.async_configure(flow["flow_id"], dict(data))
                               for _ in range(2)), return_exceptions=True)
    assert len(server.messages) == 1
    assert (await storage.async_get_smtp_config())["password"] == PASSWORD


async def test_polish_form_and_messages_have_no_english_words(hass, hass_storage):
    from homeassistant.helpers.translation import async_get_translations
    hass.config.language = "pl"
    entry, _ = await _setup(hass)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert form["description_placeholders"]["password_state"] == "nieustawione"
    english = await async_get_translations(hass, "en", "exceptions", [DOMAIN])
    polish = await async_get_translations(hass, "pl", "exceptions", [DOMAIN])
    assert set(english) == set(polish)
    assert [key for key in english if english[key] == polish[key]] == []


async def test_large_message_is_built_and_sent_outside_the_event_loop(hass, hass_storage):
    import custom_components.ha_tools_email as integration
    threads = []

    def recorded(call):
        def run(*args, **kwargs):
            threads.append(threading.current_thread())
            return call(*args, **kwargs)
        return run

    body = "Zażółć gęślą jaźń\n" * 100_000
    with SmtpStub(login=(USER, PASSWORD)) as server, \
         patch.object(integration, "build_message", recorded(integration.build_message)), \
         patch.object(integration, "deliver", recorded(integration.deliver)):
        await _start(hass, hass_storage, server)
        await _send(hass, body=body)
    assert len(threads) == 2 and threading.main_thread() not in threads
    plain = _message(server.messages[0]).get_body(("plain",)).get_content()
    assert plain.replace("\r\n", "\n") == body


async def test_restart_between_saving_the_period_and_sending_never_sends_it_twice(hass, hass_storage, freezer):
    await hass.config.async_set_time_zone("Europe/Warsaw")
    schedule = {"id": "a", "kind": "log_digest", "cadence": "daily", "time": "07:30", "recipients": [TO],
                "enabled": True}
    with SmtpStub(login=(USER, PASSWORD)) as server:
        freezer.move_to("2026-12-23T06:29:50+00:00")
        entry, storage = await _start(hass, hass_storage, server, schedules=[schedule])
        # Home Assistant stopped after the period was saved and before the message was handed over.
        with patch("custom_components.ha_tools_email.scheduler.async_send_schedule", side_effect=asyncio.CancelledError):
            freezer.move_to("2026-12-23T06:30:00+00:00")
            async_fire_time_changed(hass)
            # Time trackers dispatch their actions as background tasks in HA.
            await hass.async_block_till_done(wait_background_tasks=True)
        assert await storage.async_get_last_fired("a")
        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.data[DOMAIN].pop("schedule_consumed_periods", None)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        freezer.move_to("2026-12-23T06:30:30+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert server.messages == []
        freezer.move_to("2026-12-24T06:30:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(server.messages) == 1


@pytest.mark.parametrize("saved", ["the one being sent", "a new one", "a waiting one", "a deleted one"])
async def test_saving_a_schedule_keeps_other_reports_due_in_the_same_minute(
        hass, hass_storage, hass_ws_client, hass_admin_user, freezer, saved):
    await hass.config.async_set_time_zone("Europe/Warsaw")
    freezer.move_to("2026-12-23T06:29:50+00:00")
    rows = [{"id": key, "kind": "log_digest", "cadence": cadence, "time": "07:30", "enabled": True,
             "recipients": [f"{key}@example.invalid"], **extra}
            for key, cadence, extra in (("a", "daily", {}), ("b", "daily", {}), ("c", "weekly", {"weekday": 2}))]
    with SmtpStub(login=(USER, PASSWORD), delay=0.4) as server:
        _, storage = await _start(hass, hass_storage, server, schedules=rows)
        # The clock is moved, so the login has to be made at the test's own time.
        login = await hass.auth.async_create_refresh_token(hass_admin_user, "https://example.invalid/")
        client = await hass_ws_client(hass, hass.auth.async_create_access_token(login))
        freezer.move_to("2026-12-23T06:30:00+00:00")
        async_fire_time_changed(hass)
        for _ in range(500):  # Real time in a thread: the event loop's own clock is frozen here.
            if server.connections:
                break
            await hass.async_add_executor_job(time.sleep, 0.01)
        assert server.connections == 1
        # The save comes a few seconds into the minute, so the new trackers wait for the next one.
        freezer.move_to("2026-12-23T06:30:05+00:00")
        fired = [key for key in "abc" if await storage.async_get_last_fired(key)]
        assert len(fired) == 1
        waiting = [key for key in "abc" if key not in fired]
        target = {"the one being sent": fired[0], "a new one": "new"}.get(saved, waiting[0])
        if saved == "a deleted one":
            await client.send_json_auto_id({"type": f"{DOMAIN}/set_schedule", "action": "delete", "schedule_id": target})
        else:
            await client.send_json_auto_id({"type": f"{DOMAIN}/set_schedule", "schedule": {
                "id": target, "kind": "log_digest", "cadence": "daily", "time": "07:30",
                "recipients": [f"{target}-edited@example.invalid"]}})
        assert (await client.receive_json())["success"]
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.move_to("2026-12-23T06:31:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    sent = [address.partition("@")[0] for row in server.messages for address in row["to"]]
    expected = {"a", "b", "c"} - ({target} if "waiting" in saved or "deleted" in saved else set())
    if saved == "a waiting one":
        expected.add(f"{target}-edited")
    assert sorted(sent) == sorted(expected)


@pytest.mark.parametrize(("language", "subject", "text"), [
    ("pl", "test SMTP", ["Wysyłka przez serwer SMTP działa.", "Serwer: ", "Czas: "]),
    ("en", "SMTP Test", ["SMTP is configured correctly.", "Server: ", "Time: "])])
@pytest.mark.parametrize("way", ["action", "options"])
async def test_test_mail_uses_the_home_assistant_language(hass, hass_storage, language, subject, text, way):
    hass.config.language = language
    with SmtpStub(login=(USER, PASSWORD)) as server:
        entry, _ = await _start(hass, hass_storage, server)
        if way == "action":
            await hass.services.async_call(DOMAIN, "test", {}, blocking=True)
        else:
            await _options(hass, entry, {**FORM, "port": server.port, "default_recipient": TO})
    message = _message(server.messages[0])
    plain, html = (part.get_content() for part in message.iter_parts())
    assert subject in message["Subject"]
    assert all(part in plain for part in text) and text[0] in html
    if language == "pl":
        assert not any(word in plain + html for word in ("Server", "Time", "configured", "OK"))


async def test_smtp_uses_local_identity_without_dns(hass, hass_storage, monkeypatch):
    """The stub works even when the host has no resolvable fully qualified name."""
    monkeypatch.setattr(socket, "gethostname", lambda: "no-dot-host")

    def no_reverse_dns(*args):
        raise socket.herror("no reverse DNS")

    monkeypatch.setattr(socket, "gethostbyaddr", no_reverse_dns)
    def reject_dns(*args):
        raise RuntimeError("DNS resolution disabled in test")

    monkeypatch.setattr(socket, "gethostbyname", reject_dns)
    with SmtpStub(login=(USER, PASSWORD)) as server:
        await _start(hass, hass_storage, server)
        await _send(hass)
    assert len(server.messages) == 1
    assert "ehlo localhost.localdomain" in [command.lower() for command in server.commands]
