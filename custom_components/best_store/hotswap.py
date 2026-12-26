"""Exchange a running custom integration without restarting Home Assistant.

Home Assistant can reload a config entry, but it never forgets code: modules,
manifests, translations and everything registered in ``async_setup`` (listeners,
web routes, commands, services) stay until a restart. This module removes what
belongs to one integration, so that the next setup starts as fresh as after a
restart. It relies on internals of Home Assistant. Therefore ``preflight`` runs
first, changes nothing, and returns the reason when a restart is the safe way.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import importlib
import sys
import threading
from collections.abc import Iterable
from pathlib import Path
from types import FunctionType, MethodType
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement

from homeassistant import loader
from homeassistant.config_entries import HANDLERS, SOURCE_IGNORE, ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HassJob, HomeAssistant
from homeassistant.helpers import storage
from homeassistant.setup import async_setup_component
from homeassistant.util import package as pkg_util

from .const import LOGGER

TRACKERS = (
    "track_state_change_data",
    "track_state_report_data",
    "track_state_added_domain_data",
    "track_state_removed_domain_data",
    "track_entity_registry_updated_data",
    "track_device_registry_updated_data",
)
RUNNING = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)


class RestartNeeded(Exception):
    """The exchange cannot be done safely while Home Assistant runs."""

    def __init__(self, reason: str) -> None:
        """Initialize with a reason key (see translations)."""
        super().__init__(reason)
        self.reason = reason


class Owner:
    """Decides whether a callback or object belongs to one integration."""

    def __init__(self, domain: str, folder: Path) -> None:
        """Initialize."""
        self.package = f"custom_components.{domain}"
        self.folder = str(folder)

    def module(self, name: Any) -> bool:
        """Whether a module name is part of the integration."""
        return isinstance(name, str) and (
            name == self.package or name.startswith(self.package + ".")
        )

    def path(self, value: Any) -> bool:
        """Whether a path lies in the integration's folder."""
        text = str(value)
        return text == self.folder or text.startswith((self.folder + "/", self.folder + "\\"))

    def owns(self, obj: Any, depth: int = 5) -> bool:
        """Look through the wrappers Home Assistant puts around callbacks."""
        if obj is None or depth < 0 or isinstance(obj, (str, bytes, int, float, HomeAssistant)):
            return False
        if isinstance(obj, Path):
            return self.path(obj)
        if isinstance(obj, HassJob):
            return self.owns(obj.target, depth - 1)
        if isinstance(obj, functools.partial):
            return self.owns(obj.func, depth - 1) or any(
                self.owns(a, depth - 1) for a in (*obj.args, *obj.keywords.values())
            )
        if isinstance(obj, MethodType):
            return self.owns(obj.__func__, 0) or self.owns(obj.__self__, depth - 1)
        if isinstance(obj, FunctionType):
            if self.module(obj.__module__):
                return True
            for cell in obj.__closure__ or ():
                try:
                    if self.owns(cell.cell_contents, depth - 1):
                        return True
                except ValueError:
                    continue
            return False
        cls = obj if isinstance(obj, type) else type(obj)
        if self.module(cls.__module__):
            return True
        if isinstance(obj, storage.Store):
            return self.owns((obj._data or {}).get("data_func"), depth - 1)  # noqa: SLF001
        # Timer objects of homeassistant.helpers.event keep the callback in a field.
        if cls.__module__ == "homeassistant.helpers.event":
            return any(
                self.owns(getattr(obj, name, None), depth - 1)
                for name in ("action", "job", "_job", "_action", "_action_as_hassjob", "_pattern_time_change_listener_job")
            )
        # async_listen_once wraps the callback in an object of homeassistant.core.
        if cls.__module__ == "homeassistant.core" and hasattr(obj, "listener_job"):
            return self.owns(obj.listener_job, depth - 1)
        if cls.__module__ == "homeassistant.helpers.debounce":
            return self.owns(getattr(obj, "_function", None), depth - 1)
        return False


def _entries(hass: HomeAssistant, domain: str) -> list[ConfigEntry]:
    return [e for e in hass.config_entries.async_entries(domain) if e.source != SOURCE_IGNORE]


def _timers(hass: HomeAssistant) -> Iterable[asyncio.TimerHandle]:
    return [t for t in hass.loop._scheduled if not t.cancelled()]  # type: ignore[attr-defined]  # noqa: SLF001


def _timer_owned(owner: Owner, timer: asyncio.TimerHandle) -> bool:
    return owner.owns(timer._callback) or any(  # noqa: SLF001
        owner.owns(a) for a in timer._args or ()  # noqa: SLF001
    )


