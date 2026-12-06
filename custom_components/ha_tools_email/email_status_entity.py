"""Contract entities for dashboard cards (found by platform and translation_key)."""
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN


class EmailStatusEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, status, entry, key):
        self.status = status
        self._attr_translation_key = key
        self._attr_unique_id = f'{entry.entry_id}_{key}'
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f'{entry.entry_id}_reports')}, name='HA Tools Email',
            manufacturer='HA Tools', model='Reports', entry_type=DeviceEntryType.SERVICE)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.status.async_add_listener(self.async_write_ha_state))


class LogCountSensor(EmailStatusEntity, SensorEntity):
    """ERROR+CRITICAL or WARNING entries in the last 24 h, from the log stream."""
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, status, entry, key, field):
        super().__init__(status, entry, key)
        self.field = field

    @property
    def available(self):
        return self.status.running and self.status.counts is not None

    @property
    def native_value(self):
        counts = self.status.counts
        return counts[self.field] if counts else None

    @property
    def extra_state_attributes(self):
        counts = self.status.counts
        if not counts:
            return {}
        # Numbers only: how much of the 24 h window was observed.
        return {'covered_seconds': counts['covered_seconds'], 'requested_seconds': counts['requested_seconds']}


class LastSentSensor(EmailStatusEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self):
        return self.status.running

    @property
    def native_value(self):
        return self.status.last_sent


class SmtpConfiguredSensor(EmailStatusEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self):
        return self.status.running and self.status.smtp_configured is not None

    @property
    def is_on(self):
        return self.status.smtp_configured


def sensors(status, entry):
    return [LogCountSensor(status, entry, 'log_errors_24h', 'errors'),
            LogCountSensor(status, entry, 'log_warnings_24h', 'warnings'),
            LastSentSensor(status, entry, 'last_sent')]
