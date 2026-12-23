"""Owned native Email metadata lifecycle; no SMTP during refresh."""
import asyncio
import re
from datetime import datetime, timedelta, timezone

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, EVENT_REPORT_STATUS_UPDATED
from .feature_access import feature_access_allowed
from .report_status import PURPOSE_FEATURES
from .scheduler import async_send_now
from .email_entity import schedule_name
from .sending import action_error, async_send_once


class EmailNativeCoordinator:
    def __init__(self, hass, entry, storage):
        self.hass, self.entry, self.storage = hass, entry, storage
        self.data, self.identities = {}, {}
        self.running = False
        self._unsubscribers, self._listeners, self._platforms = [], set(), []
        self._seen = None
        self._task = None
        self._requested = False
        self.report_problem = None
        self.report_outcome = None
        self.report_outcome_unknown = None
        self._report_problem_latched = False
        self._report_problem_timestamp = None

    async def async_start(self):
        self.running = True
        try:
            await self.async_refresh()
        except Exception:
            # Metadata IO/schema failure cannot break existing Energy entities.
            self.data = {}
            self.report_problem = None
        changed = callback(lambda event: self.async_request_refresh())
        self._unsubscribers = [self.hass.bus.async_listen(EVENT_REPORT_STATUS_UPDATED, changed),
            async_track_time_interval(self.hass, changed, timedelta(seconds=30))]

    def register_platform(self, add, factory):
        slot = [add, factory, set()]
        self._platforms.append(slot)
        self._add_new(slot)

    def _add_new(self, slot):
        add, factory, known = slot
        fresh = set(self.data) - known
        if fresh:
            add([entity for key in sorted(fresh) for entity in factory(key)])
            known.update(fresh)

    async def async_allow_device_removal(self, device):
        """HA owns registry deletion. Ordinary schedule deletion preserves identities."""
        if not self.running or len(device.identifiers) != 1 or device.connections:
            return False
        domain, identifier = next(iter(device.identifiers))
        prefix = f'{self.entry.entry_id}_email_'
        if domain != DOMAIN or not identifier.startswith(prefix):
            return False
        key = identifier[len(prefix):]
        if not re.fullmatch(r'[0-9a-f]{64}', key):
            return False
        if not await self.storage.async_schedule_device_is_retired(key):
            return False
        if not self.running:
            return False
        # Re-adding this schedule after explicit device removal must rebuild its entities.
        for _, _, known in self._platforms:
            known.discard(key)
        return True

    def async_add_listener(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def async_request_refresh(self):
        if not self.running:
            return
        self._requested = True
        if self._task is None or self._task.done():
            task = self.hass.async_create_task(self._refresh_loop())
            self._task = task
            def done(finished):
                if self._task is finished:
                    self._task = None
                if not finished.cancelled():
                    finished.exception()
            task.add_done_callback(done)

    async def _refresh_loop(self):
        while self.running and self._requested:
            self._requested = False
            try:
                await self.async_refresh()
            except Exception:
                if self.running:
                    self.data = {}
                    self.report_problem = None
                    self.report_outcome = None
                    self.report_outcome_unknown = None
                    for listener in tuple(self._listeners):
                        listener({})

    async def async_refresh(self):
        bucket = self.hass.data.get(DOMAIN, {})
        zone, generation = self.hass.config.time_zone, bucket.get('schedule_generation')
        consumed = bucket.get('schedule_consumed_periods', {})
        if not isinstance(consumed, dict) or len(consumed) > 128:
            raise ValueError('native_report_context_unavailable')
        consumed = dict(consumed)
        result, token = await self.storage.async_get_report_status(None, now=datetime.now(timezone.utc),
            local_timezone=zone, consumed=consumed, native=True)
        if (not self.running or self.hass.data.get(DOMAIN) is not bucket
                or bucket.get('email_native') is not self or bucket.get('storage') is not self.storage
                or zone != self.hass.config.time_zone or generation != bucket.get('schedule_generation')
                or consumed != bucket.get('schedule_consumed_periods', {})
                or not self.storage.report_status_context_is_current(token)):
            return
        seen = set(result['history_ids']) if result['history_ids'] is not None else None
        fresh = {} if self._seen is None or seen is None else {
            key: sorted((row for row in rows if row['id'] not in self._seen),
                key=lambda row: (datetime.fromisoformat(row['timestamp']), row['id']))
            for key, rows in result['attempts'].items()}
        # Track the complete bounded history, including currently unconfigured
        # schedules, so deletion/re-add never replays old attempts as new events.
        if seen is not None:
            self._seen = seen
        history = bucket.get('log_history')
        if history is not None and any(row['kind'] == 'log_digest' for row in result['schedules'].values()):
            end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            log_rows, coverage = await history.async_query(end - timedelta(hours=24), end)
            for row in result['schedules'].values():
                if row['kind'] != 'log_digest':
                    continue
                row['log_coverage'] = coverage
                if coverage['complete']:
                    row['errors_24h'] = sum(item['count'] for item in log_rows if item['level'] in ('ERROR', 'CRITICAL'))
                    row['warnings_24h'] = sum(item['count'] for item in log_rows if item['level'] == 'WARNING')
        if (not self.running or self.hass.data.get(DOMAIN) is not bucket
                or bucket.get('email_native') is not self or bucket.get('storage') is not self.storage
                or zone != self.hass.config.time_zone or generation != bucket.get('schedule_generation')
                or consumed != bucket.get('schedule_consumed_periods', {})
                or not self.storage.report_status_context_is_current(token)):
            return
        self.data, self.identities = result['schedules'], result['identities']
        # Update only this integration's exact schedule devices; HA preserves
        # name_by_user/area/disabled settings. No source Energy device matches.
        devices = dr.async_get(self.hass)
        own = dr.async_entries_for_config_entry(devices, self.entry.entry_id)
        for key, row in self.data.items():
            identifier = (DOMAIN, f'{self.entry.entry_id}_email_{key}')
            for device in own:
                name = schedule_name(row, self.hass.config.language)
                if identifier in device.identifiers and device.name != name:
                    devices.async_update_device(device.id, name=name)
        # Retire only Energy counters; preserve all other identities and names.
        energy_keys = [key for key, row in self.data.items() if row['kind'] == 'energy_report']
        for key in energy_keys:
            registry = er.async_get(self.hass)
            for field in ('errors_24h', 'warnings_24h'):
                unique_id = f'{self.entry.entry_id}_email_{key}_{field}'
                entity_id = registry.async_get_entity_id('sensor', DOMAIN, unique_id)
                if entity_id:
                    registry.async_remove(entity_id)
        for issue, active in result['repairs'].items():
            if active is True:
                ir.async_create_issue(self.hass, DOMAIN, issue, is_fixable=False,
                    severity=ir.IssueSeverity.WARNING, translation_key=issue)
            elif active is False:
                ir.async_delete_issue(self.hass, DOMAIN, issue)
        self._update_report_problem(result.get('delivery_problem', {}))
        for slot in self._platforms:
            self._add_new(slot)
        for listener in tuple(self._listeners):
            listener(fresh)

    def _update_report_problem(self, facts):
        """Publish only this lifecycle owner's confirmed scalar delivery facts."""
        bucket = self.hass.data.get(DOMAIN, {})
        if (not self.running or bucket.get('email_native') is not self
                or bucket.get('storage') is not self.storage):
            return
        if facts.get('history_ready') is not True:
            self.report_problem = None
            self.report_outcome = None
            self.report_outcome_unknown = None
            return  # Unknown history never deletes a known issue.
        problem = facts.get('problem')
        if type(problem) is not bool:
            # Initial empty history is off. After a known problem, retention or
            # history deletion is not a successful handoff and cannot clear it.
            self.report_problem = self._report_problem_latched
            return
        stamp = facts['at']
        if self._report_problem_timestamp is not None and (stamp < self._report_problem_timestamp
                or self._report_problem_latched and not problem and stamp == self._report_problem_timestamp):
            self.report_problem = self._report_problem_latched
            return  # An older accepted record or same-time batch is not recovery.
        self._report_problem_timestamp = stamp
        self._report_problem_latched = self.report_problem = problem
        self.report_outcome = facts['outcome']
        self.report_outcome_unknown = facts['outcome_unknown']
        issue = 'reports_delivery_problem'
        registry = ir.async_get(self.hass)
        old = registry.async_get_issue(DOMAIN, issue)
        if problem and old is None:
            ir.async_create_issue(self.hass, DOMAIN, issue, is_fixable=False,
                is_persistent=False, severity=ir.IssueSeverity.WARNING,
                translation_key=issue)
        elif not problem and old is not None:
            ir.async_delete_issue(self.hass, DOMAIN, issue)

    def key_for_schedule(self, schedule_id):
        """Entity key of a configured schedule id, or None."""
        if not isinstance(schedule_id, str) or not schedule_id:
            return None
        return next((key for key, sid in self.identities.items()
                     if sid == schedule_id and key in self.data), None)

    async def async_send(self, key, user_id, entity_id=None):
        """Send one configured schedule now.

        ``user_id`` None is an automation or script (HA supplied no user): the
        administrator-only ``send_now`` action admits it like HA's admin
        services, and an Energy report then runs as the automation principal.
        ``entity_id`` None is the action path, where HA has already checked the
        caller; the button press path passes its entity for the control check.
        """
        automation = user_id is None and entity_id is None
        if not automation and (not isinstance(user_id, str) or not user_id):
            raise HomeAssistantError('An authenticated user is required')
        if not automation:
            user = await self.hass.auth.async_get_user(user_id)
            if user is None or not user.is_active:
                raise HomeAssistantError('Email action unavailable', translation_domain=DOMAIN,
                                         translation_key='report_not_available')
        policy = await self.storage.async_get_feature_access()
        bucket = self.hass.data.get(DOMAIN, {})
        sid = self.identities.get(key)
        smtp_revision, schedule_revision = self.storage.current_smtp_revision, self.storage.schedule_revision_of(sid)
        generation = bucket.get('schedule_generation')
        selected = None
        async def guard():
            row = self.data.get(key)
            if (not self.running or bucket is not self.hass.data.get(DOMAIN)
                    or bucket.get('email_native') is not self or bucket.get('storage') is not self.storage
                    or self.storage.current_feature_access_revision != policy['revision']
                    or self.storage.current_smtp_revision != smtp_revision
                    or self.storage.schedule_revision_of(sid) != schedule_revision
                    or generation != bucket.get('schedule_generation')
                    or row is None or self.identities.get(key) != sid):
                raise HomeAssistantError('Email action unavailable', translation_domain=DOMAIN,
                                         translation_key='report_not_available')
            if automation:
                return
            current = await self.hass.auth.async_get_user(user_id)
            if (current is None or current.is_active is not True
                    or (row['kind'] == 'log_digest' and current.is_admin is not True)
                    or (entity_id is not None and not current.permissions.check_entity(entity_id, POLICY_CONTROL))
                    or policy['status'] != 'ready'
                    or not feature_access_allowed(policy['policy'], PURPOSE_FEATURES[row['kind']], 'execute',
                        user_id=user_id, is_active=current.is_active, is_admin=current.is_admin)):
                raise HomeAssistantError('Email action unavailable', translation_domain=DOMAIN,
                                         translation_key='report_not_available')
        await guard()
        selected = await self.storage.async_get_schedule(sid)
        await guard()
        if selected is None or selected.get('kind') != self.data[key]['kind']:
            raise HomeAssistantError('Email schedule unavailable', translation_domain=DOMAIN,
                                     translation_key='report_not_available')
        async def before_send():
            current = await self.storage.async_get_schedule(sid)
            await guard()
            if current != selected:
                raise HomeAssistantError('Email schedule changed', translation_domain=DOMAIN,
                                         translation_key='report_not_available')
        actor = user_id
        if automation and selected['kind'] == 'energy_report':
            service = bucket.get('energy_analysis')
            if service is None:
                raise HomeAssistantError('Email action unavailable', translation_domain=DOMAIN,
                                         translation_key='report_not_available')
            actor = service._automation_actor()
        try:
            # Every caller has passed the checks above; a double tap joins the first send.
            return await async_send_once(bucket, ('schedule', sid, user_id, smtp_revision, schedule_revision),
                lambda: async_send_now(self.hass, kind=selected['kind'], cadence=selected['cadence'],
                    recipients=selected.get('recipients') or [], actor=actor,
                    before_send=before_send, attempt_schedule_id=sid))
        except Exception as error:
            raise action_error(error, 'attempt_unavailable') from None
        finally:
            self.async_request_refresh()

    def async_stop(self):
        # Unload is cleanup, not successful delivery. An old owner cannot erase
        # a replacement owner's issue, including after an awaited refresh.
        current = self.hass.data.get(DOMAIN, {}).get('email_native')
        if current is None or current is self:
            registry = ir.async_get(self.hass)
            if registry.async_get_issue(DOMAIN, 'reports_delivery_problem') is not None:
                ir.async_delete_issue(self.hass, DOMAIN, 'reports_delivery_problem')
        self.report_problem = None
        self.running = False
        for remove in self._unsubscribers:
            remove()
        self._unsubscribers.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._listeners.clear()
        self._platforms.clear()
