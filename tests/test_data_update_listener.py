"""The data update keeps running while host tracking is on, whatever listens to it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from tests.test_coordinator import _make_coordinator


class TestDataUpdateKeptGoing:
    """Home Assistant sets no timer for a coordinator nothing listens to."""

    async def _setup(self, hass, tracking):
        from custom_components.mikrotik_extended import async_setup_entry
        from tests.test_coordinator import _make_config_entry

        entry = _make_config_entry(options={"track_network_hosts": tracking})
        entry.add_to_hass(hass)
        coord = MagicMock()
        coord.async_config_entry_first_refresh = AsyncMock()
        coord.option_track_network_hosts = tracking
        tracker = MagicMock()
        tracker.async_config_entry_first_refresh = AsyncMock()
        api = MagicMock()
        api.connect.return_value = True
        with (
            patch("custom_components.mikrotik_extended.MikrotikAPI", return_value=api),
            patch("custom_components.mikrotik_extended.MikrotikCoordinator", return_value=coord),
            patch("custom_components.mikrotik_extended.MikrotikTrackerCoordinator", return_value=tracker),
            patch("custom_components.mikrotik_extended.async_start_watchdog", return_value=lambda: None),
            patch.object(hass.config_entries, "async_forward_entry_setups", return_value=True),
        ):
            assert await async_setup_entry(hass, entry)
        return coord

    async def test_listener_added_with_host_tracking(self, hass):
        coord = await self._setup(hass, True)
        coord.async_add_listener.assert_called_once()

    async def test_no_listener_without_host_tracking(self, hass):
        coord = await self._setup(hass, False)
        coord.async_add_listener.assert_not_called()

    async def test_the_listener_sets_the_timer(self, hass):
        """With a real coordinator: no timer without a listener, one with it."""
        from custom_components.mikrotik_extended import _data_update_wanted

        main = _make_coordinator(hass, options={"track_network_hosts": True})
        assert main._unsub_refresh is None
        remove = main.async_add_listener(_data_update_wanted)
        assert main._unsub_refresh is not None
        remove()
        assert main._unsub_refresh is None
