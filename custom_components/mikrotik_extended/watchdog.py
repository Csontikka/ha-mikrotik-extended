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
# The host tracking cycle pings its hosts one after the other, which takes
# long with a few hundred of them on a slow link.
RUNNING_FLOOR = 1800

IDLE = "idle"
RUNNING = "running"


def update_is_due(coordinator) -> bool:
    """Whether Home Assistant keeps a timer for this coordinator at all.

    It keeps none while polling is turned off, while nothing listens, and
    after the router refused the login, when it waits for new credentials.
    The time without an update does not count then: the timer is only set
    again when the first listener arrives, one interval later, and a check
    in between must not take the silence before it for a stop.
    """
    if coordinator.update_interval is None:
        return False
    entry = coordinator.config_entry
    if entry is not None and entry.pref_disable_polling:
        return False
    # Should Home Assistant ever rename this, nothing is taken to listen and
    # the watchdog stays quiet, which is the safe way to be wrong.
    if not getattr(coordinator, "_listeners", None):
        return False
    return not isinstance(coordinator.last_exception, ConfigEntryAuthFailed)


def stalled(coordinator, now: float) -> tuple[str, float] | None:
    """Tell whether the updates of ``coordinator`` have stopped, and for how long.

    Returns None while all is well. While no update is due at all, the time
    is counted from now: see ``update_is_due``.
    """
    if not update_is_due(coordinator):
        coordinator.cycle_finished = max(coordinator.cycle_finished, now)
        return None
    interval = coordinator.update_interval

    limit = max(OVERDUE_INTERVALS * interval.total_seconds(), OVERDUE_FLOOR)
    if coordinator.cycles_running > 0:
        age = now - coordinator.cycle_started
        return (RUNNING, age) if age > max(limit, RUNNING_FLOOR) else None
    age = now - coordinator.cycle_finished
    return (IDLE, age) if age > limit else None


async def async_check(hass: HomeAssistant, coordinators: dict, now: float | None = None) -> None:
    """Look at each coordinator once; report a stop and restart what can be restarted."""
    if not hass.is_running:
        return
    for what, coordinator in coordinators.items():
        # Read per coordinator: starting an update for the one before may
        # have taken a while.
        found = stalled(coordinator, monotonic() if now is None else now)
        if found is None:
            coordinator.stall_seen = False
            coordinator.stall_reported = False
            continue
        if not coordinator.stall_seen:
            # A timer that is merely late, after the event loop was held up,
            # fires before the next look. Only a stop seen twice is one.
            coordinator.stall_seen = True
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
