"""Log text for the reports: private values hidden, long messages shortened."""
from __future__ import annotations

import ast
import hashlib
import ipaddress
import json
import re
from typing import Any

HIDDEN = '***'
STORED_LIMIT = 300  # below the limit of excerpt(), so a kept text is not cut twice
MAX_INPUT = 4096  # masking runs in the logging thread, often the event loop
MAX_MESSAGES = 2048  # shortened texts kept in memory only, about 1 MB at most

_IPV4 = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\w]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?::\d{1,3}(?:\.\d{1,3}){3})?)(%[\w-]+)?(?![\w:]|\.\d)")
_URL_LOGIN = re.compile(r"(://)[^\s\"'<>]{0,500}@")
_URL_VALUE = re.compile(r"([?&][\w.\-\[\]%]{1,80}=)[^&\s\"'#<>)]+")
_WEBHOOK = re.compile(r"(/webhook/)[^\s/?\"'<>)]+", re.IGNORECASE)
_REMOTE_HOST = re.compile(r"[\w-]{1,63}(\.ui\.nabu\.casa|\.duckdns\.org)\b", re.IGNORECASE)
_AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)\s+[\w.~+/=-]{6,}", re.IGNORECASE)
_SECRET_NAME = (r"(?<!\w)\w{0,40}(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key"
                r"|private[_-]?key|encryption[_-]?key|authorization|credentials?|session[_-]?id|cookie)\w{0,20}")
_SECRET = re.compile(
    r"(" + _SECRET_NAME + r"(?:\\?[\"'])?\s{0,3}[:=]\s{0,3}|" + _SECRET_NAME + r"\s{1,3}(?=\\?[\"']))"
    r"(?:\\?\"(?:\\.|[^\"\\])*\\?\"?|\\?'(?:\\.|[^'\\])*\\?'?|[^\s,;&)}\]]+)", re.IGNORECASE)
_JWT = re.compile(r"\beyJ[\w-]{8,}(?:\.[\w-]*){0,4}")
_KNOWN_TOKEN = re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|glpat|xox[abprs])[-_][\w-]{12,}")
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
_LONG_TOKEN = re.compile(r"(?<![\w-])(?=[A-Za-z_-]{0,200}\d)(?=[\d_-]{0,200}[A-Za-z])"
                         r"(?:[A-Za-z0-9]{24,}|(?=[\w-]*[a-z])(?=[\w-]*[A-Z])[A-Za-z0-9_-]{32,})(?![\w-])")
_MAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")

# Folder names that carry the account name of a person.
_USER_DIR = re.compile(
    r"((?:/|\\{1,4})(?:[Uu]sers|home|Documents and Settings)(?:/|\\{1,4}))"
    r"([^/\\\n\"'<>:]{1,64}?(?=[/\\])|[^/\\\s\"'<>:,;)\]]{1,64})")
_PATH_SEGMENT = re.compile(r"(?<=/)[\w~%=+.-]+")
_SECRET_FOLDER = re.compile(r"(?:^|/)(?:token|key|apikey|secret|hook|webhook|stream|live|auth|session)s?/$", re.IGNORECASE)

_QUOTED = r"\\?\"[^\"\\\n]{0,200}\\?\"|\\?'[^'\\\n]{0,200}\\?'"
_VALUE = r"(?:" + _QUOTED + r"|[^\s,;&(){}\[\]<>\"'*][^\s,;&(){}\[\]<>\"']{0,200})"
_ASSIGN = r"[\"']?\s{0,3}[=:]\s{0,3}"
_PASSWORD_WORD = re.compile(
    r"((?<![^\W_])(?:password|passwd|passphrase|passcode|pwd|has[łl](?:o|a|em))"
    r"(?:" + _ASSIGN + r"|\s{1,3}(?:(?:is|was|to|jest)\s{1,3})?))(" + _VALUE + r")", re.IGNORECASE)
_PIN = re.compile(
    r"(?P<before>\b\w{1,30}[ _-])?(?P<name>(?<![^\W_])(?:pin(?:[ _-]?code)?|code|kod))"
    r"(?:(?P<assign>" + _ASSIGN + r")(?P<value>[\"']?[\w!@#$%^*-]{0,40}\d[\w!@#$%^*-]{0,40}[\"']?)"
    r"|(?P<space>\s{1,3}(?:is\s{1,3})?)(?P<digits>\d{3,12})(?!\w))", re.IGNORECASE)
# "error code: 500" or "exit code 1" are not secrets.
_PLAIN_CODES = ("error", "status", "exit", "response", "result", "return", "http", "close", "reason", "event",
                "country", "language", "currency", "unit", "zip", "postal", "op", "source", "unicode")
