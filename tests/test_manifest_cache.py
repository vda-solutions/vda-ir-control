"""Community profile manifest caching (no per-request network)."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vda_ir_control import manifest_cache, profile_manager, serial_profile_manager


def _hass():
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name=None: asyncio.ensure_future(coro)
    return hass


def _make(cls_module, cls_name):
    with patch.object(cls_module, "Store") as store:
        store.return_value.async_load = AsyncMock(return_value=None)
        store.return_value.async_save = AsyncMock()
        return getattr(cls_module, cls_name)(_hass())


def _manifest(n=2):
    return {
        "success": True,
        "available_profiles": [
            {"profile_id": f"p{i}", "path": f"tv/x/p{i}.json", "name": f"P{i}", "downloaded": False, "command_count": 3}
            for i in range(n)
        ],
        "message": "ok",
        "manifest_version": "1",
        "manifest_updated": "today",
    }


@pytest.fixture(params=[(profile_manager, "ProfileManager"), (serial_profile_manager, "SerialProfileManager")])
def manager(request):
    return _make(*request.param)


@pytest.mark.asyncio
async def test_cached_manifest_does_not_hit_network_again(manager):
    manager.async_fetch_manifest = AsyncMock(side_effect=lambda: _remember_and_return(manager))
    for _ in range(5):
        result = await manager.async_get_manifest_cached()
        assert len(result["available_profiles"]) == 2
    assert manager.async_fetch_manifest.await_count == 1


def _remember_and_return(manager):
    result = _manifest()
    manager._remember_manifest(result)
    return result


@pytest.mark.asyncio
async def test_callers_cannot_corrupt_the_cache(manager):
    manager.async_fetch_manifest = AsyncMock(side_effect=lambda: _remember_and_return(manager))
    first = await manager.async_get_manifest_cached()
    first["available_profiles"][0]["downloaded"] = True
    first["available_profiles"].clear()
    second = await manager.async_get_manifest_cached()
    assert len(second["available_profiles"]) == 2
    assert second["available_profiles"][0]["downloaded"] is False


@pytest.mark.asyncio
async def test_stored_meta_is_served_without_network_after_restart(manager):
    manager.async_fetch_manifest = AsyncMock(side_effect=AssertionError("network used"))
    manager._meta = {
        "manifest_profiles": _manifest()["available_profiles"],
        "manifest_last_fetch": datetime.now().isoformat(),
        "manifest_version": "7",
    }
    result = await manager.async_get_manifest_cached()
    assert [p["profile_id"] for p in result["available_profiles"]] == ["p0", "p1"]
    assert result["manifest_version"] == "7"
    manager.async_fetch_manifest.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_cache_served_immediately_and_refreshed_in_background(manager):
    gate = asyncio.Event()

    async def slow_fetch():
        await gate.wait()
        return _remember_and_return(manager)

    manager.async_fetch_manifest = AsyncMock(side_effect=slow_fetch)
    manager._meta = {
        "manifest_profiles": _manifest()["available_profiles"],
        "manifest_last_fetch": (datetime.now() - timedelta(hours=7)).isoformat(),
    }
    # Returns instantly even though the refresh is blocked on the "network".
    result = await asyncio.wait_for(manager.async_get_manifest_cached(), timeout=1)
    assert len(result["available_profiles"]) == 2
    await asyncio.sleep(0)
    assert manager.async_fetch_manifest.await_count == 1
    # A second call while the refresh is in flight must not start another.
    await manager.async_get_manifest_cached()
    assert manager.async_fetch_manifest.await_count == 1
    gate.set()
    await manager._manifest_refresh_task


@pytest.mark.asyncio
async def test_empty_cache_failure_falls_back_to_stored_profiles_with_backoff(manager):
    manager.async_fetch_manifest = AsyncMock(return_value={"success": False, "available_profiles": [], "message": "boom"})
    manager._community_profiles = {"dl1": {"profile_id": "dl1", "name": "Downloaded", "codes": {"a": "1"}, "commands": {}}}
    result = await manager.async_get_manifest_cached()
    assert result["success"] is True
    assert result["available_profiles"][0]["profile_id"] == "dl1"
    assert result["available_profiles"][0]["downloaded"] is True
    # Backoff: the next call does not retry the network immediately.
    await manager.async_get_manifest_cached()
    assert manager.async_fetch_manifest.await_count == 1


@pytest.mark.asyncio
async def test_empty_cache_timeout_falls_back(manager, monkeypatch):
    monkeypatch.setattr(manifest_cache, "MANIFEST_POPULATE_TIMEOUT", 0.05)

    async def hang():
        await asyncio.sleep(10)

    manager.async_fetch_manifest = hang
    result = await manager.async_get_manifest_cached()
    assert result["success"] is True
    assert result["available_profiles"] == []


@pytest.mark.asyncio
async def test_command_counts_fetched_concurrently(manager):
    active = 0
    peak = 0

    class Resp:
        status = 200

        async def json(self, content_type=None):
            return {"codes": {"a": 1, "b": 2}, "commands": {"x": 1}}

        async def __aenter__(self):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            return self

        async def __aexit__(self, *exc):
            nonlocal active
            active -= 1

    session = MagicMock()
    session.get = lambda url, timeout=None: Resp()
    paths = [f"tv/x/p{i}.json" for i in range(8)]
    counts = await manager._fetch_command_counts(session, "http://x", paths, "codes")
    assert counts == {p: 2 for p in paths}
    assert peak > 1
