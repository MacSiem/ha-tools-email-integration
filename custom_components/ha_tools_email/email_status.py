"""Integration-wide status for dashboard cards: log counters, SMTP and last report.

Cards find these entities by platform and translation_key. Values and
attributes are numbers, booleans and timestamps only: no log text, logger
names, paths, IP or e-mail addresses, SMTP hosts or user names.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging

from homeassistant.core import callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, EVENT_REPORT_STATUS_UPDATED
from .smtp import smtp_is_configured

REFRESH_INTERVAL = timedelta(minutes=5)
LOG_EVENT_COOLDOWN = 10  # seconds; a burst of log entries refreshes once
WINDOW = timedelta(hours=24)
REPORT_KINDS = ("log_digest", "energy_report")
ACCEPTED = ("accepted_by_smtp", "accepted_by_notify")
EVENT_SYSTEM_LOG = "system_log_event"
_LOGGER = logging.getLogger(__name__)


def smtp_verified(cfg: dict, attempts: list[dict]) -> bool:
    """Configured, and the newest SMTP test (or, without one, SMTP send) was accepted."""
    if not smtp_is_configured(cfg):
        return False
    smtp = [row for row in attempts if row.get("channel", "email") == "email"]
    tests = [row for row in smtp if row.get("kind") == "test"]
    latest = _newest(tests) or _newest(smtp)
    return latest is not None and latest.get("outcome") == "accepted_by_smtp"


def last_report_sent(attempts: list[dict]) -> datetime | None:
    """Newest accepted log digest or energy report, through any channel."""
    latest = _newest([row for row in attempts
                      if row.get("kind") in REPORT_KINDS and row.get("outcome") in ACCEPTED])
    return datetime.fromisoformat(latest["timestamp"]) if latest else None


def _newest(rows):
    best = None
    for row in rows:
        try:
            stamp = datetime.fromisoformat(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if best is None or stamp > best[0]:
            best = (stamp, row)
    return best[1] if best else None


class EmailStatus:
    """One owner per config entry; entities subscribe with async_add_listener."""

    def __init__(self, hass, storage):
        self.hass, self.storage = hass, storage
        self.counts: dict | None = None
        self.smtp_configured: bool | None = None
        self.last_sent: datetime | None = None
        self.running = False
        self._listeners = set()
        self._unsubscribers = []
        self._debouncer = None
        self._watched = None
        self._unwatch = None

    def async_add_listener(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self):
        for listener in tuple(self._listeners):
            listener()

    async def async_start(self):
        self.running = True
        self._debouncer = Debouncer(self.hass, _LOGGER, cooldown=LOG_EVENT_COOLDOWN, immediate=False,
                                    function=self._async_refresh_counts)
        self._refresh_counts()
        await self._async_refresh_delivery()
        tick = callback(lambda now: self.hass.async_create_task(self.async_refresh()))
        on_log = callback(lambda event: self.hass.async_create_task(self._debouncer.async_call()))
        on_status = callback(lambda event: self.hass.async_create_task(self._async_refresh_delivery()))
        self._unsubscribers = [
            async_track_time_interval(self.hass, tick, REFRESH_INTERVAL),
            self.hass.bus.async_listen(EVENT_SYSTEM_LOG, on_log),
            self.hass.bus.async_listen(EVENT_REPORT_STATUS_UPDATED, on_status),
        ]

    async def async_refresh(self):
        self._refresh_counts()
        await self._async_refresh_delivery()

    async def _async_refresh_counts(self):
        self._refresh_counts()

    @callback
    def _on_capture(self):
        if self.running and self._debouncer is not None:
            self.hass.async_create_task(self._debouncer.async_call())

    def _watch(self, history):
        # Follow the current ledger: system_log_event is opt-in (fire_event),
        # so the integration's own WARNING+ capture also triggers a refresh.
        if history is self._watched:
            return
        if self._unwatch is not None:
            self._unwatch()
        self._watched, self._unwatch = history, None
        if history is not None and hasattr(history, 'add_capture_listener'):
            self._unwatch = history.add_capture_listener(self._on_capture)

    def _refresh_counts(self):
        if not self.running:
            return
        # The integration's current log ledger (replaced on a restart of the ledger).
        history = self.hass.data.get(DOMAIN, {}).get('log_history')
        self._watch(history)
        counts = history.recent_counts(datetime.now(timezone.utc), WINDOW) if history is not None else None
        if counts != self.counts:
            self.counts = counts
            self._notify()

    async def _async_refresh_delivery(self):
        if not self.running:
            return
        try:
            cfg = await self.storage.async_get_smtp_config()
            attempts = (await self.storage.async_get_attempt_history())["attempts"]
        except Exception:  # noqa: BLE001 - unknown history is unknown, not "off"
            configured, sent = None, None
        else:
            configured, sent = smtp_verified(cfg, attempts), last_report_sent(attempts)
        if not self.running:
            return
        if (configured, sent) != (self.smtp_configured, self.last_sent):
            self.smtp_configured, self.last_sent = configured, sent
            self._notify()

    def async_stop(self):
        self.running = False
        for remove in self._unsubscribers:
            remove()
        self._unsubscribers.clear()
        if self._debouncer is not None:
            self._debouncer.async_cancel()
        if self._unwatch is not None:
            self._unwatch()
        self._watched = self._unwatch = None
        self._listeners.clear()
