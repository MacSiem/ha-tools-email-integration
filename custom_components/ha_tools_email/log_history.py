"""Locally persisted observations of the same WARNING+ log stream as system_log.

A checkpoint records only coverage for which the observations were durably
written. A crash can lose the uncheckpointed tail, never turn it into zeroes.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from homeassistant.components.system_log import LogEntry
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import CoreState, callback
from homeassistant.helpers.event import async_track_time_interval

from .log_text import MAX_MESSAGES, fingerprint, short_message
from .storage import _ConfirmedStore

DATA_MEMORY = 'ha_tools_email_log_memory'
RETENTION = timedelta(days=33)  # >= 31 calendar days including DST
MAX_PENDING = 4096
MAX_GROUPS_PER_HOUR = 128
MAX_WITHOUT_TEXT = 4 * MAX_MESSAGES  # fingerprints only
_LOGGER = logging.getLogger(__name__)


def _utc(value):
    return datetime.fromtimestamp(value, timezone.utc)


def _hour(value):
    return int(value // 3600) * 3600


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _usable(raw):
    """Shape read by the counters; anything else would fail there or count wrong."""
    return (isinstance(raw, dict) and raw.get('schema') == 1
            and isinstance(raw.get('hours'), dict) and isinstance(raw.get('coverage'), list)
            and all(isinstance(pair, list) and len(pair) == 2 and all(map(_number, pair)) for pair in raw['coverage'])
            and all(str(hour).isdecimal() and isinstance(groups, dict) and all(
                isinstance(row, dict) and _number(row.get('count')) and isinstance(row.get('name'), str)
                and isinstance(row.get('level'), str) for row in groups.values())
                for hour, groups in raw['hours'].items()))


class LogMemory:
    """Texts of this Home Assistant run; kept across reloads of the integration, never saved."""
    def __init__(self):
        self.lock = threading.Lock()
        self.messages = OrderedDict()
        self.without = OrderedDict()  # fingerprint -> 'limit' or 'empty'
        self.started = None
        self.forgot = False  # ``without`` itself has reached its limit


class _Capture(logging.Handler):
    def __init__(self, owner, source):
        super().__init__(logging.WARNING)
        self.owner, self.source = owner, source

    def emit(self, record):
        try:
            entry = LogEntry(record, self.source.paths_re, formatter=self.source.formatter,
                             figure_out_source=True).to_dict()
            self.owner.capture(entry)
        except Exception:
            # Never recurse into logging from a logging handler. Mark coverage
            # unknown if the HA source cannot be represented.
            self.owner.lost(record.created)


class LogHistory:
    """One integration-owned handler, checkpoint and bounded hourly ledger."""
    def __init__(self, hass):
        self.hass = hass
        self.store = _ConfirmedStore(hass, 1, 'ha_tools_email.log_history', keep_damaged=True)
        self.data = {'schema': 1, 'hours': {}, 'coverage': []}
        self._memory = hass.data.setdefault(DATA_MEMORY, LogMemory())
        self._lock = self._memory.lock
        self._io_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._pending = []
        self._lost = None
        self._since = None
        self._handler = None
        self._unsub = None
        self._unsub_shutdown = None
        self._task = None
        self._capture_listeners = set()

    def add_capture_listener(self, listener):
        """Call ``listener()`` in the event loop after each captured WARNING+ entry."""
        self._capture_listeners.add(listener)
        return lambda: self._capture_listeners.discard(listener)

    async def async_start(self):
        raw = await self.store.async_load()
        if _usable(raw):
            # Scrub legacy pre-release snapshots, preserving only aggregate fields.
            changed = False
            for groups in raw['hours'].values():
                if isinstance(groups, dict):
                    for row in groups.values():
                        if isinstance(row, dict):
                            for field in tuple(row):
                                if field not in ('name', 'level', 'count', 'minutes', 'legacy_count'):
                                    row.pop(field)
                                    changed = True
            if changed:
                await self.store.async_save_confirmed(raw)
            self.data = raw
        elif raw is not None:
            await self.store.async_keep_copy()
        source = self.hass.data.get('system_log')
        if source is None or not hasattr(source, 'paths_re'):
            return
        self._handler = _Capture(self, source)
        logging.root.addHandler(self._handler)
        self._since = datetime.now(timezone.utc).timestamp()
        if self._memory.started is None:
            self._memory.started = self._since
        # Store defers or rejects writes in STOP, then writes are allowed in
        # FINAL_WRITE. Core awaits async event listeners before closing storage.
        self._unsub_shutdown = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_FINAL_WRITE, self._async_shutdown)
        self._unsub = async_track_time_interval(self.hass, self._tick, timedelta(seconds=30))

    async def _async_shutdown(self, _event):
        # async_listen_once removed itself before invoking this listener.
        self._unsub_shutdown = None
        await self.async_stop()

    @callback
    def _tick(self, _now):
        if self._task is None or self._task.done():
            self._task = self.hass.async_create_task(self.async_checkpoint())
            self._task.add_done_callback(self._checkpoint_done)

    @staticmethod
    def _checkpoint_done(task):
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning('Log history checkpoint unavailable; coverage may be incomplete')

    def capture(self, entry):
        # Private values are hidden before the text is kept, in memory only.
        key, message = fingerprint(entry), short_message(entry)
        with self._lock:
            memory = self._memory
            if message:
                memory.without.pop(key, None)
                memory.messages[key] = message
                memory.messages.move_to_end(key)
                if len(memory.messages) > MAX_MESSAGES:
                    memory.without[memory.messages.popitem(last=False)[0]] = 'limit'
            elif key not in memory.messages:
                memory.without[key] = 'empty'
            while len(memory.without) > MAX_WITHOUT_TEXT:
                memory.without.popitem(last=False)
                memory.forgot = True
            if len(self._pending) >= MAX_PENDING:
                self._lost = self._lost or float(entry['timestamp'])
                return
            # The saved history has the fingerprint, never source, exception or text.
            self._pending.append({'timestamp': entry['timestamp'],
                'name': str(entry.get('name') or 'unknown')[:512],
                'level': str(entry.get('level') or 'UNKNOWN')[:32],
                'fingerprint': key})
        # Logging can run in any thread; listeners run in the event loop.
        for listener in tuple(self._capture_listeners):
            self.hass.loop.call_soon_threadsafe(listener)

    def messages(self):
        """Latest text of each problem seen since Home Assistant started."""
        with self._lock:
            return dict(self._memory.messages)

    def missing_text(self, problem, last_seen):
        """Why a saved problem has no text: 'restart', 'limit', 'empty' or 'unknown'."""
        with self._lock:
            memory = self._memory
            reason = memory.without.get(problem)
            if reason:
                return reason
            # Wall-clock timestamps can move backwards. Once reasons have
            # been forgotten, even an older timestamp cannot prove a restart.
            if memory.forgot:
                return 'unknown'
            return 'restart'

    def lost(self, stamp):
        with self._lock:
            self._lost = self._lost or float(stamp)

    async def async_checkpoint(self, now=None):
        async with self._io_lock:
            if self._since is None:
                return
            with self._lock:
                end = (now or datetime.now(timezone.utc)).timestamp()
                pending, self._pending = self._pending, []
                lost, self._lost = self._lost, None
            candidate = deepcopy(self.data)
            hours = candidate['hours']
            incomplete = lost is not None
            for row in pending:
                stamp = float(row['timestamp'])
                hour = str(_hour(stamp))
                key = row['fingerprint']
                group = hours.setdefault(hour, {})
                if key not in group:
                    if len(group) >= MAX_GROUPS_PER_HOUR:
                        incomplete = True
                        continue
                    group[key] = {'name': str(row.get('name') or 'unknown')[:512],
                        'level': str(row.get('level') or 'UNKNOWN')[:32],
                        'count': 0, 'minutes': {}}
                item = group[key]
                if 'minutes' not in item:
                    item['legacy_count'] = item['count']
                    item['minutes'] = {}
                item['count'] += 1
                minute = str(int(stamp // 60) % 60)
                item.setdefault('minutes', {})[minute] = item.setdefault('minutes', {}).get(minute, 0) + 1
            if not incomplete and end >= self._since:
                coverage = candidate['coverage']
                if coverage and coverage[-1][1] == self._since:
                    coverage[-1][1] = end
                else:
                    coverage.append([self._since, end])
            cutoff = end - RETENTION.total_seconds()
            candidate['hours'] = {key: val for key, val in hours.items() if int(key) + 3600 > cutoff}
            candidate['coverage'] = [[max(a, cutoff), b] for a, b in candidate['coverage'] if b > cutoff]
            # Snapshot + coverage are committed together. The in-memory tail
            # remains available for a retry if a lower Store write fails.
            try:
                await self.store.async_save_confirmed(candidate)
            except BaseException:
                with self._lock:
                    self._pending = pending + self._pending
                    self._lost = lost or self._lost
                raise
            self.data = candidate
            self._since = end

    def recent_counts(self, now, window):
        """Errors and warnings observed in the window, without Store IO.

        Reads the confirmed hourly ledger plus the in-memory tail, so a fresh
        log entry is counted before its checkpoint. Numbers only.
        """
        end = now.timestamp()
        start = int((end - window.total_seconds()) // 60) * 60
        errors = warnings = 0
        with self._lock:
            pending = list(self._pending)
            lost, since = self._lost, self._since
        for hour, groups in self.data['hours'].items():
            stamp = int(hour)
            if stamp >= end or stamp + 3600 <= start:
                continue
            for row in groups.values():
                minutes = row.get('minutes')
                if isinstance(minutes, dict):
                    count = sum(value for minute, value in minutes.items()
                                if start <= stamp + int(minute) * 60 < end)
                    if row.get('legacy_count') and stamp >= start:
                        count += row['legacy_count']
                elif stamp >= start:
                    count = row.get('count', 0)
                else:
                    count = 0
                level = str(row.get('level') or '').upper()
                if level in ('ERROR', 'CRITICAL'):
                    errors += count
                elif level == 'WARNING':
                    warnings += count
        for row in pending:
            if not start <= float(row['timestamp']) < end + 60:
                continue
            level = str(row.get('level') or '').upper()
            if level in ('ERROR', 'CRITICAL'):
                errors += 1
            elif level == 'WARNING':
                warnings += 1
        covered = sum(max(0, min(end, b) - max(start, a)) for a, b in self.data['coverage'])
        if since is not None and lost is None:
            covered += max(0, end - max(start, since))
        requested = end - start
        return {'errors': errors, 'warnings': warnings,
                'covered_seconds': int(min(covered, requested)), 'requested_seconds': int(requested)}

    async def async_query(self, start, end):
        try:
            await self.async_checkpoint()
        except Exception:
            # Continue with the last confirmed snapshot, never an unsaved tail.
            _LOGGER.warning('Log history checkpoint unavailable; coverage may be incomplete')
        start, end = start.timestamp(), end.timestamp()
        rows = []
        legacy_partial = False
        for hour, groups in self.data['hours'].items():
            stamp = int(hour)
            if stamp >= end or stamp + 3600 <= start:
                continue
            for key, row in groups.items():
                minutes = row.get('minutes')
                if isinstance(minutes, dict):
                    chosen = [(stamp + int(minute) * 60, count) for minute, count in minutes.items()
                              if start <= stamp + int(minute) * 60 and stamp + (int(minute) + 1) * 60 <= end]
                    count = sum(value for _, value in chosen)
                    observed = max((minute + 59 for minute, _ in chosen), default=None)
                    first = min((minute for minute, _ in chosen), default=None)
                    if row.get('legacy_count'):
                        if start <= stamp and stamp + 3600 <= end:
                            count += row['legacy_count']
                            first, observed = stamp, stamp + 3599
                        else:
                            legacy_partial = True
                elif start <= stamp and stamp + 3600 <= end:
                    count, first, observed = row['count'], stamp, stamp + 3599
                else:
                    legacy_partial = True
                    continue
                if count:
                    # Minute counts allow accurate interval edges while the
                    # durable identity and retention remain hourly aggregates.
                    rows.append({'name': row['name'], 'level': row['level'], 'count': count,
                                 'id': f'{hour}:{key}', 'first_occurred': first, 'timestamp': observed})
        covered = sum(max(0, min(end, b) - max(start, a)) for a, b in self.data['coverage'])
        complete = (end > start and start % 60 == 0 and end % 60 == 0 and not legacy_partial
                    and covered >= end - start - 0.001)
        return rows, {'complete': complete, 'covered_seconds': round(covered),
                      'requested_seconds': round(max(0, end - start)),
                      'resolution': 'minute', 'aggregation': 'hour',
                      'from': _utc(start).isoformat(), 'to': _utc(end).isoformat()}

    async def async_stop(self):
        # Unload and Core shutdown can overlap. Only one owns the final flush.
        async with self._stop_lock:
            if self._unsub:
                self._unsub()
                self._unsub = None
            if self._handler:
                logging.root.removeHandler(self._handler)
                self._handler = None
            if self.hass.state is CoreState.stopping and self._unsub_shutdown:
                # Store deliberately defers writes in STOP. Preserve the tail
                # and final-write listener even if config-entry unload races it.
                return
            if self._unsub_shutdown:
                self._unsub_shutdown()
                self._unsub_shutdown = None
            if self._task:
                # A task cancelled by Core must not cancel the final checkpoint.
                await asyncio.gather(self._task, return_exceptions=True)
                self._task = None
            try:
                await self.async_checkpoint()
            except Exception:
                _LOGGER.warning('Log history final checkpoint unavailable; coverage may be incomplete')
            self._since = None
