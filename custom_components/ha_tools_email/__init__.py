"""HA Tools Email — built-in SMTP for HA Tools panel (zero YAML config).

Supports !secret references in password field — if the saved password
value starts with '!secret ', the actual password is resolved from
secrets.yaml at send time.
"""
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from html import escape
from pathlib import Path

import voluptuous as vol
import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
from homeassistant.util.ssl import client_context

from .const import (
    CONF_PASSWORD_SECRET,
    DATA_SERVICES_REGISTERED,
    DATA_STORAGE,
    DATA_WS_REGISTERED,
    DOMAIN,
    ISSUE_PASSWORD_IN_HISTORY,
    SETTINGS_HINT,
    SMTP_DEFAULTS,
    STORAGE_KEY,
    VALID_ENCRYPTION,
    VERSION,
)
from .composer import _mail_text
from .scheduler import async_start_scheduler, async_stop_scheduler
from .smtp import build_message, deliver, open_smtp_connection, smtp_failure, smtp_is_configured
from .loaded import require_loaded
from .sending import async_send_once, clear_errors, user_error
from .history import PartialSMTPAcceptance, async_dispatch_attempt
from .storage import EmailStorage
from .websocket_api import async_register_commands

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "button", "event", "calendar"]


_RECIPIENT_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+")


def _validated_recipients(value: str) -> list[str]:
    """Split comma-separated addresses; reject anything that is not an address."""
    recipients = [item.strip() for item in str(value or "").split(",") if item.strip()]
    for item in recipients:
        if not _RECIPIENT_RE.fullmatch(item):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_recipient",
                translation_placeholders={"address": item})
    return recipients

def _resolve_secret(hass: HomeAssistant, value: str) -> str:
    """Resolve !secret references from secrets.yaml.

    If value starts with '!secret ', look up the key in secrets.yaml.
    Otherwise return the value as-is.
    """
    if not value or not value.startswith("!secret "):
        return value
    secret_key = value[8:].strip()
    if not secret_key:
        return value
    secrets_path = Path(hass.config.path("secrets.yaml"))
    try:
        with open(secrets_path, "r", encoding="utf-8") as f:
            secrets = yaml.safe_load(f) or {}
        return str(secrets[secret_key])
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError) as exc:
        # A YAML error can quote a part of the file, so only its kind is kept.
        raise smtp_failure(ValueError(f"SMTP password not available in secrets.yaml ({type(exc).__name__})"),
                           "smtp_secret_unavailable") from None


def _list_secrets(hass: HomeAssistant) -> list[str]:
    """Return list of available secret keys (names only, no values)."""
    secrets_path = Path(hass.config.path("secrets.yaml"))
    if not secrets_path.exists():
        return []
    try:
        with open(secrets_path, "r", encoding="utf-8") as f:
            secrets = yaml.safe_load(f) or {}
        return sorted(secrets.keys())
    except Exception:
        return []


def _send_email(hass: HomeAssistant, cfg: dict, to: str, subject: str, body: str, html: str | None = None) -> None:
    """Send email via SMTP using provided config.

    A login is optional: with an empty username the message is sent without
    AUTH (a relay that trusts the network), over plain, STARTTLS or SSL.
    """
    server = str(cfg.get("server", "") or "").strip()
    port = int(cfg.get("port", 587))
    username = str(cfg.get("username", "") or "").strip()
    password = _resolve_secret(hass, cfg.get("password", "")) if username else ""
    sender = str(cfg.get("sender", "") or "").strip() or username
    encryption = cfg.get("encryption", "starttls")

    if not smtp_is_configured({"server": server, "username": username, "password": password, "sender": sender}):
        error = ValueError(f"SMTP not configured — open {SETTINGS_HINT}")
        error.smtp_key = "smtp_not_configured"
        raise error

    # Parse recipients
    recipients = [r.strip() for r in to.split(",") if r.strip() and "@" in r.strip()]
    if not recipients:
        error = ValueError("No valid recipients")
        error.smtp_key = "smtp_no_recipient"
        raise error

    # Date in Home Assistant's time zone and a unique Message-ID on the sender's domain.
    try:
        msg = build_message(sender, recipients, subject, body, html, now=dt_util.now(), text=_mail_text)
        context = client_context()
    except OSError as error:  # a file error here: nothing has left
        raise smtp_failure(error, "smtp_not_sent")

    # Connect and send
    _LOGGER.debug("Connecting to configured SMTP server (encryption=%s)", encryption)

    smtp = open_smtp_connection(server, port, encryption, context)

    try:
        refused = deliver(smtp, username, password, sender, recipients, msg.as_string())
        if refused:
            raise PartialSMTPAcceptance("SMTP refused one or more recipients; some may already have been accepted")
        _LOGGER.info("SMTP accepted the HA Tools Email message for %d recipient(s)", len(recipients))
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


