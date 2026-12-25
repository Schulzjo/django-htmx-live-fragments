"""A job's progress while it runs inside one open transaction, kept outside the database as
the replacing-polling recipe describes (docs/spec/recipes.md#replacing-polling).

It lives in the worker's memory: `live_url` is served by one process, and the job runs in
one of its request threads. A job waits at each step until a test lets it go on.
"""

import threading

# How long a job waits for a test to let it take its next step.
STEP_TIMEOUT = 20

progress: dict[str, int] = {}
_steps: dict[str, threading.Semaphore] = {}
_lock = threading.Lock()


def steps(key: str) -> threading.Semaphore:
    with _lock:
        return _steps.setdefault(key, threading.Semaphore(0))
