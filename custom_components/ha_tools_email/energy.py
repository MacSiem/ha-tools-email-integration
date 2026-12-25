"""Bounded, read-only Energy snapshot shared by household UI and entities.

Only EnergyTariff prices measurements. This module never renders or sends mail.
The public snapshot contains no meter IDs, names, or persisted profile content.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from math import isfinite
from functools import partial
from bisect import bisect_right
import json
from math import ceil
from zoneinfo import ZoneInfo

from .const import DOMAIN
from .composer import async_grid_sensors, async_get_energy_usage, async_get_energy_metadata
from .tariff import EnergyTariff, validate_tariff_profile, price_measurements, _stamp

_OVERRIDE_UNSET = object()


def measurement_window(now, measurement_timezone):
    """HA-local midnight through the last completed absolute Recorder hour."""
    local = now.astimezone(ZoneInfo(measurement_timezone))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    from .energy_native_short import cutoff_at
    end = cutoff_at(now, measurement_timezone).replace(minute=0, second=0, microsecond=0)
    aligned = start.timestamp() % 3600 == 0 and end >= start
    return start, end, aligned


def next_cheap(model, now, horizon=timedelta(days=8)):
    """Find a strictly future cheap segment, never claim beyond the horizon.

    Civil schedules change on minute boundaries; dynamic prices may change at
    arbitrary milliseconds. Enumerating both also preserves DST folds and gaps.
    """
    start = int(now.timestamp() * 1000)
    end = int((now + horizon).timestamp() * 1000)
    result = {'start': None, 'status': 'unknown', 'reason': None,
              'searched_until': datetime.fromtimestamp(end / 1000, timezone.utc).isoformat()}
    previous = model.rate_at(start)
    # A single static zone cannot contain a distinct cheaper zone. Check all
    # configured future tariff versions before asserting that configuration.
    models = [item[3] for item in model._compiled] if hasattr(model, '_compiled') else [model]
    no_cheap = bool(models) and all(getattr(item, 'valid', False)
        and len(item.zones) == 1 and item.dynamic is None
        and next(iter(item.zones.values())).get('classification') != 'cheap'
        for item in models)
    if previous['available'] and no_cheap:
        result.update(status='none_in_tariff', reason='single_zone_tariff')
        return result
    if not previous['available'] or previous.get('classification') is None:
        result['reason'] = previous.get('reason', 'classification_unknown')
        return result
    points = set(range((start // 60000 + 1) * 60000, end + 1, 60000))
    points.update(t for t in model._boundaries if start < t <= end)
    points.add(end)
    previous_cheap = previous['classification'] == 'cheap'
    for point in sorted(points):
        row = model.rate_at(point)
        if not row['available'] or row.get('classification') is None:
            result['reason'] = row.get('reason', 'classification_unknown')
            return result
        cheap = row['classification'] == 'cheap'
        if cheap and not previous_cheap:
            result.update(start=datetime.fromtimestamp(point / 1000, timezone.utc).isoformat(), status='known')
            return result
        previous_cheap = cheap
    result.update(status='not_found_in_horizon', reason='bounded_horizon')
    return result


def build_snapshot(state, measurement, *, now, measurement_timezone, profile_source='shared'):
    profile = state.get('profile')
    model = EnergyTariff(profile)
    current_rate = model.rate_at(int(now.timestamp() * 1000))
    available = current_rate['available']
    classification = current_rate.get('classification') if available else None
    energy = current_rate.get('energyRate') if available else None
    variable = current_rate.get('variableRate') if available else None
    start, end, aligned = measurement_window(now, measurement_timezone)
    costs = price_measurements(profile, measurement, start, end, aligned)
    usage_rate = energy + variable if energy is not None and variable is not None else None
    if usage_rate is not None and not isfinite(usage_rate):
        usage_rate = None
    current = {'at': now.astimezone(timezone.utc).isoformat(), 'available': available,
        'reason': current_rate.get('reason', None), 'zone_id': current_rate.get('zone') if available else None,
        'zone_class': classification, 'cheap': None if classification is None else classification == 'cheap',
        'energy_rate': energy, 'variable_rate': variable,
        'usage_rate': usage_rate}
    issues = [{'reason': row['reason']} for row in costs['issues'][:32]]
    if not aligned:
        issues.insert(0, {'reason': 'calendar_boundary_not_recorder_hour'})
    if measurement.get('status') != 'ready':
        issues.insert(0, {'reason': 'measurement_incomplete'})
    coverage = {key: value for key, value in measurement.get('coverage', {}).items()
                if key in ('complete', 'measured_source_hours', 'expected_source_hours', 'sources',
                           'complete_sources', 'unavailable_sources')}
    # Schema extensions are retained in storage, never blindly reflected to UI.
    clock = {'mode': model.clock['mode']} if model.valid else None
    if clock and clock['mode'] == 'fixed':
        clock['offsetMinutes'] = model.clock['offsetMinutes']
    return {'schema': 1, 'generated_at': current['at'], 'tariff_revision': state.get('revision'),
        'profile_source': profile_source,
        'status': 'ready' if available and costs['complete'] else 'partial' if available else 'unavailable',
        'currency': model.profile.get('currency') if model.valid else None,
        'price_basis': model.profile.get('priceBasis') if model.valid else None,
        'measurement_timezone': measurement_timezone,
        'tariff_timezone': model.profile.get('timezone') if model.valid else None,
        'tariff_clock': clock,
        'current': current, 'next_cheap': next_cheap(model, now),
        'today': {'from': start.isoformat(), 'to': end.isoformat(), 'boundary_complete': aligned,
            'measurement_complete': measurement.get('status') == 'ready' and aligned,
            'tariff_complete': costs['complete'], 'measurement_status': measurement.get('status', 'no_data'),
            'coverage': coverage, 'energy_cost': costs['energyCost'], 'variable_cost': costs['variableCost'],
            'usage_cost': costs['usageCost'], 'fixed_monthly': costs['fixedMonthly'], 'issues': issues}}


def _source_signature(sensors, metadata):
    """Include Recorder normalization for external statistics without HA states."""
    result = []
    for row in sensors:
        sid = row['entity_id']
        raw = metadata.get(sid)
        meta = raw[1] if isinstance(raw, tuple) else raw
        meta = meta if isinstance(meta, dict) else {}
        result.append((sid, meta.get('has_sum'), meta.get('unit_of_measurement'), meta.get('unit_class')))
    return tuple(result)


MAX_PRICE_QUERIES = 64
MAX_PRICE_BUCKETS = 2048
MAX_PRICE_JSON_BYTES = 512 * 1024
MAX_PRICE_MINUTES = 2048 * 60
MAX_PRICE_WORK = 2_000_000
MAX_PENDING_PRICE_JOBS = 4
MAX_PENDING_CPU_JOBS = 8
# Recorder compilation may settle after the cutoff tick. Recheck only missing
# suffixes on the existing cadence; accepted prefixes stay cached.
NATIVE_SHORT_RETRY_SECONDS = 30


def _price_query_input(queries, profile):
    """Small structural/JSON gate before copying data into the CPU lane."""
    if not isinstance(queries, list) or not 1 <= len(queries) <= MAX_PRICE_QUERIES:
        raise ValueError('invalid_energy_price_queries')
    count = 0
    for query in queries:
        if not isinstance(query, dict) or not isinstance(query.get('buckets'), list):
            raise ValueError('invalid_energy_price_queries')
        if 'coverage' in query and not isinstance(query['coverage'], dict):
            raise ValueError('invalid_energy_price_queries')
        count += len(query['buckets'])
        if count > MAX_PRICE_BUCKETS:
            raise ValueError('invalid_energy_price_queries')
    try:
        size = len(json.dumps({'queries': queries, 'profile': profile},
                              ensure_ascii=False, allow_nan=False).encode('utf-8'))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError('invalid_energy_price_queries') from None
    if size > MAX_PRICE_JSON_BYTES:
        raise ValueError('invalid_energy_price_queries')
    return deepcopy(queries)


def _prepare_price_queries(queries, profile):
    """Bound JSON and the actual minute/rule-interval work before CPU dispatch."""
    model = EnergyTariff(profile)
    # rate_at can examine every rule and every interval, including exceptions.
    weight = 1 + sum(max(1, len(rule['intervals'])) for rule in model.rules + model.exceptions)
    count = minutes = work = 0
    for query in queries:
        if not isinstance(query, dict) or not isinstance(query.get('buckets'), list):
            raise ValueError('invalid_energy_price_queries')
        if 'coverage' in query and not isinstance(query['coverage'], dict):
            raise ValueError('invalid_energy_price_queries')
        rows = query['buckets']
        count += len(rows)
        if count > MAX_PRICE_BUCKETS:
            raise ValueError('invalid_energy_price_queries')
        for raw in rows:
            row = raw if isinstance(raw, dict) else {}
            start, end = _stamp(row.get('from')), _stamp(row.get('to'))
            # Invalid/oversized intervals return unknown immediately in the
            # existing model. They do not create an unbounded checkpoint scan.
            checkpoints = 1
            if start is not None and end is not None and 0 < end - start <= 86400000:
                span = ceil((end - start) / 60000)
                minutes += span
                checkpoints += span + 1
                checkpoints += bisect_right(model._boundaries, end - 1) - bisect_right(model._boundaries, start)
            work += checkpoints * weight
            if minutes > MAX_PRICE_MINUTES or work > MAX_PRICE_WORK:
                raise ValueError('invalid_energy_price_queries')
    return model, queries


def _price_queries(model, queries, revision, profile_source):
    results = []
    for query in queries:
        priced = model.price_buckets(query['buckets'], query.get('coverage'))
        # Keep the exact model result, except unknown clock extension fields are
        # deliberately withheld from the public API.
        clock = {'mode': model.clock['mode']} if model.valid else {}
        if clock.get('mode') == 'fixed':
            clock['offsetMinutes'] = model.clock['offsetMinutes']
        priced['clock'] = clock
        results.append(priced)
    return {'schema': 1, 'tariff_revision': revision,
            'profile_source': profile_source, 'results': results}


def _price_query_job(queries, profile, revision, profile_source):
    model, bounded = _prepare_price_queries(queries, profile)
    return _price_queries(model, bounded, revision, profile_source)


class EnergySnapshotCoordinator:
    """Serialize refreshes; all five entities read one bounded public snapshot."""

    def __init__(self, hass, storage, *, provider=None, short_provider=None):
        self.hass, self.storage, self.provider = hass, storage, provider
        self._short_provider = short_provider
        self._short_state = None
        self._short_measurement = []
        self.data = None
        self._lock = asyncio.Lock()
        data = getattr(hass, 'data', None)
        bucket = data.setdefault(DOMAIN, {}) if isinstance(data, dict) else {}
        # This lane survives config-entry unload/reload. An old worker thread
        # must actually finish before the replacement coordinator starts one.
        self._cpu_lane = bucket.setdefault('energy_cpu_lane', {'lock': asyncio.Lock(), 'pending': 0})
        self._cpu_lock = self._cpu_lane['lock']
        self._pricing_pending = 0
        self._snapshot_pending = 0
        self._tick_running = False
        self._ticks = set()  # running ticks; Core stop waits for their Recorder reads
        self._stop_unsub = None
        self._measurement = None
        self._measurement_key = None
        self._measurement_at = None
        self._listeners = set()
        self._stopped = False
        self._unsub = None
        self._boundary_unsub = None
        self._model_boundaries = []
        # Constant-size control state, separate from shared/manual snapshots.
        # Invalidation queues a bit; only the trusted tick may publish it.
        self._energy_update_key = None
        self._energy_update_invalidated = False
        self._energy_update_purged = False

    @property
    def running(self):
        return not self._stopped

    def tariff_context_is_current(self, result):
        """No-await guard for the final WS send after authorization IO."""
        try:
            self._check_running()
        except RuntimeError:
            return False
        if result.get('profile_source') == 'shared':
            if self.storage.current_tariff_revision != result.get('tariff_revision'):
                return False
        # Native entity values end at an actual completed five-minute cutoff.
        if 'entity_facts' in result:
            from .energy_native_short import cutoff_at
            if result['entity_facts'].get('measurement_through') != cutoff_at(datetime.now(timezone.utc), self.hass.config.time_zone).isoformat():
                return False
        # Historical price queries have no household measurement calendar.
        if 'today' in result:
            tz = self.hass.config.time_zone
            if tz != result.get('measurement_timezone'):
                return False
            now = datetime.now(timezone.utc)
            try:
                generated = datetime.fromisoformat(result['generated_at']).astimezone(timezone.utc)
            except (KeyError, TypeError, ValueError):
                return False
            if generated.replace(minute=0, second=0, microsecond=0) != now.replace(minute=0, second=0, microsecond=0):
                return False
            start, end, _ = measurement_window(now, tz)
            if (result['today'].get('from') != start.isoformat()
                    or result['today'].get('to') != end.isoformat()):
                return False
        return True

    async def async_price_queries(self, queries, *, profile=_OVERRIDE_UNSET):
        """Price card-supplied intervals; never read Recorder or update entities."""
        self._check_running()
        if self._pricing_pending >= MAX_PENDING_PRICE_JOBS:
            raise RuntimeError('energy_pricing_busy')
        self._pricing_pending += 1
        try:
            async with self._lock:
                self._check_running()
                shared = profile is _OVERRIDE_UNSET
                if shared:
                    state = await self.storage.async_get_tariff()
                    clean, revision = state['profile'], state['revision']
                else:
                    clean, revision = validate_tariff_profile(profile), None
                self._check_running()
                bounded = _price_query_input(queries, clean)
                result = await self._async_run_cpu(partial(_price_query_job, bounded, clean, revision,
                                                          'shared' if shared else 'override'))
                self._check_running()
                if shared:
                    current = await self.storage.async_get_tariff()
                    self._check_running()
                    if current['revision'] != revision:
                        raise RuntimeError('energy_tariff_changed')
                return result
        finally:
            self._pricing_pending -= 1

    def async_add_listener(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def async_start(self):
        if self._stopped or self._unsub is not None:
            return
        from homeassistant.helpers.event import async_track_time_interval
        listen = getattr(getattr(self.hass, 'bus', None), 'async_listen_once', None)
        if listen is not None and self._stop_unsub is None:
            self._stop_unsub = listen('homeassistant_stop', self._async_ha_stop)
        await self._async_tick(None)
        if self._stopped:
            return
        self._unsub = async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=30))
        self._schedule_boundary(datetime.now(timezone.utc))

    async def _async_ha_stop(self, _event):
        """Recorder closes its connection at final write: no read may still be running."""
        self._stop_unsub = None
        if self._ticks:
            await asyncio.wait(list(self._ticks))

    async def _async_tick(self, now):
        if self._tick_running or self._stopped or getattr(self.hass, 'is_stopping', False) is True:
            return
        done = asyncio.get_running_loop().create_future()
        self._ticks.add(done)
        try:
            await self._async_run_tick()
        finally:
            self._ticks.discard(done)
            done.set_result(None)
            if self._stopped and not self._ticks and self._stop_unsub:
                self._stop_unsub()
                self._stop_unsub = None

    async def _async_run_tick(self):
        self._tick_running = True
        result = None
        try:
            result = await self.async_refresh()
        except Exception:
            # The background reader cannot leave old monetary values available.
            self._invalidate()
        finally:
            self._tick_running = False
        self._publish_energy_update(result)
        # Refresh stale evidence for reports independently of the issue registry.
        now_utc = datetime.now(timezone.utc)
        bucket = int(now_utc.timestamp()) // 300
        if getattr(self, '_stale_repairs_bucket', None) != bucket:
            self._stale_repairs_bucket = bucket
            from .energy_repairs import async_publish_stale_sources
            await async_publish_stale_sources(self)

    def _publish_energy_update(self, result):
        """Server-tick-only, control-only notification after final fresh guards.

        One accepted update per absolute five-minute bucket, plus real tariff
        state changes. A failed refresh purges once until restoration. A lower
        API invalidation only queues a bit; a successful next tick coalesces
        pending purge+restore into one accepted update, never two refreshes.
        No await follows the ownership/context checks and precedes bus fire.
        """
        bucket = getattr(self.hass, 'data', {}).get(DOMAIN, {})
        if (self._stopped or bucket.get('energy_snapshot') is not self
                or bucket.get('storage') is not self.storage):
            return
        fire = getattr(getattr(self.hass, 'bus', None), 'async_fire', None)
        if fire is None:
            return
        accepted = (result is not None and result == self.data
                    and result.get('profile_source') == 'shared')
        if accepted and not self.tariff_context_is_current(result):
            self._invalidate()
            accepted = False
        if not accepted:
            if self._energy_update_invalidated and not self._energy_update_purged:
                fire(f'{DOMAIN}_energy_updated', {})
                self._energy_update_purged = True
            return
        current = result.get('current', {})
        stamp = datetime.fromisoformat(result['generated_at'])
        # Only bounded scalar metadata, never a source matrix or policy.
        key = (int(stamp.timestamp()) // 300,
            result.get('tariff_revision'), result.get('currency'), result.get('price_basis'),
            result.get('measurement_timezone'), result.get('tariff_timezone'),
            *(current.get(name) for name in ('available', 'zone_id', 'zone_class',
                'energy_rate', 'variable_rate', 'usage_rate')))
        if (key != self._energy_update_key or self._energy_update_invalidated
                or self._energy_update_purged):
            fire(f'{DOMAIN}_energy_updated', {})
            self._energy_update_key = key
            self._energy_update_invalidated = False
            self._energy_update_purged = False

    def _invalidate(self):
        self.data = None
        self._short_state = None
        self._short_measurement = []
        if not self._stopped:
            self._energy_update_invalidated = True
        for listener in tuple(self._listeners):
            listener()

    def _schedule_boundary(self, now):
        if self._boundary_unsub:
            self._boundary_unsub()
            self._boundary_unsub = None
        if not self._unsub:
            return
        from homeassistant.helpers.event import async_track_point_in_utc_time
        model_boundaries = self._model_boundaries
        future = [value for value in model_boundaries if value > now.timestamp() * 1000]
        minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        boundary = min(minute, datetime.fromtimestamp(min(future) / 1000, timezone.utc)) if future else minute
        self._boundary_unsub = async_track_point_in_utc_time(self.hass, self._async_tick, boundary)

    def async_stop(self):
        self._stopped = True
        self._energy_update_key = None
        self._energy_update_invalidated = False
        self._energy_update_purged = False
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._boundary_unsub:
            self._boundary_unsub()
            self._boundary_unsub = None
        # Keep the STOP fence until reads started before unload have finished.
        if self._stop_unsub and not self._ticks:
            self._stop_unsub()
            self._stop_unsub = None
        self._listeners.clear()
        self.data = None
        self._measurement = None
        self._short_state = None
        self._short_measurement = []

    @contextmanager
    def _snapshot_admission(self):
        self._check_running()
        if self._snapshot_pending >= MAX_PENDING_CPU_JOBS:
            raise RuntimeError('energy_pricing_busy')
        self._snapshot_pending += 1
        try:
            yield
        finally:
            self._snapshot_pending -= 1

    async def _async_check_source_access(self, guard, sensors=None):
        """Reauthorize this request against current concrete source IDs.

        None is the trusted background/internal path. Denial propagates without
        invalidating shared entity data or retaining a user/guard on the cache.
        If sources changed, authorize their new IDs before any metadata read.
        """
        if guard is None:
            return
        current = await async_grid_sensors(self.hass)
        self._check_running()
        ids = [row['entity_id'] for row in current]
        await guard(ids)
        self._check_running()
        if sensors is not None and ids != [row['entity_id'] for row in sensors]:
            self._measurement_key = None
            self._invalidate()
            raise RuntimeError('energy_sources_changed')

    async def _async_native_short(self, sensors, metadata, start, end, cutoff, tz, signature, guard, *, now):
        """Read only newly completed real five-minute cells on this native lane.

        A successful prefix is reused, including across tariff edits. Missing
        evidence stays unknown and can be read again after a bounded delay in
        the same cutoff: Recorder may commit after its boundary tick. No new
        timer, user actor, report DTO or fabricated measurement is involved.
        """
        from .energy_native_short import async_read_short_statistics, merge_raw, normalized_cells
        ids = list(dict.fromkeys(row['entity_id'] for row in sensors))
        if cutoff == end or not ids or start.timestamp() % 3600:
            self._short_state = None
            self._short_measurement = []
            return
        if len(ids) > 512 or not end < cutoff < end + timedelta(hours=1):
            raise ValueError('invalid_native_short_window')
        key = (end, tz, signature)
        cache = self._short_state
        if (cache is None or cache['key'] != key or cache['through'] > cutoff
                or (cache['attempted'] is not None and cache['attempted'] > cutoff)):
            cache = {'key': key, 'through': end, 'raw': {}, 'attempted': None, 'retry_at': None, 'rows': []}
        if cache['attempted'] == cutoff and (cache['through'] == cutoff or now < cache['retry_at']):
            self._short_measurement = deepcopy(cache['rows'])
            return
        await self._async_check_source_access(guard, sensors)
        self._check_running()
        if self._short_provider is not None:
            raw = await self._short_provider(self.hass, cache['through'], cutoff, ids)
        elif self.provider is None:
            raw = await async_read_short_statistics(self.hass, cache['through'], cutoff, ids)
        else:
            # Injected full-hour-only adapters cannot manufacture partial data.
            raw = {}
        self._check_running()
        await self._async_check_source_access(guard, sensors)
        merged = await self._async_run_cpu(partial(merge_raw, cache['raw'], raw, ids, cache['through'], cutoff))
        self._check_running()
        rows = await self._async_run_cpu(partial(normalized_cells, merged, metadata, ids, end, cutoff))
        self._check_running()
        await self._async_check_source_access(guard, sensors)
        accepted = len(rows) == (cutoff - end).total_seconds() // 300 and all(row['kwh'] is not None and not row.get('missing_sources') for row in rows)
        self._short_state = {'key': key, 'through': cutoff if accepted else cache['through'],
            'raw': merged if accepted else cache['raw'], 'attempted': cutoff,
            'retry_at': None if accepted else now + timedelta(seconds=NATIVE_SHORT_RETRY_SECONDS), 'rows': rows}
        self._short_measurement = deepcopy(rows)

    async def async_refresh(self, *, now=None, guard=None):
        with self._snapshot_admission():
            return await self._async_refresh(now=now, guard=guard)

    async def _async_refresh(self, *, now=None, guard=None):
        async with self._lock:
            self._check_running()
            real_time = now is None
            now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            tz = self.hass.config.time_zone
            start, end, aligned = measurement_window(now, tz)
            sensors = await async_grid_sensors(self.hass)
            self._check_running()
            await self._async_check_source_access(guard, sensors)
            metadata = await async_get_energy_metadata(self.hass, [row['entity_id'] for row in sensors])
            self._check_running()
            await self._async_check_source_access(guard, sensors)
            key = (start, end, tz, _source_signature(sensors, metadata))
            # Price edits reuse measurement history; normalization metadata is checked independently.
            expired = self._measurement_at is None or (now - self._measurement_at).total_seconds() >= 300
            if key != self._measurement_key or expired:
                if not aligned:
                    measured = {'status': 'no_data'}
                elif self.provider:
                    measured = await self.provider(self.hass, start, end)
                else:
                    measured = await async_get_energy_usage(self.hass, sensors, start, end, 'daily', metadata=metadata)
                self._check_running()
                await self._async_check_source_access(guard)
                # A source/timezone change during Recorder IO invalidates the answer.
                latest = await async_grid_sensors(self.hass)
                await self._async_check_source_access(guard, latest)
                latest_meta = await async_get_energy_metadata(self.hass, [row['entity_id'] for row in latest])
                self._check_running()
                await self._async_check_source_access(guard, latest)
                if tz != self.hass.config.time_zone or _source_signature(latest, latest_meta) != key[3]:
                    self._measurement_key = None
                    self._invalidate()
                    raise RuntimeError('energy_sources_changed')
                self._measurement, self._measurement_key, self._measurement_at = measured, key, now
            from .energy_native_short import cutoff_at
            tail_cutoff = cutoff_at(now, tz)
            await self._async_native_short(sensors, metadata, start, end, tail_cutoff, tz, key[3], guard, now=now)
            self._check_running()
            state = await self._async_snapshot_tariff()
            self._check_running()
            await self._async_check_source_access(guard, sensors)
            if real_time:
                finished = datetime.now(timezone.utc)
                if measurement_window(finished, self.hass.config.time_zone)[:2] != (start, end):
                    self._invalidate()
                    raise RuntimeError('energy_calendar_changed')
                now = finished
            if 'book' not in state:
                self._model_boundaries = EnergyTariff(state.get('profile'))._boundaries
            result = await self._async_build_snapshot(state, self._measurement, now=now, measurement_timezone=tz)
            self._check_running()
            await self._async_check_source_access(guard)
            # CPU work runs off-loop. Reject answers overtaken by a confirmed edit,
            # source normalization change, HA calendar change, or unload.
            latest = await async_grid_sensors(self.hass)
            await self._async_check_source_access(guard, latest)
            latest_meta = await async_get_energy_metadata(self.hass, [row['entity_id'] for row in latest])
            await self._async_check_source_access(guard, latest)
            latest_state = await self._async_snapshot_tariff()
            self._check_running()
            await self._async_check_source_access(guard, latest)
            if (tz != self.hass.config.time_zone or _source_signature(latest, latest_meta) != key[3]
                    or latest_state['revision'] != state['revision']
                    or getattr(self.storage, 'current_tariff_revision', latest_state['revision']) != state['revision']
                    or (real_time and (measurement_window(datetime.now(timezone.utc), tz)[:2] != (start, end)
                        or cutoff_at(datetime.now(timezone.utc), tz) != tail_cutoff))):
                self._invalidate()
                raise RuntimeError('energy_snapshot_changed')
            self.data = result
            self._schedule_boundary(now)
            for listener in tuple(self._listeners):
                listener()
            return deepcopy(self.data)

    async def async_snapshot(self, *, profile=_OVERRIDE_UNSET, now=None, guard=None):
        with self._snapshot_admission():
            return await self._async_snapshot(profile=profile, now=now, guard=guard)

    async def _async_snapshot(self, *, profile=_OVERRIDE_UNSET, now=None, guard=None):
        if profile is _OVERRIDE_UNSET:
            return await self._async_refresh(now=now, guard=guard)
        clean = validate_tariff_profile(profile)
        await self._async_refresh(now=now, guard=guard)
        # Capture the shared measurement/window before awaiting pure CPU work.
        instant = datetime.fromisoformat(self.data['generated_at'])
        tz, key = self.data['measurement_timezone'], self._measurement_key
        result = await self._async_build_snapshot({'profile': clean, 'revision': None}, self._measurement,
            now=instant, measurement_timezone=tz, profile_source='override')
        self._check_running()
        await self._async_check_source_access(guard)
        latest = await async_grid_sensors(self.hass)
        await self._async_check_source_access(guard, latest)
        latest_meta = await async_get_energy_metadata(self.hass, [row['entity_id'] for row in latest])
        self._check_running()
        await self._async_check_source_access(guard, latest)
        if (tz != self.hass.config.time_zone or _source_signature(latest, latest_meta) != key[3]
                or (now is None and measurement_window(datetime.now(timezone.utc), tz)[:2] != key[:2])):
            self._invalidate()
            raise RuntimeError('energy_snapshot_changed')
        return result

    async def _async_snapshot_tariff(self):
        read_book = getattr(self.storage, 'async_get_tariff_book', None)
        if read_book is None:  # Legacy source-only adapters retain their API.
            return await self.storage.async_get_tariff()
        state = await read_book()
        if state['book'] is not None:
            return {'book': state['book'], 'revision': state['revision']}
        return {'profile': state['legacy_profile'], 'revision': state['revision']}

    async def _async_build_snapshot(self, state, measurement, **kwargs):
        from .energy_entity_projection import build_entity_snapshot
        result, boundaries = await self._async_run_cpu(partial(
            build_entity_snapshot, state, measurement, _legacy_builder=build_snapshot,
            _short_rows=deepcopy(self._short_measurement), **kwargs))
        self._model_boundaries = boundaries
        return result

    async def _async_run_cpu(self, job):
        if self._cpu_lane['pending'] >= MAX_PENDING_CPU_JOBS:
            raise RuntimeError('energy_pricing_busy')
        self._cpu_lane['pending'] += 1
        try:
            async with self._cpu_lock:
                self._check_running()
                executor = getattr(self.hass, 'async_add_executor_job', None)
                if executor is None:  # Bounded source-only test doubles.
                    return job()
                pending = asyncio.ensure_future(executor(job))
                cancelled = False
                while True:
                    try:
                        result = await asyncio.shield(pending)
                        break
                    except asyncio.CancelledError:
                        # Cancelling an await does not stop a Python executor
                        # thread. Hold the lane until that exact job completes.
                        cancelled = True
                        if pending.cancelled():
                            raise
                    except Exception:
                        if cancelled:
                            raise asyncio.CancelledError from None
                        raise
                if cancelled:
                    raise asyncio.CancelledError
                self._check_running()
                return result
        finally:
            self._cpu_lane['pending'] -= 1

    def _check_running(self):
        data = getattr(self.hass, 'data', None)
        bucket = data.get(DOMAIN, {}) if isinstance(data, dict) else {}
        replaced = ('energy_snapshot' in bucket and bucket['energy_snapshot'] is not self
                    or 'storage' in bucket and bucket['storage'] is not self.storage)
        if self._stopped or replaced:
            raise RuntimeError('energy_snapshot_unloaded')
