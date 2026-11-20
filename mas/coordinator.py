"""Coordinator agent: decides what each pilot does next and delegates it to workers over A2A.

Loop (per pilot, round-robin):
  1. Make sure we have FRESH state: if the newest observation is missing or older than
     --stale-after seconds, the next task is an `observe` instead of a plan from stale data.
  2. Ask the planner for the next task (+ rationale). Store the decision.
  3. Save the task (pending) -> mark sent -> send over A2A -> wait -> store the result + new state.
  4. Repeat until the planner has nothing left, a pilot fails too often, or --max-tasks is reached.

Failure handling:
  - Worker unreachable / timed out: wait and retry the SAME task (same idempotency_key), up to
    --max-attempts, then abandon the task and pause that pilot.
  - Results with status failed/rejected count as failures; 3 in a row pauses the pilot.
  - On startup, unfinished tasks from a previous run are resumed first (see mas/store.py).

    python -m mas.coordinator --pilot <name> --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102
    (no --pilot: uses PILOT_1_USERNAME / PILOT_2_USERNAME from .env)
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import sys

from mas.a2a_transport import WorkerClient, WorkerStillRunning, WorkerUnavailable
from mas.contracts import TaskKind, TaskRequest, TaskResult, TaskStatus, WORKER_FOR_KIND
from mas.env import load_env, pilots_from_env
from mas.llm_planner import LLMPlanner
from mas.planner import RulePlanner, observe_task
from mas.store import FINAL_STATUSES, Store
from scripts.evidence import record

AGENT = 'coordinator'
MAX_CONSECUTIVE_FAILURES = 3


class Coordinator:
    def __init__(self, store: Store, planner, workers: dict[str, WorkerClient], pilots: list[str],
                 max_tasks: int = 20, stale_after: float = 300, max_attempts: int = 3, retry_wait: float = 5):
        self.store, self.planner, self.workers, self.pilots = store, planner, workers, pilots
        self.max_tasks, self.stale_after = max_tasks, stale_after
        self.max_attempts, self.retry_wait = max_attempts, retry_wait
        self.dispatched = 0
        self.force_observe: set[str] = set()   # pilots whose stored state proved stale

    # ----------------------------------------------------------------- routing
    def assignee_for(self, req: TaskRequest) -> str:
        role = WORKER_FOR_KIND[req.kind]
        if role == 'any':
            role = 'mining' if 'mining' in self.workers else next(iter(self.workers))
        if role not in self.workers:
            raise RuntimeError(f'No {role} worker configured for task kind {req.kind.value}')
        return role

    # --------------------------------------------------------------- dispatch
    async def dispatch(self, req: TaskRequest, assignee: str | None = None) -> TaskResult | None:
        """Store, send and wait for one task. Returns the result, or None if the worker never answered."""
        assignee = assignee or self.assignee_for(req)
        req, created = self.store.create_task(req, assignee)
        if not created:
            row = self.store.get_task(req.task_id)
            if row['status'] in FINAL_STATUSES:
                record('coordinator.skip_duplicate', agent=AGENT, task_id=req.task_id,
                       data={'idempotency_key': req.idempotency_key, 'status': row['status']})
                # We planned something that already ran: our stored state must be stale. Re-observe first.
                self.force_observe.add(req.pilot)
                return TaskResult.from_text(row['result_json']) if row['result_json'] else None

        still_running_until = None
        while True:
            self.store.mark_sent(req.task_id)
            attempts = self.store.get_task(req.task_id)['attempts']
            record('a2a.task_sent', agent=AGENT, task_id=req.task_id,
                   data={'to': assignee, 'kind': req.kind.value, 'pilot': req.pilot, 'params': req.params,
                         'attempt': attempts, 'rationale': req.rationale})
            print(f'  -> {assignee:<7} {req.kind.value:<16} {req.task_id}  (attempt {attempts})')
            try:
                result, a2a_id = await self.workers[assignee].send(req)
            except WorkerStillRunning as e:
                # Not a failure: the worker is busy with this key. Re-sending joins that run (worker idempotency).
                still_running_until = still_running_until or (asyncio.get_running_loop().time()
                                                              + req.constraints.timeout_seconds + 60)
                if asyncio.get_running_loop().time() < still_running_until:
                    record('a2a.still_running', agent=AGENT, task_id=req.task_id, data={'worker': assignee})
                    print(f'  .. {assignee} still working on {req.task_id}; waiting to join it')
                    self.store.db.execute('UPDATE tasks SET attempts=attempts-1 WHERE task_id=?', (req.task_id,))
                    await asyncio.sleep(10)
                    continue
                self.store.give_up(req.task_id, 'worker_timeout', f'{e} for longer than the task timeout')
                record('coordinator.task_abandoned', agent=AGENT, task_id=req.task_id, data={'worker': assignee})
                return None
            except WorkerUnavailable as e:
                record('a2a.worker_unavailable', agent=AGENT, task_id=req.task_id,
                       data={'worker': assignee, 'attempt': attempts, 'error': str(e)[:300]})
                print(f'  !! {e}')
                if attempts >= self.max_attempts:
                    self.store.give_up(req.task_id, 'worker_unavailable',
                                       f'{assignee} unreachable after {attempts} attempts')
                    record('coordinator.task_abandoned', agent=AGENT, task_id=req.task_id,
                           data={'worker': assignee, 'attempts': attempts})
                    return None
                await asyncio.sleep(self.retry_wait * attempts)   # back off a little more each time
                continue

            if result.idempotency_key != req.idempotency_key:
                # Not an answer to what we asked: never store it as this task's outcome.
                record('a2a.protocol_error', agent=AGENT, task_id=req.task_id,
                       data={'expected_key': req.idempotency_key, 'got_key': result.idempotency_key})
                self.store.give_up(req.task_id, 'protocol_error', 'worker answered with a different idempotency_key')
                return None
            result.task_id = req.task_id   # a duplicate reply may carry an older run's task_id
            if (result.status == TaskStatus.FAILED and result.error and result.error.retryable
                    and attempts < self.max_attempts):
                # e.g. game server error / timeout: re-send the SAME task (same key). The worker kept the key
                # 'running' with its checkpoint, so it reconciles with the game instead of repeating effects.
                record('coordinator.retry_retryable', agent=AGENT, task_id=req.task_id,
                       data={'attempt': attempts, 'error': result.error.model_dump()})
                print(f'  !! {result.error.code} (retryable) - re-sending the same task')
                await asyncio.sleep(self.retry_wait * attempts)
                continue
            self.store.set_a2a_task_id(req.task_id, a2a_id)
            self.store.record_result(result)
            record('a2a.result_received', agent=AGENT, task_id=req.task_id,
                   data={'from': result.worker, 'a2a_task_id': a2a_id, 'status': result.status.value,
                         'summary': result.summary, 'error': result.error.model_dump() if result.error else None})
            print(f'  <- {result.status.value:<9} {result.summary}')
            return result

    # ---------------------------------------------------------------- recovery
    async def recover(self) -> None:
        todo = self.store.unfinished_tasks()
        if not todo:
            return
        record('coordinator.recovery', agent=AGENT, data={'unfinished': [t['request'].task_id for t in todo]})
        print(f'Recovering {len(todo)} unfinished task(s) from the previous run')
        for t in todo:
            if t['attempts'] >= self.max_attempts:
                self.store.give_up(t['request'].task_id, 'max_attempts', 'gave up during recovery')
                continue
            await self.dispatch(t['request'], t['assignee'])

    # -------------------------------------------------------------- planning
    async def next_task(self, pilot: str) -> TaskRequest | None:
        if pilot in self.force_observe:
            self.force_observe.discard(pilot)
            why = 'Planned an intent that had already run, so the stored state is stale; refreshing first.'
            self.store.record_decision('rule', why)
            return observe_task(pilot, why)
        age = self.store.state_age_seconds(pilot)
        if age is None or age > self.stale_after:
            why = ('No observation of this pilot yet.' if age is None
                   else f'Latest observation is {age:.0f}s old (> {self.stale_after:.0f}s); refreshing before planning.')
            self.store.record_decision('rule', why, inputs={'state_age_s': age})
            return observe_task(pilot, why)

        state = self.store.latest_state(pilot)
        decision = self.planner.decide(pilot, state, self.store)
        if inspect.isawaitable(decision):          # the LLM planner is async, the rule planner is not
            decision = await decision
        self.store.record_decision(decision.planner, decision.rationale,
                                   task_id=decision.task.task_id if decision.task else None, inputs=decision.inputs)
        record('coordinator.decision', agent=AGENT, task_id=decision.task.task_id if decision.task else None,
               data={'pilot': pilot, 'planner': decision.planner, 'rationale': decision.rationale,
                     'kind': decision.task.kind.value if decision.task else None})
        print(f'[{pilot}] {decision.planner}: {decision.rationale}')
        return decision.task

    # -------------------------------------------------------------------- run
    async def run(self) -> None:
        record('coordinator.start', agent=AGENT, data={'pilots': self.pilots, 'workers': list(self.workers),
                                                       'planner': self.planner.name, 'max_tasks': self.max_tasks})
        await self.recover()
        failures = {p: 0 for p in self.pilots}
        active = list(self.pilots)
        while active and self.dispatched < self.max_tasks:
            for pilot in list(active):
                # A refresh (observe) does not use up the pilot's turn: right after it, plan and send the
                # real task. Otherwise, while the other pilot runs a long task (mining ~7 min > stale_after),
                # this pilot's state is stale again every turn and it only ever observes (seen live).
                for _ in range(2):
                    task = await self.next_task(pilot)
                    if task is None:
                        active.remove(pilot)
                        break
                    result = await self.dispatch(task)
                    self.dispatched += 1
                    ok = result is not None and result.status in (TaskStatus.COMPLETED, TaskStatus.PARTIAL,
                                                                  TaskStatus.DUPLICATE)
                    failures[pilot] = 0 if ok else failures[pilot] + 1
                    if failures[pilot] >= MAX_CONSECUTIVE_FAILURES:
                        record('coordinator.pilot_paused', agent=AGENT,
                               data={'pilot': pilot, 'consecutive_failures': failures[pilot]})
                        print(f'[{pilot}] paused after {failures[pilot]} consecutive failures')
                        active.remove(pilot)
                        break
                    if task.kind != TaskKind.OBSERVE or not ok or self.dispatched >= self.max_tasks:
                        break
                if self.dispatched >= self.max_tasks:
                    break
        record('coordinator.stop', agent=AGENT, data={'dispatched': self.dispatched, 'still_active': active})
        print(f'Coordinator stopped after {self.dispatched} task(s).')


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--pilot', action='append', help='repeat for each pilot (default: PILOT_n_USERNAME in .env)')
    ap.add_argument('--mining-url', default='http://127.0.0.1:9101')
    ap.add_argument('--trading-url', default=None)
    ap.add_argument('--db', default='logs/coordinator.sqlite3')
    ap.add_argument('--max-tasks', type=int, default=20)
    ap.add_argument('--stale-after', type=float, default=300)
    ap.add_argument('--max-attempts', type=int, default=3)
    ap.add_argument('--retry-wait', type=float, default=5)
    ap.add_argument('--planner', choices=('llm', 'rule'), default='llm',
                    help='llm = Groq decides at decision points (rule fallback); rule = deterministic baseline')
    ap.add_argument('--budget-db', default='logs/budget.sqlite3',
                    help='shared LLM budget ledger; use a separate file for assessed runs')
    ap.add_argument('--explore', choices=('all', 'first', 'none'), default='all',
                    help='which pilots make the one exploration jump. Use "first" for the scored pair: '
                         'systems explored and distance are summed over both pilots, and one round trip '
                         '(~830) fits the 1,500 distance cap while two do not')
    a = ap.parse_args()
    a.pilot = a.pilot or pilots_from_env()
    if not a.pilot:
        ap.error('no pilots: pass --pilot or set PILOT_1_USERNAME in .env')

    workers = {'mining': WorkerClient(a.mining_url, 'mining')}
    if a.trading_url:
        workers['trading'] = WorkerClient(a.trading_url, 'trading')
    explore = {'all': True, 'none': False, 'first': {a.pilot[0]}}[a.explore]
    # no trading worker -> no selling/market/travel tasks
    rule = RulePlanner(trading='trading' in workers, explore=explore)
    planner = LLMPlanner(rule=rule, budget_db=a.budget_db) if a.planner == 'llm' else rule
    store = Store(a.db)
    try:
        asyncio.run(Coordinator(store, planner, workers, a.pilot, a.max_tasks, a.stale_after,
                                a.max_attempts, a.retry_wait).run())
    finally:
        store.close()


if __name__ == '__main__':
    main()
