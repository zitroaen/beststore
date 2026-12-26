"""Installs, updates, rolls back and removes repositories."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from awesomeversion import AwesomeVersion
from awesomeversion.exceptions import AwesomeVersionException

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import files as fs
from . import hotswap, marketplace, messages
from .const import (
    APPLY_LIVE,
    BACKUP_DIR,
    BUS_EVENT,
    CARD_DIR,
    CONF_ADOPT,
    CONF_APPLY,
    CONF_AUTO_ROLLBACK,
    CONF_AUTO_UPDATE,
    CONF_BRANCH,
    CONF_FILENAME,
    CONF_INTERVAL,
    CONF_KEEP,
    CONF_KIND,
    CONF_PRERELEASE,
    CONF_REMOVE_FILES,
    CONF_REPO,
    CONF_SOURCE,
    CONF_TAKEOVER,
    DEFAULT_INTERVAL,
    DEFAULT_KEEP,
    DOMAIN,
    EVENT_AUTO,
    EVENT_FAILED,
    EVENT_MANUAL,
    EVENT_RESTART,
    HISTORY_LENGTH,
    HOW_ADOPTED,
    HOW_AUTO,
    HOW_FIRST,
    HOW_KNOWN,
    HOW_MANUAL,
    HOW_ROLLBACK,
    KIND_AUTO,
    KIND_CARD,
    KIND_INTEGRATION,
    LOGGER,
    REPO_DEFAULTS,
    SOURCE_BRANCH,
    SOURCE_RELEASE,
    SUBENTRY_REPO,
)
from .github import GitHubAuthError, GitHubClient, GitHubError, GitHubNotFound

type StoreEntry = ConfigEntry[AccountCoordinator]


@dataclass
class Release:
    """A version that can be installed."""

    version: str
    ref: str
    notes: str = ""
    url: str | None = None
    assets: dict[str, int] = field(default_factory=dict)
    is_branch: bool = False


@dataclass
class RepoState:
    """What GitHub says about one repository."""

    latest: Release | None = None
    releases: list[Release] = field(default_factory=list)
    error: str | None = None


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


class Installer:
    """Everything on disk. One instance for all accounts."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize."""
        self.hass = hass
        self.lock = asyncio.Lock()
        self.store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.installed", private=True)
        self.records: dict[str, dict[str, Any]] = {}
        self.clients: dict[str, GitHubClient] = {}
        self.www = Path(hass.config.path("www"))
        self.components = Path(hass.config.path("custom_components"))
        self.backups = Path(hass.config.path(BACKUP_DIR))

    def client(self, entry: StoreEntry) -> GitHubClient:
        """One client per account. It outlives reloads, so no token refresh gets lost."""
        if client := self.clients.get(entry.entry_id):
            client.replace_auth(dict(entry.data))
            return client

        @callback
        def _refreshed(new: dict[str, Any]) -> None:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, **new})

        client = GitHubClient(async_get_clientsession(self.hass), dict(entry.data), _refreshed)
        self.clients[entry.entry_id] = client
        return client

    async def async_load(self) -> None:
        """Read what is installed."""
        self.records = (await self.store.async_load() or {}).get("repositories", {})
        for record in self.records.values():
            if "history" not in record:  # installed by 0.1.0, the time is unknown
                versions = [(record.get("previous") or {}).get("version"), record["version"]]
                record["history"] = [
                    {"version": v, "from": None, "time": None, "how": HOW_KNOWN, "result": "live"}
                    for v in versions
                    if v
                ]

    async def _save(self) -> None:
        await self.store.async_save({"repositories": self.records})

    def record(self, repo: str) -> dict[str, Any] | None:
        """Installed state of a repository."""
        return self.records.get(repo.lower())

    async def add_history(self, repo: str, item: dict[str, Any]) -> bool:
        """Add to the version history. Returns False for a repeated failure."""
        if (record := self.record(repo)) is None:
            return True
        history = record.setdefault("history", [])
        last = history[-1] if history else {}
        if item["result"] == "failed" and (last.get("result"), last.get("version")) == (
            "failed",
            item["version"],
        ):
            return False
        record["history"] = [*history, item][-HISTORY_LENGTH:]
        await self._save()
        return True

    def target(self, repo: str, record: dict[str, Any]) -> Path:
        """Folder of the installed files."""
        if record["kind"] == KIND_INTEGRATION:
            return self.components / record["domain"]
        return self.www / CARD_DIR / fs.slug(repo)

    # ---- issues ---------------------------------------------------------

    def _issue(self, repo: str, key: str, severity: ir.IssueSeverity, fixable: bool, **ph: str) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{key}_{fs.slug(repo)}",
            is_fixable=fixable,
            severity=severity,
            translation_key=key,
            translation_placeholders={"repository": repo, **ph},
            data={"repository": repo},
        )

    def _clear_issues(self, repo: str) -> None:
        for key in ("restart", "failed", "rolled_back", "yaml_resource", "still_used", "handover_failed"):
            ir.async_delete_issue(self.hass, DOMAIN, f"{key}_{fs.slug(repo)}")

    # ---- takeover from the Marketplace --------------------------------------

    async def adopt(self, repo: str, options: dict[str, Any]) -> str:
        """Become the owner of what the Marketplace installed. Returns the version.

        Nothing is downloaded, updated, unloaded or restarted. An integration keeps
        running from the same files. The files of a card are copied, and its dashboard
        resource is pointed to the copy.
        """
        async with self.lock:
            if self.record(repo):
                raise _error("handover_failed", repository=repo, error="already installed")
            try:
                found = marketplace.check(self.hass, repo)
            except marketplace.HandoverError as err:
                raise _error("handover_failed", repository=repo, error=str(err)) from err
            record: dict[str, Any] = {
                "kind": found.kind, "domain": found.domain, "file": found.file,
                "version": found.version, "account": options.get("account"),
                CONF_REMOVE_FILES: options[CONF_REMOVE_FILES],
                "restart_pending": "pending" if found.pending_restart else None,
            }
            resources_before: list[dict[str, Any]] = []
            if found.kind == KIND_INTEGRATION:
                manifest = await self.hass.async_add_executor_job(
                    fs.read_manifest, self.components / (found.domain or "-")
                )
                if not manifest or manifest.get("domain") != found.domain:
                    raise _error("handover_failed", repository=repo, error="files are missing")
                if any(o.get("domain") == found.domain for o in self.records.values()):
                    raise _error("already_there", domain=found.domain or "")
            else:
                target = self.target(repo, record)

                def _copy() -> bool:
                    content = fs.read_tree(found.folder)
                    if not found.file or found.file not in content:
                        return False
                    staged = self.www / f".{CARD_DIR}_staged"
                    fs.write_tree(staged, content)
                    fs.swap_in(staged, target)
                    return True

                if not await self.hass.async_add_executor_job(_copy):
                    raise _error("handover_failed", repository=repo, error="files are missing")
                if (resources := self._resources()) is not None:
                    await resources.async_get_info()
                    resources_before = [dict(i) for i in resources.async_items()]
                base = f"/local/{CARD_DIR}/{fs.slug(repo)}/{quote(found.file or '')}"
                await self._register_resource(repo, record, base, found.version)
            self.records[repo.lower()] = record
            await self._save()
            try:
                await marketplace.release(self.hass, repo)
            except Exception as err:
                LOGGER.exception("The Marketplace did not release %s", repo)
                if marketplace.owns(self.hass, repo):
                    self.records.pop(repo.lower(), None)
                    await self._save()
                    await self._restore_resources(resources_before, record)
                raise _error("handover_failed", repository=repo, error=str(err)) from err
            self._clear_issues(repo)
            return found.version

    async def _restore_resources(self, before: list[dict[str, Any]], record: dict[str, Any]) -> None:
        if (resources := self._resources()) is None or not before:
            return
        for item in before:
            now = next((i for i in resources.async_items() if i["id"] == item["id"]), None)
            if now and now["url"] != item["url"]:
                await resources.async_update_item(item["id"], {"url": item["url"]})
                return
        await self._remove_resource(record)

    # ---- install ----------------------------------------------------------

    async def install(
        self, repo: str, options: dict[str, Any], package: fs.Package, version: str, keep: int
    ) -> str:
        """Install a package. Returns 'live' or 'restart'."""
        async with self.lock:
            old = self.record(repo)
            if old:
                old = {**old, "account": options.get("account"),
                       CONF_REMOVE_FILES: options[CONF_REMOVE_FILES]}
            if old and (old["kind"], old.get("domain")) != (package.kind, package.domain):
                raise _error("kind_changed", repository=repo)
            if package.kind == KIND_CARD:
                return await self._install_card(repo, options, package, version, keep, old)
            return await self._install_integration(repo, options, package, version, keep, old)

    async def _install_card(
        self, repo: str, options: dict[str, Any], package: fs.Package, version: str, keep: int,
        old: dict[str, Any] | None,
    ) -> str:
        record = {
            **(old or {}), "kind": KIND_CARD, "file": package.main_file, "domain": None,
            "account": options.get("account"), CONF_REMOVE_FILES: options[CONF_REMOVE_FILES],
        }
        target = self.target(repo, record)

        def _write() -> str | None:
            saved = None
            if old:
                saved = fs.backup(target, self.backups / fs.slug(repo), old["version"], keep)
            staged = self.www / f".{CARD_DIR}_staged"
            fs.write_tree(staged, package.files)
            fs.swap_in(staged, target)
            return saved

        saved = await self.hass.async_add_executor_job(_write)
        base = f"/local/{CARD_DIR}/{fs.slug(repo)}/{quote(package.main_file or '')}"
        self._remember(record, old, version, saved)
        self._clear_issues(repo)
        await self._register_resource(repo, record, base, version)
        self.records[repo.lower()] = record
        await self._save()
        return "live"

    async def _install_integration(
        self,
        repo: str,
        options: dict[str, Any],
        package: fs.Package,
        version: str,
        keep: int,
        old: dict[str, Any] | None,
    ) -> str:
        domain = package.domain
        assert domain is not None
        if domain == DOMAIN:
            raise _error("not_itself")
        target = self.components / domain
        if not old and not options[CONF_TAKEOVER] and await self.hass.async_add_executor_job(target.exists):
            raise _error("already_there", domain=domain)
        for key, other in self.records.items():
            if key != repo.lower() and other.get("domain") == domain:
                raise _error("already_there", domain=domain)
        if (wanted := package.manifest.get("homeassistant")) and _too_old(wanted):
            raise _error("ha_too_old", version=wanted)

        record = {
            **(old or {}), "kind": KIND_INTEGRATION, "domain": domain, "file": None,
            "account": options.get("account"), CONF_REMOVE_FILES: options[CONF_REMOVE_FILES],
        }
        previous = await self.hass.async_add_executor_job(fs.read_manifest, target)
        old_version = old["version"] if old else (previous or {}).get("version", "unknown")

        # 1. Decide how, before anything is touched.
        reason: str | None = None
        if options[CONF_APPLY] != APPLY_LIVE:
            reason = "chosen"
        elif old and old.get("restart_pending"):
            reason = "pending"
        else:
            try:
                await hotswap.preflight(self.hass, domain, target, package.manifest)
            except hotswap.RestartNeeded as err:
                reason = err.reason

        staged = self.components.parent / f".{DOMAIN}_staged"

        def _stage() -> str | None:
            fs.write_tree(staged, package.files)
            return fs.backup(target, self.backups / fs.slug(repo), old_version, keep)

        saved = await self.hass.async_add_executor_job(_stage)

        entries: list[ConfigEntry] = []
        connections: list[Any] = []
        snapshot = {
            e.entry_id: {
                "data": dict(e.data), "options": dict(e.options), "title": e.title,
                "version": e.version, "minor_version": e.minor_version,
            }
            for e in self.hass.config_entries.async_entries(domain)
        }
        # 2. Stop the old version. If that fails it keeps running untouched.
        if reason is None:
            try:
                entries, connections = await hotswap.unload(self.hass, domain, target)
            except hotswap.RestartNeeded as err:
                reason = err.reason
        # 3. Exchange the files and start the new version.
        old_files = None
        if reason is None and options[CONF_AUTO_ROLLBACK] and previous:
            old_files = await self.hass.async_add_executor_job(fs.read_tree, target)
        await self.hass.async_add_executor_job(fs.swap_in, staged, target)

        if reason is None:
            error = await self._start(domain, entries)
            if error and old_files is not None:
                await self._restore(domain, target, staged, old_files, entries, snapshot)
                hotswap.reconnect_browsers(self.hass, connections)
                self._issue(repo, "rolled_back", ir.IssueSeverity.ERROR, False,
                            version=version, old_version=old_version, error=error)
                if old:
                    self.records[repo.lower()]["skip"] = version
                    await self._save()
                raise _error("rolled_back", version=version, old_version=old_version, error=error)
            hotswap.reconnect_browsers(self.hass, connections)
        else:
            error = None

        self._remember(record, old, version, saved)
        record["restart_pending"] = reason
        self.records[repo.lower()] = record
        await self._save()
        self._clear_issues(repo)
        if reason:
            LOGGER.info("%s %s is active after a restart (%s)", repo, version, reason)
            self._issue(repo, "restart", ir.IssueSeverity.WARNING, True, version=version,
                        reason=await self._reason_text(reason))
            return "restart"
        if error:
            self._issue(repo, "failed", ir.IssueSeverity.ERROR, False, version=version, error=error)
        return "live"

    async def _start(self, domain: str, entries: list[ConfigEntry]) -> str | None:
        try:
            return await hotswap.load(self.hass, domain, entries)
        except Exception as err:
            LOGGER.exception("Starting %s failed", domain)
            return f"{type(err).__name__}: {err}"

    async def _restore(
        self, domain: str, target: Path, staged: Path, old_files: dict[str, bytes],
        entries: list[ConfigEntry], snapshot: dict[str, dict[str, Any]],
    ) -> None:
        """Bring the previous version back after a failed start."""
        LOGGER.warning("The new version of %s does not start, restoring the previous one", domain)
        try:
            await hotswap.unload(self.hass, domain, target)
        except hotswap.RestartNeeded:
            LOGGER.warning("%s could not be stopped cleanly, a restart is advisable", domain)
        await self.hass.async_add_executor_job(fs.write_tree, staged, old_files)
        await self.hass.async_add_executor_job(fs.swap_in, staged, target)
        for entry in entries:
            before = snapshot.get(entry.entry_id)
            if before and self.hass.config_entries.async_get_entry(entry.entry_id):
                self.hass.config_entries.async_update_entry(entry, **before)
        if error := await self._start(domain, entries):
            LOGGER.error("The previous version of %s does not start either: %s", domain, error)

    async def _reason_text(self, reason: str) -> str:
        from homeassistant.helpers.translation import async_get_translations

        texts = await async_get_translations(
            self.hass, self.hass.config.language, "exceptions", {DOMAIN}
        )
        return texts.get(f"component.{DOMAIN}.exceptions.reason_{reason}.message", reason)

    @staticmethod
    def _remember(record: dict[str, Any], old: dict[str, Any] | None, version: str, saved: str | None) -> None:
        if old and old["version"] != version and saved:
            record["previous"] = {"version": old["version"], "backup": saved, "file": old.get("file")}
        elif saved and not old:
            record["previous"] = {"version": saved, "backup": saved, "file": None}
        record["version"] = version
        record["restart_pending"] = None
        record.pop("skip", None)

    # ---- rollback and removal -------------------------------------------------

    async def rollback(self, repo: str, options: dict[str, Any], keep: int) -> str:
        """Return to the version before the current one."""
        record = self.record(repo)
        previous = (record or {}).get("previous")
        if not record or not previous:
            raise _error("no_backup", repository=repo)
        folder = self.backups / fs.slug(repo) / previous["backup"]
        content = await self.hass.async_add_executor_job(
            lambda: fs.read_tree(folder) if folder.is_dir() else {}
        )
        if not content:
            raise _error("no_backup", repository=repo)
        if record["kind"] == KIND_INTEGRATION:
            package = await self.hass.async_add_executor_job(fs.integration_from, content, "")
        else:
            package = fs.Package(KIND_CARD, content, main_file=previous.get("file") or record["file"])
        skipped = record["version"]
        result = await self.install(repo, options, package, previous["version"], max(keep, 1))
        self.records[repo.lower()]["skip"] = skipped
        await self._save()
        return result

    async def remove(self, repo: str, delete_files: bool) -> None:
        """Forget a repository that was removed from the store."""
        async with self.lock:
            record = self.records.pop(repo.lower(), None)
            self._clear_issues(repo)
            if not record:
                return
            await self._save()
            if not delete_files:
                return
            target = self.target(repo, record)
            if record["kind"] == KIND_INTEGRATION:
                domain = record["domain"]
                if self.hass.config_entries.async_entries(domain):
                    LOGGER.warning("%s is still set up, its files stay in place", domain)
                    self._issue(repo, "still_used", ir.IssueSeverity.WARNING, False, domain=domain)
                    return
                try:
                    await hotswap.preflight(self.hass, domain, target, {})
                    await hotswap.unload(self.hass, domain, target)
                except hotswap.RestartNeeded:
                    LOGGER.info("%s is gone after the next restart", domain)
            else:
                await self._remove_resource(record)

            def _delete() -> None:
                import shutil

                for folder in (target, self.backups / fs.slug(repo)):
                    if folder.exists():
                        shutil.rmtree(folder)

            await self.hass.async_add_executor_job(_delete)

    # ---- dashboard resources --------------------------------------------------

    def _resources(self) -> Any:
        lovelace = self.hass.data.get("lovelace")
        resources = getattr(lovelace, "resources", None)
        return resources if hasattr(resources, "async_create_item") else None

    async def _register_resource(self, repo: str, record: dict[str, Any], base: str, version: str) -> None:
        """Point the dashboards to this version. The ?v= part defeats every cache."""
        url = f"{base}?v={quote(version)}"
        record["url"] = url
        if (resources := self._resources()) is None:
            self._issue(repo, "yaml_resource", ir.IssueSeverity.WARNING, False, url=url)
            return
        await resources.async_get_info()  # loads the list if necessary
        file_name = base.rsplit("/", 1)[1].lower()
        ours: list[dict[str, Any]] = []
        for item in resources.async_items():
            path = str(item.get("url", "")).split("?")[0]
            # A copy placed in /local by hand would define the same card a second time.
            by_hand = path.startswith(("/local/", "/hacsfiles/")) and path.rsplit("/", 1)[1].lower() == file_name
            in_store = path.startswith(f"/local/{CARD_DIR}/")
            if item["id"] == record.get("resource") or path == base or (by_hand and not in_store):
                ours.append(item)
        if not ours:
            created = await resources.async_create_item({"res_type": "module", "url": url})
            record["resource"] = created["id"]
            return
        first, *doubles = ours
        if not str(first["url"]).startswith(f"/local/{CARD_DIR}/"):
            LOGGER.info("Taking over the dashboard resource %s", first["url"])
        await resources.async_update_item(first["id"], {"res_type": "module", "url": url})
        for item in doubles:
            await resources.async_delete_item(item["id"])
        record["resource"] = first["id"]

    async def _remove_resource(self, record: dict[str, Any]) -> None:
        if (resources := self._resources()) is None or not record.get("resource"):
            return
        await resources.async_get_info()
        if any(i["id"] == record["resource"] for i in resources.async_items()):
            await resources.async_delete_item(record["resource"])

    async def startup(self) -> None:
        """After a restart, everything that waited for it is active."""
        changed = False
        for record in self.records.values():
            if record.get("restart_pending"):
                record["restart_pending"] = None
                changed = True
        if changed:
            await self._save()


