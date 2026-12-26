"""Small GitHub client: device sign-in, token refresh, repository contents."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import time
from collections.abc import Callable
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import aiohttp

from . import const
from .const import (
    AUTH_APP,
    CONF_AUTH,
    CONF_CLIENT_ID,
    CONF_EXPIRES_AT,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN,
    MAX_DOWNLOAD,
)

TIMEOUT = aiohttp.ClientTimeout(total=30)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300)
USER_AGENT = "best-store-home-assistant"


class GitHubError(Exception):
    """A request failed."""


class GitHubAuthError(GitHubError):
    """Token is invalid, expired or revoked."""


class GitHubNotFound(GitHubError):
    """Not there, or the token may not see it (GitHub does not say which)."""


async def _login_post(session: aiohttp.ClientSession, path: str, data: dict) -> dict:
    try:
        async with session.post(
            f"{const.LOGIN_URL}{path}",
            data=data,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            timeout=TIMEOUT,
        ) as resp:
            if resp.status >= 500:
                raise GitHubError(f"GitHub answered with status {resp.status}")
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as err:
        raise GitHubError(f"GitHub could not be reached ({type(err).__name__})") from err


def token_data(answer: dict[str, Any]) -> dict[str, Any]:
    """Convert GitHub's token answer to what we store."""
    data: dict[str, Any] = {CONF_TOKEN: answer["access_token"]}
    if answer.get("refresh_token"):
        data[CONF_REFRESH_TOKEN] = answer["refresh_token"]
    if answer.get("expires_in"):
        data[CONF_EXPIRES_AT] = int(time.time()) + int(answer["expires_in"])
    return data


async def device_start(session: aiohttp.ClientSession, client_id: str) -> dict[str, Any]:
    """Ask for a user code."""
    answer = await _login_post(session, "/device/code", {"client_id": client_id})
    if "device_code" not in answer:
        raise GitHubAuthError(answer.get("error", "unknown error"))
    return answer


