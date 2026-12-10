"""Estimate remaining work from measured transfer progress and recent successful writes."""

from collections import deque
from math import ceil
from statistics import median
from time import monotonic


def remaining_seconds(estimate, now=None):
    if estimate is None:
        return None
    deadline, valid_until = estimate
    now = monotonic() if now is None else now
    if now < min(deadline, valid_until):
        return ceil(deadline - now)
    return None


class TransferRate:
    def __init__(self):
        self.samples = deque(maxlen=8)

    def observe(self, percent, now):
        if percent is not None and (not self.samples or percent > self.samples[-1][1]):
            self.samples.append((now, percent))

    def estimate(self, afterward=0):
        if len(self.samples) < 3:
            return None
        first_at, first_percent = self.samples[0]
        last_at, last_percent = self.samples[-1]
        span = last_at - first_at
        advanced = last_percent - first_percent
        if span < 2 or advanced < 5 or last_percent >= 100:
            return None
        transfer_left = (100 - last_percent) * span / advanced
        silence_limit = max(8, min(30, 2 * span))
        return last_at + transfer_left + afterward, last_at + min(transfer_left, silence_limit)


def _usable_sample(sample):
    return isinstance(sample, dict) and all(
        type(sample.get(field)) in (int, float) and 0 < sample[field] <= limit
        for field, limit in (("blocks", 10_000_000), ("closing", 86_400), ("readback", 86_400))
    )


class WriteEstimate:
    def __init__(self, blocks=0, history=()):
        self.blocks = blocks
        self.starts = {}
        self.writing = TransferRate()
        self.reading = TransferRate()
        comparable = [sample for sample in history
                      if _usable_sample(sample) and blocks / 4 <= sample["blocks"] <= blocks * 4][-5:]
        self.baseline = None
        if comparable:
            self.baseline = (median(sample["closing"] for sample in comparable),
                             median(sample["readback"] * blocks / sample["blocks"] for sample in comparable))

    def observe(self, phase, percent, now):
        if phase == "Writing":
            self.writing.observe(percent, now)
            if self.baseline:
                return self.writing.estimate(sum(self.baseline))
        elif phase in ("Closing session", "Drive check", "Finalizing", "Waiting for disc"):
            started = self.starts.setdefault("closing", now)
            if self.baseline:
                closing, readback = self.baseline
                return started + closing + readback, started + closing
        elif phase == "Reading back":
            started = self.starts.setdefault("readback", now)
            self.reading.observe(percent, now)
            if estimate := self.reading.estimate():
                return estimate
            if self.baseline and percent != 100:
                deadline = started + self.baseline[1]
                return deadline, deadline
        return None

    def completed_sample(self, now):
        if "closing" in self.starts and "readback" in self.starts:
            sample = {"blocks": self.blocks, "closing": self.starts["readback"] - self.starts["closing"],
                      "readback": now - self.starts["readback"]}
            if _usable_sample(sample):
                return sample


class ReadbackProgress:
    def __init__(self, display):
        self.display = display
        self.rate = TransferRate()

    def show(self, message, percent):
        now = monotonic()
        self.rate.observe(percent, now)
        self.display.show(message, percent, remaining=remaining_seconds(self.rate.estimate(), now))