def build_test_message(cfg: dict, language: str | None = None) -> tuple[str, str, str, str]:
    """Return (recipient, subject, body, html) for an SMTP test message."""
    to = (
        cfg.get("default_recipient", "")
        or cfg.get("sender", "")
        or cfg.get("username", "")
    )
    now = dt_util.now().strftime("%Y-%m-%d %H:%M:%S %Z")
    server = f"{cfg.get('server')}:{cfg.get('port')}"
    polish = str(language or "").lower().startswith("pl")
    if polish:
        subject = f"\u2705 HA Tools \u2014 test SMTP ({now})"
        heading, works = "Test SMTP udany", "Wysyłka przez serwer SMTP działa."
        server_label, time_label = "Serwer", "Czas"
    else:
        subject = f"\u2705 HA Tools \u2014 SMTP Test ({now})"
        heading, works = "SMTP Test OK", "SMTP is configured correctly."
        server_label, time_label = "Server", "Time"
    body = f"{works}\n{server_label}: {server}\n{time_label}: {now}"
    html = (
        f"<h2 style='color:#10b981'>\u2705 {heading}</h2>"
        f"<p>{works}</p>"
        f"<p>{server_label}: <code>{escape(server)}</code></p>"
        f"<p>{time_label}: {now}</p>"
        f"<hr><p style='font-size:11px;color:#999'>HA Tools Email v{VERSION}</p>"
    )
    return to, subject, body, html


def secret_reference(key: str) -> str:
    """Return the stored form of a secrets.yaml reference."""
    return f"!secret {key.strip()}"


