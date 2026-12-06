"""Energy Email: headers and an HTML body below Gmail's clipping limit on a realistic day."""
import copy
import email
import email.policy
import importlib.util
import math
import re
import unittest
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

from tests.test_build1_mail_energy import GOLDEN, MAIL

_spec = importlib.util.spec_from_file_location(
    "energy_mail_smtp", Path(__file__).resolve().parents[1] / "custom_components/ha_tools_email/smtp.py")
SMTP = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SMTP)

LIMIT = 100 * 1024  # Gmail clips above ~102 KB; stay clearly below it.


def realistic(points=24, meters=40):
    """Golden day plus one group with 40 included sub-meters (a real installation's shape)."""
    model = copy.deepcopy(GOLDEN['model'])
    if points == 96:
        start = datetime.fromisoformat(model['hourly'][0]['start'])
        rows = []
        for quarter in range(96):
            base = model['hourly'][quarter // 4]
            rows.append({**base, 'start': (start + timedelta(minutes=15 * quarter)).isoformat(), 'hour': quarter // 4,
                         **{key: base[key] / 4 for key in ('kwh', 'prev_kwh', 'recorded_kwh', 'energy_cost', 'cost')
                            if isinstance(base.get(key), (int, float))}})
        model['hourly'] = rows
    group = model['ranking'][-1]
    group['children'] = [{'id': f'sensor.meter_{index}', 'name': f'Gniazdko pomiarowe {index:02d}',
                          'kwh': round(0.4 - index * 0.008, 3), 'share': 0.01, 'cost': round(0.33 - index * 0.006, 3)}
                         for index in range(meters)]
    return model


def render(model, language='pl'):
    return MAIL.render(model, language=language, timezone_name='Europe/Warsaw', hour_cycle='24')


class EnergyMailSizeTest(unittest.TestCase):
    def test_realistic_day_html_is_below_100_kb(self):
        for points in (24, 96):
            for language in ('pl', 'en'):
                with self.subTest(points=points, language=language):
                    html = render(realistic(points), language)['html']
                    self.assertLess(len(html.encode()), LIMIT)
                    self.assertEqual(24, html.count('data-energy-bar='))

    def test_quarter_hour_readings_are_added_up_per_hour(self):
        model = realistic(96)
        hourly = MAIL._hour_groups(model['hourly'], MAIL.ZoneInfo('Europe/Warsaw'))
        self.assertEqual(24, len(hourly))
        for hour, row in enumerate(hourly):
            quarters = model['hourly'][hour * 4:hour * 4 + 4]
            self.assertTrue(math.isclose(row['kwh'], math.fsum(q['kwh'] for q in quarters), abs_tol=1e-9))
        self.assertTrue(math.isclose(math.fsum(r['kwh'] for r in hourly),
                                     math.fsum(q['kwh'] for q in model['hourly']), abs_tol=1e-9))
        self.assertIn('readings within each hour added up', unescape(render(model, 'en')['html']))
        # A missing quarter leaves the hour a gap, never a smaller bar.
        model['hourly'][5]['kwh'] = None
        self.assertIsNone(MAIL._hour_groups(model['hourly'], MAIL.ZoneInfo('Europe/Warsaw'))[1]['kwh'])

    def test_many_included_meters_are_capped_in_html_but_complete_in_text(self):
        result = render(realistic(), 'pl')
        html, text = result['html'], result['text']
        names = [f'Gniazdko pomiarowe {index:02d}' for index in range(40)]
        shown = [name for name in names if name in html]
        self.assertEqual(MAIL.MAX_CHILD_ROWS, len(shown))
        more = re.search(r'data-energy-included-more="(\d+)"', html)
        self.assertEqual(40 - len(shown), int(more.group(1)))
        self.assertIn('pełna lista w wersji tekstowej', unescape(html))
        for name in names:
            self.assertIn(name, text)

    def test_energy_mail_headers_subject_from_and_mime(self):
        result = render(realistic(), 'pl')
        now = datetime(2026, 10, 18, 7, 30, tzinfo=timezone(timedelta(hours=2)))
        message = SMTP.build_message('Dom – Energia <raporty@home.example.org>', ['a@example.org', 'b@example.org'],
                                     result['subject'], result['text'], result['html'], now=now)
        parsed = email.message_from_string(message.as_string(), policy=email.policy.default)
        self.assertEqual(result['subject'], str(parsed['Subject']))
        sender = parsed['From'].addresses[0]
        self.assertEqual(('Dom – Energia', 'raporty@home.example.org'), (sender.display_name, sender.addr_spec))
        self.assertEqual(['a@example.org', 'b@example.org'], [a.addr_spec for a in parsed['To'].addresses])
        self.assertEqual('1.0', str(parsed['MIME-Version']))
        self.assertEqual('multipart/alternative', parsed.get_content_type())
        parts = list(parsed.iter_parts())
        self.assertEqual(['text/plain', 'text/html'], [part.get_content_type() for part in parts])
        self.assertEqual(['utf-8', 'utf-8'], [part.get_content_charset() for part in parts])
        self.assertEqual(result['html'], parts[1].get_content())
        self.assertEqual(now, parsed['Date'].datetime)
        self.assertTrue(str(parsed['Message-ID']).endswith('@home.example.org>'))


if __name__ == '__main__':
    unittest.main()
