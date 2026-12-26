"""Best Store: private GitHub repositories as cards and integrations."""

from __future__ import annotations

from pathlib import Path

import voluptuous as vol

from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_NOTIFY_ENABLED, CONF_REMOVE_FILES, CONF_REPO, DOMAIN
from .manager import AccountCoordinator, Installer, StoreEntry, repo_options

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BUTTON, Platform.SENSOR, Platform.SWITCH, Platform.UPDATE]


def _make_www(path: Path) -> bool:
    if path.is_dir():
        return False
    path.mkdir(parents=True)
    return True


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Load what is installed and register the services."""
    installer = Installer(hass)
    await installer.async_load()
    await installer.startup()
    hass.data[DOMAIN] = installer
    # Home Assistant serves /local only if the folder existed when it started.
    if await hass.async_add_executor_job(_make_www, installer.www):
        await hass.http.async_register_static_paths(
            [StaticPathConfig("/local", str(installer.www), True)]
        )

    def _find(call: ServiceCall):
        repo = call.data[CONF_REPO]
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if subentry := entry.runtime_data.find(repo):
                return entry.runtime_data, subentry
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="unknown_repository",
            translation_placeholders={"repository": repo},
        )

    async def _install(call: ServiceCall) -> dict[str, str]:
        coordinator, subentry = _find(call)
        return {"result": await coordinator.install(subentry, call.data.get("version"))}

    async def _rollback(call: ServiceCall) -> dict[str, str]:
        coordinator, subentry = _find(call)
        return {"result": await coordinator.rollback(subentry)}

    async def _refresh(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await entry.runtime_data.async_refresh()

    from homeassistant.helpers.service import async_register_admin_service

    base = {vol.Required(CONF_REPO): cv.string}
    async_register_admin_service(
        hass, DOMAIN, "install", _install, vol.Schema({**base, vol.Optional("version"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, "rollback", _rollback, vol.Schema(base),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(hass, DOMAIN, "refresh", _refresh, vol.Schema({}))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: StoreEntry) -> bool:
    """Set up one GitHub account."""
    installer: Installer = hass.data[DOMAIN]
    seen = _fingerprint(entry)
    await _remove_gone(hass, entry, installer)
    coordinator = AccountCoordinator(hass, entry, installer)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start()

    async def _changed(hass: HomeAssistant, entry: StoreEntry) -> None:
        # A refreshed token also changes the entry, but needs no reload.
        if _fingerprint(entry) != seen:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_changed))
    if _fingerprint(entry) != seen:  # changed again while this setup was running
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


def _fingerprint(entry: StoreEntry) -> tuple:
    return (
        {k: v for k, v in entry.options.items() if k != CONF_NOTIFY_ENABLED},
        {k: (dict(s.data), s.title) for k, s in entry.subentries.items()},
    )


async def _remove_gone(hass: HomeAssistant, entry: StoreEntry, installer: Installer) -> None:
    """Uninstall repositories whose subentry was deleted."""
    present = {s.data[CONF_REPO].lower() for s in entry.subentries.values()}
    for repo, record in list(installer.records.items()):
        if record.get("account") == entry.entry_id and repo not in present:
            await installer.remove(repo, record.get(CONF_REMOVE_FILES, True))
    for subentry in entry.subentries.values():
        options = repo_options(subentry)
        if record := installer.record(options[CONF_REPO]):
            record["account"] = entry.entry_id
            record[CONF_REMOVE_FILES] = options[CONF_REMOVE_FILES]


async def async_unload_entry(hass: HomeAssistant, entry: StoreEntry) -> bool:
    """Unload an account."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: StoreEntry) -> None:
    """Signing out never deletes anything that is installed."""
    if installer := hass.data.get(DOMAIN):
        installer.clients.pop(entry.entry_id, None)
        for record in installer.records.values():
            if record.get("account") == entry.entry_id:
                record["account"] = None
        await installer._save()  # noqa: SLF001