_LOGIN_NAME = r"(?:user(?:[_-]?name|_id)?|login|u[żz]ytkownik(?:a|u|iem)?)"
_LOGIN_ASSIGN = re.compile(
    r"((?<![A-Za-z0-9])(?:" + _LOGIN_NAME + r"|account)" + _ASSIGN + r")(" + _VALUE + r")", re.IGNORECASE)
_LOGIN_WORD = re.compile(
    r"((?<![\w./-])" + _LOGIN_NAME + r"\s{1,3}(?:(?:is|jest)\s{1,3})?)(" + _VALUE + r")", re.IGNORECASE)
_SSID = re.compile(
    r"((?<![A-Za-z])(?:\w{0,20}ssid|wi-?fi network|network name|sie[ćc] wi-?fi)[\"']?)"
    r"(\s{0,3}[=:]\s{0,3}|\s{1,3})(" + _VALUE + r")", re.IGNORECASE)
# Ordinary words that follow "password", "user" or "login" in a sentence.
_WORDS = frozenset("""a access account action after again against agent all already an and any are as at attempt
auth authenticate authentication authorization be been before being by can cancelled cannot change changed check
client code config configuration connect connection could credentials data database defined denied did disabled do
does email empty enabled entry error exists expired fail failed failure field file flow for form found from has
have i id if in incorrect info input interface invalid is it its key length login logged manager may mismatch
missing must name needed no none not now null of ok on only or password policy process profile protected provided
refused rejected request required reset response result retry screen server service session set settings should
step succeeded successful successfully than that the then this to token too true false unauthorized unknown update
updated url user username using valid was were when which will with without wrong you your
byl było dla do i jest lub na nie oraz w z zostało""".split())

_MAC = re.compile(r"(?<![0-9A-Za-z:])[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}"
                  r"(?:(?:\1[0-9A-Fa-f]{2}){2})?(?![0-9A-Za-z]|[:-][0-9A-Fa-f])")
_HARDWARE_ID = re.compile(r"(?<![0-9A-Za-z])0x[0-9A-Fa-f]{16}(?![0-9A-Za-z])"
                          r"|(?<![\w.])[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}(?![\w.])")
_MAC_KEY = re.compile(r"((?<![A-Za-z])mac(?:[ _]?address)?" + _ASSIGN + r"[\"']?)[0-9A-Fa-f]{12}(?![0-9A-Za-z])",
                      re.IGNORECASE)
_LOCATION = re.compile(r"(?<![\w.])-?\d{1,2}\.\d{3,15}\s{0,3},\s{0,3}-?\d{1,3}\.\d{3,15}(?![\w]|\.\d)")
_LOCATION_KEY = re.compile(r"((?<![A-Za-z])(?:latitude|longitude|lat|lon|lng)[\"']?\s{0,3}[=:]?\s{0,3})-?\d{1,3}\.\d+",
                           re.IGNORECASE)
_PHONE = re.compile(r"(?<![\w+.])(?:\+|00)[1-9](?:[ .-]?\(?\d\)?){7,13}(?!\d)"
                    r"|(?<![\w.,-])\d{3}([ -])\d{3}\1\d{3}(?![\w]|[.,]\d)")
_PHONE_KEY = re.compile(r"((?<![A-Za-z])(?:phone(?:[ _]number)?|tel|telephone|mobile|msisdn|telefon\w{0,3}|sms to)"
                        r"[\"']?\s{0,3}[=:]?\s{0,3}[\"']?)\+?\d[\d .()-]{5,18}\d", re.IGNORECASE)

_URL_HOST = re.compile(r"(://(?:\*\*\*@)?)([^\s/:?#\"'<>()\[\]\\,;@]{1,253})")
_HOST_KEY = re.compile(r"((?<![A-Za-z])(?:host(?:name)?|server|broker)[\"']?\s{0,3}[=:]\s{0,3}[\"']?|\bto host )"
                       r"([^\s/:?#\"'<>()\[\]{}\\,;@=*]{1,253})", re.IGNORECASE)
_HOST_BEFORE_ADDRESS = re.compile(r"(\bfrom )([^\s()<>\"'*,;]{1,253})(?= \((?:\d{1,3}\.\d|[0-9A-Fa-f]{1,4}:))")
_DOMAIN = re.compile(
    r"(?<![\w.@/\\*<-])(?:[^\W_](?:[\w-]{0,61}[^\W_])?\.){1,8}"
    r"(?:com|net|org|edu|gov|pl|de|uk|fr|es|it|nl|be|ch|at|cz|sk|se|no|dk|fi|ie|pt|gr|hu|ro|bg|lt|lv|ee|ua|ru|by|us"
    r"|ca|au|nz|jp|cn|kr|in|br|mx|ar|za|il|tr|eu|io|co|me|tv|info|biz|xyz|online|tech|cloud|app|dev|pro|ai|gg|cc"
    r"|ovh|local|lan|home|internal|localdomain|intranet|corp|arpa|box|invalid|test|example|casa)"
    r"(?![\w-]|\.\w)", re.IGNORECASE)
