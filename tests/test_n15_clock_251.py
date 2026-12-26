"""History reason when the wall clock changes during one HA run."""
import importlib.util
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_composer import composer
from tests.test_energy_snapshot import PACKAGE, ROOT


class ClockRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_forgotten_entry_after_clock_rollback_has_unknown_reason(self):
        home = types.ModuleType('homeassistant')
        components = types.ModuleType('homeassistant.components')
        system_log = types.ModuleType('homeassistant.components.system_log')
        system_log.LogEntry = object
        const = types.ModuleType('homeassistant.const')
        const.EVENT_HOMEASSISTANT_FINAL_WRITE = 'final_write'
        core = types.ModuleType('homeassistant.core')
        core.CoreState = object
        core.callback = lambda f: f
        helpers = types.ModuleType('homeassistant.helpers')
        event = types.ModuleType('homeassistant.helpers.event')
        event.async_track_time_interval = lambda *a: lambda: None
        storage = types.ModuleType(PACKAGE + '.storage')
        storage._ConfirmedStore = lambda *a, **k: types.SimpleNamespace(async_load=AsyncMock(return_value=None))
        modules = {'homeassistant': home, 'homeassistant.components': components,
                   'homeassistant.components.system_log': system_log, 'homeassistant.const': const,
                   'homeassistant.core': core, 'homeassistant.helpers': helpers,
                   'homeassistant.helpers.event': event, PACKAGE + '.storage': storage}
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(PACKAGE + '.log_history_clock', ROOT / 'log_history.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            clock = types.SimpleNamespace(now=lambda tz: types.SimpleNamespace(timestamp=lambda: 100.0))
            source = types.SimpleNamespace(paths_re=None)
            hass = types.SimpleNamespace(data={'system_log': source},
                bus=types.SimpleNamespace(async_listen_once=lambda *a: lambda: None),
                loop=types.SimpleNamespace(call_soon_threadsafe=lambda *_: None))
            history = mod.LogHistory(hass)
            with patch.object(mod, 'datetime', clock), patch.object(mod.logging.root, 'addHandler'):
                await history.async_start()
            self.assertEqual(100.0, history._memory.started)
            self.assertEqual('restart', history.missing_text('old-untracked', 80.0))
            entry = {'name': 'after-clock-rollback', 'level': 'ERROR', 'message': '', 'timestamp': 90.0}
            with patch.object(mod, 'MAX_WITHOUT_TEXT', 1):
                history.capture(entry)
                history.capture({**entry, 'name': 'evicts-first', 'timestamp': 91.0})
            self.assertEqual('empty', history.missing_text(mod.fingerprint({**entry, 'name': 'evicts-first'}), 91.0))
            key = mod.fingerprint(entry)
            self.assertEqual('unknown', history.missing_text(key, 90.0))
            row = {'id': key, 'timestamp': 90.0, 'count': 1, 'name': entry['name'], 'level': 'ERROR'}
            for lang, phrase in [('en', 'reason is unknown'), ('pl', 'przyczyna jest nieznana')]:
                self.assertIn(phrase, composer.group_history_problems([row], {}, lang, history.missing_text)[0]['message'][0])
