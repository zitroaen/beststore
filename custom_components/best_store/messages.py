"""Tell the user about installed versions."""

from __future__ import annotations

from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_NOTIFY,
    CONF_NOTIFY_ENABLED,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_TARGETS,
    DEFAULT_NOTIFY_EVENTS,
    DEFAULT_NOTIFY_TARGETS,
    DOMAIN,
    LOGGER,
    TARGET_HA,
)
from .files import slug


@callback
def wanted(entry_options: Any, repo_options: dict[str, Any], event: str) -> bool:
    """Whether the user wants to hear about this."""
    return (
        entry_options.get(CONF_NOTIFY_ENABLED, True)
        and repo_options[CONF_NOTIFY]
        and event in entry_options.get(CONF_NOTIFY_EVENTS, DEFAULT_NOTIFY_EVENTS)
    )


@callback
def push_services(hass: HomeAssistant) -> list[str]:
    """Notify services that can be chosen."""
    general = {"notify", "send_message", TARGET_HA}
    return sorted(s for s in hass.services.async_services_for_domain("notify") if s not in general)


async def send(
    hass: HomeAssistant,
    entry_options: Any,
    event: str,
    repo: str,
    url: str | None,
    placeholders: dict[str, str],
) -> None:
    """Send to every chosen target. A failing target never disturbs an installation."""
    texts = await async_get_translations(hass, hass.config.language, "exceptions", {DOMAIN})
    name = repo.split("/")[1]

    def _text(key: str) -> str:
        text = texts.get(f"component.{DOMAIN}.exceptions.notify_{key}.message", key)
        for placeholder, value in {"name": name, **placeholders}.items():
            text = text.replace("{" + placeholder + "}", value)
        return text

    title, message = _text(f"{event}_title"), _text(event)
    for target in entry_options.get(CONF_NOTIFY_TARGETS, DEFAULT_NOTIFY_TARGETS):
        if target == TARGET_HA:
            link = f"\n\n[GitHub]({url})" if url else ""
            persistent_notification.async_create(
                hass, message + link, title, f"{DOMAIN}_{slug(repo)}"
            )
            continue
        data: dict[str, Any] = {"title": title, "message": message}
        if target.startswith("mobile_app_"):
            data["data"] = {"tag": f"{DOMAIN}_{slug(repo)}", "group": DOMAIN}
            if url:
                data["data"] |= {"url": url, "clickAction": url}
        try:
            await hass.services.async_call("notify", target, data, blocking=True)
        except Exception as err:  # noqa: BLE001
            LOGGER.warning("The message to notify.%s could not be sent: %s", target, err)
