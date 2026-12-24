"""The app clock. Timers use it, so replay can make a week pass in seconds."""

import time
from datetime import UTC, datetime, timedelta


class RealClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class ReplayClock:
    """Moves only when told to. day_seconds is how long a simulated day takes to watch."""

    def __init__(self, start: datetime, day_seconds: float = 0):
        self._now = start
        self._day_seconds = day_seconds

    def now(self) -> datetime:
        return self._now

    def advance_to(self, when: datetime) -> None:
        gap = max(when - self._now, timedelta())
        time.sleep(gap / timedelta(days=1) * self._day_seconds)
        self._now += gap


type Clock = RealClock | ReplayClock