async def device_wait(
    session: aiohttp.ClientSession, client_id: str, start: dict[str, Any]
) -> dict[str, Any]:
    """Wait until the user has entered the code."""
    interval = int(start.get("interval", 5))
    deadline = time.monotonic() + int(start.get("expires_in", 900))
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        try:
            answer = await _login_post(
                session,
                "/oauth/access_token",
                {
                    "client_id": client_id,
                    "device_code": start["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
        except GitHubAuthError:
            raise
        except GitHubError:
            continue  # short network problem, the code stays valid
        if "access_token" in answer:
            return token_data(answer)
        error = answer.get("error")
        if error == "slow_down":
            interval = int(answer.get("interval", interval + 5))
        elif error != "authorization_pending":
            raise GitHubAuthError(error or "unknown error")
    raise GitHubAuthError("expired_token")


class GitHubClient:
    """Read-only access for one account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: dict[str, Any],
        on_refresh: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize."""
        self._session = session
        self._auth = dict(auth)
        self._on_refresh = on_refresh
        self._lock = asyncio.Lock()
        self._etags: dict[str, tuple[str, Any]] = {}

    @property
    def auth(self) -> dict[str, Any]:
        """Current credentials, including a token refreshed in the meantime."""
        return dict(self._auth)

    def replace_auth(self, auth: dict[str, Any]) -> None:
        """Use what is stored in the account's entry."""
        if auth.get(CONF_TOKEN) != self._auth.get(CONF_TOKEN):
            self._etags.clear()
        self._auth = dict(auth)

    async def _token(self) -> str:
        expires = self._auth.get(CONF_EXPIRES_AT)
        if not expires or expires - time.time() > 600:
            return self._auth[CONF_TOKEN]
        async with self._lock:
            expires = self._auth[CONF_EXPIRES_AT]
            if expires - time.time() > 600:
                return self._auth[CONF_TOKEN]
            if not self._auth.get(CONF_REFRESH_TOKEN):
                raise GitHubAuthError("The sign-in has expired")
            answer = await _login_post(
                self._session,
                "/oauth/access_token",
                {
                    "client_id": self._auth[CONF_CLIENT_ID],
                    "grant_type": "refresh_token",
                    "refresh_token": self._auth[CONF_REFRESH_TOKEN],
                },
            )
            if "access_token" not in answer:
                raise GitHubAuthError(answer.get("error", "refresh failed"))
            # GitHub has already invalidated the old pair: store the new one at once.
            new = token_data(answer)
            self._auth.update(new)
            if self._on_refresh:
                self._on_refresh(new)
            return self._auth[CONF_TOKEN]

    async def _headers(self, accept: str) -> dict[str, str]:
        return {
            "Accept": accept,
            "Authorization": f"Bearer {await self._token()}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @staticmethod
    def _check(resp: aiohttp.ClientResponse) -> None:
        if resp.status < 400:
            return
        if resp.status == HTTPStatus.UNAUTHORIZED:
            raise GitHubAuthError("GitHub rejects the sign-in")
        if resp.status in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
            raise GitHubError("GitHub's hourly request limit is reached")
        if resp.status in (403, 404):
            raise GitHubNotFound("Not found, or this account has no access to it")
        raise GitHubError(f"GitHub answered with status {resp.status}")

    async def get(self, path: str) -> Any:
        """GET JSON. Unchanged answers cost nothing (ETag)."""
        headers = await self._headers("application/vnd.github+json")
        cached = self._etags.get(path)
        if cached:
            headers["If-None-Match"] = cached[0]
        try:
            async with self._session.get(
                f"{const.API_URL}{path}", headers=headers, timeout=TIMEOUT
            ) as resp:
                if resp.status == HTTPStatus.NOT_MODIFIED and cached:
                    return cached[1]
                self._check(resp)
                data = await resp.json()
                if etag := resp.headers.get("ETag"):
                    self._etags[path] = (etag, data)
                return data
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GitHubError(f"GitHub could not be reached ({type(err).__name__})") from err

    async def download(self, path: str) -> bytes:
        """Download a file. aiohttp drops the token when GitHub redirects to its CDN."""
        accept = (
            "application/octet-stream"
            if "/releases/assets/" in path
            else "application/vnd.github+json"
        )
        try:
            async with self._session.get(
                f"{const.API_URL}{path}",
                headers=await self._headers(accept),
                timeout=DOWNLOAD_TIMEOUT,
            ) as resp:
                self._check(resp)
                data = bytearray()
                async for chunk in resp.content.iter_chunked(1 << 16):
                    data += chunk
                    if len(data) > MAX_DOWNLOAD:
                        raise GitHubError("The download is larger than 100 MB")
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GitHubError(f"The download failed ({type(err).__name__})") from err

    async def login(self) -> str:
        """Name of the account."""
        return (await self.get("/user"))["login"]

    async def _pages(self, path: str, key: str | None = None) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, 11):
            data = await self.get(f"{path}{sep}per_page=100&page={page}")
            items = data[key] if key else data
            result += items
            if len(items) < 100:
                break
        return result

    async def repositories(self) -> list[dict[str, Any]]:
        """Repositories this sign-in can read, most recently changed first."""
        if self._auth.get(CONF_AUTH) == AUTH_APP:
            repos: list[dict[str, Any]] = []
            for inst in await self._pages("/user/installations", "installations"):
                repos += await self._pages(
                    f"/user/installations/{inst['id']}/repositories", "repositories"
                )
        else:
            repos = await self._pages("/user/repos?sort=pushed")
        unique = {r["full_name"]: r for r in repos}
        return sorted(unique.values(), key=lambda r: r.get("pushed_at") or "", reverse=True)

    async def repository(self, repo: str) -> dict[str, Any]:
        """Repository details."""
        return await self.get(f"/repos/{repo}")

    async def releases(self, repo: str) -> list[dict[str, Any]]:
        """Published releases, newest first."""
        return [r for r in await self.get(f"/repos/{repo}/releases?per_page=30") if not r["draft"]]

    async def commit(self, repo: str, branch: str) -> dict[str, Any]:
        """Newest commit of a branch."""
        return await self.get(f"/repos/{repo}/commits/{quote(branch, safe='')}")

    async def listing(self, repo: str, path: str, ref: str | None = None) -> list[dict[str, Any]]:
        """Directory listing."""
        suffix = f"?ref={quote(ref, safe='')}" if ref else ""
        data = await self.get(f"/repos/{repo}/contents/{quote(path)}{suffix}")
        return data if isinstance(data, list) else []

    async def json_file(self, repo: str, path: str, ref: str | None = None) -> dict[str, Any]:
        """Read a JSON file, {} if missing or invalid."""
        suffix = f"?ref={quote(ref, safe='')}" if ref else ""
        try:
            data = await self.get(f"/repos/{repo}/contents/{quote(path)}{suffix}")
            parsed = json.loads(base64.b64decode(data["content"]))
        except (GitHubNotFound, KeyError, TypeError, ValueError, binascii.Error):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def zipball(self, repo: str, ref: str) -> bytes:
        """Source archive."""
        return await self.download(f"/repos/{repo}/zipball/{quote(ref, safe='')}")

    async def asset(self, repo: str, asset_id: int) -> bytes:
        """Release attachment."""
        return await self.download(f"/repos/{repo}/releases/assets/{asset_id}")
