"""Measurement contract shared by the Python endpoints and matrix runner."""

import csv
import json
import math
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


def window(config, exchange, duration, *, record, sequence_start):
    """Pace by release index. Expired slots never trigger a catch-up burst."""
    rate = config["rate_hz"]
    slots = slot_count(duration, rate)
    rows = []
    sequence = sequence_start
    index = 0
    begin = time.monotonic_ns()
    finish = begin + round(duration * 1e9)
    while index < slots:
        due = begin + math.ceil(index * 1e9 / rate)
        now = time.monotonic_ns()
        if now < due:
            time.sleep((due - now) / 1e9)
            now = time.monotonic_ns()
        if now >= finish:
            break
        latest = min(slots - 1, int((now - begin) * rate / 1e9))
        missed = max(0, latest - index)
        index += missed
        due = begin + math.ceil(index * 1e9 / rate)
        start = time.monotonic_ns()
        ok = exchange(sequence)
        end = time.monotonic_ns()
        if record:
            rows.append((sequence, due, start, end, int(ok), missed))
        sequence += 1
        index += 1

    # Charge the entire requested window even if the last call returns early.
    end = max(finish, time.monotonic_ns())
    if end == finish:
        remaining = finish - time.monotonic_ns()
        if remaining > 0:
            time.sleep(remaining / 1e9)
    return rows, {"begin_ns": begin, "end_ns": end, "elapsed_s": (end - begin) / 1e9,
                  "scheduled_slots": slots, "trailing_missed": slots - index,
                  "attempts": sequence - sequence_start}


# Sequence zero is a full-payload probe. The high bit distinguishes delayed
# warmup deliveries from the measured one-way stream in both languages.
WARMUP_SEQUENCE = 1 << 63


def measure(config, exchange, serialized_bytes, *, full_validation, metadata=None):
    streaming = config["protocol"] == "stream"
    preflight_success = any(full_validation() for _ in range(PREFLIGHT_ATTEMPTS))
    if not preflight_success and not streaming:
        raise RuntimeError("Preflight payload validation failed")
    window(config, exchange, config["warmup_s"], record=False, sequence_start=WARMUP_SEQUENCE)
    directory = Path(config["directory"])
    write_json(directory / "ready.json", dict(
        metadata or {}, serialized_message_bytes=serialized_bytes, version=2,
        preflight_success=preflight_success, buffer_policy=config["buffer_policy"],
        protocol=config["protocol"]))
    wait_file(directory / "go")
    rows, timing = window(config, exchange, config["duration_s"], record=True, sequence_start=1)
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
