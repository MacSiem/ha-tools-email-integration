"""energy_report model: Recorder reads, request reuse and byte-identical output.

Synthetic data only: two grid meters and four devices with 45 days of hourly
statistics in Europe/Warsaw, the shape of a real household Energy dashboard.
Set HA_TOOLS_EMAIL_PERF_OUT to a file path to record timings and the output hash.
"""
import asyncio
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import models
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.statistics import async_add_external_statistics

from custom_components.ha_tools_email.const import DOMAIN
from custom_components.ha_tools_email.tariff_history import migrate_tariff_v1
from tests_ha.test_ha_runtime import _setup
from tests_ha.test_energy_runtime import profile

pytestmark = pytest.mark.asyncio

GRID = ('perf:grid_a', 'perf:grid_b')
DEVICES = ('perf:fridge', 'perf:heat_pump', 'perf:washer', 'perf:office')
DAYS = 45


def _metadata(statistic_id):
    data = {'source': 'perf', 'statistic_id': statistic_id, 'name': statistic_id.split(':')[1],
            'has_mean': False, 'has_sum': True, 'unit_of_measurement': 'kWh'}
    if hasattr(models, 'StatisticMeanType'):
        data.update(mean_type=models.StatisticMeanType.NONE, unit_class='energy')
    return data


def _series(index, start, hours):
    total, rows = 0.0, []
    for hour in range(hours):
        # Deterministic, uneven hourly use: a daily shape plus a per-source offset.
        total += round(0.05 + ((hour * (index + 3)) % 17) / 40 + (index % 3) * 0.01, 3)
        rows.append({'start': start + timedelta(hours=hour), 'sum': round(total, 3)})
    return rows


async def _install(hass, recorder_mock, storage_ready=None):
    await hass.config.async_set_time_zone('Europe/Warsaw')
    manager = await async_get_manager(hass)
    manager.data = {'energy_sources': [{'type': 'grid', 'flow_from': [
        {'stat_energy_from': sid} for sid in GRID], 'flow_to': []}],
        'device_consumption': [{'stat_consumption': sid, 'name': sid.split(':')[1]} for sid in DEVICES]}
    start = datetime(2026, 9, 3, tzinfo=timezone.utc)
    hours = DAYS * 24 + 10
    for index, sid in enumerate((*GRID, *DEVICES)):
        series = _series(index, start, hours)
        if sid in DEVICES:
            series = [{**row, 'sum': round(row['sum'] / 4, 3)} for row in series]
        async_add_external_statistics(hass, _metadata(sid), series)
    await recorder_mock.async_block_till_done()
    entry, storage = await _setup(hass)
    await storage.async_save_tariff(profile(), expected_revision=0)
    await storage.async_save_tariff_book(migrate_tariff_v1(profile(), legacy_combined=False), expected_revision=1)
    return entry, storage


class _Counter:
    def __init__(self, monkeypatch):
        self.statistics = 0
        self.metadata = 0
        original_stats = recorder_statistics.statistics_during_period
        original_meta = recorder_statistics.get_metadata

        def statistics(*args, **kwargs):
            self.statistics += 1
            return original_stats(*args, **kwargs)

        def metadata(*args, **kwargs):
            self.metadata += 1
            return original_meta(*args, **kwargs)
        monkeypatch.setattr(recorder_statistics, 'statistics_during_period', statistics)
        monkeypatch.setattr(recorder_statistics, 'get_metadata', metadata)

    def snapshot(self):
        return {'statistics_during_period': self.statistics, 'get_metadata': self.metadata}


async def _model(client, **extra):
    await client.send_json_auto_id({'type': f'{DOMAIN}/energy_report', 'period': 'day',
                                    'representation': 'model', **extra})
    response = await client.receive_json()
    assert response['success'], response
    return response['result']


def _clock():
    # freezegun freezes time.perf_counter; the process wall clock is real.
    return os.times().elapsed


def _ms(began):
    return round((_clock() - began) * 1000, 1)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@pytest.mark.freeze_time('2026-10-18T09:37:00+00:00')
