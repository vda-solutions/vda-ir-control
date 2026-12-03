"""Shared manifest caching for the community profile managers.

Listing endpoints must not hit GitHub on every request. This mixin keeps the
last fetched manifest in memory (and in the manager's stored meta so it
survives restarts), serves it while fresh, refreshes it in the background once
stale, and only blocks on the network to populate a completely empty cache.
"""

import asyncio
import copy
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

_LOGGER = logging.getLogger(__name__)

MANIFEST_CACHE_TTL = 6 * 60 * 60  # seconds a cached manifest is considered fresh
MANIFEST_POPULATE_TIMEOUT = 15  # total seconds to wait when the cache is empty
MANIFEST_RETRY_BACKOFF = 60  # seconds before retrying after a failed fetch
MANIFEST_COUNT_TIMEOUT = 10  # total seconds for all per-profile count requests
MANIFEST_COUNT_CONCURRENCY = 10


class ManifestCacheMixin:
    """Adds a time-based manifest cache to a profile manager.

    The host class must provide ``hass``, ``_meta``, ``_community_profiles``,
    ``async_load()`` and ``async_fetch_manifest()``, and call
    ``_init_manifest_cache()`` from ``__init__``.
    """

    def _init_manifest_cache(self) -> None:
        self._manifest_cache: Optional[Dict[str, Any]] = None
        self._manifest_cache_at: float = 0.0
        self._manifest_retry_after: float = 0.0
        self._manifest_lock = asyncio.Lock()
        self._manifest_refresh_task: Optional[asyncio.Task] = None

    def _remember_manifest(self, result: Dict[str, Any]) -> None:
        """Store a successful manifest fetch result in memory."""
        self._manifest_cache = copy.deepcopy(result)
        self._manifest_cache_at = time.monotonic()

    def _load_manifest_from_meta(self) -> Optional[Dict[str, Any]]:
        """Rebuild the in-memory cache from stored meta (e.g. after restart)."""
        profiles = self._meta.get("manifest_profiles")
        if not isinstance(profiles, list) or not profiles:
            return None

        age = MANIFEST_CACHE_TTL + 1  # unknown age counts as stale
        last_fetch = self._meta.get("manifest_last_fetch")
        if last_fetch:
            try:
                age = max(0.0, (datetime.now() - datetime.fromisoformat(last_fetch)).total_seconds())
            except (TypeError, ValueError):
                pass

        self._manifest_cache = {
            "success": True,
            "available_profiles": copy.deepcopy(profiles),
            "message": f"Found {len(profiles)} available profiles",
            "manifest_version": self._meta.get("manifest_version", "unknown"),
            "manifest_updated": self._meta.get("manifest_updated", "unknown"),
        }
        self._manifest_cache_at = time.monotonic() - age
        return self._manifest_cache

    def _manifest_fallback(self, message: str) -> Dict[str, Any]:
        """Build an 'available' list from locally stored profiles."""
        available: List[Dict[str, Any]] = []
        for key, profile in self._community_profiles.items():
            commands = profile.get("codes") or profile.get("commands") or {}
            available.append({
                "profile_id": profile.get("profile_id", key),
                "path": "",
                "name": profile.get("name", key),
                "manufacturer": profile.get("manufacturer", "Unknown"),
                "device_type": profile.get("device_type", "unknown"),
                "downloaded": True,
                "command_count": len(commands),
            })
        return {
            "success": True,
            "available_profiles": available,
            "message": message,
            "manifest_version": self._meta.get("manifest_version", "unknown"),
            "manifest_updated": self._meta.get("manifest_updated", "unknown"),
        }

    async def _fetch_command_counts(
        self,
        session,
        base_url: str,
        paths: List[str],
        key: str,
    ) -> Dict[str, Optional[int]]:
        """Fetch per-profile command counts concurrently with a total timeout."""
        counts: Dict[str, Optional[int]] = {}
        semaphore = asyncio.Semaphore(MANIFEST_COUNT_CONCURRENCY)

        async def one(path: str) -> None:
            async with semaphore:
                try:
                    async with session.get(f"{base_url}/{path}", timeout=5) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            counts[path] = len(data.get(key, {}))
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Failed to fetch command count for %s: %s", path, err)

        if paths:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(one(p) for p in paths)),
                    timeout=MANIFEST_COUNT_TIMEOUT,
                )
            except asyncio.TimeoutError:
                _LOGGER.warning("Timed out fetching profile command counts; using partial results")
        return counts

    def _schedule_manifest_refresh(self) -> None:
        """Refresh a stale cache in the background (at most one at a time)."""
        if self._manifest_refresh_task and not self._manifest_refresh_task.done():
            return
        if time.monotonic() < self._manifest_retry_after:
            return

        async def refresh() -> None:
            result = await self.async_fetch_manifest()
            if not result.get("success"):
                self._manifest_retry_after = time.monotonic() + MANIFEST_RETRY_BACKOFF

        self._manifest_refresh_task = self.hass.async_create_background_task(
            refresh(), "vda_ir_control manifest refresh"
        )

    async def async_get_manifest_cached(self) -> Dict[str, Any]:
        """Return the manifest result without per-request network access.

        Same shape as ``async_fetch_manifest()``. Never raises; on failure
        falls back to locally stored profiles.
        """
        await self.async_load()

        entry = self._manifest_cache or self._load_manifest_from_meta()
        if entry is not None:
            if time.monotonic() - self._manifest_cache_at > MANIFEST_CACHE_TTL:
                self._schedule_manifest_refresh()
            return copy.deepcopy(entry)

        # Empty cache: populate once (blocking, bounded), serialised.
        async with self._manifest_lock:
            if self._manifest_cache is not None:
                return copy.deepcopy(self._manifest_cache)
            if time.monotonic() < self._manifest_retry_after:
                return self._manifest_fallback("Using stored profiles (GitHub unreachable)")

            result = None
            try:
                result = await asyncio.wait_for(
                    self.async_fetch_manifest(), timeout=MANIFEST_POPULATE_TIMEOUT
                )
            except asyncio.TimeoutError:
                _LOGGER.warning("Timed out fetching profile manifest; using stored profiles")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to fetch profile manifest: %s", err)

            if result and result.get("success"):
                return copy.deepcopy(result)

            self._manifest_retry_after = time.monotonic() + MANIFEST_RETRY_BACKOFF
            return self._manifest_fallback("Using stored profiles (GitHub unreachable)")
