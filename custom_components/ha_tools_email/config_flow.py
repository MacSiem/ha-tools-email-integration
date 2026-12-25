"""Config and options flow for HA Tools Email."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_PASSWORD_SECRET,
    CONF_SEND_TEST,
    DATA_STORAGE,
    DOMAIN,
    NAME,
    VALID_ENCRYPTION,
)

_LOGGER = logging.getLogger(__name__)
# Kind of a failed test -> form field and error; the texts are in translations.
_TEST_ERRORS = {
    "smtp_auth_failed": ("base", "invalid_auth"),
    "smtp_login_not_offered": ("base", "login_not_offered"),
    "smtp_login_characters": ("password", "login_characters"),
    "smtp_address_characters": ("default_recipient", "address_characters"),
    "smtp_recipients_refused": ("default_recipient", "recipients_refused"),
    "smtp_partly_accepted": ("default_recipient", "partly_accepted"),
    "smtp_secret_unavailable": ("base", "secret_unavailable"),
    "smtp_not_sent": ("base", "not_sent"),
    "smtp_not_configured": ("base", "invalid_config"),
    "smtp_no_recipient": ("base", "invalid_config"),
    "smtp_refused": ("base", "message_refused"),
}
_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


class HAToolsEmailConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Zero-input single-instance setup flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Create the single config entry; SMTP is configured in the options."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=NAME, data={})

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the SMTP settings flow."""
        return HAToolsEmailOptionsFlow()


class HAToolsEmailOptionsFlow(config_entries.OptionsFlow):
    """Edit SMTP settings without passing secrets through action data.

    Settings live in the integration's Store (not in entry.options), and the
    stored password is never sent back to the form.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show and save the SMTP settings."""
        # Imported lazily: __init__ imports this module's package.
        from . import (
            _list_secrets,
            _send_email,
            async_update_password_issue,
            build_test_message,
            secret_reference,
        )

        storage = self.hass.data.get(DOMAIN, {}).get(DATA_STORAGE)
        if storage is None:
            return self.async_abort(reason="not_loaded")
        current = await storage.async_get_smtp_config()
        current_password = str(current.get("password", ""))
        errors: dict[str, str] = {}

        if user_input is not None:
            secret_key = str(user_input.get(CONF_PASSWORD_SECRET, "") or "").strip()
            new_password = str(user_input.get("password", "") or "")
            sender = str(user_input.get("sender", "")).strip()
            recipient = str(user_input.get("default_recipient", "") or "").strip()

            if secret_key:
                keys = await self.hass.async_add_executor_job(_list_secrets, self.hass)
                if secret_key not in keys:
                    errors[CONF_PASSWORD_SECRET] = "unknown_secret"
            if sender and not _EMAIL_RE.match(sender):
                errors["sender"] = "invalid_email"
            if recipient and not all(
                _EMAIL_RE.match(item.strip()) for item in recipient.split(",") if item.strip()
            ):
                errors["default_recipient"] = "invalid_email"

            if secret_key and not errors:
                password = secret_reference(secret_key)
            elif new_password:
                password = new_password
            else:
                password = current_password
            # A login is optional (a relay on the local network); a username needs a password.
            if str(user_input.get("username", "") or "").strip() and not password and not errors:
                errors["password"] = "password_required"

            cfg = {
                "server": str(user_input.get("server", "")).strip(),
                "port": int(user_input.get("port", 587)),
                "encryption": user_input.get("encryption", "starttls"),
                "username": str(user_input.get("username", "")).strip(),
                "password": password,
                "sender": sender,
                "default_recipient": recipient,
            }

            if not errors and user_input.get(CONF_SEND_TEST):
                from .history import async_dispatch_attempt
                from .sending import async_send_once, failure_key

                async def prepare_test():
                    to, subject, body, html = build_test_message(cfg, self.hass.config.language)
                    return cfg, to, subject, body, html

                try:
                    # A form submitted twice (a held Enter) sends one test.
                    await async_send_once(
                        self.hass.data[DOMAIN], ("options", self.flow_id, hash(tuple(sorted(cfg.items())))),
                        lambda: async_dispatch_attempt(
                            self.hass, storage, _send_email, prepare_test, kind="test"))
                except Exception as err:  # noqa: BLE001 - surface as a form error, never crash the flow
                    key = failure_key(err)
                    if key in _TEST_ERRORS:
                        field, code = _TEST_ERRORS[key]
                        if field == "default_recipient" and not recipient:
                            # The test went to the sender (or the login): mark what was used.
                            field = "sender" if sender else "base"
                        if key == "smtp_address_characters" and not sender.isascii():
                            field = "sender"
                        errors[field] = code
                    elif getattr(err, "smtp_key", None) == "smtp_outcome_unknown":
                        errors["base"] = "outcome_unknown"
                    elif key is not None:
                        errors["base"] = "cannot_connect"
                    elif isinstance(err, ValueError):
                        errors["base"] = "invalid_config"
                    else:
                        # The text of a transport error can contain an address or the server name.
                        _LOGGER.error("Unexpected error while sending the SMTP test (%s)", type(err).__name__)
                        errors["base"] = "unknown"

            if not errors:
                password_changed = bool(secret_key or new_password)
                try:
                    await storage.async_save_smtp_config(
                        cfg, password_via_options=True if password_changed else None
                    )
                except Exception:
                    errors["base"] = ("save_failed_after_test" if user_input.get(CONF_SEND_TEST)
                                      else "save_failed")
                else:
                    await async_update_password_issue(self.hass, storage)
                    # Nothing secret is kept in entry.options.
                    return self.async_create_entry(data={})

            current = {**current, **{k: v for k, v in cfg.items() if k != "password"}}

        polish = str(self.hass.config.language or "").lower().startswith("pl")
        if current_password.startswith("!secret "):
            password_state = f"secrets.yaml: {current_password[8:].strip()}"
        elif current_password:
            password_state = "ustawione" if polish else "set"
        else:
            password_state = "nieustawione" if polish else "not set"

        schema = vol.Schema(
            {
                vol.Required("server", default=current.get("server", "")): selector.TextSelector(),
                vol.Required("port", default=int(current.get("port", 587))): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=65535, mode=selector.NumberSelectorMode.BOX)
                ),
                vol.Required("encryption", default=current.get("encryption", "starttls")): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=list(VALID_ENCRYPTION), translation_key="encryption")
                ),
                vol.Optional("username", default=current.get("username", "")): selector.TextSelector(),
                vol.Optional("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_PASSWORD_SECRET): selector.TextSelector(),
                vol.Required("sender", default=current.get("sender", "")): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
                ),
                vol.Optional("default_recipient", default=current.get("default_recipient", "")): selector.TextSelector(),
                vol.Optional(CONF_SEND_TEST, default=False): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"password_state": password_state},
        )
