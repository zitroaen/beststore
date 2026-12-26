"""Switch for all messages of an account."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_NOTIFY_ENABLED, DOMAIN
from .manager import StoreEntry


async def async_setup_entry(
    hass: HomeAssistant, entry: StoreEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the switch."""
    async_add_entities([MessageSwitch(entry)])


class MessageSwitch(SwitchEntity):
    """Messages on or off, without opening the settings."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "messages"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: StoreEntry) -> None:
        """Initialize."""
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_messages"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def is_on(self) -> bool:
        """Whether messages are sent."""
        return self._entry.options.get(CONF_NOTIFY_ENABLED, True)

    def _set(self, value: bool) -> None:
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_NOTIFY_ENABLED: value}
        )
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Send messages."""
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stay quiet."""
        self._set(False)
