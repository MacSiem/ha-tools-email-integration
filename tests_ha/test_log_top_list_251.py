"""Log Digest: one position per problem, with its text, count and times; private values hidden."""
import inspect
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.setup import async_setup_component

from custom_components.ha_tools_email import websocket_api as ws
from custom_components.ha_tools_email.composer import _presentation, async_build_log_digest_payload
from custom_components.ha_tools_email.const import DOMAIN
from custom_components.ha_tools_email.log_history import DATA_MEMORY, LogHistory
from tests_ha.test_ha_runtime import _setup

pytestmark = pytest.mark.asyncio
UTC = timezone.utc
DAY = datetime(2026, 12, 20, tzinfo=UTC)
GENERIC = ('Aggregated log entry', 'Wpis z agregatu')


def _log(level, message, name='fixture.top'):
    logging.getLogger(name).log(level, message)


@pytest.fixture
async def ready(hass, hass_storage, freezer):
    freezer.move_to(DAY)
    assert await async_setup_component(hass, 'system_log', {})
    _, storage = await _setup(hass, hass_storage=hass_storage)
    return hass.data[DOMAIN]['log_history'], storage


async def _digest(hass, storage, language='en', **options):
    return await async_build_log_digest_payload(
        hass, storage, cadence='daily', now=DAY + timedelta(days=1), window_start=DAY,
        window_end=DAY + timedelta(days=1), manual_window=True,
        presentation=_presentation(language, 'UTC'), **options)


def _mine(payload, key='recent_errors'):
    return [row for row in payload['summary'][key] if row['name'].startswith('fixture.')]


@pytest.mark.parametrize(('language', 'seen'), [
    ('en', 'x5 · first 08:14 · last 21:03 (2026-12-20)'),
    ('pl', 'x5 · pierwsze 08:14 · ostatnie 21:03 (2026-12-20)')])
async def test_problem_repeated_over_hours_is_one_position_with_its_text(hass, ready, freezer, language, seen):
    history, storage = ready
    for hour, minute in ((8, 14), (9, 30), (9, 45), (15, 0), (21, 3)):
        freezer.move_to(DAY + timedelta(hours=hour, minutes=minute, seconds=20))
        _log(logging.ERROR, 'Pump did not answer')
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage, language)
    [row] = _mine(payload)
    assert row['count'] == 5
    assert payload['summary']['logger_counts']['fixture.top'] == 5
    for part in ('html', 'body'):
        assert payload[part].count('Pump did not answer') == 1
        assert seen in payload[part]
        assert not any(text in payload[part] for text in GENERIC)


async def test_changing_traceback_with_the_same_message_is_one_position(hass, ready, freezer):
    _, storage = ready
    for hour in (3, 4, 5):
        freezer.move_to(DAY + timedelta(hours=hour))
        try:
            raise ValueError(f'attempt {hour}')
        except ValueError:
            logging.getLogger('fixture.top').exception('Update failed')
    freezer.move_to(DAY + timedelta(days=1))
    [row] = _mine(await _digest(hass, storage))
    assert row['count'] == 3


async def test_severity_goes_first_then_count(hass, ready, freezer):
    _, storage = ready
    freezer.move_to(DAY + timedelta(hours=1))
    _log(logging.CRITICAL, 'critical once', 'fixture.a')
    for _ in range(4):
        _log(logging.ERROR, 'error often', 'fixture.b')
    for _ in range(3):
        _log(logging.WARNING, 'warning often', 'fixture.d')
    freezer.move_to(DAY + timedelta(hours=9))
    _log(logging.ERROR, 'error once and latest', 'fixture.c')
    _log(logging.WARNING, 'warning once and latest', 'fixture.e')
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage)
    assert [row['name'] for row in _mine(payload)] == ['fixture.a', 'fixture.b', 'fixture.c']
    assert [row['name'] for row in _mine(payload, 'recent_warnings')] == ['fixture.d', 'fixture.e']
    payload = await _digest(hass, storage, max_entries=2)
    assert [row['name'] for row in _mine(payload)] == ['fixture.a', 'fixture.b']


