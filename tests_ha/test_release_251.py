"""2.5.1: small schedule event, paged schedules, not_loaded answers and clean failed setups."""
from __future__ import annotations

import json
import logging
from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.auth.const import GROUP_ID_READ_ONLY
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

import custom_components.ha_tools_email as integration
from custom_components.ha_tools_email.const import DATA_SCHEDULER_UNSUBS, DOMAIN, EVENT_SCHEDULES_CHANGED, STORAGE_KEY
from custom_components.ha_tools_email.energy_source_device import EnergySourceDeviceAssociation
from tests_ha.test_ha_runtime import SMTP_FORM, _setup

pytestmark = pytest.mark.asyncio

MAX_STATE_ATTRS_BYTES = 16384
MAX_EVENT_DATA_BYTES = 32768


@pytest.fixture(autouse=True)
def no_mail():
    with patch("custom_components.ha_tools_email._send_email", side_effect=AssertionError("SMTP forbidden")), \
         patch("custom_components.ha_tools_email.scheduler.async_send_schedule",
               side_effect=AssertionError("Dispatch forbidden")):
        yield


def _schedule(index, **changes):
    return {"id": f"schedule-{index:03d}", "kind": "log_digest", "cadence": "daily", "time": "03:17",
            "timezone": "Europe/Warsaw", "enabled": True, "label": f"PRIVATE label {index} " + "x" * 60,
            "recipients": [f"person{index}.{n}@private.example" for n in range(3)], **changes}


async def _call(client, command, **data):
    await client.send_json_auto_id({"type": f"{DOMAIN}/{command}", **data})
    return await client.receive_json()


async def test_schedule_event_and_attributes_fit_recorder_limits(hass, hass_storage, recorder_mock,
                                                                 hass_ws_client, caplog):
    await _setup(hass, stored={"schedules": [_schedule(i) for i in range(124)]}, hass_storage=hass_storage)
    client = await hass_ws_client(hass)
    events = async_capture_events(hass, EVENT_SCHEDULES_CHANGED)
    with caplog.at_level(logging.WARNING):
        saved = await _call(client, "set_schedule", schedule=_schedule(124))
        await hass.async_block_till_done()
        await recorder_mock.async_block_till_done()
    assert saved["success"] and len(saved["result"]["schedules"]) == 125
    assert "exceeds maximum size" not in caplog.text
    data = events[0].data
    assert data == {"action": "saved", "count": 125, "revision": data["revision"],
                    "changed_ids": ["schedule-124"], "truncated": False}
    assert len(json.dumps(data)) < 1024 < MAX_EVENT_DATA_BYTES
    for state in hass.states.async_all():
        attributes = json.dumps(dict(state.attributes), default=str)
        assert len(attributes.encode()) <= MAX_STATE_ATTRS_BYTES, state.entity_id
        assert "private.example" not in attributes, state.entity_id


async def test_schedule_event_revision_deletion_and_unsafe_ids(hass, hass_storage, hass_ws_client):
    await _setup(hass, stored={"schedules": [_schedule(1)]}, hass_storage=hass_storage)
    client = await hass_ws_client(hass)
    events = async_capture_events(hass, EVENT_SCHEDULES_CHANGED)
    assert (await _call(client, "set_schedule", schedule=_schedule(2, id="person@private.example")))["success"]
    assert (await _call(client, "set_schedule", action="delete", schedule_id="schedule-001"))["success"]
    assert (await _call(client, "set_schedule", action="delete", schedule_id="schedule-001"))["success"]
    await hass.async_block_till_done()
    saved, deleted, absent = (event.data for event in events)
    assert (saved["action"], saved["count"], saved["changed_ids"], saved["truncated"]) == ("saved", 2, [], True)
    assert (deleted["action"], deleted["count"], deleted["changed_ids"]) == ("deleted", 1, ["schedule-001"])
    assert deleted["revision"] == saved["revision"] + 1 == absent["revision"]
    assert absent["changed_ids"] == []
    assert "@" not in json.dumps([saved, deleted, absent])


