"""Behavioral boundaries from the 2.5.1 review; no network or household IO."""
import asyncio
import types
import unittest
from tests.test_composer import composer
from tests.test_energy_snapshot import energy


class PrivacyReviewTests(unittest.TestCase):
    def test_paths_and_documentation(self):
        mask = composer._mask_addresses
        self.assertEqual('/token/***', mask('/token/abcdefghijk'))
        self.assertEqual('/key/***', mask('/key/abc'))
        self.assertEqual('https://<host>/token/***', mask('https://private.example/token/abcdefghijk'))
        self.assertEqual('https://www.home-assistant.io/docs/configuration/', mask('https://www.home-assistant.io/docs/configuration/'))
        self.assertEqual('https://www.home-assistant.io/docs/?x=***', mask('https://www.home-assistant.io/docs/?x=privatevalue'))
        self.assertNotIn('private.home-assistant.io', mask('https://private.home-assistant.io/docs/'))
        self.assertEqual('/docs/configuration/', mask('/docs/configuration/'))

    def test_cut_token_does_not_leak_fragment(self):
        self.assertEqual('', composer.short_message({'message': 'a' * 4100}))
        self.assertEqual('Error', composer.short_message({'message': 'Error ' + 'a' * 4100}))

    def test_truncation_whitespace_boundaries(self):
        for whitespace in (' ', '\t', '\n', '\u2003'):
            with self.subTest(whitespace=repr(whitespace)):
                self.assertEqual('', composer.short_message({'message': whitespace + 'q' * 4100}))
                self.assertEqual('Ready', composer.short_message({'message': 'Ready' + whitespace + 'q' * 4100}))
                self.assertEqual('Ready', composer.short_message({'message': 'Ready' + whitespace * 4091 + 'q' * 10}))
                self.assertEqual('Ready', composer.short_message({'message': 'Ready' + whitespace * 4091 + whitespace + 'q' * 10}))

    def test_secret_folder_must_be_complete_segment(self):
        mask = composer._mask_addresses
        for folder in ('monkey', 'hockey', 'mysecret', 'notoken', 'prewebhook', 'xauth'):
            with self.subTest(folder=folder):
                self.assertEqual(f'/{folder}/plainword', mask(f'/{folder}/plainword'))
        for folder in ('key', 'keys', 'token', 'webhooks', 'AUTH'):
            with self.subTest(folder=folder):
                self.assertEqual(f'/{folder}/***', mask(f'/{folder}/plainword'))

    def test_unknown_missing_reason_is_honest_in_both_languages(self):
        row = {'id': 'missing', 'timestamp': 2, 'count': 1, 'name': 'demo', 'level': 'ERROR'}
        for lang, phrase in [('en', 'reason is unknown'), ('pl', 'przyczyna jest nieznana')]:
            msg = composer.group_history_problems([row], {}, lang, lambda *_: 'unknown')[0]['message'][0]
            self.assertIn(phrase, msg)


class ShutdownReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_unloaded_reader_retains_stop_listener_until_read_finishes(self):
        callbacks = []
        def listen(_event, cb):
            callbacks.append(cb)
            return lambda: callbacks.remove(cb)
        hass = types.SimpleNamespace(data={}, bus=types.SimpleNamespace(async_listen_once=listen), is_stopping=False)
        old = energy.EnergySnapshotCoordinator(hass, object())
        started, release = asyncio.Event(), asyncio.Event()
        async def read():
            started.set()
            await release.wait()
        old._async_run_tick = read
        old._stop_unsub = listen('homeassistant_stop', old._async_ha_stop)
        tick = asyncio.create_task(old._async_tick(None))
        await started.wait()
        old.async_stop()  # unload; replacement may now be created
        replacement = energy.EnergySnapshotCoordinator(hass, object())
        self.assertEqual(1, len(callbacks))
        callback = callbacks.pop()  # async_listen_once removes itself on delivery
        stop = asyncio.create_task(callback(None))
        await asyncio.sleep(0)
        self.assertFalse(stop.done())
        release.set()
        await asyncio.wait_for(asyncio.gather(tick, stop), 1)
        replacement.async_stop()

    async def test_unload_removes_listener_after_reader_finishes_without_stop(self):
        callbacks = []
        hass = types.SimpleNamespace(data={}, is_stopping=False)
        old = energy.EnergySnapshotCoordinator(hass, object())
        started, release = asyncio.Event(), asyncio.Event()
        async def read():
            started.set()
            await release.wait()
        old._async_run_tick = read
        callbacks.append(1)
        old._stop_unsub = lambda: callbacks.pop()
        tick = asyncio.create_task(old._async_tick(None))
        await started.wait()
        old.async_stop()
        release.set()
        await asyncio.wait_for(tick, 1)
        self.assertEqual([], callbacks)

class HistoryOverflowReviewTests(unittest.TestCase):
    def test_forgotten_empty_entry_has_unknown_reason(self):
        import importlib.util
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from tests.test_energy_snapshot import PACKAGE, ROOT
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
        event.async_track_time_interval = lambda *a: None
        storage = types.ModuleType(PACKAGE + '.storage')
        storage._ConfirmedStore = lambda *a, **k: object()
        modules = {'homeassistant': home, 'homeassistant.components': components,
                   'homeassistant.components.system_log': system_log, 'homeassistant.const': const,
                   'homeassistant.core': core, 'homeassistant.helpers': helpers,
                   'homeassistant.helpers.event': event, PACKAGE + '.storage': storage}
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(PACKAGE + '.log_history_review', ROOT / 'log_history.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            hass = types.SimpleNamespace(data={}, loop=types.SimpleNamespace(call_soon_threadsafe=lambda *_: None))
            history = mod.LogHistory(hass)
            history._memory.started = 1
            first = {'name': 'first', 'level': 'ERROR', 'message': '', 'timestamp': 2}
            with patch.object(mod, 'MAX_WITHOUT_TEXT', 1):
                history.capture(first)
                history.capture({**first, 'name': 'second'})
            reason = history.missing_text(mod.fingerprint(first), 2)
            self.assertEqual('unknown', reason)
            for lang, phrase in [('en', 'reason is unknown'), ('pl', 'przyczyna jest nieznana')]:
                row = {'id': mod.fingerprint(first), 'timestamp': 2, 'count': 1, 'name': 'first', 'level': 'ERROR'}
                self.assertIn(phrase, composer.group_history_problems([row], {}, lang, history.missing_text)[0]['message'][0])
