"""
monitor_scheduler.py — keep exit management on its own clock.

WHY THIS EXISTS
---------------
Each executor ran one loop: manage positions, scan the universe, sleep. Exit
management therefore waited for the scan AND the sleep:

  * HFT checked its 60-minute time stop only between scans of 250 names.
  * PEAD and bounce managed positions once per cycle, then slept 30 minutes.

A position's stop or time limit was only as timely as the slowest scan.

MonitorScheduler runs the monitor whenever it is DUE, independent of what else
the process is doing. It is cooperative (no threads, so position books keep a
single writer per process): the scanners call `tick()` between tickers, and
the main loop calls `sleep()` instead of time.sleep(), which ticks while it
waits. The longest a monitor can be delayed is one ticker's scan or one
network timeout, not a whole cycle.

A monitor that raises is logged and retried on the next tick; it never stops
the loop, and it is never re-entered while already running.
"""

from __future__ import annotations

import time
from typing import Callable


class MonitorScheduler:
    def __init__(self, monitor: Callable[[], None], interval_sec: float,
                 name: str = "monitor", clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep,
                 logger=None):
        self.monitor = monitor
        self.interval = float(interval_sec)
        self.name = name
        self._clock = clock
        self._sleep = sleeper
        self._last = None
        self._running = False
        self._log = logger
        self.runs = 0
        self.errors = 0

    def due(self) -> bool:
        return self._last is None or self._clock() - self._last >= self.interval

    def run_now(self) -> None:
        if self._running:
            return
        self._running = True
        self._last = self._clock()
        try:
            self.monitor()
            self.runs += 1
        except Exception as e:           # a monitor bug must not kill the loop
            self.errors += 1
            if self._log:
                self._log.exception("%s failed: %s", self.name, e)
            else:
                print(f"[{self.name}] failed: {e}")
        finally:
            self._running = False

    def tick(self, *_args, **_kwargs) -> None:
        """Run the monitor if it is due. Safe to call as often as you like."""
        if self.due():
            self.run_now()

    def sleep(self, seconds: float) -> None:
        """Sleep `seconds`, running the monitor whenever it comes due."""
        end = self._clock() + max(0.0, float(seconds))
        while True:
            self.tick()
            remaining = end - self._clock()
            if remaining <= 0:
                return
            wait = self.interval - (self._clock() - (self._last or self._clock()))
            self._sleep(max(0.05, min(remaining, wait if wait > 0 else self.interval)))
