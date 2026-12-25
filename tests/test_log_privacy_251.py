"""Log Digest privacy: the probe of EMAIL-6 leaves nothing private; messages stay readable."""
import smtplib
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.test_composer import composer as c
from tests.test_build1_send_wire import sending
from tests.test_send_semantics import _history as history, _smtp as smtp

log_text_mask = c._mask_addresses

# (label, log message, private values that must not reach the mail, text that must stay)
PROBE = [
    ('ipv4', 'Timeout from 192.168.1.23', ['192.168.1.23'], 'Timeout'),
    ('ipv6', 'Peer 2a01:1234:5678::9 refused', ['1234:5678'], 'refused'),
    ('query', 'GET https://api.weather-host.pl/v1?access_token=abcd1234 failed',
     ['abcd1234', 'weather-host'], 'failed'),
    ('url-login', 'Stream rtsp://admin:Haslo123@10.0.0.5/live failed', ['Haslo123', 'admin:'], 'Stream'),
    ('webhook', 'Webhook /api/webhook/9f8a7b6c5d4e failed', ['9f8a7b6c5d4e'], '/api/webhook/'),
    ('bearer', 'Header Bearer abcdef123456 rejected', ['abcdef123456'], 'rejected'),
    ('password-eq', "password=hunter2 token: 'tk-998877' api_key=zzz111", ['hunter2', 'tk-998877', 'zzz111'], 'password'),
    ('email', 'Mail to jan.kowalski@example.com bounced', ['jan.kowalski', 'example.com'], 'bounced'),
    ('telegram', 'Bot ' + ''.join(('123', '456')) + ':' + ''.join(('AbCd', 'EfGh', 'IjKl', 'MnOp', 'QrSt', 'UvWx', 'Yz01', '234')) + ' failed', [''.join(('AbCd', 'EfGh'))], 'Bot'),
    ('nabu', 'https://abcdef1234.ui.nabu.casa unreachable', ['abcdef1234'], 'unreachable'),
    ('mac-path', 'File /Users/jkowalski/ha/config/x.yaml missing', ['jkowalski'], 'x.yaml missing'),
    ('linux-path', 'Permission denied: /home/anna/.ssh/key', ['anna'], 'Permission denied'),
    ('win-path', r'Cannot open C:\Users\Jan Kowalski\AppData\log.txt', ['Kowalski', 'Jan '], 'Cannot open'),
    ('win-path-escaped', r"OSError: 'C:\\Users\\piotr\\a.txt'", ['piotr'], 'OSError'),
    ('host-local', 'Cannot connect to host nas-kowalski.local:445 ssl:default', ['kowalski'], 'Cannot connect to host'),
    ('own-domain', 'DNS lookup for dom.rodzina-nowak.pl failed', ['nowak'], 'DNS lookup'),
    ('url-single-label', 'GET http://serwerek:8123/api timed out', ['serwerek'], 'timed out'),
    ('host-key', 'MQTT setup failed (host=brama-domowa, port=1883)', ['brama-domowa'], 'port=1883'),
    ('login-from', 'Login attempt with invalid authentication from laptop-ewy (192.168.1.4)',
     ['laptop-ewy'], 'invalid authentication'),
    ('mac', 'Device aa:bb:cc:dd:ee:ff did not answer', ['aa:bb:cc', 'ee:ff'], 'did not answer'),
    ('mac-dash', 'Device AA-BB-CC-11-22-33 lost', ['CC-11-22'], 'lost'),
    ('eui64', 'Zigbee 00:17:88:01:0b:cc:dd:ee left', ['88:01', 'dd:ee'], 'Zigbee'),
    ('ieee', 'Zigbee 0x00158d0001a2b3c4 offline', ['00158d0001a2b3c4'], 'offline'),
    ('coords', 'Forecast failed for 52.2297,21.0122', ['52.2297', '21.0122'], 'Forecast failed'),
    ('coords-keys', "Bad zone {'latitude': 50.0614, 'longitude': 19.9366}", ['50.0614', '19.9366'], 'Bad zone'),
    ('coords-lat-lon', 'lat=54.35 lon=18.64 out of range', ['54.35', '18.64'], 'out of range'),
    ('phone-intl', 'SMS to +48 600 123 456 failed', ['600 123', '123 456'], 'failed'),
    ('phone-local', 'Call 601-234-567 rejected', ['601-234', '234-567'], 'rejected'),
    ('phone-key', 'Notify error phone_number: 48600123456', ['600123456'], 'Notify error'),
    ('ssid', 'Could not join SSID Kowalscy_5G', ['Kowalscy'], 'Could not join'),
    ('ssid-key', "Scan result {'ssid': 'Dom Nowakow', 'signal': -60}", ['Nowakow'], 'signal'),
    ('user-eq', 'Auth failed user=jkowalski', ['jkowalski'], 'Auth failed'),
    ('username-colon', 'Connection refused, username: admin_dom', ['admin_dom'], 'Connection refused'),
    ('login-word', 'login jan.k failed', ['jan.k'], 'failed'),
    ('for-user', "Access denied for user 'marta'", ['marta'], 'Access denied'),
    ('json-user', '{"username": "piotrek", "error": "denied"}', ['piotrek'], 'denied'),
    ('password-space', 'Login with password MyP4ss! failed', ['MyP4ss'], 'failed'),
    ('password-colon', 'password: Tajne123 rejected', ['Tajne123'], 'rejected'),
    ('haslo', 'Błędne hasło Kotek77 dla panelu', ['Kotek77'], 'dla panelu'),
    ('code', 'Alarm refused code: 1234', ['1234'], 'Alarm refused'),
    ('pin', 'Keypad pin=5678 wrong', ['5678'], 'Keypad'),
    ('pin-space', 'Entered PIN 9021 twice', ['9021'], 'twice'),
    ('stream-key', 'Stream rtmp://live.example.com/live/abc123XY99 closed', ['abc123XY99'], 'closed'),
    ('url-secret', 'GET https://hooks.example.com/services/T0AB12CD/B9ZK3LQ7/x9Yb3Kd8Qw2Lm5 returned 500',
     ['x9Yb3Kd8Qw2Lm5'], 'returned 500'),
    ('path-token', 'GET /auth/external/a1b2c3d4e5f6a7b8 404', ['a1b2c3d4e5f6a7b8'], '404'),
]

