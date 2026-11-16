"""TEST STUB worker — makes NO game calls. For testing the coordinator before the real workers exist.

Every result it returns is marked: worker="test_stub-<role>", data["test_stub"]=True, and the
summary starts with "[TEST STUB]". Its results must never be presented as game outcomes.

It also serves as the REFERENCE for the idempotency rule real workers must follow:
a completed idempotency_key is stored in SQLite and, if seen again, the stored result is
returned with status=duplicate and nothing is executed.

    python -m mas.stub_worker --role mining --port 9101
    python -m mas.stub_worker --role mining --port 9101 --delay 5      # slow tasks (to kill mid-task)
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import uuid
from pathlib import Path

from mas.a2a_transport import run_worker
from mas.contracts import (PilotState, TaskError, TaskKind, TaskRequest, TaskResult, TaskStatus,
                           WORKER_FOR_KIND)

# What the stub pretends each mission needs (mirrors the real Grand Exchange missions).
STUB_MISSIONS = {'iron_supply_run': ('iron_ore', 30, 1500), 'first_cargo': ('copper_ore', 15, 1000),
                 'copper_requisition': ('copper_ore', 25, 1800)}


class IdempotencyLog:
    """Completed idempotency_key -> stored TaskResult. Survives worker restarts."""

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS done(idempotency_key TEXT PRIMARY KEY, result_json TEXT)')
        self.db.commit()

    def get(self, key: str) -> TaskResult | None:
        row = self.db.execute('SELECT result_json FROM done WHERE idempotency_key=?', (key,)).fetchone()
        return TaskResult.from_text(row[0]) if row else None

    def put(self, result: TaskResult) -> None:
        self.db.execute('INSERT OR REPLACE INTO done VALUES(?,?)', (result.idempotency_key, result.to_text()))
        self.db.commit()


class StubWorker:
    def __init__(self, role: str, delay: float, db: str | None = None):
        self.role, self.delay = role, delay
        self.done = IdempotencyLog(db or f'logs/stub_{role}.sqlite3')
        self.in_flight: dict[str, asyncio.Task] = {}   # idempotency_key -> the run currently executing it
        self.states: dict[str, PilotState] = {}

    def _state(self, pilot: str) -> PilotState:
        if pilot not in self.states:
            self.states[pilot] = PilotState(credits=250, system_id='haven', poi_id='grand_exchange',
                                            docked_at='grand_exchange_station', fuel=130, fuel_max=130,
                                            cargo_used=0, cargo_capacity=110)
        return self.states[pilot]

    async def handle(self, req: TaskRequest) -> TaskResult:
        """Idempotency, in two layers (real workers must do the same):
        1. key already COMPLETED (stored in SQLite, survives restarts) -> return stored result, do nothing;
        2. key currently RUNNING (e.g. coordinator restarted and re-sent while we were mid-task)
           -> wait for that run and return its result, instead of starting a second one."""
        if (previous := self.done.get(req.idempotency_key)) is not None:
            previous.task_id = req.task_id          # always answer with the CURRENT request's task_id
            previous.status = TaskStatus.DUPLICATE
            previous.summary = f'[TEST STUB] duplicate of {req.task_id}; nothing executed'
            return previous
        if (running := self.in_flight.get(req.idempotency_key)) is not None:
            result = (await asyncio.shield(running)).model_copy(deep=True)
            result.task_id = req.task_id
            result.status = TaskStatus.DUPLICATE
            result.summary = f'[TEST STUB] joined in-flight run of {req.task_id}; nothing executed twice'
            return result
        run = asyncio.create_task(self._execute(req))
        self.in_flight[req.idempotency_key] = run
        try:
            return await asyncio.shield(run)   # shield: a dropped connection must not cancel game work
        finally:
            if run.done():
                self.in_flight.pop(req.idempotency_key, None)

    async def _execute(self, req: TaskRequest) -> TaskResult:
        result = TaskResult(task_id=req.task_id, idempotency_key=req.idempotency_key,
                            worker=f'test_stub-{self.role}', pilot=req.pilot, status=TaskStatus.COMPLETED,
                            data={'test_stub': True})
        if WORKER_FOR_KIND[req.kind] not in ('any', self.role):
            result.status = TaskStatus.REJECTED
            result.error = TaskError(code='wrong_worker', message=f'{req.kind.value} is not a {self.role} task')
            return result

        await asyncio.sleep(self.delay)
        s, p = self._state(req.pilot), req.params

        if req.kind == TaskKind.ACCEPT_MISSION:
            mid = f'stub-{uuid.uuid4().hex[:8]}'
            ore, qty, _ = STUB_MISSIONS.get(p['template_id'], ('iron_ore', 30, 1000))
            s.active_missions.append({'mission_id': mid, 'template_id': p['template_id'],
                                      'progress': f'0/{qty}', 'complete': False})
            result.data.update(mission_id=mid, template_id=p['template_id'])
        elif req.kind == TaskKind.MINE:
            ore, want = p['ore_item_id'], int(p['target_quantity'])
            s.cargo[ore] = max(s.cargo.get(ore, 0), want)
            s.poi_id, s.docked_at = p['poi_id'], None
            for m in s.active_missions:
                m_ore, m_qty, _ = STUB_MISSIONS.get(m['template_id'], (None, 0, 0))
                if m_ore == ore:
                    m['progress'] = f'{min(s.cargo[ore], m_qty)}/{m_qty}'
                    m['complete'] = s.cargo[ore] >= m_qty
        elif req.kind == TaskKind.COMPLETE_MISSION:
            m = next((m for m in s.active_missions if m['mission_id'] == p['mission_id']), None)
            if not m or not m['complete']:
                result.status = TaskStatus.REJECTED
                result.error = TaskError(code='mission_incomplete', message='objectives not met')
            else:
                ore, qty, reward = STUB_MISSIONS.get(m['template_id'], (None, 0, 0))
                s.active_missions.remove(m)
                s.cargo[ore] = s.cargo.get(ore, 0) - qty
                s.credits += reward
                s.docked_at, s.poi_id = p['station_id'], 'grand_exchange'
                result.data.update(mission_id=m['mission_id'], template_id=m['template_id'], reward_credits=reward)

        s.cargo_used = sum(s.cargo.values())
        result.state_after = s.model_copy(deep=True)
        result.summary = f'[TEST STUB] {req.kind.value} {result.status.value} (no game action)'
        self.done.put(result)
        return result


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--role', choices=('mining', 'trading'), default='mining')
    ap.add_argument('--port', type=int, default=9101)
    ap.add_argument('--delay', type=float, default=0.5, help='seconds each task takes')
    ap.add_argument('--db', default=None, help='idempotency DB (default logs/stub_<role>.sqlite3)')
    a = ap.parse_args()
    w = StubWorker(a.role, a.delay, a.db)
    run_worker(a.role, a.port, w.handle, description=f'TEST STUB {a.role} worker (no game actions)',
               skills=[(k.value, f'stub {k.value}') for k, r in WORKER_FOR_KIND.items() if r in ('any', a.role)])
