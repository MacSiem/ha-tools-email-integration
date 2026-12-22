"""Guarded BUILD-1 collector on the existing analysis service's serialized lane.

Only detached normalized intervals survive each read. No authorization result,
source-by-year matrix or independent tariff/pricing engine is retained here.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
import hashlib
import json
from zoneinfo import ZoneInfo

from .analysis_periods import resolve_analysis_periods
from .analysis_provider import async_read_energy_chunk
from .composer import async_get_energy_metadata
from .energy_measurements import measurement_evidence
from .energy_model import build_report
from .tariff_history import HistoricalTariffRates, calculate_energy_amounts, _bounds, _fees, _version_at
from .tariff_profiles import book_to_profile

UTC = timezone.utc


def report_clock(now, zone):
    now = now.astimezone(UTC)
    local = now.astimezone(ZoneInfo(zone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    cutoff = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0) - timedelta(minutes=5)
    return {'as_of': local.date().isoformat(), 'cutoff': max(midnight, cutoff).isoformat()}



def resolve_model_periods(kind, now, zone, *, anchor=None):
    """Retain empty completed-hour frames when a real five-minute cell can exist.

    The one-hour lookahead resolves calendar boundaries only; every data read is
    clipped back to the actual server cutoff, never to that lookahead clock.
    """
    cutoff = datetime.fromisoformat(report_clock(now,zone)['cutoff'])
    resolved = resolve_analysis_periods(kind,cutoff,zone,anchor=anchor)
    current = resolved.get('current')
    if resolved.get('reason') != 'no_completed_interval' or not current:
        return resolved
    cutoff = datetime.fromisoformat(report_clock(now,zone)['cutoff'])
    frames = resolve_analysis_periods(kind,cutoff+timedelta(hours=1),zone,anchor=anchor)
    if frames.get('status') != 'ready':
        return resolved
    for frame in [frames['current'], *[p for plan in frames['comparisons'].values()
                  for p in plan.get('baseline_periods',[])]]:
        # These are calendar descriptors with zero completed measurements.
        frame.update(end=frame['start'],local_end=frame['local_start'],hours=0,
                     partial=True,status='ready',reason=None)
    return frames


def empty_completed_projection(book, start):
    """No completed samples; only an explicit empty projection before a short cell."""
    from types import SimpleNamespace
    active = next((row for row in book['tariffs'] if row['id']==book.get('active_tariff_id')),None) if book else None
    version = _version_at(active['versions'],start.timestamp()*1000) if active else None
    profile = version['profile'] if version else {}
    facts = {'hours':[], 'expected_source_ids': [], 'seen_source_ids': [],
        'currency':profile.get('currency'),'price_basis':profile.get('priceBasis'),
        'fixed_share':'0' if version else None,'rates':[],'fees':None,'measurement_fingerprint':None}
    return SimpleNamespace(report_projection=lambda:deepcopy(facts))


def report_period(period):
    """Full accepted calendar descriptor; leave the legacy period untouched."""
    return {**deepcopy(period), 'end': period['calendar_end'],
            'local_end': period['calendar_local_end'], 'complete': not period['partial']}


def baseline_fact(period, hours, scope):
    return {'period': {'start': period['start'], 'end': period['end'],
                       'calendar_end': period.get('calendar_end')},
            'hours': deepcopy(hours), 'scope': scope}


def color_totals(chunk, start, end, roots, totals):
    """Require >=90% actual hourly evidence per root across 30 whole days."""
    if not roots:
        return
    evidence = measurement_evidence(chunk['consumers'], start, end)
    for sid in roots:
        cells = evidence['per_source'].get(sid, {})
        totals[sid][0] += sum((Decimal(str(value)) for value in cells.values()), Decimal(0))
        totals[sid][1] += len(cells)


def identity_colors(totals, expected, as_of):
    qualified = [sid for sid, (_, count) in totals.items() if count >= expected * .9]
    qualified.sort(key=lambda sid: (-totals[sid][0], sid))
    return {'as_of': as_of, 'window_days': 30,
            'devices': {sid: 'd' + str(index + 1) for index, sid in enumerate(qualified[:4])}}


def normalize_short_hour(raw, metadata, ids, start, end, *, allow_cell=False):
    """One real partial hour, complete contiguous five-minute change cells only.

    Never call hourly measurement_evidence/hour_grid with partial bounds. A
    missing/duplicate/unsupported cell makes that source's partial hour unknown.
    """
    expected = set(range(int(start.timestamp()), int(end.timestamp()), 300))
    if (not expected or start.timestamp() % (300 if allow_cell else 3600) or end.timestamp() % 300
            or not 0 < (end-start).total_seconds() < 3600
            or allow_cell and (end-start).total_seconds() != 300):
        raise ValueError('invalid_short_statistics_window')
    values = {}
    for sid in ids:
        meta = metadata.get(sid)
        if isinstance(meta, tuple):
            meta = meta[1]
        factor = ({'Wh': Decimal('.001'), 'kWh': Decimal(1), 'MWh': Decimal(1000)}
                  .get(meta.get('unit_of_measurement'))) if isinstance(meta, dict) else None
        if (factor is None or meta.get('has_sum') is not True
                or meta.get('unit_class') not in (None, 'energy')):
            values[sid] = None
            continue
        cells, seen = {}, set()
        points = raw.get(sid, []) if isinstance(raw, dict) else []
        if not isinstance(points, list) or len(points) > 12:
            values[sid] = None
            continue
        for point in points:
            try:
                stamp = point['start']
                if isinstance(stamp, str):
                    stamp = datetime.fromisoformat(stamp)
                if isinstance(stamp, datetime):
                    if stamp.utcoffset() is None:
                        continue
                    stamp = stamp.timestamp()
                if type(stamp) not in (int, float) or stamp not in expected:
                    continue
                if stamp in seen:
                    cells.pop(stamp, None)
                    continue
                seen.add(stamp)
                value = point.get('change')
                if type(value) not in (int, float):
                    continue
                value = Decimal(str(value)) * factor
                if value.is_finite() and 0 <= value <= Decimal('1e18'):
                    cells[stamp] = value
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
        values[sid] = str(sum(cells.values(), Decimal(0))) if set(cells) == expected else None
    return values


async def async_short_hour(service, configuration, start, end, guard):
    ids = list(dict.fromkeys([row['entity_id'] for row in configuration['grid_sensors']] +
                            [row['stat_consumption'] for row in configuration['consumers']]))
    from .energy_read_cache import async_reuse
    # Five-minute rows change every five minutes: reused within one request only.
    return await async_reuse('short_hour', service.hass, ids, start, end, None,
                             partial(_async_short_hour, service, ids, start, end, guard), settled=False)


async def _async_short_hour(service, ids, start, end, guard):
    await guard()
    metadata = await async_get_energy_metadata(service.hass, ids)
    await guard()
    from homeassistant.components.recorder.statistics import statistics_during_period
    from homeassistant.components.recorder import get_instance
    raw = await get_instance(service.hass).async_add_executor_job(
        statistics_during_period, service.hass, start, end, set(ids), '5minute', {}, {'change'})
    await guard()
    return await service._cpu(partial(normalize_short_hour, raw, metadata, ids, start, end), guard)


def short_projection(values, configuration, tariff, start, end, source_first=None):
    def total(ids):
        rows = [values.get(sid) for sid in ids]
        return str(sum((Decimal(value) for value in rows), Decimal(0))) if rows and all(v is not None for v in rows) else None
    rate = HistoricalTariffRates(tariff).resolve_interval(start.isoformat(), end.isoformat()) if tariff else None
    known = rate and rate['available']
    def costs(value):
        if value is None or not known:
            return {}
        return {key: str(value) if value is not None else None for key, value in
                calculate_energy_amounts(Decimal(value), rate['energy_rate'], rate['variable_rate'], rate['rate_semantics']).items()}
    grid_ids = [row['entity_id'] for row in configuration['grid_sensors']]
    first = source_first if isinstance(source_first, dict) else {}
    grid_ids = [sid for sid in grid_ids if values.get(sid) is not None or sid not in first or
                first[sid] is not None and first[sid] <= start.timestamp()*1000]
    full_kwh = total(grid_ids)
    recorded = [Decimal(values[sid]) for sid in grid_ids if values.get(sid) is not None]
    kwh = str(sum(recorded, Decimal(0))) if recorded else None
    return {'from': start.isoformat(), 'to': end.isoformat(), 'kwh': full_kwh,
        'recorded_kwh': str(sum(recorded, Decimal(0))) if recorded else None,
        'measured_sources': len(recorded), 'expected_sources': len(grid_ids),
        'missing_sources': [sid for sid in grid_ids if values.get(sid) is None],
        'currency': rate.get('currency') if known else None,
        'price_basis': rate.get('price_basis') if known else None,
        'classification': rate.get('classification') if known else None,
        'zone': rate.get('zone') if known and rate.get('zone_attribution') == 'single' else None,
        'costs': costs(kwh), 'devices': {row['stat_consumption']: {
            'kwh': values.get(row['stat_consumption']),
            'costs': costs(values.get(row['stat_consumption']))}
            for row in configuration['consumers']}}


def _price_recorded_hours(projection, tariff):
    """Cost of each hour's recorded subtotal; a year is thousands of lookups."""
    rates = HistoricalTariffRates(tariff)

    def stamp(value):
        return datetime.fromtimestamp(value / 1000, UTC) if isinstance(value, (int, float)) else datetime.fromisoformat(value)
    for row in projection['hours']:
        value = row.get('recorded_kwh')
        if value is None:
            continue
        rate = rates.resolve_interval(stamp(row['from']).isoformat(), stamp(row['to']).isoformat())
        if rate and rate.get('available') and (rate.get('currency'), rate.get('price_basis')) == (projection.get('currency'), projection.get('price_basis')):
            amount = calculate_energy_amounts(Decimal(str(value)), rate['energy_rate'], rate['variable_rate'], rate['rate_semantics'])['usage_cost']
            row['recorded_cost'] = str(amount) if amount is not None else None


