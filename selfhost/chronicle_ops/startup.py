"""Finite operator-selected startup waits."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, localcontext

DEFAULT_STARTUP_TIMEOUT_SECONDS = "3600"


def monotonic():
    # The launcher passes timestamps between interpreters. On macOS Python 3.9,
    # time.monotonic() starts afresh in each process. Use the host clock as in clock.sh.
    if sys.platform == "darwin" and sys.version_info < (3, 10):
        return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
    return time.monotonic()


def startup_timeout(raw, name):
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        from .ui import OperatorError
        raise OperatorError("release.timeout-setting", name=name, detail=f"{name}={raw!r} must be a positive integer")
    return raw


# Preparation and validation run other Docker commands inside a single startup stage.
active_startup: ContextVar[tuple[StartupBudget, str] | None] = ContextVar("active_startup", default=None)


class StartupBudget:
    def __init__(self, seconds):
        self.limit = int(seconds)
        self.started = monotonic()

    @classmethod
    def for_launcher(cls):
        budget = cls(startup_timeout(os.environ.get("START_WAIT_TIMEOUT_SECONDS") or DEFAULT_STARTUP_TIMEOUT_SECONDS,
                                     "START_WAIT_TIMEOUT_SECONDS"))
        started = os.environ.get("CHRONICLE_OPS_STARTUP_STARTED")
        if started is not None:
            stamp = float(started)
            if not 0 <= stamp <= budget.started:
                raise ValueError("invalid startup timer")
            budget.started = stamp
        return budget

    def remaining(self, job, *, whole=False):
        elapsed = monotonic() - self.started
        if elapsed >= self.limit:
            raise self.expired(job, elapsed)
        # Subtract whole elapsed seconds to round up without converting large limits to floats.
        return self.limit - (int(elapsed) if whole else elapsed)

    def expired(self, job, elapsed):
        return ValueError(f"startup timed out during {job} after {elapsed:.1f}s (limit {self.limit}s)")

    @contextmanager
    def stage(self, job):
        token = active_startup.set((self, job))
        try:
            yield self.remaining(job)
            self.remaining(job)
        except subprocess.TimeoutExpired as error:
            elapsed = monotonic() - self.started
            if elapsed < self.limit and error.timeout < self.limit:
                raise ValueError(f"subprocess timed out during {job} after {error.timeout:g}s") from None
            raise self.expired(job, elapsed) from None
        finally:
            active_startup.reset(token)


def caddy_duration_nanoseconds(raw):
    """A positive Caddy duration within signed 64-bit nanoseconds, including days, in nanoseconds; else None."""
    if not raw or len(raw) > 128:
        return None
    duration = raw.removeprefix("+")
    units = {"ns": 1, "us": 1000, "µs": 1000, "μs": 1000, "ms": 1000000,
             "s": 1000000000, "m": 60000000000, "h": 3600000000000, "d": 86400000000000}
    component = re.compile(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h|d)")
    offset, nanoseconds = 0, 0
    with localcontext() as context:
        context.prec = 200
        for match in component.finditer(duration):
            if match.start() != offset:
                return None
            nanoseconds += int(Decimal(match.group(1)) * units[match.group(2)])
            if nanoseconds > 2**63 - 1:
                return None
            offset = match.end()
    return nanoseconds if offset == len(duration) and nanoseconds > 0 else None


def valid_caddy_duration(raw):
    """Accept positive Caddy durations within signed 64-bit nanoseconds, including days."""
    return caddy_duration_nanoseconds(raw) is not None
