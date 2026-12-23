"""2.5.0 card contract: log counters, SMTP state, last report, send_now and diagnostics."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from unittest.mock import patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ha_tools_email.const import DOMAIN
from custom_components.ha_tools_email.diagnostics import async_get_config_entry_diagnostics
from tests_ha.test_email_native import schedule
from tests_ha.test_ha_runtime import _setup

pytestmark = pytest.mark.asyncio
KEY = hashlib.sha256(b'stable-schedule').hexdigest()
CANARIES = ('PRIVATE', 'smtp.private.invalid', 'login-name', 'secret-value', 'stable-schedule', '192.168.')


@pytest.fixture(autouse=True)
def no_real_smtp():
    with patch('custom_components.ha_tools_email._send_email',
               side_effect=AssertionError('External SMTP forbidden')), \
         patch('custom_components.ha_tools_email.scheduler.async_send_schedule',
               side_effect=AssertionError('Automatic dispatch forbidden')):
        yield


def contract(hass, entry):
    """What a card sees: platform + translation_key, never a guessed entity_id."""
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {row.translation_key: row for row in rows if row.platform == DOMAIN and row.translation_key in
            ('log_errors_24h', 'log_warnings_24h', 'smtp_configured', 'last_sent', 'reports_problem')}


def attempt(index, kind, outcome, minutes_ago, channel=None):
    row = {'id': f'00000000-0000-4000-8000-{index:012d}',
           'timestamp': (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(),
           'source': 'manual', 'kind': kind, 'cadence': None if kind == 'test' else 'daily', 'period': None,
           'schedule_ref': None, 'recipient_count': 1, 'outcome': outcome}
    if channel:
        row['channel'] = channel
    return row


async def test_contract_entities_identity_category_and_numbers_only(hass, hass_storage):
    assert await async_setup_component(hass, 'system_log', {})
    entry, _ = await _setup(hass)
    found = contract(hass, entry)
    assert set(found) == {'log_errors_24h', 'log_warnings_24h', 'smtp_configured', 'last_sent', 'reports_problem'}
    for key in ('log_errors_24h', 'log_warnings_24h', 'smtp_configured', 'last_sent'):
        assert found[key].unique_id == f'{entry.entry_id}_{key}'
    assert found['smtp_configured'].domain == 'binary_sensor'
    assert found['smtp_configured'].entity_category is EntityCategory.DIAGNOSTIC
    assert found['last_sent'].entity_category is EntityCategory.DIAGNOSTIC
    assert found['log_errors_24h'].entity_category is None
    assert found['reports_problem'].unique_id == f'{entry.entry_id}_reports_problem'
    for key in ('log_errors_24h', 'log_warnings_24h'):
        state = hass.states.get(found[key].entity_id)
        assert state.attributes['state_class'] == 'measurement'
        assert state.state.isdigit()  # other components may already have logged
        custom = {k: v for k, v in state.attributes.items()
                  if k not in ('state_class', 'friendly_name', 'icon')}
        assert custom and all(type(value) is int for value in custom.values())
    assert hass.states.get(found['last_sent'].entity_id).attributes['device_class'] == 'timestamp'
    assert hass.states.get(found['smtp_configured'].entity_id).state == 'off'


async def test_log_counters_follow_system_log_events_with_debounce(hass, hass_storage, freezer):
    freezer.move_to('2026-12-06T12:00:00+00:00')
    assert await async_setup_component(hass, 'system_log', {})
    entry, _ = await _setup(hass)
    found = contract(hass, entry)
    errors, warnings = found['log_errors_24h'].entity_id, found['log_warnings_24h'].entity_id
    before = int(hass.states.get(errors).state), int(hass.states.get(warnings).state)
    logger = logging.getLogger('fixture.contract')
    logger.error('PRIVATE failure at 192.168.1.10')
    logger.critical('PRIVATE critical')
    logger.warning('PRIVATE warning')
    await hass.async_block_till_done()
    # A burst of entries refreshes once, after the debounce cooldown.
    assert hass.states.get(errors).state == str(before[0])
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(errors).state == str(before[0] + 2)
    assert hass.states.get(warnings).state == str(before[1] + 1)
    attributes = hass.states.get(errors).attributes
    assert 'PRIVATE' not in json.dumps(dict(attributes), default=str)
    assert '192.168' not in json.dumps(dict(attributes), default=str)
    # Older than 24 hours drops out on the 5-minute refresh, independent of schedules.
    freezer.tick(timedelta(hours=24, minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(errors).state == '0'
    assert hass.states.get(warnings).state == '0'


async def test_log_counters_also_refresh_on_system_log_event(hass, hass_storage):
    assert await async_setup_component(hass, 'system_log', {'system_log': {'fire_event': True}})
    entry, _ = await _setup(hass)
    status = hass.data[DOMAIN]['email_status']
    calls = []
    original = status._refresh_counts
    status._refresh_counts = lambda: calls.append(1) or original()
    hass.bus.async_fire('system_log_event', {'level': 'ERROR'})
    hass.bus.async_fire('system_log_event', {'level': 'ERROR'})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, datetime.now(timezone.utc) + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert calls == [1]


async def test_smtp_configured_needs_config_and_ok_test_and_last_sent_counts_reports_only(hass, hass_storage):
    entry, storage = await _setup(hass)
    found = contract(hass, entry)
    smtp, last = found['smtp_configured'].entity_id, found['last_sent'].entity_id
    await storage.async_append_attempt(attempt(1, 'test', 'accepted_by_smtp', 30))
    await hass.async_block_till_done()
    assert hass.states.get(smtp).state == 'off'  # not configured yet
    # A relay without a login is configured.
    await storage.async_save_smtp_config({'server': 'smtp.private.invalid', 'port': 25, 'encryption': 'none',
                                          'username': '', 'password': '', 'sender': 'PRIVATE@example.invalid'})
    await hass.async_block_till_done()
    assert hass.states.get(smtp).state == 'on'
    await storage.async_append_attempt(attempt(2, 'test', 'authentication_failed', 20))
    await hass.async_block_till_done()
    assert hass.states.get(smtp).state == 'off'
    assert hass.states.get(last).state == 'unknown'
    await storage.async_append_attempt(attempt(3, 'manual', 'accepted_by_smtp', 15))
    await storage.async_append_attempt(attempt(4, 'log_digest', 'send_failed', 12))
    await hass.async_block_till_done()
    assert hass.states.get(last).state == 'unknown'  # manual mail and failures are not reports
    report = attempt(5, 'energy_report', 'accepted_by_notify', 10, channel='persistent_notification')
    await storage.async_append_attempt(report)
    await hass.async_block_till_done()
    assert datetime.fromisoformat(hass.states.get(last).state) == datetime.fromisoformat(
        report['timestamp']).replace(microsecond=0)
    await storage.async_append_attempt(attempt(6, 'test', 'accepted_by_smtp', 5))
    await hass.async_block_till_done()
    assert hass.states.get(smtp).state == 'on'


async def _stub_transport(hass):
    bucket = hass.data[DOMAIN]
    sent = []
    async def config():
        return {'default_recipient': 'PRIVATE@example.invalid'}
    async def compose(*args, **kwargs):
        return {'subject': 'PRIVATE', 'body': 'PRIVATE', 'html': '<p>PRIVATE</p>', 'dedup_keys': []}
    bucket['load_config'] = config
    bucket['send_email'] = lambda *args: sent.append('stub accepted')
    return sent, patch('custom_components.ha_tools_email.composer.async_build_report_payload', new=compose)


async def test_send_now_admin_only_and_button_uses_the_presser_context(hass, hass_storage, hass_admin_user,
                                                                       hass_read_only_user):
    entry, storage = await _setup(hass, stored={'schedules': [schedule()]}, hass_storage=hass_storage)
    sent, composed = await _stub_transport(hass)
    button = er.async_get(hass).async_get_entity_id('button', DOMAIN, f'{entry.entry_id}_email_{KEY}_send')
    with composed:
        result = await hass.services.async_call(DOMAIN, 'send_now', {'schedule_id': 'stable-schedule'},
            blocking=True, return_response=True, context=Context(user_id=hass_admin_user.id))
        assert result['result'] == 'accepted_by_smtp' and result['channel'] == 'email'
        assert sent == ['stub accepted']
        with pytest.raises(Unauthorized):
            await hass.services.async_call(DOMAIN, 'send_now', {'schedule_id': 'stable-schedule'},
                blocking=True, context=Context(user_id=hass_read_only_user.id))
        with pytest.raises(UnknownUser):
            await hass.services.async_call(DOMAIN, 'send_now', {'schedule_id': 'stable-schedule'},
                blocking=True, context=Context(user_id='no-such-user'))
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, 'send_now', {'schedule_id': 'missing'},
                blocking=True, context=Context(user_id=hass_admin_user.id))
        # An automation or script (no user in the context) is admitted, like HA admin actions.
        await hass.services.async_call(DOMAIN, 'send_now', {'schedule_id': 'stable-schedule'}, blocking=True)
        assert sent == ['stub accepted'] * 2
        # The button calls the same action in the presser's context (a later press, not a double tap).
        hass.data[DOMAIN]['recent_sends'].clear()
        calls = []
        unsubscribe = hass.bus.async_listen('call_service', lambda event: calls.append(
            (event.data['domain'], event.data['service'], event.data['service_data'], event.context.user_id)))
        press = Context(user_id=hass_admin_user.id)
        await hass.services.async_call('button', 'press', {'entity_id': button}, blocking=True, context=press)
        await hass.async_block_till_done()
        unsubscribe()
        assert (DOMAIN, 'send_now', {'schedule_id': 'stable-schedule'}, hass_admin_user.id) in calls
        assert sent == ['stub accepted'] * 3
        user = await hass.auth.async_create_user('Household', group_ids=['system-users'])
        assert not user.is_admin and user.permissions.check_entity(button, 'control')
        with pytest.raises(Unauthorized):
            await hass.services.async_call('button', 'press', {'entity_id': button},
                blocking=True, context=Context(user_id=user.id))
    assert sent == ['stub accepted'] * 3
    history = (await storage.async_get_attempt_history())['attempts']
    assert [row['schedule_ref'] for row in history] == [KEY] * 3


async def test_diagnostics_are_counts_and_flags_only(hass, hass_storage):
    stored = {'schedules': [schedule(recipients=['PRIVATE@example.invalid'])],
              'smtp_config': {'server': 'smtp.private.invalid', 'port': 587, 'encryption': 'starttls',
                              'username': 'login-name', 'password': 'secret-value',
                              'sender': 'PRIVATE@example.invalid', 'default_recipient': 'PRIVATE@example.invalid'}}
    entry, storage = await _setup(hass, stored=stored, hass_storage=hass_storage)
    await storage.async_append_attempt(attempt(1, 'test', 'accepted_by_smtp', 1))
    result = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(result, default=str)
    for canary in CANARIES:
        assert canary not in text
    assert result['smtp']['configured'] is True and result['smtp']['login'] is True
    assert result['smtp']['password_kind'] == 'literal'
    assert result['schedules']['count'] == 1 and result['schedules']['with_recipients'] == 1
    assert result['attempt_history']['by_outcome'] == {'accepted_by_smtp': 1}


async def test_per_schedule_bookkeeping_is_diagnostic_and_unique_ids_unchanged(hass, hass_storage):
    entry, _ = await _setup(hass, stored={'schedules': [schedule()]}, hass_storage=hass_storage)
    registry = er.async_get(hass)
    for field, category in (('last_attempt', EntityCategory.DIAGNOSTIC), ('next_report', EntityCategory.DIAGNOSTIC),
                            ('result', EntityCategory.DIAGNOSTIC), ('errors_24h', None), ('warnings_24h', None)):
        eid = registry.async_get_entity_id('sensor', DOMAIN, f'{entry.entry_id}_email_{KEY}_{field}')
        assert eid, field
        assert registry.async_get(eid).entity_category is category
    assert registry.async_get_entity_id('button', DOMAIN, f'{entry.entry_id}_email_{KEY}_send')
