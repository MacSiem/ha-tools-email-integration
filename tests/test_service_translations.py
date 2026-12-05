"""Every action has EN/PL names, descriptions and field labels; YAML has no inline text."""
import ast
import json
import pathlib
import re
import unittest

try:  # CI installs PyYAML; Home Assistant ships it.
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMPONENT = ROOT / 'custom_components/ha_tools_email'


def _registered_services():
    names = set()
    for node in ast.walk(ast.parse((COMPONENT / '__init__.py').read_text())):
        if isinstance(node, ast.Call) and getattr(node.func, 'id', None) in (
                'async_register_admin_service', '_register_admin_response_service'):
            if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant):
                names.add(node.args[2].value)
    return names


class ServiceTranslationsTest(unittest.TestCase):
    def setUp(self):
        if yaml is None:
            self.skipTest('PyYAML is required to read services.yaml')
        self.yaml = yaml.safe_load((COMPONENT / 'services.yaml').read_text())

    def test_services_yaml_matches_registered_services(self):
        self.assertEqual(_registered_services(), set(self.yaml))
        self.assertIn('send_log_digest', self.yaml)

    def test_services_yaml_has_no_inline_names_or_descriptions(self):
        for service, spec in self.yaml.items():
            spec = spec or {}
            self.assertFalse({'name', 'description'} & set(spec), service)
            for field, field_spec in (spec.get('fields') or {}).items():
                self.assertFalse({'name', 'description'} & set(field_spec or {}), f'{service}.{field}')

    def test_every_service_and_field_is_translated_in_en_and_pl(self):
        for lang in ('en', 'pl'):
            services = json.loads((COMPONENT / 'translations' / f'{lang}.json').read_text())['services']
            self.assertEqual(set(self.yaml), set(services), lang)
            for service, spec in self.yaml.items():
                text = services[service]
                self.assertTrue(text['name'].strip() and text['description'].strip(), f'{lang}:{service}')
                fields = set((spec or {}).get('fields') or {})
                self.assertEqual(fields, set(text.get('fields', {})), f'{lang}:{service}')
                for field in fields:
                    label = text['fields'][field]
                    self.assertTrue(label['name'].strip() and label['description'].strip(),
                                    f'{lang}:{service}.{field}')

    def test_polish_translations_are_not_english_copies(self):
        en = json.loads((COMPONENT / 'translations/en.json').read_text())['services']
        pl = json.loads((COMPONENT / 'translations/pl.json').read_text())['services']
        for service in en:
            self.assertNotEqual(en[service]['name'], pl[service]['name'], service)


class VersionConsistencyTest(unittest.TestCase):
    def test_manifest_const_and_changelog_agree(self):
        manifest = json.loads((COMPONENT / 'manifest.json').read_text())['version']
        const = re.search(r'^VERSION = "([^"]+)"', (COMPONENT / 'const.py').read_text(), re.M).group(1)
        self.assertEqual(manifest, const)
        changelog = (ROOT / 'CHANGELOG.md').read_text()
        first = re.search(r'^## (\S+)', changelog, re.M).group(1)
        self.assertEqual(manifest, first)
        # Only the newest entry may be unreleased.
        self.assertLessEqual(changelog.count('(Unreleased)'), 1)
        unreleased = re.findall(r'^## (\S+) \(Unreleased\)', changelog, re.M)
        self.assertIn(unreleased, ([], [manifest]))


if __name__ == '__main__':
    unittest.main()


class SelectOptionTranslationTests(unittest.TestCase):
    def test_every_select_option_has_en_and_pl_labels(self):
        import yaml
        root = pathlib.Path(__file__).resolve().parents[1] / 'custom_components' / 'ha_tools_email'
        services = yaml.safe_load((root / 'services.yaml').read_text(encoding='utf-8'))
        selects = [field['selector']['select'] for service in services.values() if service
                   for field in (service.get('fields') or {}).values() if 'select' in field.get('selector', {})]
        self.assertTrue(selects)
        for lang in ('en', 'pl'):
            labels = json.loads((root / 'translations' / f'{lang}.json').read_text(encoding='utf-8'))['selector']
            for select in selects:
                key = select.get('translation_key')
                self.assertTrue(key, select)
                for option in select['options']:
                    self.assertTrue(labels[key]['options'].get(option), (lang, key, option))
            self.assertIn('{address}', json.loads((root / 'translations' / f'{lang}.json').read_text(encoding='utf-8'))['exceptions']['invalid_recipient']['message'])
