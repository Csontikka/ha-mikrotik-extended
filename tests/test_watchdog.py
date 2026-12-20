"""The watchdog notices updates that stopped silently, and starts them again."""

from __future__ import annotations

import logging
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mikrotik_extended import watchdog
from custom_components.mikrotik_extended.const import DOMAIN
from custom_components.mikrotik_extended.cycle import cycle, start_stamps
from custom_components.mikrotik_extended.watchdog import IDLE, RUNNING, async_check, stalled


def _coordinator(interval=30, started=0.0, finished=1000.0, **more):
    values = {
        "update_interval": timedelta(seconds=interval),
        "config_entry": SimpleNamespace(pref_disable_polling=False),
        "_listeners": {1: object()},
        "last_exception": None,
        "cycle_started": started,
        "cycle_finished": finished,
        "stall_reported": False,
        "stall_seen": False,
        "cycles_running": 1 if started > finished else 0,
        "host": "192.0.2.1",
        "async_request_refresh": AsyncMock(),
    }
    values.update(more)
    return SimpleNamespace(**values)


class TestStalled:
    def test_a_recent_cycle_is_fine(self):
        assert stalled(_coordinator(), 1000.0 + 299) is None

    def test_nothing_for_longer_than_the_floor_is_a_stop(self):
        assert stalled(_coordinator(), 1000.0 + 301) == (IDLE, 301)

    def test_a_long_interval_gets_three_of_its_own(self):
        slow = _coordinator(interval=600)
        assert stalled(slow, 1000.0 + 1799) is None
        assert stalled(slow, 1000.0 + 1801) == (IDLE, 1801)

    def test_a_running_cycle_is_given_longer(self):
        running = _coordinator(started=1001.0)
        assert stalled(running, 1001.0 + 1799) is None
        assert stalled(running, 1001.0 + 1801) == (RUNNING, 1801)

    @pytest.mark.parametrize(
        "change",
        [
            {"update_interval": None},
            {"config_entry": SimpleNamespace(pref_disable_polling=True)},
            {"_listeners": {}},
            {"last_exception": ConfigEntryAuthFailed("no")},
        ],
    )
    def test_no_update_is_due(self, change):
        coordinator = _coordinator(**change)
        assert stalled(coordinator, 1000.0 + 100000) is None
        # and that time is not held against it once an update is due again
        for name, value in vars(_coordinator()).items():
            if name in change:
                setattr(coordinator, name, value)
        assert stalled(coordinator, 1000.0 + 100000 + 299) is None
        assert stalled(coordinator, 1000.0 + 100000 + 301) == (IDLE, 301)

    def test_overlapping_cycles_count_as_running_until_the_last_ends(self):
        coordinator = SimpleNamespace()
        start_stamps(coordinator)
        with cycle(coordinator):
            first_start = coordinator.cycle_started
            with cycle(coordinator):
                assert coordinator.cycles_running == 2
                assert coordinator.cycle_started == first_start
            assert coordinator.cycles_running == 1
            assert coordinator.cycle_finished >= first_start
        assert coordinator.cycles_running == 0

    def test_a_cancelled_cycle_is_counted_out(self):
        import asyncio

        coordinator = SimpleNamespace()
        start_stamps(coordinator)
        with pytest.raises(asyncio.CancelledError), cycle(coordinator):
            raise asyncio.CancelledError
        assert coordinator.cycles_running == 0


