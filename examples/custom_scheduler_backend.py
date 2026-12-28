"""
16. Custom Scheduler Backend -- Extending the Scheduler Module

Adds a new queue backend without modifying Kirak. This one keeps jobs in process
memory, which suits tests and demos (jobs are lost on restart); swap the list for
your queue's SDK.

A backend subclasses QueueBackend and implements:

    connect / disconnect            open and close the connection
    enqueue(...)                    store a job, return its id
    dequeue(queue)                  claim the next due job, or None
    ack(job_id) / nack(job_id, ...) mark done / failed (nack may reschedule)
    reset_stale(queue)              recover jobs stuck "running" after a crash
    start_consuming(queue, handler) only used by push-based backends

Module-wide settings (poll_interval, concurrency, ...) are on
self.scheduler.config. Call self._validate_payload(payload) in enqueue so
secret-looking keys never reach the queue.

Several backends run at the same time, each with its own worker loop. Register
the type in on_kirak_ready, list instances in kirak.json, and pass "provider"
to choose one per call:

    {
      "modules": ["scheduler"],
      "scheduler": {
        "default_provider": "db",
        "providers": {
          "db":   {"type": "database"},
          "fast": {"type": "memory"}
        }
      }
    }

    await kirak.scheduler.enqueue({"task": "ping", "payload": {}, "provider": "fast"})

Only one "database" provider is allowed, and job lookup and dynamic schedules
(/scheduler/jobs, /scheduler/schedules) need it; jobs on other backends are not
queryable through the API.

See docs/contributing/adding-a-provider.md for the contract, entry points
(publishing this as a pip package) and testing.
"""

import itertools
import logging
import time
from typing import Any, Callable, Dict, List, Optional

from kirak import create_kirak_app
from kirak.scheduler.backends.base import Job, QueueBackend

logging.basicConfig(level=logging.INFO)


class MemoryQueueBackend(QueueBackend):
    """A poll-based, in-process queue. Not shared between processes."""

    TYPE_NAME = "memory"
    SECRET_FIELDS = ()

    def __init__(self, config: Dict[str, Any], scheduler: Any = None):
        super().__init__(config, scheduler)
        self._jobs: List[Dict[str, Any]] = []
        self._ids = itertools.count(1)

    async def connect(self) -> None:
        logging.getLogger("kirak.example").info("memory queue '%s' ready", self.instance_name)

    async def disconnect(self) -> None:
        self._jobs.clear()

    async def enqueue(self, task: str, payload: Dict[str, Any], *, queue: str = "default",
                      priority: int = 0, run_at: int, max_attempts: int = 3) -> str:
        self._validate_payload(payload or {})
        job_id = f"{self.instance_name}-{next(self._ids)}"
        self._jobs.append({
            "id": job_id, "queue": queue, "task": task, "payload": payload or {},
            "priority": priority, "run_at": run_at, "max_attempts": max_attempts,
            "attempts": 0, "status": "pending",
        })
        return job_id

    async def dequeue(self, queue: str) -> Optional[Job]:
        now = int(time.time())
        due = [j for j in self._jobs
               if j["status"] == "pending" and j["queue"] == queue and j["run_at"] <= now]
        if not due:
            return None
        job = max(due, key=lambda j: (j["priority"], -j["run_at"]))
        job["status"] = "running"
        job["attempts"] += 1
        return Job(job["id"], job["queue"], job["task"], job["payload"],
                   job["attempts"], job["max_attempts"])

    def _find(self, job_id: Any) -> Optional[Dict[str, Any]]:
        return next((j for j in self._jobs if j["id"] == job_id), None)

    async def ack(self, job_id: Any) -> None:
        job = self._find(job_id)
        if job:
            self._jobs.remove(job)

    async def nack(self, job_id: Any, error: str, retry_at: Optional[int]) -> None:
        job = self._find(job_id)
        if not job:
            return
        if retry_at is None:
            self._jobs.remove(job)  # permanently failed
            return
        job["status"] = "pending"
        job["run_at"] = retry_at

    async def reset_stale(self, queue: str = "default") -> int:
        stale = [j for j in self._jobs if j["status"] == "running" and j["queue"] == queue]
        for job in stale:
            job["status"] = "pending"
        return len(stale)

    async def start_consuming(self, queue: str, handler: Callable[[Job], Any]) -> None:
        raise NotImplementedError("poll-based backend: the worker calls dequeue()")


def register(kirak):
    kirak.scheduler.register_provider("memory", MemoryQueueBackend)

    @kirak.scheduler.task("ping")
    async def ping(payload: dict) -> None:
        logging.getLogger("kirak.example").info("ping payload=%s", payload)


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register,
)


@app.post("/api/ping")
async def enqueue_ping(provider: Optional[str] = None):
    """Enqueue a ping job. Omit provider to use the default instance."""
    kirak = app.get_kirak()
    result = await kirak.scheduler.enqueue({"task": "ping", "payload": {"hello": "world"},
                                            "provider": provider})
    return result["data"]


if __name__ == "__main__":
    import uvicorn

    print("Custom Scheduler Backend Example")
    print("Docs: http://localhost:8000/docs")
    print("Add to kirak.json: scheduler.default_provider = 'db' and")
    print("  scheduler.providers = {'db': {'type': 'database'}, 'fast': {'type': 'memory'}}")
    print("Then: POST /api/ping?provider=fast")
    uvicorn.run("custom_scheduler_backend:app", host="0.0.0.0", port=8000, reload=True)
