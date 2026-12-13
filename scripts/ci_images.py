"""Acquire existing disposable CI images before starting services or measurements."""

import argparse
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

ALLOWED_IMAGES = frozenset(("postgres:16-alpine", "n8nio/n8n:2.44.6", "nginx:1.28-alpine"))
ATTEMPTS = 3
PULL_TIMEOUT_SECONDS = 90
RETRY_DELAYS = (5, 15)

# Recognize transient registry transport failures, not permanent authorization,
# missing tags, integrity failures, configuration errors or failed assertions.
TRANSIENT_STATUS = re.compile(
    r"\b(?:500|502|503|504)\s+(?:internal server error|bad gateway|service unavailable|gateway timeout)\b",
    re.I,
)


def transient_registry_error(output):
    output = output.lower()
    registry = any(
        token in output
        for token in ("registry-1.docker.io", "auth.docker.io", "docker.io/", "error from registry")
    )
    return registry and (
        bool(TRANSIENT_STATUS.search(output))
        or "context deadline exceeded" in output
        or "client.timeout exceeded" in output
        or "tls handshake timeout" in output
    )


def acquire(image, *, run=subprocess.run, sleep=time.sleep):
    if image not in ALLOWED_IMAGES:
        raise ValueError("Unexpected disposable image reference")
    for attempt in range(ATTEMPTS):
        try:
            result = run(
                ["docker", "pull", image],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=PULL_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            transient = True
        else:
            if result.returncode == 0:
                print(f"Image ready: {image}", flush=True)
                return True
            transient = transient_registry_error(result.stdout + "\n" + result.stderr)
        if not transient or attempt == ATTEMPTS - 1:
            reason = (
                "transient registry attempts exhausted"
                if transient
                else "nonretryable pull failure"
            )
            print(f"Image acquisition failed: {image} ({reason})", flush=True)
            return False
        print(f"Transient registry failure for {image}; retry {attempt + 2}/{ATTEMPTS}", flush=True)
        sleep(RETRY_DELAYS[attempt])
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", nargs="+", choices=sorted(ALLOWED_IMAGES))
    args = parser.parse_args(argv)
    images = list(dict.fromkeys(args.images))
    # Pull distinct images concurrently; each has its own bounded retry budget.
    with ThreadPoolExecutor(max_workers=len(images)) as pool:
        results = list(pool.map(acquire, images))
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
