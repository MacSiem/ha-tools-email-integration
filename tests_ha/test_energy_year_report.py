"""2.5.1: a year's energy_report is computed with less work and exactly the same numbers.

Synthetic data: two grid meters and four devices, hourly from December 2025, with
both 2026 clock changes, missing hours, a meter whose state restarts and one whose
total falls back. ``EXPECTED`` was recorded with 2.5.0.
"""
import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import Statistics, StatisticsMeta
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.components.recorder.util import session_scope

from custom_components.ha_tools_email import analysis_service
from custom_components.ha_tools_email.const import DOMAIN
from custom_components.ha_tools_email.tariff import EnergyTariff
from custom_components.ha_tools_email.tariff_profiles import profile_to_book
from tests_ha.test_energy_report_perf import DEVICES, GRID, _Counter, _metadata
from tests_ha.test_ha_runtime import _setup

pytestmark = pytest.mark.asyncio

REQUESTS = {
    'year': {'period': 'year', 'mode': 'so_far'},
    'autumn_month': {'period': 'month', 'mode': 'full', 'date': '2026-10-15'},
    'spring_month': {'period': 'month', 'mode': 'full', 'date': '2026-03-15'},
    'spring_week': {'period': 'week', 'mode': 'full', 'date': '2026-03-29'},
}
EXPECTED = {
    'year': 'b11a421c0af3f56e46627110d86bd9bbb8d78e8c828b24972a9da26de1de6af2',
    'autumn_month': '59859e2b6dfab8a131ead81a03078f0d0794b723e4b512696c82dc5de4fe3444',
    'spring_month': '8b0a36a320e4b4fdc6526ee272bead21a6af46ae227dd645d1fcb81124b68603',
    'spring_week': '8b547679045d59a4c2ee5c29e7316bbff298ba41879bd52a07fc5868a781d7dd',
}


def _book():
    result = None
    for start, rate in (('2025-01-01', 1.0), ('2026-07-01', 1.13)):
        value = {'schema': 2, 'name': 'Two zones', 'currency': 'PLN', 'priceBasis': 'gross', 'timezone': 'Europe/Warsaw',
                 'clock': {'mode': 'civil'}, 'validFrom': start, 'validTo': None, 'defaultZone': 'peak',
                 'zones': [{'id': 'peak', 'label': 'peak', 'energyRate': round(.93 * rate, 4), 'variableRate': .41,
                            'classification': 'expensive'},
                           {'id': 'night', 'label': 'night', 'energyRate': round(.52 * rate, 4), 'variableRate': .12,
                            'classification': 'cheap'}],
                 'rules': [{'zone': 'night', 'intervals': [{'from': '22:00', 'to': '06:00'}, {'from': '13:00', 'to': '15:00'}]},
                           {'zone': 'night', 'weekdays': [0, 6], 'priority': 1, 'intervals': [{'from': '00:00', 'to': '24:00'}]}],
                 'exceptions': [], 'fixed': [{'id': 'fixed', 'label': 'fixed', 'monthly': 11.5}]}
        result = profile_to_book(value, book=result, tariff_id='two_zones')
        result = result.get('book', result)
    result['active_tariff_id'] = 'two_zones'
    return result


