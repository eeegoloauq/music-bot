"""Configuration, health and lazy access to optional audio providers."""

from dataclasses import dataclass
import importlib
import importlib.util
import sys

import aiohttp

from config import (
    DOWNLOAD_PROVIDER, SLSKD_HOST, SLSKD_API_KEY, SOULSEEK_SHARE_SCAN_ENABLED,
)


class SearchError(Exception):
    """A provider search could not run; an empty result means it did run."""


class SearchThrottledError(SearchError):
    """The provider is rate-limiting searches."""


@dataclass(frozen=True)
class ProviderStatus:
    state: str
    message: str

    @property
    def ready(self) -> bool:
        return self.state == "ready"


@dataclass(frozen=True)
class ProviderDetails:
    status: ProviderStatus
    provider_name: str
    sharing_enabled: bool
    shared_files: int | None = None
    shared_dirs: int | None = None
    active_downloads: int | None = None
    active_uploads: int | None = None
    search_cooldown_secs: float = 0.0
    fallback_mode: str = "manual import"


def configured() -> bool:
    return DOWNLOAD_PROVIDER == "soulseek" and bool(SLSKD_HOST)


def sharing_enabled() -> bool:
    return (configured() and SOULSEEK_SHARE_SCAN_ENABLED
            and importlib.util.find_spec("slskd_api") is not None)


async def check() -> ProviderStatus:
    if DOWNLOAD_PROVIDER == "none":
        return ProviderStatus("disabled", "No download provider is configured.")
    if not SLSKD_HOST:
        return ProviderStatus("misconfigured", "Download provider setup is incomplete.")
    if importlib.util.find_spec("slskd_api") is None:
        return ProviderStatus("misconfigured", "The Soulseek provider package is not installed.")
    try:
        async with aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=5),
        ) as session:
            async with session.get(
                f"{SLSKD_HOST}/api/v0/server",
                headers={"X-API-Key": SLSKD_API_KEY or "anonymous"},
            ) as response:
                response.raise_for_status()
                state = await response.json()
        if not isinstance(state, dict) or state.get("isLoggedIn") is not True:
            return ProviderStatus("unavailable", "The download provider is not connected.")
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return ProviderStatus("unavailable", "The download provider is unavailable.")
    return ProviderStatus("ready", "Soulseek is ready.")


def _count_active_transfers(payload) -> int:
    """Count non-completed transfers in slskd /api/v0/transfers/* payloads."""
    if not isinstance(payload, list):
        return 0
    total = 0
    for user_entry in payload:
        if not isinstance(user_entry, dict):
            continue
        for directory in user_entry.get("directories") or []:
            if not isinstance(directory, dict):
                continue
            for transfer in directory.get("files") or []:
                if not isinstance(transfer, dict):
                    continue
                state = str(transfer.get("state") or "")
                if not state.startswith("Completed"):
                    total += 1
    return total


def _count_shares(payload) -> tuple[int, int]:
    """Return (dirs, files) from slskd /api/v0/shares payload."""
    if not isinstance(payload, dict):
        return 0, 0
    dirs = 0
    files = 0
    for section in ("local", "remote"):
        entries = payload.get(section)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            dirs += int(entry.get("directories") or 0)
            files += int(entry.get("files") or 0)
    return dirs, files


async def details() -> ProviderDetails:
    """Return live provider health, share counts, active transfers, and fallback info."""
    status = await check()
    provider_name = "Soulseek (slskd)" if DOWNLOAD_PROVIDER == "soulseek" else "None"
    fallback_mode = (
        "Soulseek default · manual import fallback"
        if configured()
        else "Manual import only (local uploads)"
    )
    info = ProviderDetails(
        status=status,
        provider_name=provider_name,
        sharing_enabled=sharing_enabled(),
        search_cooldown_secs=search_cooldown_remaining(),
        fallback_mode=fallback_mode,
    )
    if not status.ready:
        return info

    shared_dirs = None
    shared_files = None
    active_downloads = None
    active_uploads = None
    headers = {"X-API-Key": SLSKD_API_KEY or "anonymous"}
    try:
        async with aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=5),
        ) as session:
            async def _fetch_json(path: str):
                try:
                    async with session.get(f"{SLSKD_HOST}{path}", headers=headers) as resp:
                        resp.raise_for_status()
                        return await resp.json()
                except (aiohttp.ClientError, TimeoutError, ValueError):
                    return None

            shares_data = await _fetch_json("/api/v0/shares")
            if isinstance(shares_data, dict):
                shared_dirs, shared_files = _count_shares(shares_data)
            dl_data = await _fetch_json("/api/v0/transfers/downloads")
            if isinstance(dl_data, list):
                active_downloads = _count_active_transfers(dl_data)
            ul_data = await _fetch_json("/api/v0/transfers/uploads")
            if isinstance(ul_data, list):
                active_uploads = _count_active_transfers(ul_data)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        pass

    return ProviderDetails(
        status=status,
        provider_name=provider_name,
        sharing_enabled=sharing_enabled(),
        shared_files=shared_files,
        shared_dirs=shared_dirs,
        active_downloads=active_downloads,
        active_uploads=active_uploads,
        search_cooldown_secs=search_cooldown_remaining(),
        fallback_mode=fallback_mode,
    )


def _backend():
    if not configured():
        raise SearchError("No download provider is configured")
    return importlib.import_module("soulseek")


async def download_album(*args, **kwargs):
    return await _backend().download_album(*args, **kwargs)


async def download_single_track(*args, **kwargs):
    return await _backend().download_single_track(*args, **kwargs)


async def find_lossy_candidates(*args, **kwargs):
    return await _backend().find_lossy_candidates(*args, **kwargs)


async def cleanup_orphan_staging():
    if configured():
        await _backend().cleanup_orphan_staging()


async def rescan_shares():
    if sharing_enabled():
        return await _backend().rescan_shares()
    return False


def schedule_rescan_shares():
    if sharing_enabled():
        return _backend().schedule_rescan_shares()
    return 0


async def get_conversations(*, include_inactive: bool = False) -> list[dict]:
    if not configured():
        return []
    return await _backend().get_conversations(include_inactive=include_inactive)


async def send_private_message(username: str, message: str) -> bool:
    return await _backend().send_private_message(username, message)


async def acknowledge_message(username: str, message_id) -> bool:
    if not configured():
        return False
    return await _backend().acknowledge_message(username, message_id)


def search_cooldown_remaining() -> float:
    if "soulseek" in sys.modules:
        return sys.modules["soulseek"].search_cooldown_remaining()
    return 0.0


async def close():
    # Importing the optional package during shutdown would break base installs.
    if "soulseek" in sys.modules:
        await sys.modules["soulseek"].close()
