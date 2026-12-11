from scripts.verify_cold_receipts import ROUNDS, summarize


def samples():
    return [
        {
            "round": index,
            "network_ms": 20.0,
            "verified": True,
            "server": {"receipt_count": 1, "invalid_count": 0},
        }
        for index in range(1, ROUNDS + 1)
    ]


def test_first_slow_receipt_is_never_excluded():
    observations = samples()
    assert summarize(observations)["passed"]
    observations[0]["network_ms"] = 4531.949
    report = summarize(observations)
    assert report["complete"] and not report["passed"]
    assert report["network_ack_p95_ms"] == 4531.949


def test_incomplete_or_unverified_receipts_fail_even_with_fast_latency():
    for field, value in (
        ("verified", False),
        ("round", 2),
        ("network_ms", None),
        ("server", {"receipt_count": 2, "invalid_count": 0}),
        ("server", {"receipt_count": 1, "invalid_count": 1}),
    ):
        observations = samples()
        observations[0][field] = value
        assert not summarize(observations)["passed"]
    assert not summarize(samples()[:-1])["passed"]
