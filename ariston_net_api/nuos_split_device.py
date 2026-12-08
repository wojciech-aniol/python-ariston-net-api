"""Nuos split device class for Ariston module."""

from __future__ import annotations

import logging
from typing import Any

from .ariston_api import AristonAPI
from .base_device import _menu_item_field
from .const import (
    NuosSplitHpState,
    NuosSplitMenuItem,
    NuosSplitOperativeMode,
    NuosSplitProperties,
    PlantData,
    PropertyType,
    SlpDeviceSettings,
)
from .velis_device import AristonVelisDevice

_LOGGER = logging.getLogger(__name__)


def _known(temperature: float | None, name: str) -> float:
    """Return a setpoint, or raise when the cloud has not sent it"""
    if temperature is None:
        raise ValueError(f"{name} temperature is unknown")
    return temperature


class AristonNuosSplitDevice(AristonVelisDevice):
    """Class representing a physical device, it's state and properties."""

    def __init__(
        self,
        api: AristonAPI,
        attributes: dict[str, Any],
    ) -> None:
        super().__init__(api, attributes)
        self.menu_items: list[dict[str, Any]] = []

    @property
    def plant_data(self) -> PlantData:
        """Final string to get plant data"""
        return PlantData.Slp

    @property
    def anti_legionella_on_off(self) -> str:
        """Final string to get anti-legionella-on-off"""
        return SlpDeviceSettings.SLP_ANTILEGIONELLA_ON_OFF

    @property
    def consumption_type(self) -> str:
        """String to get consumption type"""
        return "DhwHeatingPumpElec%2CDhwResistorElec"

    @property
    def water_heater_mode(self) -> type[NuosSplitOperativeMode]:
        """Return the water heater mode class"""
        return NuosSplitOperativeMode

    @property
    def max_setpoint_temp(self) -> str:
        return SlpDeviceSettings.SLP_MAX_SETPOINT_TEMPERATURE

    @property
    def water_heater_current_temperature(self) -> float | None:
        """Get water heater current temperature"""
        return self.data.get(NuosSplitProperties.WATER_TEMP, None)

    @property
    def water_heater_target_temperature(self) -> float | None:
        """Get water heater target temperature"""
        return self.data.get(NuosSplitProperties.COMFORT_TEMP, None)

    @property
    def water_heater_reduced_temperature(self) -> float | None:
        """Get water heater reduced temperature"""
        return self.data.get(NuosSplitProperties.REDUCED_TEMP, None)

    @property
    def water_heater_maximum_setpoint_temperature_minimum(self) -> float | None:
        """Get water heater maximum setpoint temperature minimum"""
        return self.plant_settings.get(
            SlpDeviceSettings.SLP_MAX_SETPOINT_TEMPERATURE_MIN, None
        )

    @property
    def water_heater_maximum_setpoint_temperature_maximum(self) -> float | None:
        """Get water heater maximum setpoint maximum temperature"""
        return self.plant_settings.get(
            SlpDeviceSettings.SLP_MAX_SETPOINT_TEMPERATURE_MAX, None
        )

    @property
    def water_heater_minimum_setpoint_temperature(self) -> float | None:
        """Get water heater minimum setpoint temperature value"""
        return self.plant_settings.get(
            SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE, None
        )

    @property
    def water_heater_minimum_setpoint_temperature_minimum(self) -> float | None:
        """Get water heater minimum setpoint temperature minimum"""
        return self.plant_settings.get(
            SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE_MIN, None
        )

    @property
    def water_heater_minimum_setpoint_temperature_maximum(self) -> float | None:
        """Get water heater minimum setpoint maximum temperature"""
        return self.plant_settings.get(
            SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE_MAX, None
        )

    @property
    def water_heater_preheating_on_off(self) -> bool | None:
        """Get water heater preheating on off"""
        return self.plant_settings.get(SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF, None)

    @property
    def water_heater_heating_rate(self) -> float | None:
        """Get water heater heating rate"""
        return self.plant_settings.get(SlpDeviceSettings.SLP_HEATING_RATE, None)

    @property
    def water_heater_boost(self) -> bool | None:
        """Get water heater boost"""
        return self.data.get(NuosSplitProperties.BOOST_ON, None)

    @property
    def water_heater_mode_value(self) -> int | None:
        """Get water heater mode value"""
        return self.data.get(NuosSplitProperties.OP_MODE, None)

    @property
    def hp_state_value(self) -> int | None:
        """Get heat pump state value"""
        return self.data.get(NuosSplitProperties.HP_STATE, None)

    @property
    def hp_state_text(self) -> str | None:
        """Get heat pump state name, None when missing or unknown"""
        value = self.hp_state_value
        if value is None:
            return None
        try:
            return NuosSplitHpState(value).name
        except ValueError:
            _LOGGER.debug("Unknown heat pump state value: %s", value)
            return None

    @property
    def hp_state_texts(self) -> list[str]:
        """Get the heat pump state names"""
        return [state.name for state in NuosSplitHpState]

    @property
    def is_antileg(self) -> bool | None:
        """Is anti-legionella cycle running"""
        text = self.hp_state_text
        if text is None:
            return None
        return text == NuosSplitHpState.ANTILEGIONELLA.name

    @property
    def power_consumption_value(self) -> float | None:
        """Get power consumption value, from the menu items"""
        return _menu_item_field(
            self.menu_items, NuosSplitMenuItem.POWER_CONSUMPTION, PropertyType.VALUE
        )

    # Not part of update_state: it is one more request.
    def update_menu_items(self) -> None:
        """Update the menu items from the cloud"""
        self.menu_items = self.api.get_menu_items(self.gw, list(NuosSplitMenuItem))

    async def async_update_menu_items(self) -> None:
        """Async update the menu items from the cloud"""
        self.menu_items = await self.api.async_get_menu_items(
            self.gw, list(NuosSplitMenuItem)
        )

    def set_water_heater_boost(self, boost: bool):
        """Set water heater boost"""
        self.api.set_nous_boost(self.gw, boost)
        self.data[NuosSplitProperties.BOOST_ON] = boost

    async def async_set_water_heater_boost(self, boost: bool):
        """Set water heater boost"""
        await self.api.async_set_nous_boost(self.gw, boost)
        self.data[NuosSplitProperties.BOOST_ON] = boost

    def _set_water_heater_temperature(self, temperature: float, reduced: float):
        """Set water heater temperature"""
        self.api.set_nuos_temperature(
            self.gw,
            temperature,
            reduced,
            self.water_heater_target_temperature,
            self.water_heater_reduced_temperature,
        )
        self.data[NuosSplitProperties.COMFORT_TEMP] = temperature
        self.data[NuosSplitProperties.REDUCED_TEMP] = reduced

    def set_water_heater_temperature(self, temperature: float):
        """Set water heater temperature"""
        if self.water_heater_reduced_temperature is None:
            self.update_state()
        reduced = _known(self.water_heater_reduced_temperature, "Reduced")
        self._set_water_heater_temperature(temperature, reduced)

    async def _async_set_water_heater_temperature(
        self, temperature: float, reduced: float
    ):
        """Async set water heater temperature"""
        await self.api.async_set_nuos_temperature(
            self.gw,
            temperature,
            reduced,
            self.water_heater_target_temperature,
            self.water_heater_reduced_temperature,
        )
        self.data[NuosSplitProperties.COMFORT_TEMP] = temperature
        self.data[NuosSplitProperties.REDUCED_TEMP] = reduced

    async def async_set_water_heater_temperature(self, temperature: float):
        """Async set water heater temperature"""
        if self.water_heater_reduced_temperature is None:
            await self.async_update_state()
        reduced = _known(self.water_heater_reduced_temperature, "Reduced")
        await self._async_set_water_heater_temperature(temperature, reduced)

    def set_water_heater_reduced_temperature(self, temperature: float):
        """Set water heater reduced temperature"""
        if self.water_heater_target_temperature is None:
            self.update_state()
        comfort = _known(self.water_heater_target_temperature, "Comfort")
        self._set_water_heater_temperature(comfort, temperature)

    async def async_set_water_heater_reduced_temperature(self, temperature: float):
        """Set water heater reduced temperature"""
        if self.water_heater_target_temperature is None:
            await self.async_update_state()
        comfort = _known(self.water_heater_target_temperature, "Comfort")
        await self._async_set_water_heater_temperature(comfort, temperature)

    def set_water_heater_operation_mode(self, operation_mode: str):
        """Set water heater operation mode"""
        mode = NuosSplitOperativeMode[operation_mode]
        if self.water_heater_mode_value is None:
            self.update_state()
        self.api.set_nuos_mode(self.gw, mode, self.water_heater_mode_value)
        self.data[NuosSplitProperties.OP_MODE] = mode.value

    async def async_set_water_heater_operation_mode(self, operation_mode: str):
        """Async set water heater operation mode"""
        mode = NuosSplitOperativeMode[operation_mode]
        if self.water_heater_mode_value is None:
            await self.async_update_state()
        await self.api.async_set_nuos_mode(self.gw, mode, self.water_heater_mode_value)
        self.data[NuosSplitProperties.OP_MODE] = mode.value

    def set_min_setpoint_temp(self, min_setpoint_temp: float):
        """Set water heater minimum setpoint temperature"""
        self.api.set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE,
            min_setpoint_temp,
            self.plant_settings[SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE],
        )
        self.plant_settings[SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE] = (
            min_setpoint_temp
        )

    async def async_set_min_setpoint_temp(self, min_setpoint_temp: float):
        """Async set water heater minimum setpoint temperature"""
        await self.api.async_set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE,
            min_setpoint_temp,
            self.plant_settings[SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE],
        )
        self.plant_settings[SlpDeviceSettings.SLP_MIN_SETPOINT_TEMPERATURE] = (
            min_setpoint_temp
        )

    def set_preheating(self, preheating: bool):
        """Set water heater preheating"""
        self.api.set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF,
            preheating,
            self.plant_settings[SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF],
        )
        self.plant_settings[SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF] = preheating

    async def async_set_preheating(self, preheating: bool):
        """Async set water heater preheating"""
        await self.api.async_set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF,
            preheating,
            self.plant_settings[SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF],
        )
        self.plant_settings[SlpDeviceSettings.SLP_PRE_HEATING_ON_OFF] = preheating

    def set_heating_rate(self, heating_rate: float):
        """Set water heater heating rate"""
        self.api.set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_HEATING_RATE,
            heating_rate,
            self.plant_settings[SlpDeviceSettings.SLP_HEATING_RATE],
        )
        self.plant_settings[SlpDeviceSettings.SLP_HEATING_RATE] = heating_rate

    async def async_set_heating_rate(self, heating_rate: float):
        """Async set water heater heating rate"""
        await self.api.async_set_velis_plant_setting(
            self.plant_data,
            self.gw,
            SlpDeviceSettings.SLP_HEATING_RATE,
            heating_rate,
            self.plant_settings[SlpDeviceSettings.SLP_HEATING_RATE],
        )
        self.plant_settings[SlpDeviceSettings.SLP_HEATING_RATE] = heating_rate
