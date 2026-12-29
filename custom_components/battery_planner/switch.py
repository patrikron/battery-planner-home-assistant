"""Switches for Batteriplanerare – quick settings for the planner itself.

"Tillåt export" and "Spara billig el" are the same settings as in the options form.
"Sälj nu" only changes the simulated battery.
"Stoppa batteriet" and "Använd batteriet" override the plan on the real inverter and only work
in control mode; in shadow mode they stay off and do nothing.
"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_ALLOW_EXPORT, CONF_SAVE_CHEAP, DOMAIN
from .sensor import _Entity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([OptionSwitch(c, CONF_ALLOW_EXPORT, "Tillåt export", "mdi:transmission-tower-export"),
                        OptionSwitch(c, CONF_SAVE_CHEAP, "Spara billig el", "mdi:piggy-bank-outline"),
                        SellNowSwitch(c),
                        ManualSwitch(c, "stop", "battery_stop", "Stoppa batteriet", "mdi:battery-off-outline"),
                        ManualSwitch(c, "use", "battery_use", "Använd batteriet", "mdi:battery-arrow-down-outline"),
                        ManualSwitch(c, "charge", "battery_charge_cheap", "Ladda billigt", "mdi:battery-charging-high")])


class OptionSwitch(_Entity, SwitchEntity):
    """An on/off setting from the options form, so the switch and the form always agree."""

    def __init__(self, c, option: str, name: str, icon: str):
        super().__init__(c, option, name)
        self._option = option
        self._attr_icon = icon

    @property
    def is_on(self):
        return bool(self.coordinator._opt(self._option))

    async def async_turn_on(self, **kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        if value == self.is_on:
            return   # an automation may repeat the call; do not reload for nothing
        entry = self.coordinator.entry
        # The options form saves every field, but an entry may still only have data
        options = {**entry.data, **entry.options, self._option: value}
        # The update listener reloads the entry, which plans again with the new setting
        self.hass.config_entries.async_update_entry(entry, options=options)


class SellNowSwitch(_Entity, SwitchEntity):
    """Sell from the (virtual) battery for the rest of this hour, then switch off by itself."""

    _attr_icon = "mdi:cash-fast"

    def __init__(self, c):
        super().__init__(c, "sell_now", "Sälj nu")

    @property
    def is_on(self):
        return self.coordinator.sell_now_active

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_sell_now(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_sell_now(False)


class ManualSwitch(_Entity, SwitchEntity):
    """Override the plan by hand until switched off or until the next planned grid charge.

    Stop: the battery stands still (discharge rate 0 %) and the inverter can fall asleep.
    Use: the battery covers the house (Load first, 100 %). Charge ("Ladda billigt"): the plan fills
    the battery in the cheapest known hours and keeps the energy; it ends when the battery is full.
    Only one of them is on at a time.
    """

    def __init__(self, c, value: str, key: str, name: str, icon: str):
        super().__init__(c, key, name)
        self._value = value
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.controlling

    @property
    def is_on(self):
        return self.coordinator.manual == self._value

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_manual(self._value)

    async def async_turn_off(self, **kwargs) -> None:
        if self.is_on:
            await self.coordinator.async_set_manual(None)
