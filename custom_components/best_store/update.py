"""One update entity per repository."""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_AUTO_UPDATE, NOT_INSTALLED
from .entity import RepoEntity
from .manager import StoreEntry, is_newer, repo_options


async def async_setup_entry(
    hass: HomeAssistant, entry: StoreEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add entities."""
    for subentry in entry.runtime_data.subentries:
        async_add_entities(
            [RepoUpdate(entry.runtime_data, subentry, "update")],
            config_subentry_id=subentry.subentry_id,
        )


class RepoUpdate(RepoEntity, UpdateEntity):
    """Installed and newest version."""

    _attr_name = None
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.SPECIFIC_VERSION
        | UpdateEntityFeature.RELEASE_NOTES
    )

    @property
    def title(self) -> str:
        """Shown in the update dialog."""
        return self.repo.split("/")[1]

    @property
    def auto_update(self) -> bool:
        """Installs new versions by itself."""
        return repo_options(self.subentry)[CONF_AUTO_UPDATE]

    @property
    def installed_version(self) -> str | None:
        """Installed version."""
        return self.record.get("version") or NOT_INSTALLED

    @property
    def latest_version(self) -> str | None:
        """Newest version."""
        latest = self.state_data.latest
        return latest.version if latest else self.record.get("version")

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Compare, also for branches and before the first installation."""
        latest = self.state_data.latest
        if installed_version == NOT_INSTALLED or latest is None:
            return installed_version == NOT_INSTALLED
        return is_newer(latest, installed_version)

    @property
    def release_url(self) -> str | None:
        """Release page."""
        return self.state_data.latest.url if self.state_data.latest else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Details for automations."""
        record = self.record
        return {
            "repository": self.repo,
            "kind": record.get("kind"),
            "domain": record.get("domain"),
            "previous_version": (record.get("previous") or {}).get("version"),
            "restart_needed": bool(record.get("restart_pending")),
            "available_versions": [r.version for r in self.state_data.releases[:15]],
            "error": self.state_data.error,
        }

    async def async_release_notes(self) -> str | None:
        """Notes of the newest version."""
        return self.state_data.latest.notes if self.state_data.latest else None

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Install."""
        await self.coordinator.install(self.subentry, version)
