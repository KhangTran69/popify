"""Measure a bounded, simultaneous first-intake/replay pair in synthetic CI."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


def simultaneous_pair(send, *, record_start=None):
    """Send the same request twice; report individual network timings and responses."""
    barrier = Barrier(2, timeout=5)

    def request():
        barrier.wait()
        start = time.monotonic()
        if record_start is not None:
            record_start(start)
        response = send()
        return response, (time.monotonic() - start) * 1000

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(request)
        second = executor.submit(request)
        return first.result(), second.result()


def validate_order_pair(pair):
    ordered = sorted(pair, key=lambda item: item[0].status_code)
    (duplicate, duplicate_ms), (accepted, accepted_ms) = ordered
    assert (duplicate.status_code, accepted.status_code) == (200, 202)
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["delivery_id"] == accepted.json()["delivery_id"]
    return accepted_ms, duplicate_ms


def validate_support_pair(pair):
    (first, first_ms), (second, second_ms) = pair
    assert first.status_code == second.status_code == 202
    assert first.json()["case_id"] == second.json()["case_id"]
    # The API deliberately does not distinguish first and replay receipts.
    # Include the slower response so ambiguity cannot understate latency.
    return max(first_ms, second_ms)