async def test_schedule_list_pages_only_on_request(hass, hass_storage, hass_ws_client):
    await _setup(hass, stored={"schedules": [_schedule(i) for i in range(5)]}, hass_storage=hass_storage)
    client = await hass_ws_client(hass)
    whole = (await _call(client, "list_schedules"))["result"]
    assert set(whole) == {"schedules"} and len(whole["schedules"]) == 5
    rows, offset, pages = [], 0, []
    while offset is not None:
        page = (await _call(client, "list_schedules", offset=offset, limit=2))["result"]
        pages.append({key: value for key, value in page.items() if key != "schedules"})
        rows, offset = rows + page["schedules"], page["next_offset"]
    assert [row["id"] for row in rows] == [row["id"] for row in whole["schedules"]]
    assert set(rows[0]) == set(whole["schedules"][0])
    revision = pages[0]["revision"]
    assert pages == [{"total": 5, "offset": at, "limit": 2, "next_offset": following, "revision": revision}
                     for at, following in ((0, 2), (2, 4), (4, None))]
    tail = (await _call(client, "list_schedules", offset=3))["result"]
    assert (len(tail["schedules"]), tail["limit"], tail["next_offset"]) == (2, None, None)
    beyond = (await _call(client, "list_schedules", offset=9, limit=2))["result"]
    assert (beyond["schedules"], beyond["total"], beyond["next_offset"]) == ([], 5, None)
    for wrong in ({"limit": 0}, {"offset": -1}, {"limit": 501}):
        assert (await _call(client, "list_schedules", **wrong))["error"]["code"] == "invalid_format"
    await _call(client, "set_schedule", schedule=_schedule(1, time="04:00"))
    assert (await _call(client, "list_schedules", limit=1))["result"]["revision"] > revision


SERVICES = {
    "send": {"to": "a@example.invalid", "subject": "s", "body": "b"}, "test": {},
    "save_config": {key: value for key, value in SMTP_FORM.items()},
    "get_config": {}, "list_secrets": {}, "send_energy_report": {}, "send_log_digest": {},
    "send_now": {"schedule_id": "schedule-001"},
}
RESPONSE = {"get_config", "list_secrets"}
# command -> (request, error code). Codes other than not_loaded are the ones released cards recognise.
ADMIN_COMMANDS = {
    "get_config": ({}, "not_loaded"), "list_schedules": ({}, "not_loaded"),
    "set_schedule": ({"action": "delete", "schedule_id": "schedule-001"}, "not_loaded"),
    "send_now": ({"kind": "log_digest", "cadence": "daily"}, "not_loaded"),
    "preview_energy_report": ({"cadence": "daily"}, "not_loaded"),
    "preview_log_digest": ({"cadence": "daily"}, "not_loaded"),
    "get_attempt_history": ({}, "not_loaded"),
    "get_report_status": ({"purpose": "energy_report"}, "not_loaded"),
    "list_delivery_targets": ({}, "not_loaded"),
    "get_feature_access": ({}, "feature_access_read_failed"),
    "set_feature_access": ({"policy": {"schema": 1, "features": {}}, "expected_revision": 1}, "not_loaded"),
    "set_tariff": ({"profile": None, "expected_revision": 0}, "not_loaded"),
    "set_tariff_profile": ({"profile": {}, "expected_revision": 0}, "not_loaded"),
    "preview_tariff_book": ({"book": {}, "expected_revision": 0}, "not_loaded"),
    "set_tariff_book": ({"book": {}, "expected_revision": 0}, "not_loaded"),
    "energy_statistics_status": ({}, "not_loaded"), "energy_statistics_prepare": ({}, "not_loaded"),
    "energy_statistics_disable": ({"expected_revision": 0}, "not_loaded"),
}
FEATURE_COMMANDS = {
    "energy_report": ({"representation": "model"}, "energy_report_unavailable"),
    "energy_snapshot": ({}, "not_loaded"), "get_tariff": ({}, "not_loaded"),
    "get_tariff_book": ({}, "not_loaded"), "get_tariff_profile": ({}, "not_loaded"),
}
HOUSEHOLD_COMMANDS = {
    "energy_analysis": ({}, "energy_analysis_unavailable"), "energy_patterns": ({"days": 7}, "not_loaded"),
    "feature_capabilities": ({}, "feature_access_read_failed"),
    "subscribe_analysis_updates": ({}, "analysis_subscription_unavailable"),
}
ALL_COMMANDS = {**ADMIN_COMMANDS, **FEATURE_COMMANDS, **HOUSEHOLD_COMMANDS}


async def _service(hass, name, context=None):
    return await hass.services.async_call(DOMAIN, name, SERVICES[name], blocking=True, context=context,
                                          return_response=name in RESPONSE)


async def _assert_not_loaded(hass, client):
    for name in SERVICES:
        with pytest.raises(ServiceValidationError) as caught:
            await _service(hass, name)
        assert (caught.value.translation_domain, caught.value.translation_key) == (DOMAIN, "not_loaded"), name
    for name, (data, code) in ALL_COMMANDS.items():
        error = (await _call(client, name, **data))["error"]
        assert (name, error["code"]) == (name, code), error
        assert (error["translation_domain"], error["translation_key"]) == (DOMAIN, "not_loaded"), name


