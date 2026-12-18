"""Measurement contract shared by the Python endpoints and matrix runner."""

import asyncio
import csv
import json
import math
import os
from pathlib import Path
import time


FIELDS = ("sequence", "scheduled_ns", "start_ns", "end_ns", "ok", "missed_before")
PREFLIGHT_ATTEMPTS = 3


def write_json(path, payload):
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def wait_file(path, timeout=120.0):
    deadline = time.monotonic() + timeout
    while not Path(path).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {path}")
        time.sleep(0.002)


def slot_count(duration, rate):
    """Count releases in [0, duration), rounding away float noise at integer boundaries."""
    product = duration * rate
    nearest = round(product)
    if nearest and abs(product - nearest) <= math.ulp(product):
        return nearest
    return math.ceil(product)


class Schedule:
    """Pace both APIs by release index, skipping expired slots without bursts."""

    def __init__(self, config, duration, record, sequence_start):
        self.rate = config["rate_hz"]
        self.slots = slot_count(duration, self.rate)
        self.rows = []
        self.record = record
        self.sequence_start = sequence_start
        self.sequence = sequence_start
        self.index = 0
        self.begin = time.monotonic_ns()
        self.finish = self.begin + round(duration * 1e9)

    def releases(self):
        while self.index < self.slots:
            due = self.begin + math.ceil(self.index * 1e9 / self.rate)
            now = time.monotonic_ns()
            if now >= self.finish:
                break
            if now < due:
                self.due = due
                yield (due - now) / 1e9
                continue
            latest = min(self.slots - 1, int((now - self.begin) * self.rate / 1e9))
            self.missed = max(0, latest - self.index)
            self.index += self.missed
            self.due = self.begin + math.ceil(self.index * 1e9 / self.rate)
            yield 0
            self.sequence += 1
            self.index += 1

    def complete(self, start, end, ok):
        if self.record:
            self.rows.append((self.sequence, self.due, start, end, int(ok), self.missed))

    def result(self):
        end = max(self.finish, time.monotonic_ns())
        return self.rows, {"begin_ns": self.begin, "end_ns": end, "elapsed_s": (end - self.begin) / 1e9,
                           "scheduled_slots": self.slots, "trailing_missed": self.slots - self.index,
                           "attempts": self.sequence - self.sequence_start}


def window(config, exchange, duration, *, record, sequence_start):
    schedule = Schedule(config, duration, record, sequence_start)
    for delay in schedule.releases():
        if delay:
            time.sleep(delay)
            continue
        start = time.monotonic_ns()
        ok = exchange(schedule.sequence)
        schedule.complete(start, time.monotonic_ns(), ok)
    return schedule.result()


async def async_window(config, exchange, duration, *, record, sequence_start):
    schedule = Schedule(config, duration, record, sequence_start)
    # epoll rounds asyncio.sleep() up to milliseconds. A monotonic timer
    # keeps sub-ms releases precise without sleeping on the RPC loop.
    loop = asyncio.get_running_loop()
    timer = None
    if hasattr(os, "timerfd_create"):
        timer = os.timerfd_create(time.CLOCK_MONOTONIC, flags=os.TFD_NONBLOCK)
    try:
        for delay in schedule.releases():
            if delay:
                if timer is None:
                    await asyncio.sleep(delay)
                else:
                    wake = asyncio.Event()
                    os.timerfd_settime_ns(timer, flags=os.TFD_TIMER_ABSTIME, initial=schedule.due)
                    loop.add_reader(timer, wake.set)
                    try:
                        await wake.wait()
                        os.read(timer, 8)
                    finally:
                        loop.remove_reader(timer)
                continue
            start = time.monotonic_ns()
            ok = await exchange(schedule.sequence)
            schedule.complete(start, time.monotonic_ns(), ok)
        return schedule.result()
    finally:
        if timer is not None:
            os.close(timer)


def wait_until(deadline):
    # Charge the entire requested window even if the last call returns early.
    remaining = deadline - time.monotonic_ns()
    if remaining > 0:
        time.sleep(remaining / 1e9)


# Sequence zero is a full-payload probe. The high bit distinguishes delayed
# warmup deliveries from the measured one-way stream in both languages.
WARMUP_SEQUENCE = 1 << 63


def measure(config, exchange, serialized_bytes, *, full_validation, metadata=None, run_window=window):
    streaming = config["protocol"] == "stream"
    preflight_success = any(full_validation() for _ in range(PREFLIGHT_ATTEMPTS))
    if not preflight_success and not streaming:
        raise RuntimeError("Preflight payload validation failed")
    _, warmup = run_window(config, exchange, config["warmup_s"], record=False, sequence_start=WARMUP_SEQUENCE)
    wait_until(warmup["end_ns"])
    directory = Path(config["directory"])
    write_json(directory / "ready.json", dict(
        metadata or {}, serialized_message_bytes=serialized_bytes, version=2,
        preflight_success=preflight_success, buffer_policy=config["buffer_policy"],
        protocol=config["protocol"]))
    wait_file(directory / "go")
    rows, timing = run_window(config, exchange, config["duration_s"], record=True, sequence_start=1)
    wait_until(timing["end_ns"])
    if streaming:
        # Receiver timestamps are filtered at this cutoff, independently of
        # how long the runner takes to snapshot CPU or signal release.
        timing["cutoff_ns"] = timing["end_ns"] + round(config["drain_s"] * 1e9)
        remaining = timing["cutoff_ns"] - time.monotonic_ns()
        if remaining > 0:
            time.sleep(remaining / 1e9)
    write_json(directory / "done.json", timing)
    wait_file(directory / "release")
    with (directory / "samples.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        writer.writerows(rows)