async def _report_pair(service, configuration, current, baseline, kind, zone, guard):
    """Stream the same validated source-hour intersection used by analysis."""
    from .energy_comparison_stream import PairedComparisonAccumulator
    pair = PairedComparisonAccumulator(current, baseline, timezone_name=zone,
        calendar_kind={'day':'daily', 'week':'weekly', 'month':'monthly', 'year':'yearly'}[kind])
    periods = [current, baseline]
    cursors = [datetime.fromisoformat(row['start']) for row in periods]
    ends = [datetime.fromisoformat(row['end']) for row in periods]
    while (side := pair.needs_side()) is not None:
        index = 0 if side == 'current' else 1
        cursor = cursors[index]
        stop = min(cursor + timedelta(hours=168), ends[index])
        chunk = await async_read_energy_chunk(service.hass, configuration, cursor, stop,
                                               guard=guard, include_consumers=False)
        await guard()
        await service._cpu(partial(pair.push, side, chunk['grid'], cursor, stop), guard)
        cursors[index] = stop
    return await service._cpu(pair.finish, guard)


async def _report_mean7(service, configuration, current, baselines, zone, guard):
    from .energy_comparisons import compare_daily_mean7
    snapshots = []
    for period in [current, *baselines]:
        a, b = (datetime.fromisoformat(period[key]) for key in ('start', 'end'))
        chunk = await async_read_energy_chunk(service.hass, configuration, a, b,
                                               guard=guard, include_consumers=False)
        await guard()
        snapshots.append(chunk['grid'])
    return await service._cpu(partial(compare_daily_mean7, snapshots[0], snapshots[1:],
        current, baselines, timezone_name=zone), guard)


