"""Offline tests for the coordinator store. Run: python -m tests.test_store"""
import tempfile
from pathlib import Path

from mas.contracts import PilotState, TaskKind, TaskRequest, TaskResult, TaskStatus
from mas.store import Store


def test_all() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / 'c.sqlite3')

        # 1. Creating the same idempotency_key twice inserts only once.
        s = Store(path)
        req = TaskRequest(kind=TaskKind.ACCEPT_MISSION, pilot='p1', params={'template_id': 'iron_supply_run'},
                          rationale='best paying starter mission')
        _, created = s.create_task(req, 'mining')
        again, created2 = s.create_task(req, 'mining')
        assert created and not created2 and again.task_id == req.task_id
        print('[PASS] duplicate idempotency_key is not inserted twice')

        # 2. Crash while a task is 'sent' -> a new Store (restart) finds it, with the SAME keys.
        s.mark_sent(req.task_id, a2a_task_id='a2a-1')
        s.close()
        s = Store(path)  # "restart"
        todo = s.unfinished_tasks()
        assert len(todo) == 1 and todo[0]['status'] == 'sent' and todo[0]['attempts'] == 1
        assert todo[0]['request'].idempotency_key == req.idempotency_key
        print('[PASS] in-flight task survives restart with same task_id/idempotency_key')

        # 3. Result is stored; task leaves the unfinished list; state + mission recorded.
        s.mark_sent(req.task_id)
        res = TaskResult(task_id=req.task_id, idempotency_key=req.idempotency_key, worker='mining', pilot='p1',
                         status=TaskStatus.COMPLETED, data={'mission_id': 'm-123', 'template_id': 'iron_supply_run'},
                         state_after=PilotState(credits=250, docked_at='grand_exchange_station', fuel=130))
        s.record_result(res)
        assert s.unfinished_tasks() == []
        assert s.get_task(req.task_id)['attempts'] == 2
        assert s.latest_state('p1').credits == 250
        assert s.missions('p1', 'active')[0]['mission_id'] == 'm-123'
        print('[PASS] result, fresh state and accepted mission are recorded')

        # 4. Completing the mission updates it; completed templates are queryable.
        done = TaskRequest(kind=TaskKind.COMPLETE_MISSION, pilot='p1',
                           params={'mission_id': 'm-123', 'station_id': 'grand_exchange_station'})
        s.create_task(done, 'mining')
        s.record_result(TaskResult(task_id=done.task_id, idempotency_key=done.idempotency_key, worker='mining',
                                   pilot='p1', status=TaskStatus.COMPLETED,
                                   data={'mission_id': 'm-123', 'reward_credits': 1500}))
        assert s.completed_templates('p1') == {'iron_supply_run'}
        print('[PASS] mission completion recorded')

        # 5. A final task is never resurrected by mark_sent; give_up closes open tasks.
        s.mark_sent(req.task_id)
        assert s.get_task(req.task_id)['status'] == 'completed'
        lost = TaskRequest(kind=TaskKind.OBSERVE, pilot='p1')
        s.create_task(lost, 'mining')
        s.give_up(lost.task_id, 'worker_unreachable', 'no response after 3 attempts')
        assert s.unfinished_tasks() == [] and s.get_task(lost.task_id)['status'] == 'abandoned'
        print('[PASS] final tasks stay final; give_up abandons open tasks')

        s.record_decision('rule', 'test decision', task_id=req.task_id, inputs={'credits': 250})
        s.close()
    print('STORE TESTS PASS')


if __name__ == '__main__':
    test_all()
