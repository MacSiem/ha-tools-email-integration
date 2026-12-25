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
MAX_INPUT = 65536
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


def mask_private(value: Any) -> str:
    """Hide passwords, tokens, email, IP and remote access addresses in log text."""
    text = str(value or "")
    text = _URL_LOGIN.sub(r"\1" + HIDDEN + "@", text)
    text = _URL_VALUE.sub(r"\1" + HIDDEN, text)
    text = _WEBHOOK.sub(r"\1" + HIDDEN, text)
    text = _REMOTE_HOST.sub(HIDDEN + r"\1", text)
    text = _AUTH_SCHEME.sub(r"\1 " + HIDDEN, text)
    text = _SECRET.sub(r"\1" + HIDDEN, text)
    for pattern in (_JWT, _KNOWN_TOKEN, _UUID, _LONG_TOKEN):
        text = pattern.sub(HIDDEN, text)
    text = _MAIL.sub(HIDDEN + "@" + HIDDEN, text)
    text = _IPV6.sub(_mask_ipv6, text)
    return _IPV4.sub(_mask_ipv4, text)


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
        text = text[:MAX_INPUT].rsplit(None, 1)[0]
    return ' '.join(excerpt(text, STORED_LIMIT).split())