# Module paths and entity IDs look like domains; these first parts are neither hosts nor private.
_CODE_ROOTS = ("homeassistant", "custom_components", "localhost")
_ENTITY_DOMAINS = frozenset("""automation binary_sensor button calendar camera climate cover device_tracker event fan
group humidifier image input_boolean input_button input_number input_select input_text light lock media_player
notify number person remote scene script select sensor siren sun switch text timer todo update vacuum valve
water_heater weather zone""".split())


def _mask_ipv6(match: re.Match) -> str:
    candidate = match.group(1)
    try:
        address = ipaddress.IPv6Address(candidate)
    except ValueError:
        return match.group(0)
    # Keep only the first group: enough to tell link-local from global, not the host.
    first = address.exploded.split(":", 1)[0].lstrip("0") or "0"
    return f"{first}:x:x:x"


def _mask_ipv4(match: re.Match) -> str:
    octets = match.groups()
    if any(int(octet) > 255 for octet in octets):
        return match.group(0)
    return f"{int(octets[0])}.{int(octets[1])}.x.x"


def _ordinary(value: str) -> bool:
    return value.strip("\\\"'.:!?").lower() in _WORDS


def _mask_word_value(match: re.Match) -> str:
    """A password or login written after its name; sentences stay readable."""
    value = match.group(2)
    quoted = value.lstrip("\\")[:1] in ("'", '"')
    return match.group(0) if not quoted and _ordinary(value) else match.group(1) + HIDDEN


def _mask_ssid(match: re.Match) -> str:
    name, separator, value = match.groups()
    if separator.isspace() and value.lstrip("\\")[:1] not in ("'", '"'):
        # "SSID not found" stays; a network name has capitals, digits or joiners.
        if _ordinary(value) or value.isalpha() and value.islower():
            return match.group(0)
    return name + separator + HIDDEN


def _mask_pin(match: re.Match) -> str:
    before = (match.group("before") or "").rstrip(" _-").lower()
    value = "value" if match.group("assign") is not None else "digits"
    if match.group("name").lower() in ("code", "kod") and (
            before in _PLAIN_CODES or len(match.group(value).strip("\"'")) < 4):
        return match.group(0)  # an answer such as {'code': 401} is not an alarm code
    return match.group(0)[:match.start(value) - match.start()] + HIDDEN


def _random_part(part: str) -> bool:
    letters = any(c.isalpha() for c in part)
    digits = any(c.isdigit() for c in part)
    if len(part) < 8 or not (letters and digits):
        return False
    changes = sum(a.isdigit() != b.isdigit() for a, b in zip(part, part[1:]))
    return len(part) >= 16 or changes >= 3 or len(part) >= 12 and all(c in "0123456789abcdefABCDEF" for c in part)


def _mask_segment(match: re.Match) -> str:
    """A key or token written as a part of an address or path."""
    value = match.group(0)
    if _SECRET_FOLDER.search(match.string, max(0, match.start() - 12), match.start()):
        return HIDDEN
    return HIDDEN if any(map(_random_part, re.split(r"[-_.~%=+]", value))) else value


def _local_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return (host in ("localhost", "none") or host.startswith(("***", "<"))
            or host.endswith(".localhost") or re.fullmatch(r"[\dx.]+", host) is not None)


def _mask_host(match: re.Match) -> str:
    host = match.group(2)
    if _local_host(host) or (match.group(1).startswith("://") and host.lower() == "www.home-assistant.io"):
        return match.group(0)
    return match.group(1) + "<host>"


def _mask_domain(match: re.Match) -> str:
    name = match.group(0)
    labels = name.lower().split(".")
    if ("_" in name or labels[0] in _CODE_ROOTS or len(labels) == 2 and labels[0] in _ENTITY_DOMAINS
            or name.lower().endswith((".ui.nabu.casa", ".duckdns.org"))):
        return name
    return "<host>"


