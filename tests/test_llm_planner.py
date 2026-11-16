"""Offline tests for the LLM planner, using a fake LLM (no Groq calls, no budget used).
Run: python -m tests.test_llm_planner"""
import asyncio
import os
import tempfile
from pathlib import Path

from mas.contracts import (PilotState, TaskError, TaskKind, TaskRequest, TaskResult, TaskStatus)
from mas.llm_planner import LLMPlanner
from mas.store import Store
from scripts import budget


class FakeLLM:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0

    async def __call__(self, messages):
        self.calls += 1
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, 120, 40


def observe(store: Store, pilot: str, **state) -> PilotState:
    req = TaskRequest(kind=TaskKind.OBSERVE, pilot=pilot)
    store.create_task(req, 'mining')
    s = PilotState(**state)
    store.record_result(TaskResult(task_id=req.task_id, idempotency_key=req.idempotency_key, worker='t',
                                   pilot=pilot, status=TaskStatus.COMPLETED, state_after=s))
    return s


async def run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, bdb = Store(str(Path(tmp) / 'c.sqlite3')), str(Path(tmp) / 'b.sqlite3')
        base = dict(credits=250, system_id='haven', docked_at='grand_exchange_station', fuel=130, fuel_max=130)

        # 1. Valid choice -> that mission is accepted, decision attributed to the LLM, budget counted.
        llm = FakeLLM(['{"choice": "copper_requisition", "reason": "highest reward reachable without a jump"}'])
        p = LLMPlanner(budget_db=bdb, completer=llm)
        s = observe(store, 'p1', **base)
        d = await p.decide('p1', s, store)
        assert d.planner == 'llm' and d.task.kind == TaskKind.ACCEPT_MISSION
        assert d.task.params['template_id'] == 'copper_requisition' and 'LLM chose' in d.task.rationale
        db = budget.connection(bdb); assert budget.usage(db)['requests'] == 1; db.close()
        print('[PASS] valid LLM choice becomes the task; budget records the request')

        # 2. Invalid option id -> rule fallback (rule plan starts with iron_supply_run).
        p = LLMPlanner(budget_db=bdb, completer=FakeLLM(['{"choice": "buy_a_battleship", "reason": "yolo"}']),
                       max_wait=0)
        d = await p.decide('p1', s, store)
        assert d.planner == 'rule-fallback' and d.task.params['template_id'] == 'iron_supply_run'
        print('[PASS] invalid LLM choice is rejected -> rule fallback')

        # 3. LLM error -> rule fallback, request recorded as failed. (Wait out the 2/min limit with a fresh ledger.)
        bdb2 = str(Path(tmp) / 'b2.sqlite3')
        p = LLMPlanner(budget_db=bdb2, completer=FakeLLM([ConnectionError('groq down')]))
        d = await p.decide('p1', s, store)
        assert d.planner == 'rule-fallback' and d.task is not None
        print('[PASS] LLM API error -> rule fallback')

        # 4. Routine step (mission complete -> turn in) makes NO LLM call.
        llm = FakeLLM([])
        p = LLMPlanner(budget_db=str(Path(tmp) / 'b3.sqlite3'), completer=llm)
        s = observe(store, 'p2', **base, active_missions=[{'mission_id': 'm1', 'template_id': 'iron_supply_run',
                                                           'progress': '30/30', 'complete': True}])
        d = await p.decide('p2', s, store)
        assert llm.calls == 0 and d.task.kind == TaskKind.COMPLETE_MISSION
        print('[PASS] routine step is deterministic (0 LLM calls)')

        # 5. After a failed mine, the LLM decides recovery; retry gets a NEW idempotency key.
        mission = {'mission_id': 'm2', 'template_id': 'iron_supply_run', 'progress': '4/30', 'complete': False}
        s = observe(store, 'p3', **base, active_missions=[mission])
        first = (await LLMPlanner(budget_db=str(Path(tmp) / 'b4.sqlite3'), completer=FakeLLM([])).decide('p3', s, store)).task
        store.create_task(first, 'mining')
        store.record_result(TaskResult(task_id=first.task_id, idempotency_key=first.idempotency_key, worker='t',
                                       pilot='p3', status=TaskStatus.PARTIAL,
                                       error=TaskError(code='deposit_too_sparse', message='iron nearly gone')))
        llm = FakeLLM(['{"choice": "retry_here", "reason": "deposits regenerate; no other known iron belt"}'])
        d = await LLMPlanner(budget_db=str(Path(tmp) / 'b5.sqlite3'), completer=llm).decide('p3', s, store)
        assert llm.calls == 1 and d.planner == 'llm' and d.task.kind == TaskKind.MINE
        assert d.task.idempotency_key != first.idempotency_key
        print('[PASS] failed mine -> LLM recovery decision; retry is a new task, not a duplicate')

        # 6. No API key -> fallback WITHOUT spending a budget slot.
        saved = os.environ.pop('GROQ_API_KEY', None)
        try:
            bdb6 = str(Path(tmp) / 'b6.sqlite3')
            d = await LLMPlanner(budget_db=bdb6).decide('p1', observe(store, 'p4', **base), store)
            db = budget.connection(bdb6); assert budget.usage(db)['requests'] == 0; db.close()
            assert d.planner == 'rule-fallback'
        finally:
            if saved:
                os.environ['GROQ_API_KEY'] = saved
        print('[PASS] no GROQ_API_KEY -> rule fallback, no budget used')
        store.close()
    print('LLM PLANNER TESTS PASS')


if __name__ == '__main__':
    asyncio.run(run())
