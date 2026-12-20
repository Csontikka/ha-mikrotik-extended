"""When the update cycles of a coordinator began and ended, for the watchdog."""

from __future__ import annotations

from contextlib import contextmanager
from time import monotonic


def start_stamps(coordinator) -> None:
    """Set the marks on a new coordinator; the time counts from its creation."""
    coordinator.cycles_running = 0
    coordinator.cycle_started = 0.0
    coordinator.cycle_finished = monotonic()
    coordinator.stall_seen = False
    coordinator.stall_reported = False


@contextmanager
def cycle(coordinator):
    """Mark one cycle as running for as long as the block runs.

    Two cycles can overlap on Home Assistant releases where a requested
    update does not wait for a scheduled one, so they are counted, and the
    start kept is that of the one running longest.
    """
    running = getattr(coordinator, "cycles_running", 0)
    if running <= 0:
        coordinator.cycle_started = monotonic()
    coordinator.cycles_running = max(running, 0) + 1
    try:
        yield
    finally:
        coordinator.cycles_running -= 1
        coordinator.cycle_finished = monotonic()
