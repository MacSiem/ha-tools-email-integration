"""2.5.1: pricing an interval checks rule boundaries only, with the same answer as every minute."""
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import random
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'ha_tools_email'
package = types.ModuleType('_tariff_checkpoints_package')
package.__path__ = [str(ROOT)]
with patch.dict(sys.modules, {package.__name__: package}):
    spec = importlib.util.spec_from_file_location(package.__name__ + '.tariff', ROOT / 'tariff.py')
    engine = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = engine
    spec.loader.exec_module(engine)

HOUR = 3600000


def ms(*parts):
    return int(datetime(*parts, tzinfo=timezone.utc).timestamp() * 1000)


def every_minute(tariff, row):
    """The 2.5.0 algorithm: look at each minute of the interval."""
    start, end = row['from'], row['to']
    first = tariff.rate_at(start)
    if not first['available']:
        return first['reason']
    zones = {first['zone']}
    stamps = {end - 1, *range((start // 60000 + 1) * 60000, end, 60000),
              *(point for point in tariff._boundaries if start < point < end)}
    for stamp in sorted(stamps):
        rate = tariff.rate_at(stamp)
        if not rate['available']:
            return rate['reason']
        if (rate['energyRate'], rate['variableRate']) != (first['energyRate'], first['variableRate']):
            return 'mixed_rate_bucket'
        zones.add(rate['zone'])
    return first['energyRate'], first['variableRate'], sorted(zones)


def answer(result):
    return (result['energyRate'], result['variableRate'], result['zones']) if result['available'] else result['reason']


def profile(timezone_name='Europe/Warsaw', rules=(('cheap', '22:00', '06:00'),), **changes):
    return {'schema': 1, 'currency': 'PLN', 'priceBasis': 'gross', 'timezone': timezone_name,
            'clock': {'mode': 'civil'}, 'defaultZone': 'day',
            'zones': [{'id': 'day', 'energyRate': 1.1, 'variableRate': .3},
                      {'id': 'cheap', 'energyRate': .5, 'variableRate': .1},
                      {'id': 'cheap_too', 'energyRate': .5, 'variableRate': .1}],
            'rules': [{'zone': zone, 'intervals': [{'from': a, 'to': b}]} for zone, a, b in rules], **changes}


class TariffCheckpoints(unittest.TestCase):
    def compare(self, value, start, hours, lengths=(HOUR, HOUR // 2, 5 * 60000, 24 * HOUR), offsets=(0, 90000)):
        tariff = engine.EnergyTariff(value)
        self.assertEqual([], tariff.errors)
        seen = set()
        for hour in range(hours):
            for offset in offsets:
                for length in lengths:
                    row = {'from': start + hour * HOUR + offset, 'to': start + hour * HOUR + offset + length, 'kwh': 2}
                    expected, actual = every_minute(tariff, row), answer(tariff.price_bucket(row))
                    self.assertEqual(expected, actual, (value['timezone'], row))
                    seen.add(expected if isinstance(expected, str) else 'priced')
        return seen

    def test_clock_changes_overnight_zones_and_partial_hours(self):
        for zone, days in (('Europe/Warsaw', ((2026, 3, 28), (2026, 10, 24))),
                           ('Australia/Lord_Howe', ((2026, 4, 4), (2026, 10, 3))),
                           ('Asia/Kathmandu', ((2026, 3, 28),))):
            for day in days:
                with self.subTest(zone=zone, day=day):
                    self.assertIn('mixed_rate_bucket', self.compare(profile(zone), ms(*day), 48))

    def test_boundary_inside_the_skipped_hour(self):
        # 02:00-03:00 does not exist on 29 March; 02:30 still separates the neighbours.
        value = profile(rules=(('cheap', '02:30', '06:00'),))
        self.compare(value, ms(2026, 3, 28, 22), 8, lengths=(HOUR, 2 * HOUR, 3 * HOUR))

    def test_dates_validity_fixed_clock_and_dynamic_prices(self):
        base = ms(2026, 10, 24)
        self.compare(profile(exceptions=[{'zone': 'cheap', 'dates': ['2026-10-25'],
                                          'intervals': [{'from': '00:00', 'to': '24:00'}]}]), base, 48)
        self.assertIn('outside_validity', self.compare(profile(validTo='2026-10-25'), base, 60))
        self.compare(profile(clock={'mode': 'fixed', 'offsetMinutes': 60}), base, 48)
        prices = [{'from': base + i * HOUR // 4, 'to': base + (i + 1) * HOUR // 4,
                   'energyRate': (.4, .4, .4, .4, .9)[i // 4 % 5], 'variableRate': .1} for i in range(200) if i != 77]
        self.assertLessEqual({'missing_rate', 'mixed_rate_bucket', 'priced'},
                             self.compare(profile(dynamic={'intervals': prices}), base, 48))

    def test_random_schedules(self):
        source = random.Random(251)
        for _ in range(60):
            rules = []
            for _ in range(source.randint(0, 4)):
                a, b = source.sample(range(0, 1440, source.choice((1, 15, 60))), 2)
                rules.append((source.choice(('day', 'cheap', 'cheap_too')),
                              f'{a // 60:02}:{a % 60:02}', f'{b // 60:02}:{b % 60:02}'))
            value = profile(source.choice(('Europe/Warsaw', 'America/St_Johns', 'UTC')), rules)
            for index, rule in enumerate(value['rules']):
                rule['priority'] = source.choice((0, 0, index))
                if source.random() < .4:
                    rule['weekdays'] = source.sample(range(7), 3)
            start = source.choice((ms(2026, 3, 28), ms(2026, 10, 24), ms(2026, 7, 1))) + source.randrange(24) * HOUR
            self.compare(value, start, 6, lengths=(HOUR, 7 * HOUR))

    def test_one_hour_needs_a_few_lookups_not_sixty(self):
        tariff = engine.EnergyTariff(profile())
        with patch.object(tariff, 'rate_at', wraps=tariff.rate_at) as lookup:
            for hour in range(24):
                tariff.price_bucket({'from': ms(2026, 7, 1, hour), 'to': ms(2026, 7, 1, hour) + HOUR, 'kwh': 1})
        self.assertLessEqual(lookup.call_count, 24 * 4)


if __name__ == '__main__':
    unittest.main()