def _too_old(wanted: str) -> bool:
    try:
        return AwesomeVersion(HA_VERSION) < AwesomeVersion(wanted)
    except AwesomeVersionException:
        return False


def repo_options(subentry: ConfigSubentry) -> dict[str, Any]:
    """Options of a repository with defaults filled in."""
    return {**REPO_DEFAULTS, **subentry.data}


class AccountCoordinator(DataUpdateCoordinator[dict[str, RepoState]]):
    """Looks for new versions in the repositories of one account."""

    config_entry: StoreEntry

    def __init__(self, hass: HomeAssistant, entry: StoreEntry, installer: Installer) -> None:
        """Initialize."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"Best Store {entry.title}",
            update_interval=timedelta(minutes=entry.options.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
        )
        self.installer = installer
        self.client = installer.client(entry)

    @property
    def subentries(self) -> list[ConfigSubentry]:
        """Repositories of this account."""
        return [s for s in self.config_entry.subentries.values() if s.subentry_type == SUBENTRY_REPO]

    @property
    def keep(self) -> int:
        """Number of old versions to keep."""
        return int(self.config_entry.options.get(CONF_KEEP, DEFAULT_KEEP))

    async def _async_update_data(self) -> dict[str, RepoState]:
        result: dict[str, RepoState] = {}
        failures: list[str] = []
        for subentry in self.subentries:
            options = repo_options(subentry)
            repo = options[CONF_REPO]
            try:
                releases = await self._releases(repo, options)
                result[repo] = RepoState(releases[0] if releases else None, releases)
                if not releases:
                    result[repo].error = "No release published yet"
            except GitHubAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except GitHubNotFound as err:
                known = (self.data or {}).get(repo) or RepoState()
                result[repo] = RepoState(known.latest, known.releases, str(err))
            except GitHubError as err:
                failures.append(str(err))
                known = (self.data or {}).get(repo) or RepoState()
                result[repo] = RepoState(known.latest, known.releases, str(err))
        if failures and len(failures) == len(self.subentries):
            raise UpdateFailed(failures[0])
        return result

    async def _releases(self, repo: str, options: dict[str, Any]) -> list[Release]:
        if options[CONF_SOURCE] != SOURCE_BRANCH:
            found = [
                Release(
                    r["tag_name"], r["tag_name"], r.get("body") or "", r.get("html_url"),
                    {a["name"]: a["id"] for a in r.get("assets", [])},
                )
                for r in await self.client.releases(repo)
                if options[CONF_PRERELEASE] or not r["prerelease"]
            ]
            if found or options[CONF_SOURCE] == SOURCE_RELEASE:
                return found
        branch = options[CONF_BRANCH] or (await self.client.repository(repo))["default_branch"]
        commit = await self.client.commit(repo, branch)
        return [
            Release(
                commit["sha"][:7], commit["sha"], commit["commit"]["message"],
                commit.get("html_url"), is_branch=True,
            )
        ]

    async def _package(self, repo: str, options: dict[str, Any], release: Release) -> fs.Package:
        run = self.hass.async_add_executor_job
        archive = await run(fs.read_zip, await self.client.zipball(repo, release.ref), True)
        hacs = {}
        if "hacs.json" in archive:
            hacs = await self.client.json_file(repo, "hacs.json", release.ref)
        if (wanted := hacs.get("homeassistant")) and _too_old(wanted):
            raise _error("ha_too_old", version=wanted)
        prefix = fs.find_integration(archive)
        kind = options[CONF_KIND]
        asset_name = hacs.get("filename", "")
        if kind == KIND_INTEGRATION or (kind == KIND_AUTO and (prefix or hacs.get("zip_release"))):
            if hacs.get("zip_release") and asset_name in release.assets:
                data = await self.client.asset(repo, release.assets[asset_name])
                inner = await run(fs.read_zip, data, False)
                return await run(fs.integration_from, inner, fs.find_integration(inner) or "")
            if prefix is None and hacs.get("content_in_root"):
                prefix = ""
            if prefix is None:
                raise fs.PackageError("No integration found below custom_components")
            return await run(fs.integration_from, archive, prefix)
        wanted_file = options[CONF_FILENAME] or asset_name
        by_name = {n.lower(): n for n in release.assets}
        for name in fs.card_names(repo, wanted_file):
            if real := by_name.get(name.lower()):
                content = await self.client.asset(repo, release.assets[real])
                return fs.check_card(fs.Package(KIND_CARD, {real: content}, main_file=real))
        return await run(fs.card_from, archive, repo, wanted_file)

    def find(self, repo: str) -> ConfigSubentry | None:
        """Subentry of a repository."""
        return next((s for s in self.subentries if s.data[CONF_REPO].lower() == repo.lower()), None)

    async def install(
        self, subentry: ConfigSubentry, version: str | None = None, how: str = HOW_MANUAL
    ) -> str:
        """Install the newest or the given version, note it and tell the user."""
        repo = subentry.data[CONF_REPO]
        before = (self.installer.record(repo) or {}).get("version")
        latest = ((self.data or {}).get(repo) or RepoState()).latest
        target = version or (latest.version if latest else None)
        try:
            result = await self._install(subentry, version)
        except HomeAssistantError as err:
            if target:
                detail = (err.translation_placeholders or {}).get("error") or str(err)
                await self._note(subentry, how, before, target, "failed", detail)
            raise
        await self._note(subentry, how if before else HOW_FIRST, before, target or "", result)
        return result

    async def _note(
        self, subentry: ConfigSubentry, how: str, before: str | None, version: str,
        result: str, error: str | None = None,
    ) -> None:
        options = repo_options(subentry)
        repo = options[CONF_REPO]
        item = {
            "version": version, "from": before, "time": dt_util.utcnow().isoformat(),
            "how": how, "result": result,
        }
        if error:
            item["error"] = error
        newest = ((self.data or {}).get(repo) or RepoState()).latest
        record = self.installer.record(repo)
        if record and newest and record["version"] != newest.version:
            # An older version was chosen, or the newest does not start: stay on this
            # version until something newer than today's newest is published.
            if how not in (HOW_AUTO, HOW_ADOPTED) or record.get("skip") == version:
                record["skip"] = newest.version
        new = await self.installer.add_history(repo, item)
        self.async_update_listeners()
        if not new:
            return
        self.hass.bus.async_fire(BUS_EVENT, {"repository": repo, **item})
        if result == "failed":
            # Whoever pressed the button already sees the error.
            event = EVENT_FAILED if how == HOW_AUTO else None
        elif result == "restart":
            event = EVENT_RESTART
        else:
            event = {HOW_AUTO: EVENT_AUTO, HOW_MANUAL: EVENT_MANUAL, HOW_ROLLBACK: EVENT_MANUAL}.get(how)
        if event is None or not messages.wanted(self.config_entry.options, options, event):
            return
        state = (self.data or {}).get(repo) or RepoState()
        url = next((r.url for r in state.releases if r.version == version), None)
        self.hass.async_create_background_task(
            messages.send(
                self.hass, self.config_entry.options, event, repo, url,
                {"version": version, "old_version": before or "-", "error": error or ""},
            ),
            "best_store_message",
        )

    async def _install(self, subentry: ConfigSubentry, version: str | None) -> str:
        options = repo_options(subentry)
        repo = options[CONF_REPO]
        state = (self.data or {}).get(repo)
        release = state.latest if state else None
        if not self.installer.record(repo) and marketplace.owns(self.hass, repo):
            # Two owners would overwrite each other's files.
            raise _error("handover_failed", repository=repo, error="Marketplace")
        if version and (not release or release.version != version):
            release = next((r for r in (state.releases if state else []) if r.version == version), None)
        if release is None:
            raise _error("no_version", repository=repo)
        try:
            package = await self._package(repo, options, release)
        except GitHubAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise _error("download_failed", repository=repo, error=str(err)) from err
        except (GitHubError, fs.PackageError) as err:
            raise _error("download_failed", repository=repo, error=str(err)) from err
        try:
            return await self.installer.install(
                repo, {**options, "account": self.config_entry.entry_id}, package,
                release.version, self.keep,
            )
        except OSError as err:
            raise _error("write_failed", repository=repo, error=str(err)) from err

    async def rollback(self, subentry: ConfigSubentry) -> str:
        """Return to the previous version."""
        options = {**repo_options(subentry), "account": self.config_entry.entry_id}
        repo = options[CONF_REPO]
        before = (self.installer.record(repo) or {}).get("version")
        # Listeners (and with them the automatic part) are woken by _note, once it is noted
        # that the older version was chosen on purpose.
        result = await self.installer.rollback(repo, options, self.keep)
        version = (self.installer.record(repo) or {})["version"]
        await self._note(subentry, HOW_ROLLBACK, before, version, result)
        return result

    async def automatic(self) -> None:
        """First installation of new repositories and automatic updates."""
        for subentry in self.subentries:
            options = repo_options(subentry)
            repo = options[CONF_REPO]
            state = (self.data or {}).get(repo)
            record = self.installer.record(repo)
            if not state or not state.latest:
                continue
            newest = state.latest.version
            if not record and options[CONF_ADOPT] and marketplace.owns(self.hass, repo):
                if self._tried.get(repo) != HOW_ADOPTED:
                    self._tried[repo] = HOW_ADOPTED
                    await self._adopt(subentry, options)
                continue
            if record and (
                not options[CONF_AUTO_UPDATE]
                or record["version"] == newest
                or record.get("skip") == newest
                or record.get("restart_pending")
                or not is_newer(state.latest, record["version"])
            ):
                continue
            if not record and self._tried.get(repo) == newest:
                continue
            self._tried[repo] = newest
            try:
                await self.install(subentry, how=HOW_AUTO)
            except HomeAssistantError as err:
                LOGGER.error("%s", err)
                if not record:
                    self.installer._issue(  # noqa: SLF001
                        repo, "failed", ir.IssueSeverity.ERROR, False, version=newest, error=str(err)
                    )

    async def _adopt(self, subentry: ConfigSubentry, options: dict[str, Any]) -> None:
        repo = options[CONF_REPO]
        try:
            version = await self.installer.adopt(
                repo, {**options, "account": self.config_entry.entry_id}
            )
        except HomeAssistantError as err:
            LOGGER.error("%s", err)
            self.installer._issue(  # noqa: SLF001
                repo, "handover_failed", ir.IssueSeverity.WARNING, False,
                error=(err.translation_placeholders or {}).get("error") or str(err),
            )
            return
        LOGGER.info("Took over %s %s from the Marketplace", repo, version)
        await self._note(subentry, HOW_ADOPTED, None, version, "live")

    _tried: dict[str, str]

    def start(self) -> None:
        """Run the automatic part now and after every check."""
        self._tried = {}

        @callback
        def _changed() -> None:
            if self._busy or not self.last_update_success:
                return
            self._busy = True
            self.config_entry.async_create_background_task(self.hass, _run(), "best_store_automatic")

        async def _run() -> None:
            try:
                await self.automatic()
            finally:
                self._busy = False

        self._busy = False

        @callback
        def _begin(_hass: HomeAssistant) -> None:
            self.config_entry.async_on_unload(self.async_add_listener(_changed))
            _changed()

        # Exchanging an integration that is still starting would force a restart.
        self.config_entry.async_on_unload(async_at_started(self.hass, _begin))


def is_newer(release: Release, installed: str) -> bool:
    """Whether a release is newer than what is installed."""
    if release.is_branch:
        return release.version != installed
    try:
        return AwesomeVersion(release.version) > AwesomeVersion(installed)
    except AwesomeVersionException:
        return release.version != installed
