"""Switches for Batteriplanerare – quick settings for the planner itself.

They only change the planner's own options and the simulated battery; nothing else in
Home Assistant is touched (shadow mode).
"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_ALLOW_EXPORT, DOMAIN
from .sensor import _Entity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([AllowExportSwitch(c), SellNowSwitch(c)])


class AllowExportSwitch(_Entity, SwitchEntity):
    """Same setting as "Tillåt försäljning från batteriet" in the options form."""

    _attr_icon = "mdi:transmission-tower-export"

    def __init__(self, c):
        super().__init__(c, "allow_export", "Tillåt export")

    @property
    def is_on(self):
        return bool(self.coordinator._opt(CONF_ALLOW_EXPORT))

    async def async_turn_on(self, **kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        entry = self.coordinator.entry
        # The options form saves every field, but an entry may still only have data
        options = {**entry.data, **entry.options, CONF_ALLOW_EXPORT: value}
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