PRIVATE = {
    'password=Hunter2-qa': 'Hunter2-qa',
    "{'api_key': 'qa key 77'}": 'qa key 77',
    '{"access_token": "short-qa"}': 'short-qa',
    'Authorization: Bearer abc.def-ghi123': 'abc.def-ghi123',
    'token "qa-tok"': 'qa-tok',
    'got eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJxYSJ9.c2lnbmF0dXJl here': 'eyJhbGci',
    'id 0123456789abcdef0123456789abcdef failed': '0123456789abcdef',
    'mqtt://qauser:qapass@broker.invalid:1883': 'qapass',
    'GET https://api.invalid/v1?appid=qa123&q=x failed': 'qa123',
    'POST https://ha.invalid/api/webhook/qa-hook-id failed': 'qa-hook-id',
    'https://qahome.duckdns.org:8123 refused': 'qahome',
    'mail to qa.person@example.invalid bounced': 'qa.person',
    'host 192.168.7.23 and fe80::1c2b:3cff:fe4d:5e6f down': ('192.168.7.23', '5e6f'),
}


async def test_private_values_are_hidden_everywhere_and_no_text_is_saved(hass, ready, hass_storage, freezer):
    history, storage = ready
    freezer.move_to(DAY + timedelta(hours=5))
    for number, message in enumerate(PRIVATE):
        _log(logging.ERROR, 'Sample ' + message, f'fixture.private{number}')
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage, max_entries=100)
    assert len(_mine(payload)) == len(PRIVATE)
    for secrets in PRIVATE.values():
        for secret in (secrets,) if isinstance(secrets, str) else secrets:
            assert secret not in payload['html'] and secret not in payload['body'], secret
    kept = repr(history.messages())
    saved = json.dumps(hass_storage['ha_tools_email.log_history']['data'])
    assert 'Sample' in kept and 'Sample' not in saved
    assert 'Sample' not in json.dumps(payload['dedup_keys'])
    for secrets in PRIVATE.values():
        for secret in (secrets,) if isinstance(secrets, str) else secrets:
            for text in (kept, saved):
                assert secret not in text, secret


async def test_ordinary_text_stays_readable(hass, ready, freezer):
    _, storage = ready
    message = ('Setup of sensor.living_room_temperature_2 took 12.4 s in /usr/src/homeassistant/components/zha/x.py '
               'at 12:34:56 with HA 2026.12.0')
    freezer.move_to(DAY + timedelta(hours=5))
    _log(logging.ERROR, message)
    freezer.move_to(DAY + timedelta(days=1))
    assert message in (await _digest(hass, storage))['body']


async def test_long_text_is_shortened(hass, ready, freezer):
    _, storage = ready
    freezer.move_to(DAY + timedelta(hours=5))
    _log(logging.ERROR, 'Beginning ' + 'long word ' * 5000 + 'the end')
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage)
    line = next(line for line in payload['body'].splitlines() if 'Beginning' in line)
    assert '…' in line and len(line) < 420
    assert payload['html'].count('long word') < 40


async def test_history_of_250_is_grouped_and_says_that_the_text_is_missing(hass, ready):
    history, storage = ready
    # As written by 2.5.0: hourly rows, also without minutes, no text anywhere.
    first = int(DAY.timestamp())
    history.data['hours'] = {str(first + hour * 3600): {'f' * 64: {
        'name': 'fixture.old', 'level': 'ERROR', 'count': 2, **({'minutes': {'7': 2}} if hour else {})}}
        for hour in (0, 6, 20)}
    for language, text in (('en', 'Text not available'), ('pl', 'Brak treści')):
        payload = await _digest(hass, storage, language)
        [row] = _mine(payload)
        assert row['count'] == 6
        assert row['_first_seen'] == DAY and row['_last_seen'] == DAY + timedelta(hours=20, minutes=7, seconds=59)
        assert text in payload['html'] and text in payload['body']


