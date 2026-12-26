"""Version history per repository."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import RepoEntity
from .manager import StoreEntry


async def async_setup_entry(
    hass: HomeAssistant, entry: StoreEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add entities."""
    for subentry in entry.runtime_data.subentries:
        async_add_entities(
            [HistorySensor(entry.runtime_data, subentry, "history")],
            config_subentry_id=subentry.subentry_id,
        )


class HistorySensor(RepoEntity, SensorEntity):
    """State is the installed version, so Home Assistant's own history shows the timeline."""

    _attr_translation_key = "history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"history"})

    @property
    def available(self) -> bool:
        """What is installed is known even when GitHub is not reachable."""
        return True

    @property
    def native_value(self) -> str | None:
        """Installed version."""
        return self.record.get("version")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The list, newest first."""
        history = list(reversed(self.record.get("history", [])))
        last = next((h for h in history if h["result"] != "failed"), {})
        return {
            "last_change": last.get("time"),
            "last_change_by": last.get("how"),
            "previous_version": last.get("from"),
            "history": history,
        }
