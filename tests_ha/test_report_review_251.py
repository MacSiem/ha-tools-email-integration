"""2.5.1 review of the release report: log texts across a reload, honest failure messages, stopping."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError

from custom_components.ha_tools_email import log_history as log_history_module
from custom_components.ha_tools_email.const import DOMAIN
from custom_components.ha_tools_email.log_history import LogHistory
from tests_ha.smtp_stub import SmtpStub
from tests_ha.test_ha_runtime import _options, _setup
from tests_ha.test_log_top_list_251 import DAY, _digest, _log, _mine, ready  # noqa: F401 - fixture
from tests_ha.test_smtp_delivery_251 import FORM, PASSWORD, TO, USER, _outcomes, _send, _start

pytestmark = pytest.mark.asyncio
DATA_MEMORY = getattr(log_history_module, 'DATA_MEMORY', 'ha_tools_email_log_memory')


async def test_reloading_the_integration_keeps_the_texts(hass, ready, freezer):
    _, storage = ready
    freezer.move_to(DAY + timedelta(hours=1))
    _log(logging.ERROR, 'Pump did not answer')
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    hass.data['system_log'].records.clear()  # only the integration's memory is left
    freezer.move_to(DAY + timedelta(days=1))
    [row] = _mine(await _digest(hass, storage))
    assert row['_message'] == 'Pump did not answer'


@pytest.mark.parametrize(('language', 'restarted', 'empty'), [
    ('en', 'Text not available: Home Assistant has restarted since.',
     'Text not available: the log entry had no message.'),
    ('pl', 'Brak treści: Home Assistant został od tego czasu uruchomiony ponownie.',
     'Brak treści: wpis w dzienniku był pusty.')])
async def test_the_reason_is_right_in_the_minute_of_the_start_and_for_an_empty_entry(
        hass, ready, freezer, language, restarted, empty):
    history, storage = ready
    freezer.move_to(DAY + timedelta(hours=2, seconds=10))
    _log(logging.ERROR, 'Before the restart', 'fixture.before')
    await history.async_stop()
    hass.data.pop(DATA_MEMORY, None)
    freezer.move_to(DAY + timedelta(hours=2, seconds=40))
    history = LogHistory(hass)
    await history.async_start()
    hass.data[DOMAIN]['log_history'] = history
    _log(logging.ERROR, '', 'fixture.empty')
    for number in range(2100):  # more than the memory keeps, spread so that each hour can hold them
        if not number % 100:
            freezer.move_to(DAY + timedelta(hours=3 + number // 100))
        _log(logging.WARNING, 'Sensor silent', f'fixture.many{number}')
    hass.data['system_log'].records.clear()
    freezer.move_to(DAY + timedelta(days=1))
    texts = {row['name']: row['_message'] for row in _mine(await _digest(hass, storage, language, max_entries=200))}
    assert (texts['fixture.before'], texts['fixture.empty']) == (restarted, empty)
    await history.async_stop()


@pytest.mark.usefixtures('socket_enabled', 'smtp_local_identity')
async def test_a_connection_lost_before_data_says_the_message_was_not_sent(hass, hass_storage):
    with SmtpStub(login=(USER, PASSWORD), drop_at_recipient=True) as server:
        _, storage = await _start(hass, hass_storage, server)
        with pytest.raises(HomeAssistantError) as caught:
            await _send(hass)
        await hass.async_block_till_done()
    assert caught.value.translation_key == 'smtp_not_sent'
    assert not server.messages
    assert await _outcomes(storage) == ['send_failed']


@pytest.mark.usefixtures('socket_enabled', 'smtp_local_identity')
@pytest.mark.parametrize(('options', 'error'), [
    ({'refuse': [USER]}, {'sender': 'recipients_refused'}),
    ({'drop_at_recipient': True}, {'base': 'not_sent'})])
async def test_options_test_without_a_default_recipient(hass, hass_storage, options, error):
    with SmtpStub(login=(USER, PASSWORD), **options) as server:
        entry, _ = await _setup(hass)
        _, result = await _options(hass, entry, {**FORM, 'port': server.port, 'default_recipient': ''})
    assert result['errors'] == error


async def test_core_stop_waits_for_the_running_read_and_starts_no_new_one(hass, hass_storage):
    await _setup(hass)
    coordinator = hass.data[DOMAIN]['energy_snapshot']
    release, calls = asyncio.Event(), []

    async def slow(_coordinator):
        calls.append(1)
        await release.wait()

    with patch('custom_components.ha_tools_email.energy_repairs.async_publish_stale_sources', slow):
        coordinator._stale_repairs_bucket = None
        tick = asyncio.create_task(coordinator._async_tick(None))
        while not calls:
            await asyncio.sleep(0.01)
        hass.set_state(CoreState.stopping)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        stopped = asyncio.create_task(hass.async_block_till_done())
        await asyncio.sleep(0.1)
        waited = not stopped.done()
        release.set()
        await tick
        await stopped
        coordinator._stale_repairs_bucket = None
        await coordinator._async_tick(None)
    hass.set_state(CoreState.running)
    assert waited and len(calls) == 1
