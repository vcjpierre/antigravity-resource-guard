"""Non-blocking GitHub Releases update checker for Resource Guard."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_SLUG = "vcjpierre/antigravity-resource-guard"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{REPO_SLUG}/releases/latest"
CHECK_INTERVAL_SECONDS = 86400.0  # 24h
MANUAL_COOLDOWN_SECONDS = 15.0


def parse_semver(version: str) -> tuple[int, ...]:
    """Parse strings like 'v1.2.3' or '1.2.3-beta' into a numeric tuple."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not match:
        return (0, 0, 0)
    return tuple(int(g or 0) for g in match.groups())


def validate_release_url(url: str) -> str:
    """Allow only HTTPS URLs pointing to this repository on github.com."""
    try:
        parsed = urllib.parse.urlparse(url)
        if (
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() == "github.com"
            and parsed.path.startswith(f"/{REPO_SLUG}/")
        ):
            return url
    except Exception:
        pass
    return RELEASES_PAGE_URL


def read_plugin_version(plugin_root: Path) -> str:
    manifest = plugin_root / "plugin.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"]).strip()
        except Exception:
            pass
    return "0.0.0"


class UpdateChecker:
    """Checks GitHub Releases in a background thread without blocking MCP calls."""

    def __init__(self, plugin_root: Path) -> None:
        self.current_version = read_plugin_version(plugin_root)
        self._lock = threading.Lock()
        self._last_attempt = 0.0
        self._checking = False
        self._state: dict[str, Any] = {
            "current_version": self.current_version,
            "latest_version": self.current_version,
            "update_available": False,
            "release_url": RELEASES_PAGE_URL,
            "checked_at": None,
            "checking": False,
            "error": "",
        }
        # Delayed background check so server startup remains instant
        threading.Thread(target=self._startup_check, name="rg-update-check", daemon=True).start()

    def _startup_check(self) -> None:
        time.sleep(5.0)
        self.check_async(force=False)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def check_async(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._checking:
                return dict(self._state)
            cooldown = MANUAL_COOLDOWN_SECONDS if force else CHECK_INTERVAL_SECONDS
            if self._last_attempt > 0 and (now - self._last_attempt) < cooldown:
                return dict(self._state)
            self._last_attempt = now
            self._checking = True
            self._state["checking"] = True
            self._state["error"] = ""

        threading.Thread(target=self._run_check, name="rg-update-fetch", daemon=True).start()
        return self.get_status()

    def _run_check(self) -> None:
        error = ""
        latest_version = self.current_version
        release_url = RELEASES_PAGE_URL
        update_available = False
        try:
            req = urllib.request.Request(
                RELEASES_API_URL,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "resource-guard-antigravity",
                },
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            tag = str(data.get("tag_name") or "").strip()
            if tag:
                latest_version = tag.lstrip("vV")
                release_url = validate_release_url(str(data.get("html_url") or RELEASES_PAGE_URL))
                update_available = parse_semver(latest_version) > parse_semver(self.current_version)
        except Exception as exc:
            error = f"No se pudo comprobar actualizaciones: {exc}"
        finally:
            with self._lock:
                self._checking = False
                self._state["checking"] = False
                self._state["checked_at"] = time.time()
                self._state["error"] = error
                if not error:
                    self._state["latest_version"] = latest_version
                    self._state["release_url"] = release_url
                    self._state["update_available"] = update_available