async def _install(hass):
    await hass.config.async_set_time_zone('Europe/Warsaw')
    manager = await async_get_manager(hass)
    manager.data = {'energy_sources': [{'type': 'grid', 'flow_from': [
        {'stat_energy_from': sid} for sid in GRID], 'flow_to': []}],
        'device_consumption': [{'stat_consumption': sid, 'name': sid.split(':')[1]} for sid in DEVICES]}
    start = datetime(2025, 11, 30, 23, tzinfo=timezone.utc)
    hours = int((datetime(2026, 11, 1, 10, tzinfo=timezone.utc) - start).total_seconds() // 3600)
    for sid in (*GRID, *DEVICES):
        async_add_external_statistics(hass, _metadata(sid), [])
    recorder = get_instance(hass)
    await recorder.async_block_till_done()

    def insert():
        with session_scope(hass=hass) as session:
            ids = {row.statistic_id: row.id for row in session.query(StatisticsMeta).all()}
            for index, sid in enumerate((*GRID, *DEVICES)):
                total, rows = 0.0, []
                for hour in range(hours):
                    total += round(.05 + ((hour * (index + 3)) % 17) / 40 + (index % 3) * .01, 3) / (1 if sid in GRID else 4)
                    if index in (1, 3) and hour % 701 < 5:
                        continue  # Missing hours of a grid meter and of a device.
                    if index == 4 and hour == 6000:
                        total = 3.0  # The recorded total itself falls back.
                    state = total - 400 if index == 2 and hour > 5000 else total
                    at = (start + timedelta(hours=hour)).timestamp()
                    rows.append({'metadata_id': ids[sid], 'start_ts': at, 'created_ts': at,
                                 'sum': round(total, 3), 'state': round(state, 3)})
                session.execute(Statistics.__table__.insert(), rows)
    await recorder.async_add_executor_job(insert)
    entry, storage = await _setup(hass)
    await storage.async_save_tariff_book(_book(), expected_revision=0)
    return entry


@pytest.fixture
def large_messages(monkeypatch):
    original = aiohttp.ClientSession._ws_connect
    monkeypatch.setattr(aiohttp.ClientSession, '_ws_connect',
                        lambda self, url, **kw: original(self, url, **{**kw, 'max_msg_size': 0}))


async def _model(client, request):
    await client.send_json_auto_id({'type': f'{DOMAIN}/energy_report', 'representation': 'model', **request})
    response = await client.receive_json(timeout=300)
    assert response['success'], response
    return response['result']


def _facts(value):
    """Everything in the model except values that describe this run, not the energy data."""
    per_run = ('measurement_fingerprint', 'membership_revision')

    def clean(item):
        if isinstance(item, dict):
            return {key: clean(row) for key, row in item.items() if key not in per_run}
        return [clean(row) for row in item] if isinstance(item, list) else item
    return hashlib.sha256(json.dumps(clean(value), sort_keys=True).encode()).hexdigest()


@pytest.mark.freeze_time('2026-11-01T09:37:00+00:00')
async def test_reports_equal_2_5_0(hass, hass_storage, recorder_mock, hass_ws_client, large_messages):
    await _install(hass)
    client = await hass_ws_client(hass)
    assert {name: _facts(await _model(client, request)) for name, request in REQUESTS.items()} == EXPECTED


@pytest.mark.freeze_time('2026-11-01T09:37:00+00:00')
async def test_year_report_work_is_bounded_and_off_the_event_loop(hass, hass_storage, recorder_mock,
                                                                 hass_ws_client, large_messages, monkeypatch):
    await _install(hass)
    client = await hass_ws_client(hass)
    lookups = {'loop': 0, 'worker': 0}
    captures = []
    rate_at, capture = EnergyTariff.rate_at, analysis_service.capture_energy_configuration

    def counted(self, instant):
        lookups['loop' if threading.current_thread() is threading.main_thread() else 'worker'] += 1
        return rate_at(self, instant)

    def captured(*args, **kwargs):
        captures.append(1)
        return capture(*args, **kwargs)
    monkeypatch.setattr(EnergyTariff, 'rate_at', counted)
    monkeypatch.setattr(analysis_service, 'capture_energy_configuration', captured)
    reads = _Counter(monkeypatch)
    # Only this request: no periodic entity refresh in between.
    with patch.object(hass.data[DOMAIN]['energy_snapshot'], '_async_tick'):
        await _model(client, REQUESTS['year'])
    # 2.5.0 needed 1.78 million rate lookups (0.45 million on the event loop), rebuilt
    # the Energy configuration 9862 times and read Recorder statistics 197 times.
    assert lookups['loop'] == 0
    assert lookups['worker'] < 100_000
    assert len(captures) <= 3
    assert reads.statistics <= 160