async def async_update_password_issue(hass: HomeAssistant, storage: EmailStorage) -> None:
    """Warn once about literal passwords saved through action data before 2.1.0."""
    cfg = await storage.async_get_smtp_config()
    password = str(cfg.get("password", ""))
    at_risk = (
        bool(password)
        and not password.startswith("!secret ")
        and not await storage.async_password_via_options()
    )
    if at_risk:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_PASSWORD_IN_HISTORY,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PASSWORD_IN_HISTORY,
            learn_more_url="https://github.com/MacSiem/ha-tools-email-integration#smtp-password-security",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_PASSWORD_IN_HISTORY)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up HA Tools Email component."""
    await _async_ensure_setup(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up HA Tools Email from a config entry."""
    await _async_ensure_setup(hass)
    from .energy_repairs import clear_legacy_issues
    clear_legacy_issues(hass)
    from .energy import EnergySnapshotCoordinator
    from .log_history import LogHistory
    from .email_native import EmailNativeCoordinator
    from .email_status import EmailStatus
    from .energy_statistics_runtime import EnergyStatisticsRuntime
    from .energy_source_device import EnergySourceDeviceAssociation
    from .registry_adapter import RegistryMembership
    from .analysis_service import EnergyAnalysisService

    coordinator = EnergySnapshotCoordinator(hass, await _async_get_storage(hass))
    bucket = hass.data[DOMAIN]
    previous_runtime = bucket.get('energy_statistics_runtime')
    if previous_runtime is not None:
        previous_runtime.async_stop()
    previous_service = bucket.get('energy_analysis')
    if previous_service is not None:
        previous_service.async_stop()
    bucket['energy_snapshot'] = coordinator
    log_history = LogHistory(hass)
    bucket['log_history'] = log_history
    registry, service = None, None
    association = EnergySourceDeviceAssociation(hass, entry)
    native = EmailNativeCoordinator(hass, entry, coordinator.storage)
    bucket["email_native"] = native
    status = EmailStatus(hass, coordinator.storage)
    bucket["email_status"] = status
    statistics_runtime = EnergyStatisticsRuntime(hass, entry.entry_id)
    bucket["energy_statistics_runtime"] = statistics_runtime
    platforms_started = False
    try:
        registry = RegistryMembership(hass, lambda revision: hass.bus.async_fire(
            f'{DOMAIN}_energy_analysis_updated', {'registry_revision': revision}))
        service = EnergyAnalysisService(hass, entry.entry_id, coordinator, registry)
        bucket['energy_membership'], bucket['energy_analysis'] = registry, service
        registry.start()
        await log_history.async_start()
        await coordinator.async_start()
        await native.async_start()
        await status.async_start()
        platforms_started = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        bucket['energy_source_device'] = association
        await association.async_start()
        statistics_runtime.async_start()
        # Last: schedules must never be armed for an entry that did not load.
        await async_start_scheduler(
            hass, coordinator.storage, coordinator.storage.async_get_smtp_config, _send_email)
    except BaseException:
        # Cancellation is also a setup failure: remove listeners and prevent an
        # in-flight analysis from publishing through a half-initialized entry.
        # Home Assistant does not run async_on_unload after an ordinary setup
        # exception, so everything this attempt started is released here.
        async_stop_scheduler(hass)
        if platforms_started:
            await _async_unload_started_platforms(hass, entry)
        for stop in (statistics_runtime.async_stop, log_history.async_stop, native.async_stop,
                     status.async_stop, association.async_stop,
                     service.async_stop if service is not None else None,
                     registry.stop if registry is not None else None, coordinator.async_stop):
            try:
                pending = stop() if stop is not None else None
                if inspect.isawaitable(pending):
                    await pending
            except Exception as err:  # noqa: BLE001 - keep the original setup error
                _LOGGER.warning("Cleanup after a failed setup was incomplete (%s)", type(err).__name__)
        current = hass.data.get(DOMAIN, {})
        for key, owned in (('log_history', log_history), ('energy_statistics_runtime', statistics_runtime), ('email_native', native), ('email_status', status), ('energy_source_device', association),
                           ('energy_analysis', service), ('energy_membership', registry),
                           ('energy_snapshot', coordinator)):
            if current.get(key) is owned:
                current.pop(key, None)
        raise
    return True


