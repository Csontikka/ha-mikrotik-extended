"""Notice when the updates of a router have stopped without a word.

Home Assistant runs each update from a timer that the update before it set.
If that chain breaks, nothing fails and nothing is logged: the entities keep
their last values and look alive. This looks at each coordinator once a
minute. When an update is long overdue and none is running, it says so in
the log and starts one, which also sets the timer again. When one has been
running for a very long time, it only says so, since a read that is waiting
on the router cannot be stopped from here.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_time_interval

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = timedelta(seconds=60)
# An update counts as overdue after this many of its intervals, and never
# sooner than the floor: a cycle over a slow link may take minutes.
OVERDUE_INTERVALS = 3
OVERDUE_FLOOR = 300
RUNNING_FLOOR = 900

IDLE = "idle"
RUNNING = "running"


def stalled(coordinator, now: float) -> tuple[str, float] | None:
    """Tell whether the updates of ``coordinator`` have stopped, and for how long.

    Returns None while all is well, or when no update is due at all: polling
    is turned off, nothing listens, or the router refused the login and
    Home Assistant is waiting for new credentials.
    """
    interval = coordinator.update_interval
    if interval is None:
        return None
    entry = coordinator.config_entry
    if entry is not None and entry.pref_disable_polling:
        return None
    if not getattr(coordinator, "_listeners", True):
        return None
    if isinstance(coordinator.last_exception, ConfigEntryAuthFailed):
        return None

    limit = max(OVERDUE_INTERVALS * interval.total_seconds(), OVERDUE_FLOOR)
    if coordinator.cycle_started > coordinator.cycle_finished:
        age = now - coordinator.cycle_started
        return (RUNNING, age) if age > max(limit, RUNNING_FLOOR) else None
    age = now - coordinator.cycle_finished
    return (IDLE, age) if age > limit else None


async def async_check(hass: HomeAssistant, coordinators: dict, now: float | None = None) -> None:
    """Look at each coordinator once; report a stop and restart what can be restarted."""
    if not hass.is_running:
        return
    now = monotonic() if now is None else now
    for what, coordinator in coordinators.items():
        found = stalled(coordinator, now)
        if found is None:
            coordinator.stall_reported = False
            continue
        state, age = found
        minutes = int(age // 60)
        every = int(coordinator.update_interval.total_seconds())
        if state == RUNNING:
            if not coordinator.stall_reported:
                coordinator.stall_reported = True
                _LOGGER.warning(
                    "Mikrotik %s: a %s update has been running for %d minutes and has not ended. The values of its entities are that old",
                    coordinator.host,
                    what,
                    minutes,
                )
            continue
        if not coordinator.stall_reported:
            coordinator.stall_reported = True
            _LOGGER.warning(
                "Mikrotik %s: no %s update has run for %d minutes, though one is due every %d seconds, and none is running. Starting one now. Please report this if you see it",
                coordinator.host,
                what,
                minutes,
                every,
            )
        try:
            await coordinator.async_request_refresh()
        except Exception:
            _LOGGER.exception("Mikrotik %s: the %s update could not be started", coordinator.host, what)


def async_start_watchdog(hass: HomeAssistant, config_entry: ConfigEntry, coordinators: dict) -> CALLBACK_TYPE:
    """Check the coordinators of one entry every minute; returns the function that stops it."""

    async def _tick(_now) -> None:
        await async_check(hass, coordinators)

    return async_track_time_interval(hass, _tick, CHECK_EVERY, name=f"mikrotik_extended watchdog {config_entry.entry_id}", cancel_on_shutdown=True)
