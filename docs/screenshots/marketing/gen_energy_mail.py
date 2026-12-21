import importlib, sys, types, json, copy
from pathlib import Path
ROOT = Path(sys.argv[1]); OUT = Path(sys.argv[2])
pkg = types.ModuleType('_mailpkg'); pkg.__path__ = [str(ROOT / 'custom_components/ha_tools_email')]; sys.modules['_mailpkg'] = pkg
MAIL = importlib.import_module('_mailpkg.mail_energy')
raw = (ROOT / 'tests/fixtures/build1/golden-energy-2026-10-17.json').read_text()
raw = raw.replace('2026-10-17T', '2026-12-20T').replace('2026-10-18T', '2026-12-21T').replace('+02:00', '+01:00').replace('Europe/Warsaw', 'Europe/Berlin')
m = json.loads(raw)['model']
K = 0.36  # PLN-like golden rates -> typical EUR household rates (0.22 / 0.34 EUR/kWh)
MONEY = {'energy_cost', 'variable_cost', 'usage_cost', 'fixed_share', 'total_with_fixed', 'effective_rate', 'energy_rate', 'variable_rate', 'rate', 'cost', 'monthly', 'fixed_monthly'}
def scale(o, parent=None):
    if isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, (int, float)) and not isinstance(v, bool) and (k in MONEY or (parent == 'alternatives' and k == 'delta')):
                o[k] = round(v * K, 6)
            else:
                scale(v, k if isinstance(v, list) else parent)
    elif isinstance(o, list):
        for x in o: scale(x, parent)
scale(m)
m['currency'] = 'EUR'
NAMES = {'Pompa ciepła': 'Heat Pump', 'Sprężarka pompy': 'Heat Pump Compressor', 'Bojler': 'Water Heater', 'Zmywarka': 'Dishwasher',
         'Pralka': 'Washing Machine', 'Lodówka': 'Kitchen Fridge', 'TV salon': 'Living Room TV', 'Suszarka na ręczniki': 'Bathroom Towel Rail',
         'Niezmierzone': 'Unmeasured', 'Pozostałe zmierzone': 'Other measured', 'Bez pokoju': 'No room',
         'Kotłownia': 'Utility Room', 'Kuchnia': 'Kitchen', 'Łazienka': 'Bathroom', 'Salon': 'Living Room', 'Parter': 'Ground Floor', 'Piętro': 'First Floor'}
IDS = {'kotlownia': 'utility_room', 'kuchnia': 'kitchen', 'lazienka': 'bathroom', 'salon': 'living_room', 'parter': 'ground_floor', 'pietro': 'first_floor',
       'sensor.pompa_ciepla_energia': 'sensor.heat_pump_energy', 'sensor.pompa_ciepla_sprezarka': 'sensor.heat_pump_compressor_energy',
       'sensor.bojler_energia': 'sensor.water_heater_energy', 'sensor.zmywarka_energia': 'sensor.dishwasher_energy', 'sensor.pralka_energia': 'sensor.washing_machine_energy',
       'sensor.lodowka_energia': 'sensor.kitchen_fridge_energy', 'sensor.tv_salon_energia': 'sensor.living_room_tv_energy', 'sensor.suszarka_reczniki_energia': 'sensor.towel_rail_energy'}
LABELS = {'tania': 'off-peak', 'droga': 'peak', 'piątek, 16 paź': 'Saturday, 19 Dec', 'sobota, 10 paź': 'Sunday, 13 Dec', 'średnia 7 dni': '7-day average',
          'sobota, 17 paź 2026': 'Sunday, 20 Dec 2026', 'opłata stała sieciowa': 'network standing charge', 'opłata abonamentowa': 'metering fee',
          'opłata mocowa': 'capacity charge', 'opłata handlowa': 'supplier fee', 'G12': 'Day/Night', 'G11': 'Single rate'}
def tr(o):
    if isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, str):
                o[k] = NAMES.get(v, IDS.get(v, LABELS.get(v, v)))
            else: tr(v)
    elif isinstance(o, list):
        for x in o: tr(x)
tr(m)
mode = sys.argv[3] if len(sys.argv) > 3 else 'day'
for d in m['devices']: d['children'] = []
for d in m.get('ranking', []): d['children'] = []
if mode == 'week':
    F = 7.12
    def mul(o):
        if isinstance(o, dict):
            for k, v in list(o.items()):
                if isinstance(v, (int, float)) and not isinstance(v, bool) and (k in ('kwh', 'import_kwh', 'measured_kwh', 'unmeasured_kwh', 'energy_cost', 'variable_cost', 'usage_cost', 'cost', 'fixed_share', 'total_with_fixed', 'delta', 'delta_kwh')):
                    o[k] = round(v * F, 4)
                elif k not in ('hourly', 'tariff'): mul(v)
        elif isinstance(o, list):
            for x in o: mul(x)
    mul(m)
    m['period'].update(kind='week', start='2026-12-14T00:00:00+01:00', end='2026-12-21T00:00:00+01:00', hours=168, label='Week 51, 14–20 Dec 2026')
    m['coverage'].update(expected_hours=168, measured_hours=168)
    m['totals']['fixed_share'] = round(m['tariff']['fixed_monthly'] * 7 / 31, 4)
    m['totals']['total_with_fixed'] = round(m['totals']['usage_cost'] + m['totals']['fixed_share'], 4)
    days = [(17.9, 16.4, 0.31), (18.6, 17.8, 0.33), (19.4, 18.1, 0.32), (16.8, 17.5, 0.36), (17.2, 18.9, 0.34), (24.3, 21.7, 0.38), (19.4, 19.1, 0.33)]
    total = sum(d[0] for d in days)
    m['daily'] = [{'start': f'2026-12-{14+i:02d}T00:00:00+01:00', 'kwh': k, 'prev_kwh': pk, 'zones': [{'id': 'cheap', 'kwh': round(k*c, 2)}, {'id': 'exp', 'kwh': round(k*(1-c), 2)}]} for i, (k, pk, c) in enumerate(days)]
    prev = sum(d[1] for d in days)
    m['comparisons'] = [
        {'key': 'previous_week', 'label': 'previous week', 'kwh': round(prev, 2), 'delta_kwh': round(m['totals']['import_kwh'] - prev, 2), 'delta_pct': round((m['totals']['import_kwh'] - prev) / prev * 100, 1), 'coverage_ok': True},
        {'key': 'avg_4w', 'label': '4-week average', 'kwh': 138.6, 'delta_kwh': round(m['totals']['import_kwh'] - 138.6, 2), 'delta_pct': round((m['totals']['import_kwh'] - 138.6) / 138.6 * 100, 1), 'coverage_ok': True}]
    m.pop('hourly', None)
r = MAIL.render(m, language='en', timezone_name='Europe/Berlin', hour_cycle='24')
OUT.write_text(r['html'])
leftover = [w for w in ['PLN', 'zł', 'Pompa', 'tania', 'droga', 'opłata', 'Kuchnia'] if w in r['html']]
print('subject', r.get('subject'), 'len', len(r['html']), 'leftover', leftover)