def _yaml_uses(config: Any, domain: str) -> bool:
    if not isinstance(config, dict):
        return False
    for key, value in config.items():
        if str(key).split(" ")[0] == domain:
            return True
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict) and item.get("platform") == domain:
                return True
    return False


def _requirement_conflict(old: list[str], new: list[str]) -> bool:
    """Python packages that are already in use cannot be exchanged at runtime."""
    for text in set(new) - set(old):
        try:
            requirement = Requirement(text)
        except InvalidRequirement:
            return True
        name = requirement.name.lower().replace("-", "_")
        loaded = any(m.split(".")[0].lower() == name for m in sys.modules)
        if loaded and not pkg_util.is_installed(text):
            return True
    return False


async def preflight(
    hass: HomeAssistant, domain: str, folder: Path, new_manifest: dict[str, Any]
) -> None:
    """Raise RestartNeeded if the integration cannot be exchanged live."""
    package = f"custom_components.{domain}"
    if package not in sys.modules:
        return  # not in use: nothing to exchange, only caches to clear
    try:
        integration = await loader.async_get_integration(hass, domain)
        component = await integration.async_get_component()
    except (loader.IntegrationNotFound, ImportError) as err:
        raise RestartNeeded("internals") from err
    if integration.is_built_in:
        raise RestartNeeded("internals")

    entries = _entries(hass, domain)
    if any(not e.state.recoverable for e in entries):
        raise RestartNeeded("entry_state")
    if any(e.state is ConfigEntryState.LOADED for e in entries) and not hasattr(
        component, "async_unload_entry"
    ):
        raise RestartNeeded("no_unload")
    if _yaml_uses(hass.config_entries._hass_config, domain):  # noqa: SLF001
        raise RestartNeeded("yaml")
    if _requirement_conflict(integration.requirements, new_manifest.get("requirements", [])):
        raise RestartNeeded("requirements")
    for name in list(hass.config.top_level_components):
        other = hass.data[loader.DATA_INTEGRATIONS].get(name)
        if (
            name != domain
            and isinstance(other, loader.Integration)
            and domain in (*other.dependencies, *other.after_dependencies)
        ):
            raise RestartNeeded("used_by_other")
    owner = Owner(domain, folder)
    for thread in threading.enumerate():
        if owner.module(type(thread).__module__) or owner.owns(getattr(thread, "_target", None)):
            raise RestartNeeded("thread")
    try:
        _probe(hass)
    except (AttributeError, KeyError, TypeError, ValueError, ImportError) as err:
        LOGGER.warning("Home Assistant's internals have changed, live updates are off: %r", err)
        raise RestartNeeded("internals") from err


def _probe(hass: HomeAssistant) -> None:
    """Touch every internal the cleanup uses, before anything is changed."""
    list(_timers(hass))
    for listeners in list(hass.bus._listeners.values()):  # noqa: SLF001
        for _job, _filter in listeners:
            break
    router = hass.http.app.router
    list(router._resources)  # noqa: SLF001
    if not callable(router.unindex_resource):
        raise TypeError("router")
    for key in (loader.DATA_COMPONENTS, loader.DATA_INTEGRATIONS, loader.DATA_MISSING_PLATFORMS):
        dict(hass.data[key])
    if not isinstance(hass.data["websocket_api"], dict):
        raise TypeError("websocket_api")
    HANDLERS.get("")


def _discard_jobs(owner: Owner, jobs_by_key: dict[Any, Any]) -> int:
    count = 0
    for key, jobs in list(jobs_by_key.items()):
        for job in list(jobs):
            target = job.target if isinstance(job, HassJob) else job
            if owner.owns(job) or owner.owns(target):
                if isinstance(jobs, dict):
                    jobs.pop(job, None)
                else:
                    jobs.remove(job)
                count += 1
        if not jobs:
            jobs_by_key.pop(key, None)
    return count


async def _run_stop_listeners(hass: HomeAssistant, owner: Owner) -> None:
    """Let the integration finish its work exactly as on a real shutdown.

    Integrations save pending data on the stop event. Without this step, the old
    code would do it at the next real stop and overwrite newer data.
    """
    for event_type in (EVENT_HOMEASSISTANT_STOP, EVENT_HOMEASSISTANT_FINAL_WRITE):
        for item in list(hass.bus._listeners.get(event_type, [])):  # noqa: SLF001
            job = item[0]
            if not owner.owns(job):
                continue
            once = getattr(job, "target", None)
            if hasattr(once, "listener_job"):
                # Calling the wrapper would only start a task. Take it apart to wait for the end.
                if once.remove:
                    once.remove()
                    once.remove = None
                job = once.listener_job
            result = hass.async_run_hass_job(job, Event(event_type))
            if result is not None:
                async with asyncio.timeout(20):
                    await result
    # Stores with a delayed write that is still counting down.
    for timer in _timers(hass):
        target = getattr(timer._callback, "__self__", None)  # noqa: SLF001
        if isinstance(target, storage.Store) and owner.owns(target):
            await target._async_handle_write_data()  # noqa: SLF001


