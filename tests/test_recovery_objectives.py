import pytest

from scripts.recovery_objectives import evaluate


@pytest.mark.parametrize(
    "age,duration,point_ok,duration_ok",
    [
        (86400, 14400, True, True),
        (86401, 14400, False, True),
        (86400, 14401, True, False),
        (86401, 14401, False, False),
    ],
)
def test_original_objectives_are_independent(age, duration, point_ok, duration_ok):
    report = evaluate(
        scope="synthetic", last_verified_epoch=0, loss_epoch=age, restored_epoch=age + duration
    )
    assert report["point_age_within_rpo_limit"] is point_ok
    assert report["duration_within_rto_limit"] is duration_ok
    assert report["gate_decision"] == "not_evaluated"


@pytest.mark.parametrize("times", [(100, 99, 101), (99, 100, 98), (True, 100, 101), (-1, 0, 1)])
def test_invalid_chronology_fails_closed(times):
    with pytest.raises(ValueError):
        evaluate(
            scope="operator_supplied",
            last_verified_epoch=times[0],
            loss_epoch=times[1],
            restored_epoch=times[2],
        )
