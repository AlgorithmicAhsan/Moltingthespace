"""In-process stand-in for WorkerClient: calls a worker's handle() directly, no A2A/HTTP.

Used by the single-agent baseline (mas/baseline.py) and by offline full-loop tests. Same
`send(req) -> (TaskResult, id)` interface as mas.a2a_transport.WorkerClient.
"""
from __future__ import annotations

import uuid

from mas.contracts import TaskRequest, TaskResult


class LocalWorkerClient:
    def __init__(self, worker, role: str):
        self.worker, self.role = worker, role

    async def send(self, req: TaskRequest) -> tuple[TaskResult, str]:
        # Round-trip through JSON like the real transport, so nothing relies on shared objects.
        result = await self.worker.handle(TaskRequest.from_text(req.to_text()))
        return TaskResult.from_text(result.to_text()), f'local-{uuid.uuid4().hex[:8]}'
