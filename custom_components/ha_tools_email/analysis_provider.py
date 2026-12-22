"""HA Energy source configuration and guarded, bounded Recorder chunk IO.

Grid imports and device consumption are different configured sets. This adapter
never infers consumers from grid rows or guesses a PV-to-grid cost allocation.
A service supplies a fresh authorization/lifecycle/context guard around each IO.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json

from .composer import (_mail_text, _energy_grid_import_ids, async_get_energy_metadata,
                       async_get_energy_usage)
from .energy_measurements import hour_grid, MAX_SOURCES
from .energy_read_cache import async_reuse
from .feature_access import feature_access_allowed
from .energy_registry import build_interval_breakdown
from .tariff_history import _bounded


def _consumer_display_names(devices):
    """Shallow view of display names only; structural fields stay byte-for-byte.

    The caller caps the source list first and still applies the unchanged full
    JSON/size/depth guard to the entire view, including all unknown RAW fields.
    No recursive repair, ID normalization or RAW mutation belongs here.
    """
    view = devices
    for index, device in enumerate(devices):
        name = device.get('name') if isinstance(device, dict) else None
        if not isinstance(name, str):
            continue
        # Preserve the existing JSON budget before allocating a UTF-16 copy of
        # an already oversized name. The full validator below remains decisive.
        if len(name) > 4_000_000:
            _bounded(name)
        if any(0xD800 <= ord(char) <= 0xDFFF for char in name):
            if view is devices:
                view = list(devices)
            view[index] = {**device, 'name': _mail_text(name)}
    return view


def _grid_import_absence_confirmed(preferences):
    """Malformed Energy preferences cannot establish an absent grid import."""
    for row in preferences.get('energy_sources', []):
        if not isinstance(row, dict) or row.get('type') not in ('grid', 'solar', 'battery', 'gas', 'water'):
            return False
        if row['type'] != 'grid':
            continue
        flat = row.get('stat_energy_from')
        if flat is not None and (not isinstance(flat, str) or not flat.strip()):
            return False
        flows = row.get('flow_from', [])
        if not isinstance(flows, list) or any(not isinstance(flow, dict)
                or not isinstance(flow.get('stat_energy_from'), str)
                or not flow['stat_energy_from'].strip() for flow in flows):
            return False
    return True


def capture_energy_configuration(preferences, *, currency=None, cost_sensors=None):
    """Detach only operational fields from actual HA Energy preferences.

    Supports legacy flow_from/flow_to and current flat grid entries. HA declares
    consumer meters through device_consumption, including included_in_stat.
    A grid-only setup without export is an explicit configured-domain assumption,
    never an independent physical proof that every source exists in HA.
    """
    if not isinstance(preferences, dict):
        raise ValueError('invalid_energy_configuration')
    sources, devices = preferences.get('energy_sources', []), preferences.get('device_consumption', [])
    if not isinstance(sources, list) or not isinstance(devices, list) or len(devices) > MAX_SOURCES:
        raise ValueError('invalid_energy_configuration')
    display_devices = _consumer_display_names(devices)
    # Retain every field for validation. Only the direct display-name strings
    # change; malformed IDs, unknown fields, cycles and size still fail closed.
    _bounded(preferences if display_devices is devices else
             {**preferences, 'device_consumption': display_devices})
    devices = display_devices
    ids = _energy_grid_import_ids(preferences)
    if len(ids) > MAX_SOURCES:
        raise ValueError('invalid_energy_configuration')
    projection, mixed = [], False
    for source in sources:
        if not isinstance(source, dict):
            mixed = True
            projection.append({'type': 'invalid_source'})
            continue
        kind = source.get('type')
        if kind in ('water', 'gas'):
            continue
        clean = {'type': kind if isinstance(kind, str) else 'invalid_source'}
        for key in ('stat_energy_from', 'stat_energy_to'):
            value = source.get(key)
            clean[key] = value if isinstance(value, str) else None
        for key, field in (('flow_from', 'stat_energy_from'), ('flow_to', 'stat_energy_to')):
            flows = source.get(key, [])
            clean[key] = [flow[field] for flow in flows
                          if isinstance(flow, dict) and isinstance(flow.get(field), str)] if isinstance(flows, list) else []
        projection.append(clean)
        mixed = mixed or kind != 'grid' or bool(clean['stat_energy_to'] or clean['flow_to'])
    consumers = []
    for device in devices:
        if not isinstance(device, dict):
            raise ValueError('invalid_energy_configuration')
        row = {key: deepcopy(device.get(key)) for key in ('stat_consumption', 'included_in_stat')}
        name = device.get('name')
        if isinstance(name, str) and name.strip():
            row['name'] = name
        consumers.append(row)
    probe = build_interval_breakdown(0, [{**row, 'domain': 'grid_import', 'kwh': 0} for row in consumers], {})
    if probe['configured_consumers'] != len(consumers):
        raise ValueError('invalid_energy_configuration')
    domain = 'site_consumption' if mixed or not ids else 'grid_import'
    result = {'grid_sensors': [{'entity_id': sid, 'name': sid} for sid in ids], 'consumers': consumers,
              'consumer_domain': domain, 'domain_provenance': ('ha_energy_grid_only_configuration'
                  if domain == 'grid_import' else 'ha_energy_mixed_or_unproven_configuration'),
              'electricity_configuration': projection,
              'grid_import_absence_confirmed': not ids and _grid_import_absence_confirmed(preferences)}
    from .native_energy_pricing import capture_native_pricing
    native = capture_native_pricing(preferences, ids, currency)
    # This is Core's explicit energy/info mapping; never infer an entity suffix.
    if native['valid'] and isinstance(cost_sensors, dict):
        for source in native['sources']:
            if (source['cost_statistic_id'] is None
                    and (source['price_entity_id'] is not None or source['number_price'] is not None)):
                actual = cost_sensors.get(source['energy_id'])
                if isinstance(actual, str) and actual and len(actual) <= 255:
                    source['cost_statistic_id'] = actual
    if not native['valid'] or any(s['cost_statistic_id'] is not None or
            s['price_entity_id'] is not None or s['number_price'] is not None for s in native['sources']):
        result['native_pricing'] = native
    result['source_signature'] = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(',', ':'),
                                                          allow_nan=False).encode('utf-8')).hexdigest()
    return result


async def async_require_energy_source_access(hass, user_id, source_ids, *, feature_policy=None,
                                             feature='energy_analysis', operation='read', additional_source_ids=None):
    """Fresh detailed-analysis access, including entity-restricted HA users.

    External statistics have no entity policy target. They require admin or
    broad entity-read access; restricted users must not gain them by treating
    their statistic ID as an entity ID. No role/access result survives an await.
    The caller derives user_id from the authenticated connection, never input.
    """
    from homeassistant.auth.permissions.const import POLICY_READ
    from homeassistant.core import valid_entity_id

    if (not isinstance(source_ids, list) or len(source_ids) > 2 * MAX_SOURCES
            or any(not isinstance(sid, str) or not sid for sid in source_ids)):
        raise ValueError('invalid_energy_configuration')
    additional = [] if additional_source_ids is None else additional_source_ids
    if (not isinstance(additional, list) or len(additional) > 2 * MAX_SOURCES
            or any(not isinstance(sid, str) or not sid for sid in additional)):
        raise ValueError('invalid_energy_configuration')
    # One fresh principal and no intervening await for the complete published set.
    # Base grid/consumers and optional cost/price each retain their source budgets.
    ids = tuple(dict.fromkeys([*source_ids, *additional]))
    user = await hass.auth.async_get_user(user_id)
    if user is None or not user.is_active:
        raise PermissionError('energy_sources_unauthorized')
    # Evaluate both gates from the same fresh HA user with no intervening IO.
    # Legacy callers can request source-only checks; the detailed service always
    # supplies its revision-fenced policy, including on cached results.
    if feature_policy is not None:
        try:
            allowed = feature_access_allowed(feature_policy, feature, operation,
                user_id=user_id, is_active=user.is_active, is_admin=user.is_admin)
        except ValueError:
            allowed = False
        if not allowed:
            raise PermissionError('energy_feature_unauthorized')
    if user.is_admin:
        return
    permissions = getattr(user, 'permissions', None)
    if permissions is None:
        raise PermissionError('energy_sources_unauthorized')
    if permissions.access_all_entities(POLICY_READ):
        return
    if any(not valid_entity_id(sid) or not permissions.check_entity(sid, POLICY_READ) for sid in ids):
        raise PermissionError('energy_sources_unauthorized')


async def async_capture_energy_configuration(hass):
    from homeassistant.components.energy.data import async_get_manager
    manager = await async_get_manager(hass)
    return capture_energy_configuration(manager.data or {}, currency=getattr(hass.config, 'currency', None),
        cost_sensors=hass.data.get('energy', {}).get('cost_sensors', {}))


def _instant(value):
    instant = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError('aware_analysis_boundary_required')
    return instant.astimezone(timezone.utc)


async def async_read_energy_chunk(hass, configuration, start, end, *, guard, include_consumers=True):
    """Read actual source hours after a caller-owned fresh context/access check.

    No authorization result is cached. A revoked role/context after any await
    aborts the read; the caller must recheck again before publishing its DTO.
    """
    start, end = _instant(start), _instant(end)
    grid = hour_grid(start, end)
    if len(grid) > 7 * 24:
        raise ValueError('analysis_chunk_too_large')
    configuration = deepcopy(configuration)
    sensors = configuration['grid_sensors']
    configured = [{'entity_id': row['stat_consumption'], 'name': row.get('name') or row['stat_consumption']}
                  for row in configuration['consumers']]
    consumers = configured if include_consumers else []
    ids = list(dict.fromkeys(row['entity_id'] for row in [*sensors, *consumers]))

    async def read():
        await guard()
        metadata = await async_get_energy_metadata(hass, ids)
        await guard()
        household = await async_get_energy_usage(hass, sensors, start, end, 'hour', metadata=metadata)
        await guard()
        measured = await async_get_energy_usage(hass, consumers, start, end, 'hour', metadata=metadata) if consumers else None
        await guard()
        return {'grid': household, 'consumers': measured}
    # Names are part of the produced rows, so they are part of the reuse key.
    def identity(devices):
        return (json.dumps([sensors, devices], sort_keys=True, default=str, separators=(',', ':')),)
    # The household rows of a full read are the same as those of a grid-only read.
    wider = None if include_consumers else (identity(configured), True, lambda chunk: {**chunk, 'consumers': None})
    return await async_reuse('chunk', hass, identity(consumers), start, end, include_consumers, read,
                             settled=True, wider=wider)
