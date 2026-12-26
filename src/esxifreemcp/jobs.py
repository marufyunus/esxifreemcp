"""Long operations, such as copying a disk, that outlive one tool call."""

from __future__ import annotations

import contextvars
import itertools
import threading
import time
from collections.abc import Callable
from typing import Any

from esxifreemcp.errors import EsxiError


class Job:
    def __init__(self, number: int, title: str) -> None:
        self.id = f"job-{number}"
        self.title = title
        self.started = time.monotonic()
        self.finished: float | None = None
        self.step = "starting"
        self.result: Any = None
        self.error = ""
        self.done = threading.Event()

    def describe(self) -> dict[str, Any]:
        state = "running" if not self.done.is_set() else "failed" if self.error else "finished"
        seconds = (self.finished or time.monotonic()) - self.started
        out = {"job": self.id, "title": self.title, "state": state, "seconds": round(seconds)}
        if state == "running":
            out["step"] = self.step
        elif self.error:
            out["error"] = self.error
        else:
            out["result"] = self.result
        return out


class Jobs:
    def __init__(self) -> None:
        self._numbers = itertools.count(1)
        self._jobs: dict[str, Job] = {}

    def start(self, title: str, work: Callable[[Job], Any], wait: float = 20) -> dict[str, Any]:
        """Run work in the background. Quick work comes back finished right away."""
        job = Job(next(self._numbers), title)
        self._jobs[job.id] = job

        def body() -> None:
            try:
                job.result = work(job)
            except EsxiError as exc:
                job.error = str(exc)
            except Exception as exc:  # a job must never vanish without a trace
                job.error = f"unexpected {type(exc).__name__}: {exc}"
            finally:
                job.finished = time.monotonic()
                job.done.set()

        # The work keeps the name and the access of whoever started it.
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(body,), name=job.id, daemon=True).start()
        job.done.wait(wait)
        if job.error:
            raise EsxiError(f"{title} failed: {job.error}")
        return job.describe()

    def get(self, job_id: str) -> Job:
        if job_id not in self._jobs:
            raise EsxiError(f"there is no {job_id}, jobs are forgotten when the server restarts")
        return self._jobs[job_id]

    def all(self) -> list[dict[str, Any]]:
        return [job.describe() for job in self._jobs.values()]
