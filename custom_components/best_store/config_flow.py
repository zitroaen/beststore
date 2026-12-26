"""Sign-in, options and adding repositories."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector as sel
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    APPLIES,
    AUTH_APP,
    AUTH_TOKEN,
    CONF_ADOPT,
    CONF_APP_SLUG,
    CONF_APPLY,
    CONF_AUTH,
    CONF_AUTO_ROLLBACK,
    CONF_AUTO_UPDATE,
    CONF_BRANCH,
    CONF_CLIENT_ID,
    CONF_FILENAME,
    CONF_INTERVAL,
    CONF_KEEP,
    CONF_KIND,
    CONF_LOGIN,
    CONF_NOTIFY,
    CONF_NOTIFY_ENABLED,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_TARGETS,
    CONF_PRERELEASE,
    CONF_REMOVE_FILES,
    CONF_REPO,
    CONF_SOURCE,
    CONF_TAKEOVER,
    CONF_TOKEN,
    DEFAULT_INTERVAL,
    DEFAULT_KEEP,
    DEFAULT_NOTIFY_EVENTS,
    DEFAULT_NOTIFY_TARGETS,
    DOMAIN,
    GITHUB_APP_SLUG,
    GITHUB_CLIENT_ID,
    KIND_CARD,
    KINDS,
    LOGGER,
    NOTIFY_EVENTS,
    REPO_DEFAULTS,
    SOURCES,
    SUBENTRY_REPO,
    TARGET_HA,
)
from .github import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubNotFound,
    device_start,
    device_wait,
)
from . import marketplace
from .messages import push_services


def _password() -> sel.TextSelector:
    return sel.TextSelector(sel.TextSelectorConfig(type=sel.TextSelectorType.PASSWORD))


def _choice(values: list[str], key: str) -> sel.SelectSelector:
    return sel.SelectSelector(
        sel.SelectSelectorConfig(
            options=values, translation_key=key, mode=sel.SelectSelectorMode.DROPDOWN
        )
    )


class BestStoreFlow(ConfigFlow, domain=DOMAIN):
    """Add a GitHub account. Several accounts are several entries."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._app: dict[str, str] = {}
        self._start: dict[str, Any] = {}
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._reason = ""

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Repositories are subentries."""
        return {SUBENTRY_REPO: RepositoryFlow}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options of the account."""
        return AccountOptions()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose how to sign in."""
        return self.async_show_menu(step_id="user", menu_options=["app", "token"])

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The sign-in is no longer accepted."""
        return self.async_show_menu(step_id="reauth", menu_options=["app", "token"])

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Replace the token or switch the kind of sign-in."""
        return self.async_show_menu(step_id="reconfigure", menu_options=["app", "token"])

    async def async_step_token(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Access token."""
        errors: dict[str, str] = {}
        if user_input:
            auth = {CONF_AUTH: AUTH_TOKEN, CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            result = await self._finish(auth, errors)
            if result:
                return result
        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): _password()}),
            errors=errors,
            description_placeholders={
                "url": "https://github.com/settings/personal-access-tokens/new"
            },
        )

    async def async_step_app(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in on github.com. Asks for the app's ID if none is built in."""
        errors: dict[str, str] = {}
        if user_input:
            self._app = {
                CONF_CLIENT_ID: user_input[CONF_CLIENT_ID].strip(),
                CONF_APP_SLUG: user_input.get(CONF_APP_SLUG, "").strip().rstrip("/").split("/")[-1],
            }
        elif GITHUB_CLIENT_ID:
            self._app = {CONF_CLIENT_ID: GITHUB_CLIENT_ID, CONF_APP_SLUG: GITHUB_APP_SLUG}
        if self._app:
            try:
                self._start = await device_start(
                    async_get_clientsession(self.hass), self._app[CONF_CLIENT_ID]
                )
                return await self.async_step_device()
            except GitHubAuthError:
                errors["base"] = "app_rejected"
            except GitHubError:
                errors["base"] = "cannot_connect"
        known = next(
            (e.data for e in self._async_current_entries() if e.data.get(CONF_CLIENT_ID)), self._app
        )
        return self.async_show_form(
            step_id="app",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_CLIENT_ID): str, vol.Optional(CONF_APP_SLUG): str}),
                user_input or known,
            ),
            errors=errors,
            description_placeholders={"url": "https://github.com/settings/apps/new"},
        )

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the code and wait."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                device_wait(
                    async_get_clientsession(self.hass), self._app[CONF_CLIENT_ID], self._start
                )
            )
        if self._task.done():
            if err := self._task.exception():
                LOGGER.debug("Sign-in failed: %s", err)
                self._reason = "code_expired" if "expired" in str(err) else "sign_in_failed"
                return self.async_show_progress_done(next_step_id="failed")
            return self.async_show_progress_done(next_step_id="done")
        slug = self._app[CONF_APP_SLUG]
        return self.async_show_progress(
            step_id="device",
            progress_action="wait_for_device",
            description_placeholders={
                "url": self._start.get("verification_uri", "https://github.com/login/device"),
                "code": self._start["user_code"],
                "install_url": f"https://github.com/apps/{slug}/installations/new"
                if slug
                else "https://github.com/settings/installations",
            },
            progress_task=self._task,
        )

    async def async_step_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Code expired or access was denied."""
        return self.async_abort(reason=self._reason)

    async def async_step_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Signed in."""
        assert self._task
        errors: dict[str, str] = {}
        auth = {CONF_AUTH: AUTH_APP, **self._app, **self._task.result()}
        return await self._finish(auth, errors) or self.async_abort(reason="cannot_connect")

    async def _finish(self, auth: dict[str, Any], errors: dict[str, str]) -> ConfigFlowResult | None:
        client = GitHubClient(async_get_clientsession(self.hass), auth)
        try:
            login = await client.login()
        except (GitHubAuthError, GitHubNotFound):
            errors["base"] = "invalid_auth"
            return None
        except GitHubError:
            errors["base"] = "cannot_connect"
            return None
        data = {**client.auth, CONF_LOGIN: login}
        # The same account may be added twice, for example with tokens for different repositories.
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            entry = (
                self._get_reauth_entry()
                if self.source == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            if entry.data[CONF_LOGIN] != login:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(entry, data=data)
        same = [e for e in self._async_current_entries() if e.data.get(CONF_LOGIN) == login]
        if any(e.data.get(CONF_TOKEN) == auth[CONF_TOKEN] for e in same):
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=f"{login} ({len(same) + 1})" if same else login,
            data=data,
            options={CONF_INTERVAL: DEFAULT_INTERVAL, CONF_KEEP: DEFAULT_KEEP},
        )


