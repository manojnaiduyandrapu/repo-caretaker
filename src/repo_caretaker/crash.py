"""Crash points for tests: die here as if the machine lost power."""

import os
import signal


def crash_point(name: str) -> None:
    if os.environ.get("CARETAKER_CRASH_AT") == name:
        os.kill(os.getpid(), signal.SIGKILL)
