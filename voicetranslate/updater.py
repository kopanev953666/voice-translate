"""Updates from GitHub Releases: is there a newer version, download its installer, check it, start it.
No windows here (app.py shows them). Network calls go through `get` (requests.get by default; tests pass a fake).

The public repository holds only the description and the installers (one .exe per release, tag v<version>).
Nothing is installed without the user: the normal installer opens, with its usual pages and the admin prompt.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import VTError

log = logging.getLogger(__name__)

REPO = "kopanev953666/voice-translate"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "VoiceTranslate-updater"}
TIMEOUT = 20                  # seconds for the version check (GitHub sometimes answers slowly); runs in the background
CHECK_DELAY_MS = 10_000       # after start, so the check never slows the program down
CHECK_EVERY = 24 * 3600 // 5  # seconds: while the program runs, look again five times a day (every 4 h 48 min)
CHECK_TICK_MS = 30 * 60_000   # how often the program asks "is a check due?" (wall clock: sleep is counted)


def check_due(last: float | None, now: float, every: float = CHECK_EVERY) -> bool:
    """A periodic check is due: never checked yet, `every` seconds have passed, or the clock went back."""
    return last is None or now - last >= every or now < last
MAX_SIZE = 300 * 1024 * 1024  # an installer larger than this is not ours

MSG_NO_NETWORK = "Не удалось связаться с GitHub — проверьте интернет и повторите позже"
MSG_BAD_FILE = "Скачанный файл не совпадает с файлом на GitHub — обновление отменено, попробуйте позже"
MSG_DOWNLOAD = "Не удалось скачать обновление — проверьте интернет и повторите позже"


@dataclass(frozen=True)
class Update:
    version: str          # "1.0.25"
    url: str              # the installer's download address (in our repository only)
    name: str             # VoiceTranslate-Setup-1.0.25.exe
    size: int
    sha256: str = ""      # from GitHub's asset digest, when it gives one
    page: str = ""        # the release page


def parse_version(text: str) -> tuple[int, ...] | None:
    """"v1.0.25" / "1.0.25" -> (1, 0, 25); anything else (e.g. "1.0.19-beta") -> None."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", (text or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def update_from_release(data: dict, current: str) -> Update | None:
    """The newer version in a GitHub "latest release" answer, or None (same or older, a draft or prerelease,
    no installer in it)."""
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    version = (data.get("tag_name") or "").lstrip("v")
    if not is_newer(version, current):
        return None
    for asset in data.get("assets") or []:
        name = asset.get("name") or ""
        url = asset.get("browser_download_url") or ""
        size = asset.get("size") or 0
        if (name.lower().startswith("voicetranslate-setup") and name.lower().endswith(".exe")
                and url.startswith(DOWNLOAD_PREFIX) and 0 < size <= MAX_SIZE):
            digest = asset.get("digest") or ""
            sha = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else ""
            return Update(version, url, name, int(size), sha, data.get("html_url") or "")
    return None


def _get(url: str, **kw):
    import requests
    return requests.get(url, **kw)


def check(current: str, get: Callable = _get) -> Update | None:
    """The newer release, or None when this is the newest. Raises VTError when GitHub cannot be reached."""
    try:
        r = get(API_LATEST, headers=HEADERS, timeout=TIMEOUT)
    except Exception as e:
        log.info("update check failed: %s", type(e).__name__)
        raise VTError(MSG_NO_NETWORK) from None
    if getattr(r, "status_code", 0) == 404:
        return None                       # no release yet
    if getattr(r, "status_code", 0) != 200:
        log.info("update check: HTTP %s", getattr(r, "status_code", "?"))
        raise VTError(MSG_NO_NETWORK)
    try:
        data = r.json()
    except ValueError:
        raise VTError(MSG_NO_NETWORK) from None
    return update_from_release(data, current)


def download(update: Update, progress: Callable[[int], None] | None = None, get: Callable = _get,
             folder: Path | None = None) -> Path:
    """Download the installer to a temporary folder and check its size (and SHA-256 when GitHub gave it).
    progress(percent) is called as it goes. Returns the file path; raises VTError."""
    folder = Path(folder or Path(tempfile.gettempdir()) / "VoiceTranslate-update")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / update.name
    part = path.with_suffix(".part")
    sha = hashlib.sha256()
    done = 0
    try:
        with get(update.url, headers={"User-Agent": HEADERS["User-Agent"]}, stream=True, timeout=30) as r:
            if getattr(r, "status_code", 0) != 200:
                raise VTError(MSG_DOWNLOAD)
            last = -1
            with open(part, "wb") as f:
                for chunk in r.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    done += len(chunk)
                    if done > update.size:
                        raise VTError(MSG_BAD_FILE)
                    f.write(chunk)
                    sha.update(chunk)
                    pct = done * 100 // update.size
                    if progress and pct != last:
                        last = pct
                        progress(pct)
    except VTError:
        _remove(part)
        raise
    except Exception as e:
        log.info("update download failed: %s", type(e).__name__)
        _remove(part)
        raise VTError(MSG_DOWNLOAD) from None
    if done != update.size or (update.sha256 and sha.hexdigest() != update.sha256):
        log.warning("update file check failed: %d of %d bytes", done, update.size)
        _remove(part)
        raise VTError(MSG_BAD_FILE)
    _remove(path)
    part.rename(path)
    return path


def _remove(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def start_installer(path: Path) -> None:
    """Open the installer the usual way (Windows asks for admin rights). Raises VTError when it did not start,
    e.g. the user said «Нет» to the admin prompt."""
    try:
        os.startfile(str(path))            # ShellExecute: shows the admin prompt the installer asks for
    except OSError as e:
        log.info("installer not started: %s", e)
        raise VTError("Установщик не запустился (возможно, отказ в разрешении администратора). "
                      f"Его можно запустить вручную: {path}") from None