class AccountOptions(OptionsFlow):
    """Interval and number of old versions."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and store."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_INTERVAL: int(user_input[CONF_INTERVAL]),
                    CONF_KEEP: int(user_input[CONF_KEEP]),
                    CONF_NOTIFY_TARGETS: user_input[CONF_NOTIFY_TARGETS],
                    CONF_NOTIFY_EVENTS: user_input[CONF_NOTIFY_EVENTS],
                    CONF_NOTIFY_ENABLED: self.config_entry.options.get(CONF_NOTIFY_ENABLED, True),
                }
            )
        box = sel.NumberSelectorMode.BOX
        chosen = self.config_entry.options.get(CONF_NOTIFY_TARGETS, [])
        targets = list(dict.fromkeys([TARGET_HA, *push_services(self.hass), *chosen]))
        schema = vol.Schema(
            {
                vol.Required(CONF_INTERVAL, default=DEFAULT_INTERVAL): sel.NumberSelector(
                    sel.NumberSelectorConfig(
                        min=5, max=1440, step=5, mode=box, unit_of_measurement="min"
                    )
                ),
                vol.Required(CONF_KEEP, default=DEFAULT_KEEP): sel.NumberSelector(
                    sel.NumberSelectorConfig(min=1, max=20, step=1, mode=box)
                ),
                vol.Required(CONF_NOTIFY_EVENTS, default=DEFAULT_NOTIFY_EVENTS): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=NOTIFY_EVENTS, translation_key="notify_events", multiple=True,
                        mode=sel.SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_NOTIFY_TARGETS, default=DEFAULT_NOTIFY_TARGETS): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=targets, translation_key="notify_targets", multiple=True,
                        mode=sel.SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
        )


def _repo_schema() -> dict[Any, Any]:
    d = REPO_DEFAULTS
    return {
        vol.Required(CONF_KIND, default=d[CONF_KIND]): _choice(KINDS, "kind"),
        vol.Required(CONF_APPLY, default=d[CONF_APPLY]): _choice(APPLIES, "apply"),
        vol.Required(CONF_AUTO_UPDATE, default=d[CONF_AUTO_UPDATE]): bool,
        vol.Required(CONF_NOTIFY, default=d[CONF_NOTIFY]): bool,
        vol.Required(CONF_AUTO_ROLLBACK, default=d[CONF_AUTO_ROLLBACK]): bool,
        vol.Required(CONF_PRERELEASE, default=d[CONF_PRERELEASE]): bool,
        vol.Required(CONF_SOURCE, default=d[CONF_SOURCE]): _choice(SOURCES, "source"),
        vol.Optional(CONF_BRANCH): str,
        vol.Optional(CONF_FILENAME): str,
        vol.Required(CONF_REMOVE_FILES, default=d[CONF_REMOVE_FILES]): bool,
    }


class RepositoryFlow(ConfigSubentryFlow):
    """Add or change a repository."""

    def __init__(self) -> None:
        """Initialize."""
        self._data: dict[str, Any] = {}
        self._domain = ""
        self._version = ""

    def _client(self) -> GitHubClient:
        return self.hass.data[DOMAIN].client(self._get_entry())  # shares the token refresh

    def _present(self) -> set[str]:
        return {
            s.data[CONF_REPO].lower()
            for e in self.hass.config_entries.async_entries(DOMAIN)
            for s in e.subentries.values()
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Pick a repository."""
        errors: dict[str, str] = {}
        if user_input:
            repo = user_input[CONF_REPO].strip().removesuffix(".git").rstrip("/")
            repo = "/".join(repo.split("github.com/")[-1].split("/")[:2])
            if repo.count("/") != 1 or not all(repo.split("/")):
                errors[CONF_REPO] = "invalid_repository"
            elif repo.lower() in self._present():
                errors[CONF_REPO] = "already_added"
            else:
                try:
                    details = await self._client().repository(repo)
                    domain = await self._domain_of(details["full_name"], user_input)
                except GitHubNotFound:
                    errors[CONF_REPO] = "no_access"
                except GitHubAuthError:
                    errors["base"] = "invalid_auth"
                except GitHubError:
                    errors["base"] = "cannot_connect"
                else:
                    self._data = {**user_input, CONF_REPO: details["full_name"]}
                    if domain == DOMAIN:
                        return self.async_abort(reason="not_itself")
                    installer = self.hass.data[DOMAIN]
                    if marketplace.owns(self.hass, details["full_name"]) and not installer.record(
                        details["full_name"]
                    ):
                        try:
                            found = marketplace.check(self.hass, details["full_name"])
                        except marketplace.HandoverError as err:
                            return self.async_abort(
                                reason="no_handover", description_placeholders={"error": str(err)}
                            )
                        self._version = found.version
                        return await self.async_step_from_marketplace()
                    folder = Path(self.hass.config.path("custom_components", domain or "-"))
                    if (
                        domain
                        and not installer.record(details["full_name"])
                        and await self.hass.async_add_executor_job(folder.exists)
                    ):
                        self._domain = domain
                        return await self.async_step_takeover()
                    return self._create()
        try:
            repos = [
                sel.SelectOptionDict(
                    value=r["full_name"],
                    label=f"{r['full_name']} 🔒" if r.get("private") else r["full_name"],
                )
                for r in await self._client().repositories()
                if r["full_name"].lower() not in self._present()
            ]
        except GitHubError as err:
            LOGGER.warning("The list of repositories could not be read: %s", err)
            repos = []
        schema = vol.Schema(
            {
                vol.Required(CONF_REPO): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=repos, custom_value=True, mode=sel.SelectSelectorMode.DROPDOWN
                    )
                ),
                **_repo_schema(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def _domain_of(self, repo: str, options: dict[str, Any]) -> str | None:
        """Domain if the repository holds an integration."""
        if options[CONF_KIND] == KIND_CARD:
            return None
        try:
            folders = await self._client().listing(repo, "custom_components")
        except GitHubNotFound:
            return None
        return next((f["name"] for f in folders if f["type"] == "dir"), None)

    async def async_step_from_marketplace(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Installed by the Marketplace: change the owner, keep everything else."""
        if user_input is not None:
            self._data[CONF_ADOPT] = True
            return self._create()
        return self.async_show_form(
            step_id="from_marketplace",
            data_schema=vol.Schema({}),
            description_placeholders={
                "repository": self._data[CONF_REPO], "version": self._version
            },
        )

    async def async_step_takeover(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The integration is already there, for example from the Marketplace."""
        if user_input is not None:
            self._data[CONF_TAKEOVER] = True
            return self._create()
        return self.async_show_form(
            step_id="takeover",
            data_schema=vol.Schema({}),
            description_placeholders={"domain": self._domain, "repository": self._data[CONF_REPO]},
        )

    def _create(self) -> SubentryFlowResult:
        repo = self._data[CONF_REPO]
        return self.async_create_entry(title=repo, data=self._data, unique_id=repo.lower())

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Change the options of a repository."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            keep = {k: subentry.data[k] for k in (CONF_REPO, CONF_TAKEOVER, CONF_ADOPT) if k in subentry.data}
            return self.async_update_and_abort(
                self._get_entry(), subentry, data={**user_input, **keep}
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(_repo_schema()), {**REPO_DEFAULTS, **subentry.data}
            ),
            description_placeholders={"repository": subentry.data[CONF_REPO]},
        )
