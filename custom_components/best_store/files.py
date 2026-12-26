"""Unpacking, placing, backing up. Everything here blocks: run it in the executor."""

from __future__ import annotations

import io
import json
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .const import MAX_UNPACKED

DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")


class PackageError(Exception):
    """The repository's content cannot be installed."""


@dataclass
class Package:
    """What will be installed, held in memory."""

    kind: str
    files: dict[str, bytes]
    domain: str | None = None
    main_file: str | None = None
    manifest: dict[str, Any] = field(default_factory=dict)


def slug(repo: str) -> str:
    """Folder name for a repository."""
    return re.sub(r"[^a-z0-9._-]", "-", repo.lower().replace("/", "--"))


def read_zip(data: bytes, strip_root: bool) -> dict[str, bytes]:
    """Read an archive. Refuses paths that leave the target, links and zip bombs."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as err:
        raise PackageError("The download is not a valid zip file") from err
    files: dict[str, bytes] = {}
    total = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                continue
            path = PurePosixPath(info.filename)
            parts = path.parts[1:] if strip_root else path.parts
            if not parts:
                continue
            if path.is_absolute() or ".." in parts or "\\" in info.filename or ":" in parts[0]:
                raise PackageError(f"Unsafe path in the archive: {info.filename}")
            total += info.file_size
            if total > MAX_UNPACKED:
                raise PackageError("The unpacked archive is too large")
            files["/".join(parts)] = archive.read(info)
    return files


def _usable(name: str) -> bool:
    return "__pycache__" not in name.split("/") and not name.endswith((".pyc", ".DS_Store"))


def integration_from(files: dict[str, bytes], prefix: str) -> Package:
    """Build an integration package from the files below prefix."""
    picked = {
        name[len(prefix) :]: content
        for name, content in files.items()
        if name.startswith(prefix) and _usable(name)
    }
    try:
        manifest = json.loads(picked["manifest.json"])
        domain = manifest["domain"]
    except (KeyError, ValueError, TypeError) as err:
        raise PackageError("No valid manifest.json found") from err
    if not isinstance(domain, str) or not DOMAIN_RE.match(domain):
        raise PackageError(f"Invalid domain in manifest.json: {domain}")
    if not manifest.get("version"):
        raise PackageError("manifest.json has no version, Home Assistant would refuse it")
    if "__init__.py" not in picked:
        raise PackageError("The integration has no __init__.py")
    for name, content in picked.items():
        if name.endswith(".py"):
            try:
                compile(content, name, "exec", dont_inherit=True)
            except (SyntaxError, ValueError) as err:
                raise PackageError(f"{name} cannot be read by Python: {err}") from err
    return Package("integration", picked, domain=domain, manifest=manifest)


def find_integration(files: dict[str, bytes]) -> str | None:
    """Prefix of the integration in a source archive."""
    found = sorted(
        name[: -len("manifest.json")]
        for name in files
        if re.fullmatch(r"custom_components/[^/]+/manifest\.json", name)
    )
    if len(found) > 1:
        raise PackageError("The repository holds more than one integration")
    return found[0] if found else None


def card_names(repo: str, wanted: str) -> list[str]:
    """File names to look for, best first."""
    if wanted:
        return [wanted.split("/")[-1]]
    name = repo.split("/")[1]
    short = name.removeprefix("lovelace-")
    return list(dict.fromkeys(f"{n}{e}" for n in (name, short) for e in (".js", "-bundle.js", ".umd.js")))


def card_from(files: dict[str, bytes], repo: str, wanted: str) -> Package:
    """Build a card package from a source archive."""
    lower = {name.lower(): name for name in files}
    main = None
    if wanted and "/" in wanted:
        main = lower.get(wanted.lower().lstrip("/"))
    if not main:
        for candidate in card_names(repo, wanted):
            for folder in ("dist/", ""):
                if main := lower.get(f"{folder}{candidate}".lower()):
                    break
            if main:
                break
    if not main and not wanted:
        scripts = [n for n in files if re.fullmatch(r"dist/[^/]+\.js", n)]
        if len(scripts) == 1:
            main = scripts[0]
    if not main:
        raise PackageError(
            "No card file found. Set the file name in the repository's options or in hacs.json"
        )
    folder = main[: main.rfind("/") + 1]
    picked = {main[len(folder) :]: files[main]}
    if folder:  # a build folder may hold further parts the card loads later
        picked |= {
            n[len(folder) :]: c
            for n, c in files.items()
            if n.startswith(folder) and _usable(n) and not n.endswith(".map")
        }
    return check_card(Package("card", picked, main_file=main[len(folder) :]))


def check_card(package: Package) -> Package:
    """Refuse obviously wrong files."""
    content = package.files[package.main_file or ""].lstrip()
    if not content:
        raise PackageError("The card file is empty")
    if content[:1] == b"<":
        raise PackageError("The card file holds HTML instead of JavaScript")
    return package


def write_tree(target: Path, files: dict[str, bytes]) -> None:
    """Write files into a fresh folder."""
    if target.exists():
        shutil.rmtree(target)
    for name, content in files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def swap_in(staged: Path, target: Path) -> None:
    """Replace target by staged; on an error the old folder is put back."""
    target.parent.mkdir(parents=True, exist_ok=True)
    old = staged.with_name(staged.name + ".old")
    if old.exists():
        shutil.rmtree(old)
    had_old = target.exists()
    if had_old:
        target.rename(old)
    try:
        staged.rename(target)
    except OSError:
        if had_old:
            old.rename(target)
        raise
    if had_old:
        shutil.rmtree(old, ignore_errors=True)


def backup(target: Path, folder: Path, version: str, keep: int) -> str | None:
    """Copy the installed state away. Returns the backup's folder name."""
    if not target.exists() or keep < 1:
        return None
    name = re.sub(r"[^A-Za-z0-9._-]", "_", version) or "unknown"
    dest = folder / name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(target, dest, ignore=shutil.ignore_patterns("__pycache__"))
    dest.touch()
    olds = sorted((d for d in folder.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime_ns)
    for obsolete in olds[:-keep]:
        shutil.rmtree(obsolete, ignore_errors=True)
    return name


def read_tree(folder: Path) -> dict[str, bytes]:
    """Read a folder back into memory."""
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file() and _usable(p.relative_to(folder).as_posix())
    }


def read_manifest(folder: Path) -> dict[str, Any] | None:
    """Manifest of an installed integration."""
    try:
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
