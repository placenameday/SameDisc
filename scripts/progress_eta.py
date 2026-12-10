"""Estimate remaining work from measured transfer progress and recent successful writes."""

from collections import deque
from itertools import combinations
from math import ceil
from statistics import median
from time import monotonic


RECENT_WRITES = 20
TIMING_GROUPS = 64
AVERAGE_WINDOW = 8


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
    return (isinstance(sample, dict) and type(sample.get("blocks")) is int and 0 < sample["blocks"] <= 10_000_000
            and all(type(sample.get(field)) in (int, float) and 0 < sample[field] <= 86_400
                    for field in ("closing", "readback")))


def _usable_record(record):
    return _usable_sample(record) and isinstance(record.get("key"), str)


def _size_band(blocks):
    return 1 << (blocks.bit_length() - 1)


def _average_measured(previous, sample):
    fields = ("blocks", "closing", "readback")
    if not _usable_sample(previous) or type(previous.get("count")) is not int or previous["count"] < 1:
        return {"count": 1, **{field: sample[field] for field in fields}}
    count = previous["count"] + 1
    weight = 1 / min(count, AVERAGE_WINDOW)
    result = {field: previous[field] + weight * (sample[field] - previous[field]) for field in fields}
    return {**result, "blocks": round(result["blocks"]), "count": count}


def _size_adjusted_time(points, blocks, phase):
    if len(points) < 3 or not points[0]["blocks"] <= blocks <= points[-1]["blocks"]:
        return None
    if points[-1]["blocks"] < 2 * points[0]["blocks"]:
        return None
    slopes = [(end[phase] - start[phase]) / (end["blocks"] - start["blocks"])
              for start, end in combinations(points, 2) if end["blocks"] >= 1.25 * start["blocks"]]
    if len(slopes) < 2:
        return None
    # Use a median slope and keep the fitted duration nondecreasing with image size.
    per_block = max(0, median(slopes))
    fixed = max(0, median(item[phase] - per_block * item["blocks"] for item in points))
    close_to_fit = sum(abs(fixed + per_block * item["blocks"] - item[phase]) <= 0.3 * max(1, item[phase])
                       for item in points)
    if close_to_fit >= max(3, ceil(0.75 * len(points))):
        return fixed + per_block * blocks
    return None


class WriteTimingHistory:
    def __init__(self, saved):
        self.recent = []
        self.averages = []
        if isinstance(saved, list):
            # Seed the averages once from the previous format's retained samples.
            for record in saved[-RECENT_WRITES:]:
                if _usable_record(record):
                    self.record(record["key"], record)
        elif isinstance(saved, dict) and saved.get("version") == 1:
            recent = saved.get("recent")
            averages = saved.get("averages")
            if isinstance(recent, list):
                self.recent = [record for record in recent[-RECENT_WRITES:] if _usable_record(record)]
            if isinstance(averages, list):
                self.averages = [dict(record) for record in averages[-TIMING_GROUPS:] if _usable_record(record)
                                 and type(record.get("count")) is int and record["count"] > 0]
                self._seed_measured_averages()

    def _seed_measured_averages(self):
        missing = {(row["key"], row["blocks"]): row for row in self.averages if not _usable_sample(row.get("measured"))}
        for sample in self.recent:
            row = missing.get((sample["key"], _size_band(sample["blocks"])))
            if row is not None:
                row["measured"] = _average_measured(row.get("measured"), sample)

    def record(self, key, sample):
        blocks = sample["blocks"]
        band = _size_band(blocks)
        self.recent.append({"key": key, "blocks": blocks, "closing": sample["closing"], "readback": sample["readback"]})
        self.recent = self.recent[-RECENT_WRITES:]
        closing = sample["closing"]
        # Normalize each readback to the lower bound of its size band before averaging.
        readback = sample["readback"] * band / blocks
        previous = next((item for item in reversed(self.averages) if item["key"] == key and item["blocks"] == band), None)
        measured = _average_measured(previous.get("measured") if previous else None, sample)
        if previous is None:
            count = 1
        else:
            count = previous["count"] + 1
            weight = 1 / min(count, AVERAGE_WINDOW)
            closing = previous["closing"] + weight * (closing - previous["closing"])
            readback = previous["readback"] + weight * (readback - previous["readback"])
            self.averages.remove(previous)
        self.averages.append({"key": key, "blocks": band, "closing": closing, "readback": readback, "count": count,
                              "measured": measured})
        self.averages = self.averages[-TIMING_GROUPS:]

    def estimator(self, key, blocks):
        recent = [record for record in self.recent if record["key"] == key]
        group = [item for item in reversed(self.averages) if item["key"] == key]
        # Use the nearest populated size band for this drive and media, preferring a recent match on ties.
        band = blocks.bit_length()
        averages = (item for item in group if abs(item["blocks"].bit_length() - band) <= 1)
        average = min(averages, key=lambda item: abs(item["blocks"].bit_length() - band), default=None)
        measured = [item["measured"] for item in group if _usable_sample(item.get("measured"))]
        return WriteEstimate(blocks, recent, average=average, size_points=measured)

    def data(self):
        return {"version": 1, "recent": self.recent, "averages": self.averages}


class WriteEstimate:
    def __init__(self, blocks=0, history=(), *, average=None, size_points=()):
        self.blocks = blocks
        self.starts = {}
        self.writing = TransferRate()
        self.reading = TransferRate()
        comparable = [sample for sample in history
                      if _usable_sample(sample) and blocks / 4 <= sample["blocks"] <= blocks * 4]
        nearby = [sample for sample in comparable if blocks / 1.25 <= sample["blocks"] <= blocks * 1.25][-5:]
        selected = nearby if len(nearby) >= 3 else comparable[-5:]
        self.baseline = None
        if len(selected) < 3 and average is not None:
            self.baseline = (average["closing"], average["readback"] * blocks / average["blocks"])
        elif selected:
            self.baseline = (median(sample["closing"] for sample in selected),
                             median(sample["readback"] * blocks / sample["blocks"] for sample in selected))
        if len(nearby) < 3 and size_points:
            points = sorted(size_points, key=lambda sample: sample["blocks"])
            closing, readback = self.baseline or (None, None)
            closing = _size_adjusted_time(points, blocks, "closing") or closing
            readback = _size_adjusted_time(points, blocks, "readback") or readback
            if closing is not None and readback is not None:
                self.baseline = closing, readback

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