async def test_text_returns_after_restart_when_the_problem_is_in_the_current_log(hass, ready, freezer):
    history, storage = ready
    freezer.move_to(DAY + timedelta(hours=5))
    _log(logging.ERROR, 'Still in the log')
    await history.async_stop()
    history = LogHistory(hass)
    await history.async_start()
    hass.data[DOMAIN]['log_history'] = history
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage)
    assert payload['body'].count('Still in the log') == 1
    assert 'x1 · at 2026-12-20 05:00' in payload['body']
    await history.async_stop()


@pytest.mark.parametrize(('language', 'restarted', 'dropped'), [
    ('en', 'Text not available: Home Assistant has restarted since.',
     'Text not kept: more than 2048 different log entries since Home Assistant started.'),
    ('pl', 'Brak treści: Home Assistant został od tego czasu uruchomiony ponownie.',
     'Brak treści: od uruchomienia Home Assistanta było ponad 2048 różnych wpisów w dzienniku i tej treści nie zachowano.')])
async def test_text_pushed_out_by_the_limit_is_not_blamed_on_a_restart(hass, ready, freezer, language,
                                                                       restarted, dropped):
    history, storage = ready
    freezer.move_to(DAY + timedelta(hours=1))
    _log(logging.ERROR, 'Before the restart', 'fixture.before')
    await history.async_stop()
    hass.data.pop(DATA_MEMORY)  # a restart of Home Assistant forgets the texts
    freezer.move_to(DAY + timedelta(hours=2))
    history = LogHistory(hass)
    await history.async_start()
    hass.data[DOMAIN]['log_history'] = history
    # 17 hours of 128 problems, the most one hour of history holds: 2176 texts, the first 128 pushed out.
    for hour in range(17):
        freezer.move_to(DAY + timedelta(hours=3 + hour))
        for number in range(128):
            _log(logging.ERROR if not hour else logging.WARNING, 'Sensor silent', f'fixture.big{hour}.{number}')
    freezer.move_to(DAY + timedelta(days=1))
    payload = await _digest(hass, storage, language, max_entries=200)
    texts = {row['name']: row['_message'] for row in _mine(payload)}
    assert texts.pop('fixture.before') == restarted
    assert len(texts) == 128 and set(texts.values()) == {dropped}
    assert payload['body'].count(restarted) == 1
    await history.async_stop()


async def test_saved_history_keeps_the_format_of_250(hass, ready, hass_storage, freezer):
    history, _ = ready
    freezer.move_to(DAY + timedelta(hours=5))
    _log(logging.ERROR, 'Format check')
    await history.async_checkpoint()
    data = hass_storage['ha_tools_email.log_history']['data']
    assert set(data) == {'schema', 'hours', 'coverage'} and data['schema'] == 1
    rows = [row for group in data['hours'].values() for row in group.values()]
    assert rows and all(set(row) == {'name', 'level', 'count', 'minutes'} for row in rows)


async def test_summary_command_counts_each_problem_once(hass, ready, freezer):
    freezer.move_to(DAY + timedelta(hours=2))
    _log(logging.ERROR, 'Twice')
    freezer.move_to(DAY + timedelta(hours=7))
    _log(logging.ERROR, 'Twice')
    results = []
    connection = SimpleNamespace(send_result=lambda _id, value: results.append(value),
                                 send_error=lambda *args: pytest.fail(str(args)))
    end = DAY + timedelta(days=1)
    freezer.move_to(end)
    with patch.object(ws, '_utcnow', return_value=end):
        await inspect.unwrap(ws._ws_preview_log_digest)(hass, connection, {'id': 1, 'cadence': 'daily', 'timezone': 'UTC'})
    [row] = [row for row in results[0]['recent_errors'] if row['name'] == 'fixture.top']
    assert row['count'] == 2
    json.dumps(results[0])