async def _remove_leftovers(hass: HomeAssistant, owner: Owner, domain: str) -> dict[str, int]:
    """Remove everything the integration registered outside of its config entries."""
    count: dict[str, int] = {}

    removed = 0
    for event_type, listeners in list(hass.bus._listeners.items()):  # noqa: SLF001
        for item in list(listeners):
            if owner.owns(item[0]):
                listeners.remove(item)
                removed += 1
    count["listeners"] = removed

    removed = 0
    for key in TRACKERS:
        if (data := hass.data.get(key)) is not None:
            removed += _discard_jobs(owner, data.callbacks)
    for signal, targets in list(hass.data.get("dispatcher", {}).items()):
        for target in list(targets):
            if owner.owns(target) or owner.owns(targets[target]):
                targets.pop(target)
                removed += 1
        if not targets:
            hass.data["dispatcher"].pop(signal, None)
    count["trackers"] = removed

    removed = 0
    for timer in _timers(hass):
        if _timer_owned(owner, timer):
            timer.cancel()
            removed += 1
    count["timers"] = removed

    current = asyncio.current_task()
    tasks = [
        t
        for t in asyncio.all_tasks()
        if t is not current
        and (frame := getattr(t.get_coro(), "cr_code", None)) is not None
        and owner.path(frame.co_filename)
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=10)
    count["tasks"] = len(tasks)

    commands = hass.data["websocket_api"]
    owned = [name for name, handler in commands.items() if owner.owns(handler[0])]
    for name in owned:
        commands.pop(name)
    count["commands"] = len(owned)

    count["services"] = 0
    for service in list(hass.services.async_services_for_domain(domain)):
        hass.services.async_remove(domain, service)
        count["services"] += 1

    count["routes"] = _remove_routes(hass, owner)
    return count


def _remove_routes(hass: HomeAssistant, owner: Owner) -> int:
    """Remove web views and static paths, plus scripts loaded from there."""
    router = hass.http.app.router
    prefixes: list[str] = []
    removed = 0
    for resource in list(router._resources):  # noqa: SLF001
        directory = getattr(resource, "_directory", None)
        if directory is not None:
            owned = owner.path(directory)
        else:
            owned = any(
                owner.owns(route.handler)
                or any(
                    owner.path(a)
                    for a in getattr(route.handler, "args", ())
                    if isinstance(a, (str, Path))
                )
                or _closure_path(owner, route.handler)
                for route in resource
            )
        if not owned:
            continue
        prefixes.append(resource.canonical)
        router._resources.remove(resource)  # noqa: SLF001
        router.unindex_resource(resource)
        removed += 1
    for key in ("frontend_extra_module_url", "frontend_extra_js_url_es5"):
        if (manager := hass.data.get(key)) is None:
            continue
        for url in list(manager.urls):
            if any(url.split("?")[0] == p or url.startswith(p.rstrip("/") + "/") for p in prefixes):
                manager.remove(url)
    return removed


def _closure_path(owner: Owner, handler: Any) -> bool:
    for cell in getattr(handler, "__closure__", None) or ():
        try:
            content = cell.cell_contents
        except ValueError:
            continue
        if isinstance(content, (str, Path)) and owner.path(content):
            return True
    return False


def _forget_code(hass: HomeAssistant, owner: Owner, domain: str) -> None:
    """Drop modules and every cache that still describes the old version."""
    for name in list(sys.modules):
        if owner.module(name):
            del sys.modules[name]
    if (parent := sys.modules.get("custom_components")) is not None:
        parent.__dict__.pop(domain, None)
    importlib.invalidate_caches()

    for key in (loader.DATA_COMPONENTS, loader.DATA_INTEGRATIONS, loader.DATA_MISSING_PLATFORMS):
        cache = hass.data[key]
        for name in list(cache):
            if name == domain or name.startswith(domain + "."):
                cache.pop(name)
    hass.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
    HANDLERS.pop(domain, None)

    hass.data.pop(domain, None)
    for key in list(hass.data):
        if owner.owns(hass.data[key], 1):
            hass.data.pop(key)

    components = hass.config.components
    for name in list(components):
        if name == domain:
            components.remove(name)
        elif domain in name.split("."):
            set.discard(components, name)

    if (manager := hass.data.get("requirements_manager")) is not None:
        manager.integrations_with_reqs.pop(domain, None)
        manager.install_failure_history.clear()
    if (done := hass.data.get("deps_reqs_processed")) is not None:
        done.discard(domain)
    for platform in hass.data.get("integration_platforms", []):
        platform.seen_components.discard(domain)

    if (cache := hass.data.get("translation_flatten_cache")) is not None:
        for loaded in cache.cache_data.loaded.values():
            loaded.discard(domain)
    if (cache := hass.data.get("icon_cache")) is not None:
        cache._loaded.discard(domain)  # noqa: SLF001
    if (cache := hass.data.get("service_description_cache")) is not None:
        for key in [k for k in cache if k[0] == domain]:
            cache.pop(key)
    hass.data.pop("all_service_descriptions_cache", None)

    for entry in hass.config_entries.async_entries(domain):
        for name in (
            "supports_unload",
            "supports_remove_device",
            "_supports_options",
            "_supports_reconfigure",
            "_supported_subentry_types",
            "_integration_for_domain",
        ):
            if hasattr(entry, name):
                object.__setattr__(entry, name, None)
        entry.clear_state_cache()


