from threading import Lock

import httpx
import pytest

from scripts.arrival_replay import simultaneous_pair, validate_order_pair, validate_support_pair


def test_duplicate_race_requires_matching_durable_receipt():
    lock = Lock()
    calls = []

    def send():
        with lock:
            calls.append(True)
            return httpx.Response(
                202 if len(calls) == 1 else 200,
                json={"delivery_id": 7, "duplicate": len(calls) > 1},
            )

    accepted, duplicate = validate_order_pair(simultaneous_pair(send))
    assert len(calls) == 2
    assert accepted >= 0 and duplicate >= 0


def test_duplicate_pair_rejects_different_id_or_failed_acknowledgment():
    accepted = (httpx.Response(202, json={"delivery_id": 1}), 5)
    for response in (
        httpx.Response(200, json={"duplicate": True, "delivery_id": 2}),
        httpx.Response(503, json={"detail": "unavailable"}),
        httpx.Response(202, json={"delivery_id": 1}),
    ):
        with pytest.raises(AssertionError):
            validate_order_pair((accepted, (response, 7)))


def test_support_race_counts_slower_receipt_and_requires_same_case():
    first = (httpx.Response(202, json={"case_id": 9}), 3)
    second = (httpx.Response(202, json={"case_id": 9}), 8)
    assert validate_support_pair((first, second)) == 8
    with pytest.raises(AssertionError):
        validate_support_pair((first, (httpx.Response(202, json={"case_id": 10}), 4)))


def test_simultaneous_replay_records_both_http_invocations():
    lock = Lock()
    starts = []

    def record(started):
        with lock:
            starts.append(started)

    pair = simultaneous_pair(lambda: httpx.Response(202), record_start=record)
    assert len(starts) == len(pair) == 2
    assert all(start >= 0 for start in starts)
