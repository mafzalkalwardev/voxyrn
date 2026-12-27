"""Pace browser launches and actual dials without interrupting connected calls."""
from __future__ import annotations

import logging
import threading
import time

import psutil

from src.capacity import per_agent_mb
from src.llm_queue import model_under_pressure

log = logging.getLogger("GoogleVoiceAgent")


class CapacityHold(Exception):
    """No dial was attempted. Release the browser and keep the assignment."""


def _sample():
    # Blocking sampling avoids the meaningless first per-thread cpu_percent reading.
    return psutil.cpu_percent(interval=0.2), psutil.virtual_memory().available // 2**20


class LiveCapacity:
    def __init__(self, maximum, *, local_model=False, sample=_sample, clock=time.monotonic,
                 sleep=time.sleep, model_pressure=model_under_pressure):
        self.maximum = maximum
        self.limit = min(2, maximum)
        self._sample, self._clock, self._sleep = sample, clock, sleep
        self._lock = threading.Lock()
        self._next_sample = self._next_launch = self._next_dial = 0
        self._healthy_since = None
        self._open = set()
        self._local_model = local_model
        self._model_pressure = model_pressure
        self._busy = False
        self._paused = False
        self.cpu = self.free = 0

    def _refresh(self):
        now = self._clock()
        if now < self._next_sample:
            return
        previous = (self.limit, self._paused)
        try:
            self.cpu, self.free = self._sample()
        except (OSError, psutil.Error):
            log.exception("Capacity sample unavailable. Holding new calls.")
            self.cpu, self.free = 100, 0
        self._next_sample = now + 1
        self._busy = self._local_model and self._model_pressure()
        if self._busy or self.cpu >= 90 or self.free < 1024:
            self._paused = True
            self.limit = max(1, self.limit // 2)
            self._healthy_since = None
        elif self.cpu >= 80 or self.free < 1280:
            self.limit = max(1, self.limit - 1)
            self._healthy_since = None
        else:
            self._paused = False
            if self.cpu < 70 and self.free >= 1024 + per_agent_mb() and len(self._open) >= self.limit:
                if self._healthy_since is None:
                    self._healthy_since = now
                elif now - self._healthy_since >= 8:
                    self.limit = min(self.maximum, self.limit + 1)
                    self._healthy_since = None
            else:
                self._healthy_since = None
        if previous != (self.limit, self._paused):
            log.info("Capacity limit=%d paused=%s model_busy=%s CPU=%.0f%% available=%d MiB",
                     self.limit, self._paused, self._busy, self.cpu, self.free)

    def reserve(self, slot):
        with self._lock:
            self._refresh()
            now = self._clock()
            if (self._paused or len(self._open) >= self.limit or now < self._next_launch
                    or self.free < 1024 + per_agent_mb()):
                return False
            self._open.add(slot)
            self._next_launch = now + 1
            return True

    def release(self, slot):
        with self._lock:
            self._open.discard(slot)

    def before_dial(self):
        while True:
            with self._lock:
                self._refresh()
                if self._paused or len(self._open) > self.limit:
                    raise CapacityHold()
                now = self._clock()
                delay = self._next_dial - now
                if delay <= 0:
                    gap = 2 if self._local_model else 1
                    self._next_dial = now + gap + int(self.cpu >= 70 or self.free < 1536)
                    return
            self._sleep(min(0.5, delay))

    def snapshot(self):
        with self._lock:
            return dict(limit=0 if self._paused else self.limit, open=len(self._open),
                        cpu=round(self.cpu, 1), available_mib=self.free, model_busy=self._busy)
