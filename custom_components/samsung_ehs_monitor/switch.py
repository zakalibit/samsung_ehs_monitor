"""Local operating power control for the EHS space-heating zone."""
from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import SmartThingsError
from .const import DOMAIN
from .decoder import field


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.data.get("local_host"):
        async_add_entities([SamsungEHSPowerSwitch(hass.data[DOMAIN][entry.entry_id])])


class SamsungEHSPowerSwitch(CoordinatorEntity, SwitchEntity):
    key = "heating_power"
    _attr_has_entity_name = True
    _attr_name = "Heating power"
    _attr_icon = "mdi:heat-pump"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_{self.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, coordinator.device_id)},
            "name": "Samsung EHS Monitor", "manufacturer": "Samsung",
        }

    @property
    def available(self):
        return super().available and self.is_on is not None

    @property
    def is_on(self):
        state = field(self.coordinator.data or {}, "INDOOR1", "switch", "switch")
        return {"on": True, "off": False}.get(state)

    async def _set_power(self, enabled):
        try:
            await self.coordinator.client.set_power(enabled)
        except SmartThingsError as exc:
            self.coordinator.record_failure("Local control", str(exc), "power_command")
            raise HomeAssistantError(str(exc)) from exc
        # Read the actual appliance state; no optimistic toggle or heat samples.
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError("Power command confirmed, but refreshing heat-pump telemetry failed")

    async def async_turn_on(self, **kwargs):
        await self._set_power(True)

    async def async_turn_off(self, **kwargs):
        await self._set_power(False)
