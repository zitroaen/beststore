"""Constants for Best Store."""

from __future__ import annotations

import logging

DOMAIN = "best_store"
LOGGER = logging.getLogger(__package__)

# Public identifiers of the GitHub App used for "Sign in with GitHub" (device flow).
# Neither is a secret. While they are empty the sign-in form asks for them.
GITHUB_CLIENT_ID = ""
GITHUB_APP_SLUG = ""

API_URL = "https://api.github.com"
LOGIN_URL = "https://github.com/login"

SUBENTRY_REPO = "repository"

CONF_AUTH = "auth"
AUTH_TOKEN = "token"
AUTH_APP = "app"
CONF_TOKEN = "token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_EXPIRES_AT = "expires_at"
CONF_CLIENT_ID = "client_id"
CONF_APP_SLUG = "app_slug"
CONF_LOGIN = "login"

CONF_INTERVAL = "interval"
CONF_KEEP = "keep_versions"
DEFAULT_INTERVAL = 60
DEFAULT_KEEP = 3

CONF_REPO = "repository"
CONF_KIND = "kind"
CONF_SOURCE = "source"
CONF_BRANCH = "branch"
CONF_PRERELEASE = "prerelease"
CONF_AUTO_UPDATE = "auto_update"
CONF_APPLY = "apply"
CONF_AUTO_ROLLBACK = "auto_rollback"
CONF_REMOVE_FILES = "remove_files"
CONF_FILENAME = "filename"
CONF_TAKEOVER = "takeover"

KIND_AUTO = "auto"
KIND_CARD = "card"
KIND_INTEGRATION = "integration"
KINDS = [KIND_AUTO, KIND_CARD, KIND_INTEGRATION]

SOURCE_AUTO = "auto"
SOURCE_RELEASE = "release"
SOURCE_BRANCH = "branch"
SOURCES = [SOURCE_AUTO, SOURCE_RELEASE, SOURCE_BRANCH]

APPLY_LIVE = "live"
APPLY_RESTART = "restart"
APPLIES = [APPLY_LIVE, APPLY_RESTART]

REPO_DEFAULTS = {
    CONF_KIND: KIND_AUTO,
    CONF_SOURCE: SOURCE_AUTO,
    CONF_BRANCH: "",
    CONF_FILENAME: "",
    CONF_PRERELEASE: False,
    CONF_AUTO_UPDATE: False,
    CONF_APPLY: APPLY_LIVE,
    CONF_AUTO_ROLLBACK: True,
    CONF_REMOVE_FILES: True,
    CONF_TAKEOVER: False,
}

NOT_INSTALLED = "-"
CARD_DIR = "best_store"
BACKUP_DIR = "best_store_backups"
MAX_DOWNLOAD = 100 * 1024 * 1024
MAX_UNPACKED = 400 * 1024 * 1024
