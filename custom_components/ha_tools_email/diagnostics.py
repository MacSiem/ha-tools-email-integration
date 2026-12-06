"""Diagnostics for HA Tools Email: version, flags and counts only.

No e-mail addresses, SMTP hosts, user names, passwords or secret names,
schedule IDs, log text or report content leave Home Assistant through this file.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DATA_STORAGE, DOMAIN, VERSION
from .smtp import smtp_is_configured


def _schedules(rows: Any) -> dict[str, Any]:
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return {
        "count": len(rows),
        "enabled": sum(1 for row in rows if row.get("enabled", True)),
        "by_kind": dict(sorted(Counter(str(row.get("kind")) for row in rows).items())),
        "by_cadence": dict(sorted(Counter(str(row.get("cadence")) for row in rows).items())),
        "with_recipients": sum(1 for row in rows if row.get("recipients")),
    }


def _attempts(rows: Any) -> dict[str, Any]:
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return {
        "count": len(rows),
        "by_outcome": dict(sorted(Counter(str(row.get("outcome")) for row in rows).items())),
        "by_kind": dict(sorted(Counter(str(row.get("kind")) for row in rows).items())),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return counts and flags for the config entry."""
    bucket = hass.data.get(DOMAIN, {})
    storage = bucket.get(DATA_STORAGE)
    state: dict[str, Any] = await storage.async_get_state() if storage else {}
    smtp = state.get("smtp_config") or {}
    password = str(smtp.get("password", "") or "")
    try:
        history = (await storage.async_get_attempt_history())["attempts"] if storage else []
    except Exception:  # noqa: BLE001 - diagnostics must not fail on unavailable history
        history = None
    status = bucket.get("email_status")
    counts = status.counts if status is not None else None
    return {
        "version": VERSION,
        "smtp": {
            "configured": smtp_is_configured(smtp),
            "login": bool(str(smtp.get("username", "") or "").strip()),
            "encryption": smtp.get("encryption") if smtp.get("encryption") in ("starttls", "ssl", "none") else None,
            "port": smtp.get("port") if type(smtp.get("port")) is int else None,
            "password_kind": "secrets_yaml" if password.startswith("!secret ") else ("literal" if password else "missing"),
            "sender_set": bool(smtp.get("sender")),
            "default_recipient_set": bool(smtp.get("default_recipient")),
            "password_via_options": bool((state.get("security") or {}).get("password_via_options")),
        },
        "schedules": _schedules(state.get("schedules")),
        "scheduler_state_count": len(state.get("scheduler_state") or {}),
        "attempt_history": None if history is None else _attempts(history),
        "status": None if status is None else {
            "smtp_verified": status.smtp_configured,
            "last_sent_known": status.last_sent is not None,
            "log_errors_24h": counts.get("errors") if counts else None,
            "log_warnings_24h": counts.get("warnings") if counts else None,
            "log_covered_seconds": counts.get("covered_seconds") if counts else None,
        },
    }
