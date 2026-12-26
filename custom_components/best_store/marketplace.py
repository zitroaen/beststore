"""Take repositories over from Home Assistant's Marketplace.

The Marketplace refuses to let go of an integration that is set up: its entries
would have to be deleted first, and with them the settings. Here the repository
only changes its owner. The Marketplace forgets that it installed the files, the
files themselves are not touched by it.

This uses internals of the Marketplace. ``check`` therefore looks at all of them
before anything is changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import KIND_CARD, KIND_INTEGRATION, LOGGER

DOMAIN = "marketplace"
KINDS = {"integration": KIND_INTEGRATION, "plugin": KIND_CARD}


class HandoverError(Exception):
    """The Marketplace cannot hand the repository over."""


@dataclass
class Installed:
    """What the Marketplace has installed."""

    kind: str
    version: str
    folder: Path
    domain: str | None
    file: str | None
    pending_restart: bool


def _manager(hass: HomeAssistant) -> Any:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return getattr(entry, "runtime_data", None)
    return None


def _repository(hass: HomeAssistant, repo: str) -> Any:
    if (manager := _manager(hass)) is None:
        return None
    try:
        repository = manager.repositories.get_by_full_name(repo)
        return repository if repository is not None and repository.data.installed else None
    except AttributeError:
        return None


def owns(hass: HomeAssistant, repo: str) -> bool:
    """Whether the Marketplace has installed this repository."""
    return _repository(hass, repo) is not None


def check(hass: HomeAssistant, repo: str) -> Installed:
    """Describe the installation. Raises if a handover is not possible, changes nothing."""
    if (repository := _repository(hass, repo)) is None:
        raise HandoverError("The Marketplace has not installed this repository")
    try:
        if repository.installing:
            raise HandoverError("The Marketplace is just installing this repository")
        manager, data = repository.marketplace, repository.data
        for needed in (
            repository.async_remove_entity_device,
            repository.async_dispatch_changed,
            repository.remove,
            manager.data.async_write,
            manager.common.custom_repositories.discard,
            repository._install_lock.acquire,  # noqa: SLF001
            manager.filesystem_lock.acquire,
        ):
            if not callable(needed):
                raise TypeError(needed)
        kind = KINDS.get(str(data.category))
        version = data.installed_version or data.installed_commit
        local = repository.content.path.local
        _ = data.installed_commit
        pending = bool(repository.pending_restart)
        domain, file = data.domain, data.file_name
    except (AttributeError, TypeError) as err:
        LOGGER.warning("The Marketplace has changed, no handover possible: %r", err)
        raise HandoverError("This version of the Marketplace is not supported yet") from err
    if kind is None:
        raise HandoverError("Only integrations and cards can be taken over")
    if not version or not local or (kind == KIND_INTEGRATION and not domain):
        raise HandoverError("The Marketplace does not know enough about this installation")
    return Installed(
        kind,
        str(version),
        Path(local),
        domain if kind == KIND_INTEGRATION else None,
        str(file).split("/")[-1] if kind == KIND_CARD and file else None,
        pending,
    )


async def release(hass: HomeAssistant, repo: str) -> None:
    """Make the Marketplace forget the installation. No file is touched."""
    repository = _repository(hass, repo)
    if repository is None:
        return
    manager = repository.marketplace
    async with repository._install_lock, manager.filesystem_lock:  # noqa: SLF001
        data = repository.data
        repo_id = data.id
        before = (data.installed, data.installed_version, data.installed_commit)
        data.installed, data.installed_version, data.installed_commit = False, None, None
        try:
            # Saved first: only what is on disk counts after a restart.
            await manager.data.async_write()
        except Exception:
            data.installed, data.installed_version, data.installed_commit = before
            raise
        # From here on the handover is complete, the rest is tidying up.
        try:
            repository.async_dispatch_changed("uninstall")
            if repo_id in manager.common.custom_repositories:
                repository.remove()
                manager.common.custom_repositories.discard(repo_id)
                await manager.data.async_write()
        except Exception:
            LOGGER.warning("%s stays listed in the Marketplace", repo, exc_info=True)
        try:
            await repository.async_remove_entity_device()
        except Exception:
            LOGGER.warning("The Marketplace's device of %s stays", repo, exc_info=True)
        for domain, issue_id in list(ir.async_get(hass).issues):
            if domain == DOMAIN and issue_id.startswith(
                (f"removed_{repo_id}", f"restart_required_{repo_id}_")
            ):
                ir.async_delete_issue(hass, DOMAIN, issue_id)