READABLE = [
    'Error code: 500 from the API',
    'Process ended with exit code 1234',
    'Invalid password for user',
    'Password is incorrect, check the configuration',
    'Login failed: authentication required',
    'SSID not found',
    'Entity sensor.kitchen_temperature and zone.home are unavailable',
    'homeassistant.components.cloud raised aiohttp.client_exceptions.ClientError',
    'File /config/custom_components/zigbee2mqtt/coordinator.py line 12 in configuration.yaml',
    'Connecting to http://localhost:8123/api failed',
    'Update at 2026-12-25 10:00:00+01:00 took 1234567890 ms',
]


class LogPrivacyTest(unittest.TestCase):
    def test_probe_leaves_nothing_private_and_stays_readable(self):
        leaks = []
        for label, message, private, kept in PROBE:
            entry = {'name': 'homeassistant.components.synthetic', 'level': 'ERROR', 'message': [message]}
            # The mail hides the text twice: when it is kept and when it is written.
            for shown in (c.short_message(entry), c._log_excerpt(c.short_message(entry)), c._log_excerpt(message)):
                leaks += [(label, value, shown) for value in private if value in shown]
                self.assertIn(kept, shown, label)
        self.assertEqual([], leaks)

    def test_hidden_values_say_what_they_were(self):
        shown = log_text_mask('nas.local aa:bb:cc:dd:ee:ff 52.2297, 21.0122 +48 600 123 456 /home/ala/x')
        self.assertEqual('<host> <mac> <location> <phone> /home/***/x', shown)

    def test_ordinary_messages_are_not_touched(self):
        for message in READABLE:
            self.assertEqual(message, log_text_mask(message))

    def test_masking_twice_changes_nothing(self):
        for _, message, _, _ in PROBE:
            once = log_text_mask(message)
            self.assertEqual(once, log_text_mask(once))

    def test_only_the_start_of_a_very_long_message_is_masked_quickly(self):
        for unit in ('a', '1a-', 'a.', ':1', '/a1', 'user ', 'pin ', '+1 ', '1.', 'a@', 'password ', '://a'):
            message = (unit * 70000)[:65536]
            started = time.perf_counter()
            shown = c.short_message({'message': [message]})
            # Far above the measured time, so a slow runner does not fail it.
            self.assertLess(time.perf_counter() - started, 0.5, unit)
            self.assertLessEqual(len(shown), 320)
        self.assertNotIn('END-MARK', c.short_message({'message': ['word ' * 3000 + 'END-MARK']}))


class SendFailureTextTest(unittest.IsolatedAsyncioTestCase):
    """"May have been sent" only for a failure at or after the handover of the message."""

    async def test_an_error_while_the_mail_is_prepared_was_not_sent(self):
        for error in (FileNotFoundError('/config/secret'), ConnectionResetError(), TimeoutError()):
            async def prepare():
                raise error
            storage = SimpleNamespace(async_append_attempt=AsyncMock())
            with self.assertRaises(OSError):
                await history.async_dispatch_attempt(None, storage, None, prepare)
            self.assertEqual('smtp_not_sent', sending.failure_key(error))

    def test_an_error_before_data_is_not_sent_and_after_data_unknown(self):
        for started, key in ((False, 'smtp_not_sent'), (True, 'smtp_outcome_unknown')):
            class Client:
                def data(self, message):
                    raise smtplib.SMTPServerDisconnected('gone')

                def sendmail(self, *args):
                    if started:
                        self.data(args[-1])
                    raise smtplib.SMTPServerDisconnected('gone')

            with self.assertRaises(smtplib.SMTPServerDisconnected) as caught:
                smtp.deliver(Client(), '', '', 'a@example.invalid', ['b@example.invalid'], 'x')
            self.assertEqual(key, sending.failure_key(caught.exception))


if __name__ == '__main__':
    unittest.main()
