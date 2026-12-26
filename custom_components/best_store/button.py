"""Buttons: check now, previous version."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import RepoEntity
from .manager import AccountCoordinator, StoreEntry


async def async_setup_entry(
    hass: HomeAssistant, entry: StoreEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add entities."""
    async_add_entities([CheckButton(entry.runtime_data)])
    for subentry in entry.runtime_data.subentries:
        async_add_entities(
            [RollbackButton(entry.runtime_data, subentry, "rollback")],
            config_subentry_id=subentry.subentry_id,
        )


class CheckButton(CoordinatorEntity[AccountCoordinator], ButtonEntity):
    """Look for new versions now."""

    _attr_has_entity_name = True
    _attr_translation_key = "check"

    def __init__(self, coordinator: AccountCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_check"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"Best Store {entry.title}",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Also usable after a failed check."""
        return True

    async def async_press(self) -> None:
        """Check."""
        await self.coordinator.async_refresh()


class RollbackButton(RepoEntity, ButtonEntity):
    """Return to the version before."""

    _attr_translation_key = "rollback"
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def available(self) -> bool:
        """Only with a saved version."""
        return bool(self.record.get("previous"))

    async def async_press(self) -> None:
        """Roll back."""
        await self.coordinator.rollback(self.subentry)
