"""Coordinator memory: a SQLite database that survives crashes and restarts.

What is stored
  tasks         every TaskRequest the coordinator created, its status, and the worker's TaskResult
  observations  every pilot-state snapshot workers returned (newest = what we plan from)
  missions      game missions we accepted / completed, per pilot
  decisions     why the coordinator chose each task (planner, inputs, rationale)

Task lifecycle
  pending ──send──▶ sent ──result──▶ completed | partial | failed | rejected | duplicate
     │                │
     └── give_up ─────┴──▶ abandoned       (too many attempts / worker missing for good)

Restart recovery (the key idea)
  After a crash, any task still 'pending' or 'sent' is unfinished. We re-send it with the SAME
  task_id and idempotency_key. The worker has a record of keys it already completed, so:
    - if the worker had finished it, it returns the stored result and does nothing in the game;
    - if it had not, it does the work now.
  Either way the game effect happens at most once. Tasks in a final state are never re-sent.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from mas.contracts import PilotState, TaskRequest, TaskResult

DEFAULT_DB = 'logs/coordinator.sqlite3'
OPEN_STATUSES = ('pending', 'sent')
FINAL_STATUSES = ('completed', 'partial', 'failed', 'rejected', 'duplicate', 'abandoned')

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id          TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    kind             TEXT NOT NULL,
    pilot            TEXT NOT NULL,
    assignee         TEXT NOT NULL,          -- worker role: mining / trading
    request_json     TEXT NOT NULL,          -- the full TaskRequest, re-sent as-is on recovery
    rationale        TEXT,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    a2a_task_id      TEXT,                   -- id the A2A server gave this task (for log tracing)
    result_json      TEXT,
    error_code       TEXT,
    error_message    TEXT,
    created_at       TEXT NOT NULL,
    sent_at          TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS observations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    pilot           TEXT NOT NULL,
    source_task_id  TEXT,
    observed_at     TEXT NOT NULL,
    state_json      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_pilot ON observations(pilot, id);

CREATE TABLE IF NOT EXISTS missions (
    mission_id      TEXT PRIMARY KEY,        -- the game's id for this accepted mission
    pilot           TEXT NOT NULL,
    template_id     TEXT,                    -- e.g. iron_supply_run
    status          TEXT NOT NULL,           -- active / completed / abandoned
    accepted_at     TEXT,
    completed_at    TEXT,
    reward_credits  INTEGER
);

CREATE TABLE IF NOT EXISTS decisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL,
    planner         TEXT NOT NULL,           -- 'llm' or 'rule'
    task_id         TEXT,                    -- the task this decision produced (if any)
    inputs_json     TEXT,                    -- short summary of what the planner looked at
    rationale       TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: str = DEFAULT_DB):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')   # safe if the process is killed mid-write
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------ tasks
    def create_task(self, req: TaskRequest, assignee: str) -> tuple[TaskRequest, bool]:
        """Save a new task as 'pending'. Returns (task, created).
        If a task with the same idempotency_key already exists, nothing is inserted and the
        existing task is returned with created=False — so planning the same thing twice
        never produces two game actions."""
        existing = self.db.execute('SELECT request_json FROM tasks WHERE idempotency_key=?',
                                   (req.idempotency_key,)).fetchone()
        if existing:
            return TaskRequest.from_text(existing['request_json']), False
        self.db.execute(
            'INSERT INTO tasks(task_id, idempotency_key, kind, pilot, assignee, request_json, rationale, created_at)'
            ' VALUES(?,?,?,?,?,?,?,?)',
            (req.task_id, req.idempotency_key, req.kind.value, req.pilot, assignee,
             req.to_text(), req.rationale, _now()))
        self.db.commit()
        return req, True

    def mark_sent(self, task_id: str, a2a_task_id: str | None = None) -> None:
        """Record a send attempt. Called BEFORE waiting for the worker, so a crash while
        waiting leaves the task in 'sent' and recovery knows to re-send it."""
        self.db.execute(
            "UPDATE tasks SET status='sent', attempts=attempts+1, sent_at=?,"
            " a2a_task_id=COALESCE(?, a2a_task_id) WHERE task_id=? AND status IN ('pending','sent')",
            (_now(), a2a_task_id, task_id))
        self.db.commit()

    def set_a2a_task_id(self, task_id: str, a2a_task_id: str) -> None:
        self.db.execute('UPDATE tasks SET a2a_task_id=? WHERE task_id=?', (a2a_task_id, task_id))
        self.db.commit()

    def record_result(self, result: TaskResult) -> None:
        """Store the worker's result, the fresh pilot state, and any mission changes — in one transaction."""
        with self.db:
            self.db.execute(
                'UPDATE tasks SET status=?, result_json=?, error_code=?, error_message=?, finished_at=?'
                ' WHERE task_id=?',
                (result.status.value, result.to_text(),
                 result.error.code if result.error else None,
                 result.error.message if result.error else None,
                 _now(), result.task_id))
            if result.state_after:
                self.db.execute(
                    'INSERT INTO observations(pilot, source_task_id, observed_at, state_json) VALUES(?,?,?,?)',
                    (result.pilot, result.task_id, result.state_after.observed_at,
                     result.state_after.model_dump_json()))
            self._update_missions(result)

    def _update_missions(self, result: TaskResult) -> None:
        row = self.db.execute('SELECT kind FROM tasks WHERE task_id=?', (result.task_id,)).fetchone()
        if not row or result.status.value not in ('completed', 'duplicate'):
            return
        d = result.data
        if row['kind'] == 'accept_mission' and d.get('mission_id'):
            self.db.execute(
                'INSERT OR IGNORE INTO missions(mission_id, pilot, template_id, status, accepted_at)'
                " VALUES(?,?,?,'active',?)",
                (d['mission_id'], result.pilot, d.get('template_id'), _now()))
        elif row['kind'] == 'complete_mission' and d.get('mission_id'):
            self.db.execute(
                "UPDATE missions SET status='completed', completed_at=?, reward_credits=? WHERE mission_id=?",
                (_now(), d.get('reward_credits'), d['mission_id']))

    def give_up(self, task_id: str, code: str, message: str) -> None:
        """Close a task we will not retry (e.g. worker unreachable after max attempts)."""
        self.db.execute(
            "UPDATE tasks SET status='abandoned', error_code=?, error_message=?, finished_at=?"
            " WHERE task_id=? AND status IN ('pending','sent')",
            (code, message, _now(), task_id))
        self.db.commit()

    def unfinished_tasks(self) -> list[dict]:
        """Tasks to resume after a restart, oldest first: [{'request', 'assignee', 'status', 'attempts'}]."""
        rows = self.db.execute(
            "SELECT request_json, assignee, status, attempts FROM tasks"
            " WHERE status IN ('pending','sent') ORDER BY created_at").fetchall()
        return [{'request': TaskRequest.from_text(r['request_json']), 'assignee': r['assignee'],
                 'status': r['status'], 'attempts': r['attempts']} for r in rows]

    def get_task(self, task_id: str) -> dict | None:
        r = self.db.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        return dict(r) if r else None

    def recent_tasks(self, limit: int = 10, pilot: str | None = None) -> list[dict]:
        q = 'SELECT task_id, kind, pilot, status, error_code, rationale, created_at, finished_at FROM tasks'
        args: tuple = ()
        if pilot:
            q, args = q + ' WHERE pilot=?', (pilot,)
        return [dict(r) for r in self.db.execute(q + ' ORDER BY created_at DESC LIMIT ?', (*args, limit))]

    # ------------------------------------------------------------ observations
    def latest_state(self, pilot: str) -> PilotState | None:
        r = self.db.execute('SELECT state_json FROM observations WHERE pilot=? ORDER BY id DESC LIMIT 1',
                            (pilot,)).fetchone()
        return PilotState.model_validate_json(r['state_json']) if r else None

    def state_age_seconds(self, pilot: str) -> float | None:
        """How old our newest observation is. The coordinator refuses to plan from stale state."""
        s = self.latest_state(pilot)
        if not s:
            return None
        return (datetime.now(timezone.utc) - datetime.fromisoformat(s.observed_at)).total_seconds()

    # ---------------------------------------------------------------- missions
    def missions(self, pilot: str, status: str | None = None) -> list[dict]:
        q, args = 'SELECT * FROM missions WHERE pilot=?', [pilot]
        if status:
            q += ' AND status=?'
            args.append(status)
        return [dict(r) for r in self.db.execute(q, args)]

    def park_mission(self, pilot: str, mission_id: str, template_id: str | None = None) -> None:
        """Planner decided to leave an active mission alone for now (e.g. its ore is depleted)."""
        self.db.execute("INSERT INTO missions(mission_id, pilot, template_id, status) VALUES(?,?,?,'parked') "
                        "ON CONFLICT(mission_id) DO UPDATE SET status='parked'", (mission_id, pilot, template_id))
        self.db.commit()

    def parked_missions(self, pilot: str) -> set[str]:
        return {m['mission_id'] for m in self.missions(pilot, 'parked')}

    def completed_templates(self, pilot: str) -> set[str]:
        return {m['template_id'] for m in self.missions(pilot, 'completed') if m['template_id']}

    def count_keys(self, prefix: str, exclude_statuses: tuple[str, ...] = ()) -> int:
        """How many tasks have an idempotency_key starting with prefix (e.g. mine tasks for one mission),
        optionally not counting tasks in some statuses (e.g. failed/abandoned = the game never answered)."""
        q = 'SELECT COUNT(*) FROM tasks WHERE idempotency_key LIKE ?'
        if exclude_statuses:
            q += f" AND status NOT IN ({','.join('?' * len(exclude_statuses))})"
        return self.db.execute(q, (prefix.replace('%', r'\%') + '%', *exclude_statuses)).fetchone()[0]

    def last_task(self, pilot: str) -> dict | None:
        r = self.db.execute('SELECT * FROM tasks WHERE pilot=? ORDER BY created_at DESC LIMIT 1', (pilot,)).fetchone()
        return dict(r) if r else None

    def latest_result(self, pilot: str, kind: str) -> dict | None:
        """Newest completed result of a task kind: {'data': ..., 'cargo': cargo right after it, 'finished_at'}."""
        r = self.db.execute("SELECT result_json, finished_at FROM tasks WHERE pilot=? AND kind=? AND result_json IS NOT NULL"
                            " AND status IN ('completed','duplicate') ORDER BY finished_at DESC LIMIT 1",
                            (pilot, kind)).fetchone()
        if not r:
            return None
        res = TaskResult.from_text(r['result_json'])
        return {'data': res.data, 'cargo': res.state_after.cargo if res.state_after else None,
                'finished_at': r['finished_at']}

    def deposit_intel(self) -> dict[tuple[str, str], dict]:
        """Latest deposit readings seen by ANY pilot's mine tasks: (poi, ore) -> {remaining, richness, seen_at, yield}.
        `yield` = units of that ore our last task there actually got, which matters more than the display."""
        intel: dict[tuple[str, str], dict] = {}
        for res_json, finished in self.db.execute(
                "SELECT result_json, finished_at FROM tasks WHERE kind='mine' AND result_json IS NOT NULL "
                "ORDER BY finished_at"):
            d = json.loads(res_json).get('data', {})
            poi = d.get('poi')
            for r in d.get('poi_resources') or []:
                if poi and r.get('item_id'):
                    intel[(poi, r['item_id'])] = {'remaining': r.get('remaining'), 'richness': r.get('richness'),
                                                  'seen_at': finished, 'yield': (d.get('mined') or {}).get(r['item_id'], 0),
                                                  'cycles': d.get('cycles')}
        return intel

    def visited_systems(self, pilot: str) -> list[str]:
        """Systems this pilot has been observed in (from stored observations), first-seen order."""
        seen: list[str] = []
        for (js,) in self.db.execute('SELECT state_json FROM observations WHERE pilot=? ORDER BY id', (pilot,)):
            sid = json.loads(js).get('system_id')
            if sid and sid not in seen:
                seen.append(sid)
        return seen

    def times_completed(self, pilot: str, template_id: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM missions WHERE pilot=? AND template_id=? AND status='completed'",
                               (pilot, template_id)).fetchone()[0]

    # --------------------------------------------------------------- decisions
    def record_decision(self, planner: str, rationale: str, task_id: str | None = None,
                        inputs: dict | None = None) -> None:
        self.db.execute('INSERT INTO decisions(at, planner, task_id, inputs_json, rationale) VALUES(?,?,?,?,?)',
                        (_now(), planner, task_id, json.dumps(inputs or {}, default=str), rationale))
        self.db.commit()
