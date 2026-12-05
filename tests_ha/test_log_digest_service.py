"""send_log_digest action: admin-only, schema, existing log-email path and response."""
from unittest.mock import Mock

import pytest
import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized

from custom_components.ha_tools_email.const import DATA_SEND_EMAIL, DOMAIN
from tests_ha.test_ha_runtime import SMTP_FORM, _setup


async def _ready(hass, hass_storage):
    _, storage = await _setup(hass, {'smtp_config': {**SMTP_FORM, 'password': 'pw'}, 'schedules': []}, hass_storage)
    send = Mock()
    hass.data[DOMAIN][DATA_SEND_EMAIL] = send
    return storage, send


async def test_send_log_digest_uses_log_path_and_returns_attempt(hass, hass_storage):
    storage, send = await _ready(hass, hass_storage)
    assert hass.services.has_service(DOMAIN, 'send_log_digest')
    response = await hass.services.async_call(DOMAIN, 'send_log_digest', {
        'cadence': 'weekly', 'to': 'a@example.com, b@example.com',
        'period_mode': 'rolling', 'max_entries': 5}, blocking=True, return_response=True)
    assert response['result'] == 'accepted_by_smtp'
    assert response['channel'] == 'email'
    assert isinstance(response['attempt_id'], str) and response['at']
    assert send.call_count == 1
    _, cfg, to, subject, body, _ = send.call_args.args
    assert to == 'a@example.com, b@example.com'
    assert cfg['server'] == SMTP_FORM['server'] and subject and body
    attempts = (await storage.async_get_attempt_history())['attempts']
    assert [(row['id'], row['kind'], row['outcome']) for row in attempts] == [
        (response['attempt_id'], 'log_digest', 'accepted_by_smtp')]


async def test_send_log_digest_defaults_to_smtp_default_recipient(hass, hass_storage):
    _, send = await _ready(hass, hass_storage)
    await hass.services.async_call(DOMAIN, 'send_log_digest', {}, blocking=True)
    assert send.call_args.args[2] == SMTP_FORM['default_recipient']


async def test_send_log_digest_is_admin_only(hass, hass_storage, hass_admin_user, hass_read_only_user):
    _, send = await _ready(hass, hass_storage)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, 'send_log_digest', {}, blocking=True,
                                       context=Context(user_id=hass_read_only_user.id))
    send.assert_not_called()
    await hass.services.async_call(DOMAIN, 'send_log_digest', {}, blocking=True,
                                   context=Context(user_id=hass_admin_user.id))
    assert send.call_count == 1


@pytest.mark.parametrize('data', [{'cadence': 'yearly'}, {'period_mode': 'since'},
                                  {'max_entries': 0}, {'max_entries': 1001}])
async def test_send_log_digest_rejects_invalid_fields(hass, hass_storage, data):
    _, send = await _ready(hass, hass_storage)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, 'send_log_digest', data, blocking=True)
    send.assert_not_called()


@pytest.mark.parametrize('service,data', [
    ('send_log_digest', {'to': 'not-an-email'}),
    ('send_log_digest', {'to': 'a@example.com, broken'}),
    ('send', {'to': 'not-an-email', 'subject': 's', 'body': 'b'}),
])
async def test_invalid_recipient_is_a_translated_validation_error(hass, hass_storage, service, data):
    from homeassistant.exceptions import ServiceValidationError
    storage, send = await _ready(hass, hass_storage)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == 'invalid_recipient'
    assert err.value.translation_placeholders['address'] in data['to']
    send.assert_not_called()
    assert (await storage.async_get_attempt_history())['attempts'] == []
