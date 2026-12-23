"""2.5.1: settings are never replaced by an empty file, and a removed integration forgets the password."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store, get_internal_store_manager
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_tools_email.const import DATA_STORAGE, DOMAIN, STORAGE_KEY
from tests_ha.test_ha_runtime import SMTP_FORM, _setup

pytestmark = pytest.mark.asyncio
LOG_KEY = "ha_tools_email.log_history"
SETTINGS = {"smtp_config": {**SMTP_FORM, "password": "CANARY-stored"}, "tariff_revision": 7,
            "schedules": [{"id": "a", "kind": "log_digest", "cadence": "daily", "time": "07:30",
                           "recipients": ["x@example.invalid"], "enabled": True}]}
# The test harness replaces these for every test; here the real files matter.
REAL_STORE = {name: getattr(Store, name) for name in ("_async_load", "_async_write_data", "async_remove")}


@pytest.fixture
def folder(hass, tmp_path):
    """A real .storage folder; HA's own listing of it is made before the test writes a file."""
    hass.config.config_dir = str(tmp_path)
    (tmp_path / ".storage").mkdir()
    with patch.multiple(Store, **REAL_STORE):
        yield tmp_path / ".storage"


def _write(folder: Path, key, data):
    (folder / key).write_text(json.dumps({"version": 1, "minor_version": 1, "key": key, "data": data}))


async def _add(hass):
    entry = MockConfigEntry(domain=DOMAIN, title="HA Tools Email", unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry, hass.data[DOMAIN][DATA_STORAGE]


async def test_file_restored_while_ha_runs_is_read_not_replaced(hass, folder):
    await get_internal_store_manager(hass).async_initialize()
    _write(folder, STORAGE_KEY, SETTINGS)
    _, storage = await _add(hass)
    assert (await storage.async_get_smtp_config())["password"] == "CANARY-stored"
    await storage.async_set_last_fired("a", "daily:2026-12-23", "2026-12-23T07:30:00+01:00")
    stored = json.loads((folder / STORAGE_KEY).read_text())["data"]
    assert (stored["tariff_revision"], [row["id"] for row in stored["schedules"]]) == (7, ["a"])


@pytest.mark.parametrize(("key", "data"), [
    (STORAGE_KEY, ["CANARY-stored"]), (STORAGE_KEY, "CANARY-stored"),
    (LOG_KEY, ["CANARY-stored"]), (LOG_KEY, {"schema": 9, "CANARY-stored": 1}),
    (LOG_KEY, {"schema": 1, "hours": {"x": {"CANARY-stored": 1}}, "coverage": []}),
    (LOG_KEY, {"schema": 1, "hours": {}, "coverage": ["CANARY-stored"]})])
async def test_unexpected_content_is_kept_as_a_copy(hass, folder, caplog, key, data):
    _write(folder, key, data)
    original = (folder / key).read_text()
    with caplog.at_level(logging.ERROR):
        _, storage = await _add(hass)
    await storage.async_set_last_fired("a", "daily:2026-12-23", "2026-12-23T07:30:00+01:00")
    copies = list(folder.glob(f"{key}.corrupt.*"))
    assert [row.read_text() for row in copies] == [original]
    assert copies[0].name in caplog.text and "CANARY" not in caplog.text


async def test_missing_files_start_clean_without_copies(hass, folder, caplog):
    with caplog.at_level(logging.ERROR):
        _, storage = await _add(hass)
    assert (await storage.async_get_smtp_config())["server"] == ""
    assert not list(folder.glob("*.corrupt.*")) and "unexpected content" not in caplog.text


async def test_removing_the_integration_erases_only_the_password(hass, folder):
    _write(folder, STORAGE_KEY, SETTINGS)
    entry, _ = await _add(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "smtp_password_in_history") is not None
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "CANARY-stored" not in "".join(
        path.read_text() for path in folder.iterdir() if path.name.startswith(DOMAIN))
    assert [key for key in issues.issues if key[0] == DOMAIN] == []
    stored = json.loads((folder / STORAGE_KEY).read_text())["data"]
    assert (stored["smtp_config"]["server"], stored["tariff_revision"], len(stored["schedules"])) == (
        SMTP_FORM["server"], 7, 1)
    _, storage = await _add(hass)
    assert (await storage.async_get_smtp_config())["password"] == ""
    assert [row["id"] for row in await storage.async_list_schedules()] == ["a"]


async def test_removal_keeps_a_secrets_reference(hass, hass_storage):
    entry, _ = await _setup(hass, {"smtp_config": {**SMTP_FORM, "password": "!secret smtp"}, "schedules": []},
                            hass_storage)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[STORAGE_KEY]["data"]["smtp_config"]["password"] == "!secret smtp"


@pytest.mark.parametrize("damaged_now", [False, True])
async def test_removal_erases_the_password_from_copies_of_the_settings(hass, folder, damaged_now):
    _write(folder, STORAGE_KEY, ["CANARY-stored"] if damaged_now else
           {**SETTINGS, "smtp_config": {**SMTP_FORM, "password": "!secret smtp"}})
    (folder / f"{STORAGE_KEY}.corrupt.2026-12-01T10:00:00+00:00").write_text('{"password": "CANARY-stored"')
    for other in ("other_tool.storage.corrupt.2026-12-01T10:00:00+00:00", f"{LOG_KEY}.corrupt.2026-12-01",
                  f"{STORAGE_KEY}_backup"):
        (folder / other).write_text("not ours to delete")
    entry, _ = await _add(hass)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not list(folder.glob(f"{STORAGE_KEY}.corrupt.*"))
    assert "CANARY-stored" not in "".join(path.read_text() for path in folder.iterdir())
    assert sum(path.read_text() == "not ours to delete" for path in folder.iterdir()) == 3
    if not damaged_now:
        assert json.loads((folder / STORAGE_KEY).read_text())["data"]["smtp_config"]["password"] == "!secret smtp"
