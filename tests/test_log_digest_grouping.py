"""Log Digest: identical problems are grouped with first/last time; IP addresses are masked."""
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_composer import composer as c

NOW = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)


def _row(ip, minutes_ago, count=1, level='ERROR', name='homeassistant.components.synthetic'):
    stamp = (NOW - timedelta(minutes=minutes_ago)).timestamp()
    return {'level': level, 'name': name, 'source': ['synthetic.py', 10], 'count': count,
            'timestamp': stamp, 'first_occurred': stamp,
            'message': [f'Connection to {ip} timed out after 10 s']}


class LogDigestGroupingTest(unittest.TestCase):
    def build(self, rows, language='en'):
        return c.build_log_digest_payload(rows, cadence='daily', now=NOW,
                                          presentation=c._presentation(language, 'Europe/Warsaw'))

    def test_identical_entries_are_grouped_with_count_first_and_last(self):
        rows = [_row('192.168.1.23', 600, count=2), _row('192.168.1.57', 300), _row('192.168.4.9', 30, count=3)]
        payload = self.build(rows)
        summary = payload['summary']
        self.assertEqual(1, summary['unique_problems'])
        self.assertEqual(6, summary['total'])
        entry = summary['recent_errors'][0]
        self.assertEqual(NOW - timedelta(minutes=600), entry['_first_seen'])
        self.assertEqual(NOW - timedelta(minutes=30), entry['_last_seen'])
        for part in ('html', 'body'):
            # Europe/Warsaw: 10:00 and 20:30 local on 2026-12-06.
            self.assertIn('x6 · first 11:00 · last 20:30 (2026-12-06)', payload[part])
        pl = self.build(rows, 'pl')
        self.assertIn('pierwsze 11:00 · ostatnie 20:30', pl['html'])

    def test_retained_first_occurred_is_the_first_time(self):
        row = _row('10.0.0.1', 5, count=4)
        row['first_occurred'] = (NOW - timedelta(days=2, minutes=5)).timestamp()
        payload = self.build([row])
        self.assertIn('first 2026-12-04 20:55 · last 2026-12-06 20:55', payload['body'])

    def test_ipv4_and_ipv6_addresses_are_masked_in_html_and_text(self):
        rows = [_row('192.168.1.23', 10),
                {**_row('x', 20, level='WARNING', name='homeassistant.components.ipv6'),
                 'message': ['Peer [fe80::1c2b:3cff:fe4d:5e6f%eth0]:8123 and 2001:db8:85a3::8a2e:370:7334 refused; '
                             'mapped ::ffff:10.1.2.3 seen at 12:34:56 on aa:bb:cc:dd:ee:ff']}]
        payload = self.build(rows)
        for part in ('html', 'body'):
            text = payload[part]
            for raw in ('192.168.1.23', 'fe80::1c2b', '5e6f', '2001:db8:85a3', '7334', '10.1.2.3'):
                self.assertNotIn(raw, text)
            self.assertIn('192.168.x.x', text)
            self.assertIn('[fe80:x:x:x]:8123', text)
            self.assertIn('2001:x:x:x', text)
            # Times and hardware identifiers are not addresses and stay readable.
            self.assertIn('12:34:56', text)
        self.assertEqual('Connection to 192.168.x.x timed out after 10 s',
                         payload['summary']['recent_errors'][0]['_message'])

    def test_masking_leaves_versions_and_out_of_range_numbers(self):
        self.assertEqual('HA 2026.12.0 and 999.1.1.1', c._mask_addresses('HA 2026.12.0 and 999.1.1.1'))
        self.assertEqual('host 8.8.x.x:53', c._mask_addresses('host 8.8.8.8:53'))

    def test_different_problems_stay_separate(self):
        rows = [_row('192.168.1.23', 10), _row('192.168.1.24', 10, level='WARNING')]
        self.assertEqual(2, self.build(rows)['summary']['unique_problems'])


if __name__ == '__main__':
    unittest.main()