def _stale_connections(owner: Owner) -> list[Any]:
    """Open browser connections that still listen to the old code."""
    from homeassistant.components.websocket_api.connection import ActiveConnection

    return [
        obj
        for obj in gc.get_objects()
        if type(obj) is ActiveConnection
        and any(owner.owns(unsub) for unsub in obj.subscriptions.values())
    ]


def reconnect_browsers(hass: HomeAssistant, connections: list[Any]) -> None:
    """Close these connections. The frontend reconnects and subscribes again by itself."""

    def _close() -> None:
        for connection in connections:
            handler = getattr(connection.send_message, "__self__", None)
            if (cancel := getattr(handler, "_cancel", None)) is not None:
                cancel()

    if connections:
        hass.loop.call_later(2, _close)  # let the "installed" answer go out first


async def unload(hass: HomeAssistant, domain: str, folder: Path) -> tuple[list[ConfigEntry], list[Any]]:
    """Stop the running version completely. Returns its entries and open connections."""
    owner = Owner(domain, folder)
    entries = [e for e in _entries(hass, domain) if e.state is not ConfigEntryState.NOT_LOADED]
    unloaded: list[ConfigEntry] = []
    for entry in entries:
        try:
            ok = await hass.config_entries.async_unload(entry.entry_id)
        except Exception:
            LOGGER.exception("Unloading %s failed", entry.title)
            ok = False
        if not ok:
            # The old code is still complete: bring back what was stopped.
            for other in unloaded:
                await hass.config_entries.async_setup(other.entry_id)
            raise RestartNeeded("unload_failed")
        unloaded.append(entry)
    if f"custom_components.{domain}" not in sys.modules:
        _forget_code(hass, owner, domain)
        return entries, []
    connections = _stale_connections(owner)
    for connection in connections:
        for key, unsub in list(connection.subscriptions.items()):
            if owner.owns(unsub):
                connection.subscriptions.pop(key)
                try:
                    unsub()
                except Exception:
                    LOGGER.debug("Ending a subscription of %s failed", domain, exc_info=True)
    try:
        await _run_stop_listeners(hass, owner)
    except Exception:
        LOGGER.exception("%s reported an error while finishing", domain)
    count = await _remove_leftovers(hass, owner, domain)
    # Finishing tasks may have asked for one more save.
    for item in list(hass.bus._listeners.get(EVENT_HOMEASSISTANT_FINAL_WRITE, [])):  # noqa: SLF001
        if owner.owns(item[0]):
            await _run_stop_listeners(hass, owner)
            break
    _forget_code(hass, owner, domain)
    LOGGER.debug("Removed the running version of %s: %s", domain, count)
    return entries, connections


async def load(hass: HomeAssistant, domain: str, entries: list[ConfigEntry]) -> str | None:
    """Start the version that is on disk now. Returns an error text or None."""
    try:
        integration = await loader.async_get_integration(hass, domain)
        await integration.async_get_component()
    except (loader.IntegrationNotFound, ImportError) as err:
        return f"{type(err).__name__}: {err}"
    if not entries:
        return None
    if not await async_setup_component(hass, domain, hass.config_entries._hass_config):  # noqa: SLF001
        return "The integration could not be set up, see the log"
    failed = []
    for entry in entries:
        if entry.disabled_by or hass.config_entries.async_get_entry(entry.entry_id) is None:
            continue
        if entry.state is ConfigEntryState.NOT_LOADED:
            await hass.config_entries.async_setup(entry.entry_id)
        if entry.state not in RUNNING:
            failed.append(f"{entry.title}: {entry.reason or entry.state.value}")
    return "; ".join(failed) or None
