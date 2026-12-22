"""One answer for actions and commands used while the integration is not loaded."""
from __future__ import annotations

from .const import DOMAIN

NOT_LOADED = "not_loaded"
NOT_LOADED_MESSAGE = (
    "HA Tools Email is not loaded. Add or reload it in Settings \u2192 Devices & services."
)


def is_loaded(hass) -> bool:
    """Actions and commands stay registered; only a loaded entry can serve them."""
    entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if entries is None:
        return True  # A bare Core stand-in; Home Assistant always has the entry manager.
    from homeassistant.config_entries import ConfigEntryState
    return any(entry.state is ConfigEntryState.LOADED for entry in entries(DOMAIN))


def require_loaded(hass) -> None:
    """Refuse an action; Home Assistant has already checked the caller."""
    if not is_loaded(hass):
        from homeassistant.exceptions import ServiceValidationError
        raise ServiceValidationError(
            NOT_LOADED_MESSAGE, translation_domain=DOMAIN, translation_key=NOT_LOADED)


def refuse_not_loaded(hass, connection, msg, code: str = NOT_LOADED) -> bool:
    """Answer a command without a loaded entry. Call it only after authorization.

    ``code`` keeps the error code that released cards already recognise for a
    command; the translated message is the same for every code.
    """
    if is_loaded(hass):
        return False
    connection.send_error(msg["id"], code, NOT_LOADED_MESSAGE,
                          translation_domain=DOMAIN, translation_key=NOT_LOADED)
    return True