def _same_annual_baseline(previous, year_ago):
    """Only suppress a second ready request for the identical Recorder window."""
    if not isinstance(previous, dict) or not isinstance(year_ago, dict):
        return False
    if previous.get('status') != 'ready' or year_ago.get('status') != 'ready':
        return False
    left, right = previous.get('baseline_periods'), year_ago.get('baseline_periods')
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != 1 or len(right) != 1:
        return False
    fields = ('start', 'end', 'calendar_end', 'timezone')
    return (isinstance(left[0], dict) and isinstance(right[0], dict)
            and all(field in left[0] and field in right[0] and left[0][field] == right[0][field]
                    for field in fields))


async def async_collect_inputs(service, configuration, period, context, accumulator,
                               membership, book, guard, native=None):
    """Caller holds service lock and admission slot throughout all guarded IO."""
    now = datetime.fromisoformat(context['report_cutoff'])
    zone = ZoneInfo(period['timezone'])
    measured_until = min(datetime.fromisoformat(period['calendar_end']), now)
    start, completed = (datetime.fromisoformat(period[key]) for key in ('start', 'end'))
    scope = 'full_period' if measured_until == datetime.fromisoformat(period['calendar_end']) else (
        'same_local_window:' + measured_until.astimezone(zone).strftime('%m-%dT%H:%M:%S') +
        ':fold=' + str(measured_until.astimezone(zone).fold))
    projection = await service._cpu(accumulator.report_projection, guard)
    active = next((row for row in book['tariffs'] if row['id'] == book.get('active_tariff_id')), None) if book else None
    if measured_until > completed:
        values = await async_short_hour(service, configuration, completed, measured_until, guard)
        cell = await service._cpu(partial(short_projection, values, configuration, active, completed, measured_until, projection.get('source_first')), guard)
        projection['hours'].append(cell)
        expected_ids = set(projection['expected_source_ids'])
        seen_ids = set(projection['seen_source_ids'])
        first = projection.get('source_first', {})
        for row in configuration['grid_sensors']:
            sid = row['entity_id']
            if values.get(sid) is not None or sid not in first or (
                    first[sid] is not None and first[sid] <= completed.timestamp() * 1000):
                expected_ids.add(sid)
                if values.get(sid) is not None:
                    seen_ids.add(sid)
        projection['expected_source_ids'] = sorted(expected_ids)
        projection['seen_source_ids'] = sorted(seen_ids & expected_ids)
        projection['measurement_fingerprint'] = hashlib.sha256(json.dumps(
            {'completed': projection.get('measurement_fingerprint'), 'partial': cell},
            sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        if active:
            # Reuse the very same engine's fixed-fee integration; never scale a
            # rounded period fee or split arbitrary named wire components.
            def add_fee():
                fee, amounts, _, identities = _fees(active['versions'], completed.timestamp()*1000,
                                                       measured_until.timestamp()*1000)
                if projection['fixed_share'] is not None and fee['total_known'] and identities == {(projection['currency'], projection['price_basis'])}:
                    projection['fixed_share'] = str(Decimal(projection['fixed_share']) + sum(amounts.values(), Decimal(0)))
                else:
                    projection['fixed_share'] = None
            await service._cpu(add_fee, guard)
    # Price the recorded subtotal using the same historical tariff engine.
    # Native HA costs are independent meter facts and cannot be allocated to a subtotal.
    if active and native is None:
        await service._cpu(partial(_price_recorded_hours, projection, active), guard)
    if native is not None:
        facts = await service._cpu(native.report_hours, guard)
        by_start = {row['from']: row for row in facts['hours']}
        projection['currency'], projection['price_basis'] = facts['currency'], 'ha_recorded_cost'
        projection['fixed_share'] = None
        for row in projection['hours']:
            instant = row['from'] if isinstance(row['from'], (int, float)) else datetime.fromisoformat(row['from']).timestamp()*1000
            row.update(currency=facts['currency'], price_basis='ha_recorded_cost',
                costs={'usage_cost': by_start.get(instant, {}).get('usage_cost') if row.get('kwh') is not None else None}, zone=None)
            for device in row['devices'].values():
                device['costs'] = {}
    # Thirty full local days; aggregate root source cells only, independent of
    # the selected historical period and registry ordering. Cache never grants ACL.
    as_of = context['report_color_as_of']
    color_key = {key: value for key, value in context.items() if key not in (
        'period_kind', 'period_signature', 'period_anchor', 'report_mode', 'report_cutoff', 'report_clock',
        'actor_signature')}
    cached = service._report_colors
    if cached is not None and cached[0] == color_key:
        colors = deepcopy(cached[1])
    else:
        roots = [row['stat_consumption'] for row in configuration['consumers'] if row['included_in_stat'] is None]
        totals = {sid: [Decimal(0), 0] for sid in roots}
        local_end = datetime.fromisoformat(as_of).replace(tzinfo=zone)
        cursor, limit = (local_end-timedelta(days=30)).astimezone(UTC), local_end.astimezone(UTC)
        expected = (limit-cursor).total_seconds()/3600
        while roots and cursor < limit:
            stop = min(cursor+timedelta(hours=168), limit)
            chunk = await async_read_energy_chunk(service.hass, configuration, cursor, stop, guard=guard)
            await guard()
            await service._cpu(partial(color_totals, chunk, cursor, stop, roots, totals), guard)
            del chunk
            cursor = stop
        colors = await service._cpu(partial(identity_colors, totals, expected, as_of), guard)
        await guard()
        service._report_colors = (deepcopy(color_key), deepcopy(colors))
    request_clock = datetime.fromisoformat(context['report_clock'])
    resolved = resolve_model_periods(context['period_kind'], request_clock, period['timezone'], anchor=context['period_anchor'])
    if context.get('request_kind') == 'report_window':
        resolved['comparisons']['previous'] = deepcopy(context['report_comparison_plan'])
    if (context['period_kind'] == 'year' and _same_annual_baseline(
            resolved['comparisons'].get('previous'), resolved['comparisons'].get('year_ago'))):
        resolved['comparisons'].pop('year_ago')
    requests, baseline_cache, previous_facts = [], {}, None
    labels = {'previous': {'day':'previous_day','week':'previous_week','month':'previous_month','year':'previous_year'}[context['period_kind']], 'same_weekday': 'same_weekday_last_week', 'mean7': 'avg_7d', 'year_ago': 'same_week_last_year' if context['period_kind']=='week' else 'same_month_last_year' if context['period_kind']=='month' else 'previous_year'}
    for key, plan in resolved['comparisons'].items():
        rows = []
        for baseline in plan['baseline_periods'] if plan['status'] == 'ready' else []:
            baseline = deepcopy(baseline)
            a, b = (datetime.fromisoformat(baseline[k]) for k in ('start', 'end'))
            # Resolver owns DST/calendar clamping; append the same actual local
            # minute offset to its completed-hour cutoff, bounded by calendar end.
            tail = measured_until-completed
            target_end = min(b+tail, datetime.fromisoformat(baseline['calendar_end']))
            cache_key = (a.isoformat(), target_end.isoformat())
            if cache_key in baseline_cache:
                rows.append(deepcopy(baseline_cache[cache_key]))
                continue
            hours = []
            cursor = a
            while cursor < b:
                stop = min(cursor+timedelta(hours=168), b)
                chunk = await async_read_energy_chunk(service.hass, configuration, cursor, stop,
                                                      guard=guard, include_consumers=False)
                await guard()
                evidence = await service._cpu(partial(measurement_evidence, chunk['grid'], cursor, stop), guard)
                hours.extend(evidence['hourly_buckets'])
                del chunk, evidence
                cursor = stop
            if target_end > b:
                values = await async_short_hour(service, configuration, b, target_end, guard)
                values = [values.get(row['entity_id']) for row in configuration['grid_sensors']]
                quantity = str(sum((Decimal(value) for value in values), Decimal(0))) if all(v is not None for v in values) else None
                hours.append({'from': b.isoformat(), 'to': target_end.isoformat(), 'kwh': quantity})
            baseline['end'] = target_end.isoformat()
            fact = await service._cpu(partial(baseline_fact, baseline, hours, scope), guard)
            baseline_cache[cache_key] = fact
            rows.append(fact)
        if key == 'previous' and rows:
            # Comparison totals keep the matched measured window. Chart ghosts
            # additionally use actual remaining hourly facts of that prior period.
            baseline = plan['baseline_periods'][0]
            prior = await service._cpu(partial(deepcopy, rows[0]['hours']), guard)
            cursor = datetime.fromisoformat(rows[0]['period']['end'])
            limit = datetime.fromisoformat(baseline['calendar_end'])
            if cursor.minute or cursor.second or cursor.microsecond:
                cursor = cursor.replace(minute=0,second=0,microsecond=0)+timedelta(hours=1)
            while cursor < limit:
                stop = min(cursor+timedelta(hours=168),limit)
                chunk = await async_read_energy_chunk(service.hass,configuration,cursor,stop,
                    guard=guard,include_consumers=False)
                await guard()
                evidence = await service._cpu(partial(measurement_evidence,chunk['grid'],cursor,stop),guard)
                prior.extend(evidence['hourly_buckets'])
                del chunk,evidence
                cursor = stop
            previous_facts = {'start':baseline['start'],'end':baseline['calendar_end'],'hours':prior}
        if key == 'mean7':
            requests.append({'key': 'avg_7d', 'baselines': rows})
        else:
            requests.append({'key': labels[key], **(rows[0] if rows else {})})
    for request in requests:
        request['paired'] = {'status': 'unknown', 'reason': 'no_common_measurements',
                             'chart': {'markers': []}}
    # These detached comparison facts are computed from Recorder cells, not
    # from already aggregated hourly totals. The tail is deliberately excluded
    # until both sides can prove a matching completed five-minute mask.
    if completed > start and configuration['grid_sensors']:
        current_frame = {'start': start.isoformat(), 'end': completed.isoformat()}
        for request in requests:
            if request['key'] == 'avg_7d':
                baselines = request.get('baselines', [])
                periods = [row.get('period') for row in baselines]
                if len(periods) == 7 and all(period and datetime.fromisoformat(period['end']) > datetime.fromisoformat(period['start']) for period in periods):
                    # Drop any short tail: mean7's grid consists of whole hours.
                    frames = [{**period, 'end': datetime.fromisoformat(period['end']).replace(minute=0, second=0, microsecond=0).isoformat()} for period in periods]
                    request['paired'] = await _report_mean7(service, configuration, current_frame, frames, period['timezone'], guard)
            elif request.get('period'):
                baseline = request['period']
                baseline_end = datetime.fromisoformat(baseline['end']).replace(minute=0, second=0, microsecond=0)
                if baseline_end > datetime.fromisoformat(baseline['start']):
                    frame = {**baseline, 'end': baseline_end.isoformat()}
                    request['paired'] = await _report_pair(service, configuration, current_frame, frame, period['kind'], period['timezone'], guard)
    tariff = {'availability_reason': 'no_tariff_config'} if not active and native is None else {}
    if active:
        # Choose the version at the measured window end, rather than silently
        # labelling historical costs with the newest user profile.
        version = _version_at(active['versions'], (measured_until-timedelta(microseconds=1)).timestamp()*1000)
        if version is None:
            start_ms, end_ms = start.timestamp() * 1000, measured_until.timestamp() * 1000
            intervals = [_bounds(row) for row in active['versions']]
            has_history = any(a is not None and a < end_ms and (b is None or b > start_ms) for a, b in intervals)
            tariff = {'history_incomplete': True} if has_history else {'availability_reason': 'no_tariff_history'}
        else:
            tariff = await service._cpu(partial(book_to_profile, book, version_id=version['id']), guard)
            tariff['applied_history'] = []
            start_ms, end_ms = start.timestamp() * 1000, measured_until.timestamp() * 1000
            covered_until, history_gap = start_ms, False
            for historical in active['versions']:
                valid_from, valid_to = _bounds(historical)
                if valid_from is None or valid_from >= end_ms or valid_to is not None and valid_to <= start_ms:
                    continue
                if valid_from > covered_until:
                    history_gap = True
                covered_until = max(covered_until, min(end_ms, valid_to if valid_to is not None else end_ms))
                historic_profile = deepcopy(historical['profile'])
                historic_profile.update(validFrom=historical.get('valid_from'),
                    rateSemantics=historical['rate_semantics'])
                for item in historic_profile['zones']:
                    amount = (calculate_energy_amounts(1, item.get('energyRate'), item.get('variableRate'),
                        historic_profile.get('rateSemantics', 'components'))['usage_cost']
                        if not historic_profile.get('dynamic') else None)
                    item['rate'] = float(amount) if amount is not None else None
                tariff['applied_history'].append(historic_profile)
            tariff['history_incomplete'] = history_gap or covered_until < end_ms
            for item in tariff['zones']:
                amounts = calculate_energy_amounts(1,item.get('energyRate'),item.get('variableRate'),
                    tariff.get('rateSemantics','components'))
                item['rate'] = float(amounts['usage_cost']) if amounts['usage_cost'] is not None else None
    membership = deepcopy(membership)
    # Recorder metadata can name an external statistic with no HA entity and no
    # readings. Prefer an explicit registry/configured name over that fallback.
    grid_ids = [row['entity_id'] for row in configuration['grid_sensors']]
    await guard()
    grid_metadata = await async_get_energy_metadata(service.hass, grid_ids)
    await guard()
    for row in configuration['grid_sensors']:
        sid = row['entity_id']
        meta = membership.setdefault('sources', {}).setdefault(sid, {})
        raw = grid_metadata.get(sid) if isinstance(grid_metadata, dict) else None
        raw = raw[1] if isinstance(raw, tuple) and len(raw) > 1 else raw
        recorded_name = raw.get('name') if isinstance(raw, dict) else None
        recorded_name = recorded_name.strip() if isinstance(recorded_name, str) else None
        if recorded_name and len(recorded_name) > 256:
            recorded_name = None
        configured_name = row.get('name')
        if not meta.get('name') or meta['name'] == sid:
            meta['name'] = (configured_name if isinstance(configured_name, str) and configured_name != sid else None) or recorded_name or sid
    for row in configuration['consumers']:
        if row.get('name'):
            membership.setdefault('sources', {}).setdefault(row['stat_consumption'], {})['name'] = row['name']
    inputs = {'period': report_period(period), 'projection': projection, 'consumers': deepcopy(configuration['consumers']),
        'membership': deepcopy(membership), 'consumer_domain': configuration['consumer_domain'], 'measured_until': measured_until.isoformat(), 'scope': scope,
        'comparisons': requests, 'previous': previous_facts, 'colors': colors, 'color_as_of': as_of, 'tariff': tariff}
    model = await service._cpu(partial(build_report, inputs), guard)
    actual_now = service._clock().astimezone(zone)
    if period['kind'] == 'day' and start.astimezone(zone).date() == actual_now.date():
        from .energy_live import build_current
        model['current'] = await service._cpu(partial(build_current,book,now=actual_now),guard)
        if model['current']['next_change'] is not None:
            context['report_live_expires_at'] = model['current']['next_change']
    return model
