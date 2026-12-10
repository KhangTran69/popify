"""Bounded synchronous execution of explicitly synthetic arrival tasks."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

MAX_PARALLELISM = 4
MAX_BATCH = 200


def execute_arrivals(tasks, *, parallelism, clock=time.monotonic):
    """Return start/completion times and results in the original task order."""
    if (
        type(parallelism) is not int
        or not 1 <= parallelism <= MAX_PARALLELISM
        or len(tasks) > MAX_BATCH
    ):
        raise ValueError("Invalid synthetic arrival concurrency")
    if not tasks:
        return [], 0
    lock = Lock()
    active = peak = 0

    def measure(task):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            started = clock()
        try:
            result = task()
            return started, clock(), result
        finally:
            with lock:
                active -= 1

    if parallelism == 1:
        return [measure(task) for task in tasks], 1
    with ThreadPoolExecutor(max_workers=parallelism) as executor:
        # The executor waits for submitted work before returning or raising.
        # A failed arrival is never counted as successful evidence.
        results = list(executor.map(measure, tasks))
    return results, peak
