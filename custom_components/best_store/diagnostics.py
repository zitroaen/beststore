"""Diagnostics without credentials."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_CLIENT_ID, CONF_LOGIN, CONF_REFRESH_TOKEN, CONF_TOKEN
from .manager import StoreEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: StoreEntry) -> dict[str, Any]:
    """Return state for a bug report."""
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(
            dict(entry.data), {CONF_TOKEN, CONF_REFRESH_TOKEN, CONF_CLIENT_ID, CONF_LOGIN}
        ),
        "options": dict(entry.options),
        "repositories": [dict(s.data) for s in coordinator.subentries],
        "installed": coordinator.installer.records,
        "latest": {
            repo: {"version": s.latest.version if s.latest else None, "error": s.error}
            for repo, s in (coordinator.data or {}).items()
        },
    }