@pytest.mark.parametrize("state", ["unloaded", "never_added"])
async def test_not_loaded_answer_comes_after_the_permission_check(
        hass, hass_storage, hass_ws_client, hass_read_only_access_token, state):
    admin_only = {"schema": 1, "features": {feature: {"read": {"mode": "admin"}}
                                            for feature in ("energy_analysis", "energy_tariff")}}
    entry, _storage = await _setup(hass, stored={"schedules": [_schedule(1)]}, hass_storage=hass_storage)
    client = await hass_ws_client(hass)
    changed = await _call(client, "set_feature_access", policy=admin_only, expected_revision=0)
    assert changed["success"], changed
    await hass.async_block_till_done()
    if state == "unloaded":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    await _assert_not_loaded(hass, client)
    household = await hass_ws_client(hass, hass_read_only_access_token)
    for name, (data, _code) in {**ADMIN_COMMANDS, **FEATURE_COMMANDS}.items():
        assert (name, (await _call(household, name, **data))["error"]["code"]) == (name, "unauthorized")
    user = await hass.auth.async_create_user("Fixture readonly", group_ids=[GROUP_ID_READ_ONLY])
    for name in SERVICES:
        with pytest.raises(Unauthorized):
            await _service(hass, name, Context(user_id=user.id))


async def test_component_without_an_entry_registers_everything(hass, hass_ws_client):
    assert await async_setup_component(hass, DOMAIN, {})
    await _assert_not_loaded(hass, await hass_ws_client(hass))
    assert not hass.data[DOMAIN].get(DATA_SCHEDULER_UNSUBS)
    for language, expected in (("en", "HA Tools Email is not loaded."),
                               ("pl", "Integracja HA Tools Email nie jest załadowana.")):
        strings = await async_get_translations(hass, language, "exceptions", [DOMAIN])
        assert strings[f"component.{DOMAIN}.exceptions.not_loaded.message"].startswith(expected)


def _failing(hass, stage):
    """Make one setup step fail after everything before it has really happened."""
    error = RuntimeError(f"synthetic {stage} failure")
    if stage == "platforms":
        forward = hass.config_entries.async_forward_entry_setups

        async def partial(entry, platforms):
            await forward(entry, list(platforms)[:2])
            raise error
        return patch.object(hass.config_entries, "async_forward_entry_setups", partial)
    if stage == "association":
        return patch.object(EnergySourceDeviceAssociation, "async_start", side_effect=error)
    start = integration.async_start_scheduler

    async def armed(*args):
        await start(*args)
        if hass.data[DOMAIN].get("energy_analysis") is not None:
            raise error
    return patch.object(integration, "async_start_scheduler", armed)


@pytest.mark.parametrize("stage", ["platforms", "association", "scheduler"])
async def test_failed_setup_leaves_nothing_running_and_keeps_data(hass, hass_storage, hass_ws_client, stage):
    stored = {"smtp_config": {**SMTP_FORM, "password": "KEEP"}, "schedules": [_schedule(1)]}
    hass_storage[STORAGE_KEY] = {"version": 1, "minor_version": 1, "key": STORAGE_KEY, "data": deepcopy(stored)}
    assert await async_setup_component(hass, DOMAIN, {})
    client = await hass_ws_client(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="HA Tools Email", unique_id=DOMAIN)
    entry.add_to_hass(hass)
    await hass.async_block_till_done()
    listeners = dict(hass.bus.async_listeners())
    with _failing(hass, stage):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not hass.data[DOMAIN].get(DATA_SCHEDULER_UNSUBS)
    own = {row.entity_id for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert [entity_id for entity_id in own
            if (state := hass.states.get(entity_id)) is not None and state.state != "unavailable"] == []
    after = hass.bus.async_listeners()
    extra = {name: count - listeners.get(name, 0) for name, count in after.items() if count > listeners.get(name, 0)}
    assert {name for name in extra if DOMAIN in name or name in ("energy_updated", "system_log_event")} == set(), extra
    await _assert_not_loaded(hass, client)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(hass.data[DOMAIN][DATA_SCHEDULER_UNSUBS]) == 1
    listed = (await _call(client, "list_schedules"))["result"]["schedules"]
    assert [row["id"] for row in listed] == ["schedule-001"]
    assert (await hass.data[DOMAIN]["storage"].async_get_smtp_config())["password"] == "KEEP"

    def listening():
        # Core's Store listens for the final write only while a delayed save is pending.
        return {name: count for name, count in hass.bus.async_listeners().items()
                if name != "homeassistant_final_write"}
    loaded = listening()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert listening() == loaded