async def test_energy_report_model_reads_and_reuse(hass, hass_storage, recorder_mock,
                                                  hass_ws_client, monkeypatch):
    await _install(hass, recorder_mock)
    counter = _Counter(monkeypatch)
    client = await hass_ws_client(hass)
    record = {}

    # The Energy card's sequence: the full day model, then the live "today so far".
    began = _clock()
    full = await _model(client, mode='full')
    record['card_full_ms'] = _ms(began)
    record['card_full_reads'] = counter.snapshot()
    before = counter.snapshot()
    began = _clock()
    first = await _model(client, mode='so_far')
    record['card_so_far_ms'] = _ms(began)
    record['card_so_far_reads'] = {key: value - before[key] for key, value in counter.snapshot().items()}

    # The same read again (another card, or a re-render) within the same minute.
    before = counter.snapshot()
    began = _clock()
    second = await _model(client, mode='so_far')
    record['repeat_ms'] = _ms(began)
    record['repeat_reads'] = {key: value - before[key] for key, value in counter.snapshot().items()}
    assert json.dumps(second, sort_keys=True) == json.dumps(first, sort_keys=True)

    # A different day reads Recorder again, but completed baseline days are shared.
    before = counter.snapshot()
    began = _clock()
    yesterday = await _model(client, mode='full', date='2026-10-17')
    record['other_day_ms'] = _ms(began)
    record['other_day_reads'] = {key: value - before[key] for key, value in counter.snapshot().items()}

    # Two cards asking at the same moment share one computation.
    before = counter.snapshot()
    other = await hass_ws_client(hass)
    await client.send_json_auto_id({'type': f'{DOMAIN}/energy_report', 'period': 'week',
                                    'representation': 'model', 'mode': 'so_far'})
    await other.send_json_auto_id({'type': f'{DOMAIN}/energy_report', 'period': 'week',
                                   'representation': 'model', 'mode': 'so_far'})
    week_a, week_b = await asyncio.gather(client.receive_json(), other.receive_json())
    assert week_a['success'] and week_b['success']
    assert json.dumps(week_a['result'], sort_keys=True) == json.dumps(week_b['result'], sort_keys=True)
    record['concurrent_week_reads'] = {key: value - before[key] for key, value in counter.snapshot().items()}

    # The mail an administrator would receive for yesterday (calendar) and a manual rolling day.
    for mode in ('calendar', 'rolling'):
        await client.send_json_auto_id({'type': f'{DOMAIN}/preview_energy_report', 'cadence': 'daily',
                                        'format': 'mail', 'period_mode': mode})
        preview = await client.receive_json()
        assert preview['success'], preview
        html = preview['result'].get('html') or ''
        record[f'mail_{mode}_html_bytes'] = len(html.encode())

    record['today_full_sha256'] = _digest(full)
    record['today_sha256'] = _digest(first)
    record['yesterday_sha256'] = _digest(yesterday)
    record['week_sha256'] = _digest(week_a['result'])
    out = os.environ.get('HA_TOOLS_EMAIL_PERF_OUT')
    if out:
        with open(out, 'w', encoding='utf-8') as handle:
            json.dump(record, handle, indent=1, sort_keys=True)
        with open(out + '.models.json', 'w', encoding='utf-8') as handle:
            json.dump({'today_full': full, 'today': first, 'yesterday': yesterday,
                       'week': week_a['result']}, handle, indent=1, sort_keys=True)
    assert first['period']['kind'] == 'day'


@pytest.mark.freeze_time('2026-10-18T09:37:00+00:00')
async def test_energy_report_model_is_byte_identical_without_reuse(hass, hass_storage, recorder_mock,
                                                                   hass_ws_client):
    """The read reuse, result cache and calendar memo change timing only, never output."""
    from custom_components.ha_tools_email import analysis_periods
    await _install(hass, recorder_mock)
    client = await hass_ws_client(hass)
    service = hass.data[DOMAIN]['energy_analysis']
    requests = ({'mode': 'full'}, {'mode': 'so_far'}, {'mode': 'full', 'date': '2026-10-17'},
                {'mode': 'so_far', 'period': 'week'})
    reused = [await _model(client, **request) for request in requests]
    # Again, with every reuse layer off and empty.
    service._window_cache.enabled = False
    service._window_cache.clear()
    analysis_periods._MEMO.clear()
    plain = []
    for request in requests:
        service._cache = None
        plain.append(await _model(client, **request))
        analysis_periods._MEMO.clear()
    for request, left, right in zip(requests, reused, plain):
        assert json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True), request