async def _async_unload_started_platforms(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove entities of a failed setup, also when only some platforms started.

    Core does not unload forwarded platforms after a setup error. Each platform
    is unloaded on its own, because one that never loaded raises ValueError.
    """
    for platform in PLATFORMS:
        try:
            await hass.config_entries.async_unload_platforms(entry, [platform])
        except ValueError:
            _LOGGER.debug("Platform %s was not loaded in the failed setup", platform)
        except Exception as err:  # noqa: BLE001 - keep the original setup error
            _LOGGER.warning("Platform %s could not be removed after a failed setup (%s)",
                            platform, type(err).__name__)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device) -> bool:
    """Let HA remove a retired schedule device when its administrator requests it."""
    native = hass.data.get(DOMAIN, {}).get("email_native")
    if native is None or native.entry is not entry:
        return False
    return await native.async_allow_device_removal(device)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the SMTP password; other settings stay for adding the integration again."""
    for issue in (ISSUE_PASSWORD_IN_HISTORY, "email_native_auth", "email_native_failures"):
        ir.async_delete_issue(hass, DOMAIN, issue)
    try:
        await (await _async_get_storage(hass)).async_forget_password()
    except Exception as err:  # noqa: BLE001 - removal itself must succeed
        _LOGGER.error("The SMTP password could not be erased from .storage/%s (%s); delete that file",
                      STORAGE_KEY, type(err).__name__)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        bucket = hass.data[DOMAIN]
        log_history = bucket.pop('log_history', None)
        if log_history:
            await log_history.async_stop()
        statistics_runtime = bucket.pop("energy_statistics_runtime", None)
        if statistics_runtime:
            statistics_runtime.async_stop()
        native = bucket.pop("email_native", None)
        if native:
            native.async_stop()
        status = bucket.pop("email_status", None)
        if status:
            status.async_stop()
        association = bucket.pop('energy_source_device', None)
        if association:
            association.async_stop()
        service = bucket.pop('energy_analysis', None)
        if service:
            service.async_stop()
        registry = bucket.pop('energy_membership', None)
        if registry:
            registry.stop()
        coordinator = bucket.pop('energy_snapshot', None)
        if coordinator:
            coordinator.async_stop()
        async_stop_scheduler(hass)
    return unloaded


async def _async_ensure_setup(hass: HomeAssistant) -> None:
    """Initialize storage, services and websocket API; schedules need a loaded entry."""
    bucket = hass.data.setdefault(DOMAIN, {})
    storage = await _async_get_storage(hass)
    bucket["load_config"] = storage.async_get_smtp_config
    bucket["send_email"] = _send_email

    await _async_register_services(hass)

    if not bucket.get(DATA_WS_REGISTERED):
        async_register_commands(hass)
        bucket[DATA_WS_REGISTERED] = True

    await async_update_password_issue(hass, storage)


async def _async_get_storage(hass: HomeAssistant) -> EmailStorage:
    """Return the Store wrapper, loading it on first use."""
    bucket = hass.data.setdefault(DOMAIN, {})
    storage = bucket.get(DATA_STORAGE)
    if storage is None:
        storage = EmailStorage(hass)
        await storage.async_load()
        bucket[DATA_STORAGE] = storage
    return storage


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register legacy services used by existing HA Tools cards."""
    bucket = hass.data.setdefault(DOMAIN, {})
    if bucket.get(DATA_SERVICES_REGISTERED):
        return
    storage = await _async_get_storage(hass)

    async def handle_send(call: ServiceCall) -> None:
        """Handle ha_tools_email.send service call."""
        require_loaded(hass)
        _validated_recipients(call.data.get("to", ""))
        async def prepare():
            cfg = await storage.async_get_smtp_config()
            to = call.data.get("to", "") or cfg.get("default_recipient", "")
            if not to:
                raise user_error("smtp_no_recipient" if smtp_is_configured(cfg) else "smtp_not_configured")
            return (cfg, to, call.data.get("subject", "HA Tools Email"),
                    call.data.get("body", ""), call.data.get("html"))
        async with clear_errors():
            await async_dispatch_attempt(hass, storage, _send_email, prepare, kind="manual")

    async def handle_test(call: ServiceCall) -> None:
        """Send a test email to verify SMTP config."""
        require_loaded(hass)
        async def prepare():
            cfg = await storage.async_get_smtp_config()
            to, subject, body, html = build_test_message(cfg, hass.config.language)
            if not to:
                raise user_error("smtp_not_configured")
            return cfg, to, subject, body, html
        async with clear_errors():
            await async_send_once(hass.data[DOMAIN], ("test", storage.current_smtp_revision),
                lambda: async_dispatch_attempt(hass, storage, _send_email, prepare, kind="test"))

    async def handle_save_config(call: ServiceCall) -> None:
        """Save non-secret SMTP settings; passwords are never accepted as action data.

        Home Assistant records action data in its database, so a password passed
        here would be kept in the recorder history and in every backup.
        """
        require_loaded(hass)
        if "password" in call.data:
            raise ServiceValidationError(
                "Passwords can no longer be passed as action data because Home Assistant "
                "stores action data in its database. Set the password in "
                f"{SETTINGS_HINT}, or pass password_secret with the name of a "
                "secrets.yaml key.",
                translation_domain=DOMAIN, translation_key="password_in_action",
            )
        current = await storage.async_get_smtp_config()
        password = current.get("password", "")
        secret_key = str(call.data.get(CONF_PASSWORD_SECRET, "") or "").strip()
        if secret_key:
            keys = await hass.async_add_executor_job(_list_secrets, hass)
            if secret_key not in keys:
                raise ServiceValidationError(
                    f"secrets.yaml has no key named '{secret_key}'",
                    translation_domain=DOMAIN, translation_key="unknown_secret_key",
                    translation_placeholders={"key": secret_key},
                )
            password = secret_reference(secret_key)
        data = {
            "server": call.data.get("server", ""),
            "port": int(call.data.get("port", 587)),
            "username": call.data.get("username", ""),
            "password": password,
            "sender": call.data.get("sender", ""),
            "encryption": call.data.get("encryption", "starttls"),
            "default_recipient": call.data.get("default_recipient", ""),
        }
        await storage.async_save_smtp_config(data)
        await async_update_password_issue(hass, storage)

    async def handle_get_config(call: ServiceCall) -> ServiceResponse:
        """Return non-secret SMTP state to an administrator."""
        require_loaded(hass)
        cfg = await storage.async_get_smtp_config()
        raw_pwd = str(cfg.get("password", ""))
        return {
            "server": cfg.get("server", ""),
            "port": cfg.get("port", SMTP_DEFAULTS["port"]),
            "username": cfg.get("username", ""),
            "sender": cfg.get("sender", ""),
            "encryption": cfg.get("encryption", SMTP_DEFAULTS["encryption"]),
            "default_recipient": cfg.get("default_recipient", ""),
            "uses_secret": raw_pwd.startswith("!secret "),
            "configured": smtp_is_configured(cfg),
        }

    async def handle_list_secrets(call: ServiceCall) -> ServiceResponse:
        """Return list of available secret keys from secrets.yaml."""
        require_loaded(hass)
        keys = await hass.async_add_executor_job(_list_secrets, hass)
        return {"secrets": keys}

    async def handle_send_energy_report(call: ServiceCall) -> ServiceResponse:
        require_loaded(hass)
        from .scheduler import async_send_now
        from .delivery import normalize_channels
        # HA supplies this identity; action data cannot inject an actor.
        actor = call.context.user_id
        if not actor:
            service = hass.data[DOMAIN].get('energy_analysis')
            if service is None:
                raise ServiceValidationError('energy_analysis_not_ready')
            actor = service._automation_actor()
        async with clear_errors():
            result = await async_send_now(hass,kind='energy_report',
                cadence=call.data.get('cadence','daily'),actor=actor,
                channels=normalize_channels(call.data.get('targets')),
                period_mode='calendar',report_timezone=hass.config.time_zone,
                **({'date':call.data['date']} if 'date' in call.data else {}))
        from datetime import datetime, timezone
        return {'at':datetime.now(timezone.utc).isoformat(),
                'result':result['status'],'channel':result['channel'],
                'attempt_id':result['attempt_id']}

    _register_admin_response_service(hass,DOMAIN,'send_energy_report',handle_send_energy_report,
        schema=vol.Schema({vol.Optional('cadence',default='daily'):vol.In(['daily','weekly','monthly']),
            vol.Optional('targets'):[cv.string],
            vol.Optional('date'):cv.string}),supports_response=SupportsResponse.OPTIONAL)

    async def handle_send_log_digest(call: ServiceCall) -> ServiceResponse:
        """Same log-digest path as the admin websocket send_now and Send now button."""
        require_loaded(hass)
        from .scheduler import async_send_now
        recipients = _validated_recipients(call.data.get('to', ''))
        async with clear_errors():
            result = await async_send_now(hass, kind='log_digest',
                cadence=call.data.get('cadence', 'daily'), recipients=recipients,
                **({'period_mode': call.data['period_mode']} if 'period_mode' in call.data else {}),
                **({'max_entries': call.data['max_entries']} if 'max_entries' in call.data else {}))
        from datetime import datetime, timezone
        return {'at': datetime.now(timezone.utc).isoformat(),
                'result': result['status'], 'channel': 'email',
                'attempt_id': result['attempt_id']}

    _register_admin_response_service(hass, DOMAIN, 'send_log_digest', handle_send_log_digest,
        schema=vol.Schema({vol.Optional('cadence', default='daily'): vol.In(['daily', 'weekly', 'monthly']),
            vol.Optional('to'): cv.string,
            vol.Optional('period_mode'): vol.In(['rolling', 'calendar']),
            vol.Optional('max_entries'): vol.All(vol.Coerce(int), vol.Range(min=1, max=1000))}),
        supports_response=SupportsResponse.OPTIONAL)

    async def handle_send_now(call: ServiceCall) -> ServiceResponse:
        """Send one existing schedule now (administrators and automations only).

        The per-schedule Send now button calls this action in the presser's
        context, so the same administrator check applies to both.
        """
        require_loaded(hass)
        native = hass.data.get(DOMAIN, {}).get("email_native")
        key = native.key_for_schedule(call.data["schedule_id"]) if native is not None else None
        if key is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unknown_schedule")
        result = await native.async_send(key, call.context.user_id)
        from datetime import datetime, timezone
        return {"at": datetime.now(timezone.utc).isoformat(), "result": result["status"],
                "channel": result.get("channel", "email"), "attempt_id": result["attempt_id"]}

    _register_admin_response_service(hass, DOMAIN, "send_now", handle_send_now,
        schema=vol.Schema({vol.Required("schedule_id"): vol.All(cv.string, vol.Length(min=1, max=128))}),
        supports_response=SupportsResponse.OPTIONAL)

    # Register services
    async_register_admin_service(
        hass, DOMAIN, "send", handle_send,
        schema=vol.Schema({
            vol.Optional("to"): cv.string,
            vol.Required("subject"): cv.string,
            vol.Required("body"): cv.string,
            vol.Optional("html"): cv.string,
        }),
    )

    async_register_admin_service(
        hass, DOMAIN, "test", handle_test,
        schema=vol.Schema({}),
    )

    async_register_admin_service(
        hass, DOMAIN, "save_config", handle_save_config,
        schema=vol.Schema({
            vol.Required("server"): cv.string,
            vol.Required("port"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            # Empty for a relay that accepts mail without a login.
            vol.Optional("username", default=""): cv.string,
            # Accepted only to return a clear error; never stored.
            vol.Optional("password"): cv.string,
            vol.Optional(CONF_PASSWORD_SECRET): cv.string,
            vol.Required("sender"): cv.string,
            vol.Required("encryption"): vol.In(list(VALID_ENCRYPTION)),
            vol.Optional("default_recipient", default=""): cv.string,
        }),
    )

    _register_admin_response_service(
        hass, DOMAIN, "get_config", handle_get_config,
        schema=vol.Schema({}),
    )

    _register_admin_response_service(
        hass, DOMAIN, "list_secrets", handle_list_secrets,
        schema=vol.Schema({}),
    )

    _LOGGER.info(
        "HA Tools Email actions registered: send, test, save_config, "
        "get_config, list_secrets, send_energy_report, send_log_digest, send_now"
    )
    bucket[DATA_SERVICES_REGISTERED] = True


def _register_admin_response_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    handler: Callable[[ServiceCall], Awaitable[ServiceResponse]],
    *,
    schema: vol.Schema,
    supports_response=SupportsResponse.ONLY,
) -> None:
    """Register an admin response service across supported HA versions."""
    if "supports_response" in inspect.signature(
        async_register_admin_service
    ).parameters:
        async_register_admin_service(
            hass,
            domain,
            service,
            handler,
            schema=schema,
            supports_response=supports_response,
        )
        return

    async def admin_handler(call: ServiceCall) -> ServiceResponse:
        """Backport the helper's fail-closed gate while preserving responses."""
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None:
                raise UnknownUser(context=call.context)
            if not user.is_admin:
                raise Unauthorized(context=call.context)
        return await handler(call)

    hass.services.async_register(
        domain,
        service,
        admin_handler,
        schema=schema,
        supports_response=supports_response,
    )
