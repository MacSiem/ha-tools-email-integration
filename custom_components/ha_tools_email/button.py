"""Per-schedule Send now: the administrator-only send_now action, in the presser's context."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .email_entity import EmailScheduleEntity

SERVICE_SEND_NOW = 'send_now'


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN]['email_native']
    coordinator.register_platform(async_add_entities,
        lambda key: [EmailSendButton(coordinator, key, 'send')])


class EmailSendButton(EmailScheduleEntity, ButtonEntity):
    async def async_press(self):
        schedule_id = self.coordinator.identities.get(self.key)
        if schedule_id is None:
            raise HomeAssistantError('Email schedule unavailable', translation_domain=DOMAIN,
                                     translation_key='report_not_available')
        # Same action and the same administrator check as a script or card;
        # the press context carries the presser, never a stored identity.
        await self.hass.services.async_call(DOMAIN, SERVICE_SEND_NOW, {'schedule_id': schedule_id},
                                            blocking=True, context=self._context)
