"""Reuse of Recorder reads inside one analysis request and across requests.

One analysis request reads the same completed windows several times (period,
paired comparison, average of seven days, chart ghosts). The request scope
returns the first read again. Completed windows that ended at least
``SETTLED_AFTER`` ago are also kept by the service for ``KEEP_SECONDS`` within
the current clock hour, so the next request (another card, another mode of the
same day) does not read them again. A new hour, another source set or other
unit metadata starts empty; after ``KEEP_SECONDS`` Recorder is read again, so
late imported statistics appear as they did before.

Nothing here grants access: every caller still runs its guard around each read,
and the published result is validated again by the caller.
"""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from datetime import timedelta
import pickle

# Recorder compiles an hour a few seconds after it ends; external importers can
# backfill later. Windows closer to "now" than this are never kept across requests.
SETTLED_AFTER = timedelta(minutes=15)
MAX_WINDOWS = 512
# Same lifetime as a cached analysis result.
KEEP_SECONDS = 300

_request = ContextVar('ha_tools_email_energy_request_reads', default=None)


class WindowCache:
    """Service-owned completed-window reads for the current clock hour only."""

    def __init__(self):
        self._hour = None
        self._rows = {}
        self.enabled = True

    def clear(self):
        self._hour = None
        self._rows = {}

    def _bucket(self, now):
        hour = now.replace(minute=0, second=0, microsecond=0)
        if hour != self._hour:
            self._hour, self._rows = hour, {}
        return hour

    def get(self, key, now, tick):
        if not self.enabled:
            return None
        self._bucket(now)
        row = self._rows.get(key)
        if row is None:
            return None
        if not 0 <= tick - row[0] < KEEP_SECONDS:
            del self._rows[key]
            return None
        return row[1]

    def put(self, key, value, end, now, tick):
        if not self.enabled or end > now - SETTLED_AFTER:
            return
        self._bucket(now)
        if len(self._rows) >= MAX_WINDOWS:
            self._rows.pop(next(iter(self._rows)))
        self._rows[key] = (tick, value)


class RequestReads:
    def __init__(self, window_cache, clock, normalization, tick):
        self.window_cache, self.clock, self.normalization, self.tick = window_cache, clock, normalization, tick
        self.rows = {}


def begin(window_cache, clock, normalization, tick):
    """Open the request scope.

    ``normalization`` returns the guard's current signature; ``tick`` is the
    service's monotonic clock used for the lifetime of kept windows.
    """
    return _request.set(RequestReads(window_cache, clock, normalization, tick))


def end(token):
    _request.reset(token)


def _key(kind, hass, ids, start, end, extra, normalization):
    return (kind, id(hass), tuple(ids), start.isoformat(), end.isoformat(), extra, normalization)


class _Kept:
    """Detached value. Plain rows are kept serialized: several times faster than deepcopy."""

    __slots__ = ('_data', '_value')

    def __init__(self, value):
        self._value = None
        try:
            self._data = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
        except Exception:  # noqa: BLE001 - a value that cannot be serialized is copied
            self._data, self._value = None, deepcopy(value)

    def copy(self):
        return deepcopy(self._value) if self._data is None else pickle.loads(self._data)


async def async_reuse(kind, hass, ids, start, end, extra, read, *, settled, wider=None):
    """Return ``read()``'s value, reusing an identical read of this request or hour.

    ``settled`` allows keeping the value across requests within the clock hour.
    ``wider`` is ``(ids, extra, project)`` of a read that contains this one;
    if that read is already available, ``project`` extracts the part needed.
    Callers receive their own copy; the stored value is never handed out.
    """
    scope = _request.get()
    if scope is None:
        return await read()
    normalization = scope.normalization()
    key = _key(kind, hass, ids, start, end, extra, normalization)
    now, tick = scope.clock(), scope.tick()
    cache = scope.window_cache if settled and normalization is not None else None

    def available(wanted):
        stored = scope.rows.get(wanted)
        if stored is None and cache is not None:
            stored = cache.get(wanted, now, tick)
            if stored is not None:
                scope.rows[wanted] = stored
        return stored
    stored = available(key)
    if stored is not None:
        return stored.copy()
    if wider is not None:
        wider_ids, wider_extra, project = wider
        stored = available(_key(kind, hass, wider_ids, start, end, wider_extra, normalization))
        if stored is not None:
            return project(stored.copy())
    value = await read()
    kept = _Kept(value)
    scope.rows[key] = kept
    if cache is not None:
        cache.put(key, kept, end, now, tick)
    return value

