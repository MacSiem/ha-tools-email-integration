import importlib, sys, types, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
ROOT = Path(sys.argv[1]); OUT = Path(sys.argv[2])
pkg = types.ModuleType('_mailpkg'); pkg.__path__ = [str(ROOT / 'custom_components/ha_tools_email')]; sys.modules['_mailpkg'] = pkg
C = importlib.import_module('_mailpkg.composer')
now = datetime(2026, 12, 21, 7, 0, tzinfo=timezone.utc)
def ts(h): return (now - timedelta(hours=h)).timestamp()
entries = [
  {"name": "homeassistant.components.zha.core.cluster_handlers", "level": "ERROR", "message": ["[0x5A3F:1:0x0006]: failed to read attribute on_off: Kitchen Leak Sensor did not respond (delivery timeout)"], "source": ["components/zha/core/cluster_handlers/__init__.py", 540], "timestamp": ts(1.2), "first_occurred": ts(20), "count": 14},
  {"name": "homeassistant.components.sonos", "level": "ERROR", "message": ["Sonos One (Living Room) unreachable: connection timed out after 10 s"], "source": ["components/sonos/speaker.py", 712], "timestamp": ts(3.5), "first_occurred": ts(18), "count": 6},
  {"name": "homeassistant.components.shelly", "level": "ERROR", "message": ["Shelly Plus 1PM (Garage Door) disconnected; retrying in 60 s"], "source": ["components/shelly/coordinator.py", 388], "timestamp": ts(5), "first_occurred": ts(9), "count": 4},
  {"name": "homeassistant.components.automation.hallway_lights_at_night", "level": "ERROR", "message": ["Hallway lights at night: Error executing script. Entity light.hallway_ceiling is unavailable"], "source": ["components/automation/__init__.py", 701], "timestamp": ts(6.4), "first_occurred": ts(6.4), "count": 1},
  {"name": "homeassistant.components.mqtt", "level": "WARNING", "message": ["Aqara Door Sensor (Back Door): battery at 8 %, last seen 2 h ago"], "source": ["components/mqtt/sensor.py", 210], "timestamp": ts(0.6), "first_occurred": ts(22), "count": 23},
  {"name": "homeassistant.helpers.template", "level": "WARNING", "message": ["Template variable warning: 'outdoor_temp' is undefined when rendering '{{ outdoor_temp | float }}'"], "source": ["helpers/template.py", 2650], "timestamp": ts(2.1), "first_occurred": ts(23), "count": 48},
  {"name": "homeassistant.components.recorder.core", "level": "WARNING", "message": ["Database is growing quickly: 412 MB, purge keeps 10 days"], "source": ["components/recorder/core.py", 1033], "timestamp": ts(4), "first_occurred": ts(4), "count": 1},
  {"name": "homeassistant.components.met", "level": "WARNING", "message": ["Weather forecast update took 12.4 s (longer than the 10 s interval)"], "source": ["components/met/coordinator.py", 96], "timestamp": ts(8), "first_occurred": ts(21), "count": 9},
]
pres = C._presentation('en', 'Europe/Berlin')
p = C.build_log_digest_payload(entries, cadence='daily', now=now, since=now - timedelta(days=1), max_entries=5, presentation=pres)
OUT.write_text(p['html'])
print(p['subject']); print(len(p['html']))
