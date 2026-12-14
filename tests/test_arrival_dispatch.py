from threading import Barrier

import pytest

from scripts.arrival_dispatch import execute_arrivals, measure_request_start


def test_concurrent_tasks_overlap_without_reordering_result_identity():
    barrier = Barrier(3, timeout=3)

    def task(value):
        barrier.wait()
        return value

    results, peak = execute_arrivals([lambda value=i: task(value) for i in range(3)], parallelism=3)
    assert peak == 3
    assert [result for _, _, result in results] == [0, 1, 2]
    assert all(started <= ended for started, ended, _ in results)


@pytest.mark.parametrize("parallelism", [0, 5, True, 1.5])
def test_invalid_parallelism_is_refused(parallelism):
    with pytest.raises(ValueError):
        execute_arrivals([], parallelism=parallelism)


def test_sequential_and_empty_work_preserve_order():
    assert execute_arrivals([], parallelism=1) == ([], 0)
    results, peak = execute_arrivals([lambda: 1, lambda: 2], parallelism=1)
    assert peak == 1 and [result for _, _, result in results] == [1, 2]


def test_failed_arrival_never_returns_successful_evidence():
    def failed():
        raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError, match="synthetic failure"):
        execute_arrivals([lambda: 1, failed], parallelism=2)


def test_request_start_preserves_first_actual_invocation_and_result():
    def task(*, record_start):
        record_start(12.0)
        record_start(11.0)
        return 3.0

    assert measure_request_start(task) == (11.0, 3.0)


@pytest.mark.parametrize("starts", [[], [float("nan")], [-1], [1, 2, 3]])
def test_request_start_refuses_missing_or_invalid_evidence(starts):
    def task(*, record_start):
        for start in starts:
            record_start(start)
        return 3.0

    with pytest.raises(ValueError, match="HTTP arrival"):
        measure_request_start(task)