class TestCheck:
    async def test_a_stop_is_logged_once_and_an_update_started_each_time(self, hass, caplog):
        coordinator = _coordinator()
        with caplog.at_level(logging.WARNING):
            await async_check(hass, {"data": coordinator}, 1000.0 + 540)
            assert not caplog.records
            coordinator.async_request_refresh.assert_not_awaited()
            await async_check(hass, {"data": coordinator}, 1000.0 + 600)
            await async_check(hass, {"data": coordinator}, 1000.0 + 660)
        lines = [r.getMessage() for r in caplog.records if "no data update has run" in r.getMessage()]
        assert len(lines) == 1
        assert "192.0.2.1" in lines[0] and "10 minutes" in lines[0] and "every 30 seconds" in lines[0]
        assert coordinator.async_request_refresh.await_count == 2

    async def test_a_cycle_that_does_not_end_is_logged_and_left_alone(self, hass, caplog):
        coordinator = _coordinator(started=1001.0)
        with caplog.at_level(logging.WARNING):
            await async_check(hass, {"host tracking": coordinator}, 1001.0 + 2340)
            await async_check(hass, {"host tracking": coordinator}, 1001.0 + 2400)
            await async_check(hass, {"host tracking": coordinator}, 1001.0 + 2460)
        lines = [r.getMessage() for r in caplog.records if "has been running for" in r.getMessage()]
        assert len(lines) == 1 and "host tracking update" in lines[0]
        coordinator.async_request_refresh.assert_not_awaited()

    async def test_a_healthy_coordinator_is_left_alone_and_a_new_stop_is_reported_again(self, hass, caplog):
        coordinator = _coordinator()
        with caplog.at_level(logging.WARNING):
            await async_check(hass, {"data": coordinator}, 1000.0 + 540)
            await async_check(hass, {"data": coordinator}, 1000.0 + 600)
            coordinator.cycle_finished = 2000.0
            await async_check(hass, {"data": coordinator}, 2000.0 + 10)
            assert coordinator.stall_reported is False and coordinator.stall_seen is False
            await async_check(hass, {"data": coordinator}, 2000.0 + 540)
            await async_check(hass, {"data": coordinator}, 2000.0 + 600)
        assert sum("no data update has run" in r.getMessage() for r in caplog.records) == 2
        assert coordinator.async_request_refresh.await_count == 2

    async def test_one_failing_start_does_not_stop_the_check_of_the_next(self, hass, caplog):
        first = _coordinator(async_request_refresh=AsyncMock(side_effect=RuntimeError("boom")))
        second = _coordinator()
        await async_check(hass, {"data": first, "host tracking": second}, 1000.0 + 540)
        await async_check(hass, {"data": first, "host tracking": second}, 1000.0 + 600)
        second.async_request_refresh.assert_awaited_once()
        assert "could not be started" in caplog.text

    async def test_nothing_is_done_while_home_assistant_is_not_running(self, hass):
        coordinator = _coordinator()
        hass.set_state(hass.state.__class__.stopping)
        await async_check(hass, {"data": coordinator}, 1000.0 + 540)
        await async_check(hass, {"data": coordinator}, 1000.0 + 600)
        coordinator.async_request_refresh.assert_not_awaited()


class _Chain(DataUpdateCoordinator):
    """A real coordinator, with the stamps the integration's own ones keep."""

    def __init__(self, hass, entry):
        super().__init__(hass, logging.getLogger(__name__), config_entry=entry, name="chain", update_interval=timedelta(seconds=30))
        self.host = "192.0.2.1"
        self.cycles = 0
        start_stamps(self)

    async def _async_update_data(self):
        with cycle(self):
            self.cycles += 1
            return {}


async def test_a_broken_timer_chain_is_set_going_again(hass, caplog):
    """The case of the report: listeners, an interval, and no timer set."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = _Chain(hass, entry)
    remove = coordinator.async_add_listener(MagicMock())
    assert coordinator._unsub_refresh is not None
    coordinator._async_unsub_refresh()
    assert coordinator._unsub_refresh is None

    await async_check(hass, {"data": coordinator}, monotonic() + 100)
    assert coordinator.cycles == 0

    with caplog.at_level(logging.WARNING):
        await async_check(hass, {"data": coordinator}, monotonic() + 540)
        assert coordinator.cycles == 0
        await async_check(hass, {"data": coordinator}, monotonic() + 600)
    await hass.async_block_till_done()

    assert coordinator.cycles == 1
    assert coordinator._unsub_refresh is not None
    assert "no data update has run" in caplog.text
    remove()
    await coordinator.async_shutdown()


async def test_a_first_listener_after_a_long_time_without_one_is_no_stop(hass, caplog):
    """No timer is kept while nothing listens; the silence of that time is not a stop."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = _Chain(hass, entry)
    later = monotonic() + 7200
    await async_check(hass, {"host tracking": coordinator}, later - 60)
    await async_check(hass, {"host tracking": coordinator}, later)

    remove = coordinator.async_add_listener(MagicMock())
    assert coordinator._unsub_refresh is not None
    with caplog.at_level(logging.WARNING):
        await async_check(hass, {"host tracking": coordinator}, later + 20)
        await async_check(hass, {"host tracking": coordinator}, later + 80)
    await hass.async_block_till_done()

    assert coordinator.cycles == 0
    assert "update has run" not in caplog.text
    remove()
    await coordinator.async_shutdown()


async def test_the_coordinators_keep_the_stamps_the_watchdog_reads(hass):
    from custom_components.mikrotik_extended.coordinator import MikrotikCoordinator, MikrotikTrackerCoordinator

    for cls in (MikrotikCoordinator, MikrotikTrackerCoordinator):
        coordinator = cls.__new__(cls)
        coordinator._async_run_cycle = AsyncMock(side_effect=RuntimeError("the cycle failed"))
        before = monotonic()
        with pytest.raises(RuntimeError):
            await cls._async_update_data(coordinator)
        assert before <= coordinator.cycle_started <= coordinator.cycle_finished
        assert coordinator.cycles_running == 0


def test_setup_starts_the_watchdog_and_unload_stops_it():
    import inspect

    import custom_components.mikrotik_extended as integration

    source = inspect.getsource(integration.async_setup_entry)
    assert "config_entry.async_on_unload(async_start_watchdog(" in source
    assert timedelta(seconds=60) == watchdog.CHECK_EVERY
