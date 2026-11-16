"""Worker-side idempotency: one game effect per idempotency_key, even across crashes.

Three cases a worker must handle (contract rule 2):
  1. key already DONE        -> return the stored TaskResult (status=duplicate), touch nothing in the game;
  2. key RUNNING in this process (coordinator re-sent after its own restart)
                             -> wait for that run and return its result, never start a second one;
  3. key RUNNING in the DB but not in this process (the WORKER crashed mid-task)
                             -> hand the handler the saved checkpoint so it can reconcile with the
                                game first (e.g. a sale: compare cargo now vs. before the sale) and
                                only do what is still missing.

The SQLite table survives restarts. `checkpoint` is a small JSON blob the handler saves right
before an irreversible step (sell, accept, complete), so a resumed run knows what to verify.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from mas.contracts import TaskRequest, TaskResult, TaskStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    idempotency_key TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    status          TEXT NOT NULL,         -- running / done
    checkpoint_json TEXT,                  -- saved by the handler before irreversible steps
    result_json     TEXT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IdempotencyStore:
    """Completed idempotency_key -> stored TaskResult, plus 'running' markers with checkpoints."""

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)
        # Older stub DBs used a `done` table; keep reading it so earlier runs stay deduplicated.
        self.db.execute('CREATE TABLE IF NOT EXISTS done(idempotency_key TEXT PRIMARY KEY, result_json TEXT)')
        self.db.commit()

    def get(self, key: str) -> TaskResult | None:
        row = self.db.execute("SELECT result_json FROM keys WHERE idempotency_key=? AND status='done'",
                              (key,)).fetchone()
        if not row:
            row = self.db.execute('SELECT result_json FROM done WHERE idempotency_key=?', (key,)).fetchone()
        return TaskResult.from_text(row[0]) if row and row[0] else None

    def running(self, key: str) -> dict | None:
        """The interrupted run's record if this key was started but never finished."""
        row = self.db.execute("SELECT task_id, checkpoint_json, started_at FROM keys "
                              "WHERE idempotency_key=? AND status='running'", (key,)).fetchone()
        if not row:
            return None
        return {'task_id': row[0], 'checkpoint': json.loads(row[1]) if row[1] else {}, 'started_at': row[2]}

    def start(self, req: TaskRequest) -> None:
        self.db.execute('INSERT OR IGNORE INTO keys(idempotency_key, task_id, kind, status, started_at) '
                        "VALUES(?,?,?,'running',?)", (req.idempotency_key, req.task_id, req.kind.value, _now()))
        self.db.commit()

    def checkpoint(self, key: str, data: dict) -> None:
        self.db.execute("UPDATE keys SET checkpoint_json=? WHERE idempotency_key=? AND status='running'",
                        (json.dumps(data, default=str), key))
        self.db.commit()

    def put(self, result: TaskResult) -> None:
        self.db.execute(
            'INSERT INTO keys(idempotency_key, task_id, kind, status, result_json, started_at, finished_at) '
            "VALUES(?,?,?,'done',?,?,?) ON CONFLICT(idempotency_key) DO UPDATE SET "
            "status='done', result_json=excluded.result_json, finished_at=excluded.finished_at",
            (result.idempotency_key, result.task_id, '', result.to_text(), _now(), _now()))
        self.db.commit()

    def close(self) -> None:
        self.db.close()


# handler(req, resumed) where resumed is None for a fresh run, or the interrupted run's record.
Executor = Callable[[TaskRequest, dict | None], Awaitable[TaskResult]]


class IdempotentRunner:
    """Wraps a worker's execute function with the three idempotency cases above."""

    def __init__(self, store: IdempotencyStore, execute: Executor, label: str = ''):
        self.store, self.execute, self.label = store, execute, label
        self.in_flight: dict[str, asyncio.Task] = {}

    async def handle(self, req: TaskRequest) -> TaskResult:
        if (previous := self.store.get(req.idempotency_key)) is not None:
            previous.task_id = req.task_id          # always answer with the CURRENT request's task_id
            previous.status = TaskStatus.DUPLICATE
            previous.summary = f'{self.label}duplicate of an earlier run; nothing executed. Was: {previous.summary}'
            return previous
        if (running := self.in_flight.get(req.idempotency_key)) is not None:
            result = (await asyncio.shield(running)).model_copy(deep=True)
            result.task_id = req.task_id
            result.status = TaskStatus.DUPLICATE
            result.summary = f'{self.label}joined the in-flight run; nothing executed twice. {result.summary}'
            return result

        resumed = self.store.running(req.idempotency_key)   # set only if a previous process died mid-task
        self.store.start(req)
        run = asyncio.create_task(self._run(req, resumed))
        self.in_flight[req.idempotency_key] = run
        try:
            return await asyncio.shield(run)   # shield: a dropped A2A connection must not cancel game work
        finally:
            if run.done():
                self.in_flight.pop(req.idempotency_key, None)

    async def _run(self, req: TaskRequest, resumed: dict | None) -> TaskResult:
        result = await self.execute(req, resumed)
        result.task_id, result.idempotency_key = req.task_id, req.idempotency_key
        # A retryable failure stays 'running' (with its checkpoint), so a retry under the same key
        # reconciles with the game first instead of being answered as a duplicate.
        if result.error is None or not result.error.retryable:
            self.store.put(result)
        return result
