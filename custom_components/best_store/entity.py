"""Shared entity code."""

from __future__ import annotations

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_REPO, DOMAIN
from .files import slug
from .manager import AccountCoordinator, RepoState


class RepoEntity(CoordinatorEntity[AccountCoordinator]):
    """Belongs to one repository."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AccountCoordinator, subentry: ConfigSubentry, key: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.subentry = subentry
        self.repo: str = subentry.data[CONF_REPO]
        owner, name = self.repo.split("/")
        self._attr_unique_id = f"{slug(self.repo)}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.repo.lower())},
            name=name,
            manufacturer=owner,
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=f"https://github.com/{self.repo}",
        )

    @property
    def state_data(self) -> RepoState:
        """What GitHub says."""
        return (self.coordinator.data or {}).get(self.repo) or RepoState()

    @property
    def record(self) -> dict:
        """What is installed."""
        return self.coordinator.installer.record(self.repo) or {}