def mask_private(value: Any) -> str:
    """Hide secrets, personal data and network names in log text."""
    text = str(value or "")
    text = _URL_LOGIN.sub(r"\1" + HIDDEN + "@", text)
    text = _URL_VALUE.sub(r"\1" + HIDDEN, text)
    text = _WEBHOOK.sub(r"\1" + HIDDEN, text)
    text = _USER_DIR.sub(r"\1" + HIDDEN, text)
    text = _PATH_SEGMENT.sub(_mask_segment, text)
    text = _REMOTE_HOST.sub(HIDDEN + r"\1", text)
    text = _AUTH_SCHEME.sub(r"\1 " + HIDDEN, text)
    text = _SECRET.sub(r"\1" + HIDDEN, text)
    text = _PASSWORD_WORD.sub(_mask_word_value, text)
    text = _PIN.sub(_mask_pin, text)
    text = _LOGIN_ASSIGN.sub(_mask_word_value, text)
    text = _LOGIN_WORD.sub(_mask_word_value, text)
    text = _SSID.sub(_mask_ssid, text)
    for pattern in (_JWT, _KNOWN_TOKEN, _UUID, _LONG_TOKEN):
        text = pattern.sub(HIDDEN, text)
    text = _MAIL.sub(HIDDEN + "@" + HIDDEN, text)
    # Before IPv6: eight pairs of a hardware address also parse as one.
    text = _MAC.sub("<mac>", text)
    text = _HARDWARE_ID.sub("<mac>", text)
    text = _MAC_KEY.sub(r"\1<mac>", text)
    text = _IPV6.sub(_mask_ipv6, text)
    text = _IPV4.sub(_mask_ipv4, text)
    text = _LOCATION.sub("<location>", text)
    text = _LOCATION_KEY.sub(r"\1" + HIDDEN, text)
    text = _PHONE_KEY.sub(r"\1<phone>", text)
    text = _PHONE.sub("<phone>", text)
    text = _URL_HOST.sub(_mask_host, text)
    text = _HOST_KEY.sub(_mask_host, text)
    text = _HOST_BEFORE_ADDRESS.sub(_mask_host, text)
    return _DOMAIN.sub(_mask_domain, text)


def entry_message(entry: dict[str, Any]) -> str:
    message = entry.get("message", "")
    if isinstance(message, list):
        return " ".join(str(item) for item in message)
    return str(message or "")


def excerpt(value: str, limit: int = 320) -> str:
    """Bound long diagnostics, selecting explicit JSON reasons wherever they occur."""
    text = mask_private(value)
    if len(text) <= limit:
        return text
    priority, secondary = [], []
    pattern = r'(?P<quote>[\'"])(?P<key>reason|cause|error|detail|message)(?P=quote)\s*:\s*(?P<value>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
    for match in re.finditer(pattern, text, re.IGNORECASE):
        encoded = match.group("value")
        if len(encoded) > 1000:
            continue
        try:
            item = mask_private(ast.literal_eval(encoded).strip())
        except (ValueError, SyntaxError, AttributeError):
            continue
        if item:
            target = priority if match.group('key').lower() in ('reason', 'cause', 'error') else secondary
            if len(target) < 3:
                target.append(match.group('key') + ': ' + item[:180])
    parts = (priority + secondary)[:3]
    if parts:
        lines = text.rstrip().splitlines()
        first = lines[0].strip()
        last = lines[-1].strip()
        # A traceback's final exception is independent evidence from a nested
        # JSON/repr reason. Reserve room for both before filling with context.
        terminal = last if 'Traceback' in text and re.match(r'^[A-Za-z_][\w.]*\s*:', last) else ''
        if terminal:
            parts = [parts[0][:110], terminal[:130]]
            if first and len(first) <= 160 and not first.startswith(('{', '[', 'Traceback')):
                parts.insert(0, first[:60])
        elif first and len(first) <= 160 and not first.startswith(('{', '[', 'Traceback')):
            parts.insert(0, first)
        return (' · '.join(parts))[:limit] + ' …'
    tail = max(1, limit // 6)
    return text[:limit-tail-3] + ' … ' + text[-tail:]


def fingerprint(entry: dict[str, Any]) -> str:
    """Identity of a problem: source, level and exception, never the message text."""
    identity = json.dumps([entry.get('name'), entry.get('level'), entry.get('source'),
                           entry.get('exception')], ensure_ascii=False, default=str)
    return hashlib.sha256(identity.encode('utf-8', 'replace')).hexdigest()


def short_message(entry: dict[str, Any]) -> str:
    """Latest message of a log entry on one line, private values hidden, shortened."""
    message = entry.get('message')
    if isinstance(message, (list, tuple)):
        message = message[-1] if message else ''
    text = str(message or '')
    if len(text) > MAX_INPUT:
        # A value cut in half would no longer look like a token: drop it.
        prefix = text[:MAX_INPUT]
        text = (prefix if prefix[-1].isspace() or text[MAX_INPUT].isspace()
                else re.sub(r'\S+$', '', prefix)).rstrip()
    return ' '.join(excerpt(text, STORED_LIMIT).split())
