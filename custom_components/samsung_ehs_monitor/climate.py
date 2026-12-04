"""Local zone-one power, operating mode and controller target temperature."""
from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import SmartThingsError
from .const import DOMAIN
from .decoder import field
from .performance import number


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.data.get('local_host'):
        async_add_entities([SamsungEHSClimate(hass.data[DOMAIN][entry.entry_id])])


class SamsungEHSClimate(CoordinatorEntity, ClimateEntity):
    key = "heating_control"
    _attr_has_entity_name = True
    _attr_name = 'Heating control'
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE |
                                ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF)

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f'{coordinator.device_id}_{self.key}'
        self._attr_device_info = {
            'identifiers': {(DOMAIN, coordinator.device_id)},
            'name': 'Samsung EHS Monitor', 'manufacturer': 'Samsung',
        }

    @property
    def controls(self):
        return (self.coordinator.data or {}).get('_local_controls', {})

    @property
    def available(self):
        lo, hi, step = self.min_temp, self.max_temp, self.target_temperature_step
        return (super().available and self.hvac_mode is not None and len(self.hvac_modes) > 1
                and all(number(v) for v in (lo, hi, step)) and lo < hi and step > 0)

    @property
    def hvac_modes(self):
        return [HVACMode.OFF, *[HVACMode(mode) for mode in self.controls.get('supported_modes', [])
                               if mode in ('heat', 'cool', 'auto')]]

    @property
    def hvac_mode(self):
        power = self._read('switch', 'switch')
        if power == 'off':
            return HVACMode.OFF
        mode = self._read('airConditionerMode', 'airConditionerMode')
        return HVACMode(mode) if power == 'on' and mode in ('heat', 'cool', 'auto') else None

    def _read(self, capability, attribute):
        return field(self.coordinator.data or {}, 'INDOOR1', capability, attribute)

    @property
    def native_current_temperature(self):
        return self._read('temperatureMeasurement', 'temperature')

    @property
    def native_target_temperature(self):
        return self._read('thermostatCoolingSetpoint', 'coolingSetpoint')

    # HA 2026.11 introduced native temperature properties. Older versions
    # retain the same Celsius values through their original property names.
    if not hasattr(ClimateEntity, 'native_temperature_unit'):
        _attr_temperature_unit = UnitOfTemperature.CELSIUS
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self):
        return self.controls.get('minimum_temperature')

    @property
    def max_temp(self):
        return self.controls.get('maximum_temperature')

    @property
    def target_temperature_step(self):
        return self.controls.get('temperature_step')

    async def _command(self, method, value):
        error = None
        try:
            await getattr(self.coordinator.client, method)(value)
        except SmartThingsError as exc:
            self.coordinator.record_failure('Local control', str(exc), method)
            error = exc
        # A mode change can power on before the mode write fails. Always read
        # actual state back, including partially applied commands.
        await self.coordinator.async_refresh()
        if error is not None:
            raise HomeAssistantError(str(error)) from error
        if not self.coordinator.last_update_success:
            raise HomeAssistantError('Control command completed, but refreshing heat-pump telemetry failed')

    async def async_set_hvac_mode(self, hvac_mode):
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        elif hvac_mode in self.hvac_modes:
            await self._command('set_mode', str(hvac_mode))
        else:
            raise HomeAssistantError('This heat pump does not advertise the requested operating mode')

    async def async_set_temperature(self, **kwargs):
        if ATTR_TEMPERATURE not in kwargs:
            return
        if 'hvac_mode' in kwargs:
            await self.async_set_hvac_mode(kwargs['hvac_mode'])
            if kwargs['hvac_mode'] == HVACMode.OFF:
                return
        await self._command('set_temperature', kwargs[ATTR_TEMPERATURE])

    async def async_turn_on(self):
        await self._command('set_power', True)

    async def async_turn_off(self):
        await self._command('set_power', False)
