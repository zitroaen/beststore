"""Repair flow: restart from the notice."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import DOMAIN as HA_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult


class RestartFlow(RepairsFlow):
    """Ask, then restart."""

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> FlowResult:
        """First step."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> FlowResult:
        """Restart after confirmation."""
        if user_input is not None:
            await self.hass.services.async_call(HA_DOMAIN, "restart", blocking=False)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders=getattr(self, "placeholders", None),
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the flow."""
    from homeassistant.helpers import issue_registry as ir

    from .const import DOMAIN

    flow = RestartFlow()
    if issue := ir.async_get(hass).async_get_issue(DOMAIN, issue_id):
        flow.placeholders = issue.translation_placeholders
    return flow
