"""Offline full loop: coordinator + rule planner + REAL mining/trading worker code + fake game.
No network: workers are called in-process (mas/local_transport.py) and the game is tests/fake_game.py.
Run: python -m tests.test_full_loop"""
import asyncio
import tempfile
from pathlib import Path

from mas.baseline import build
from mas.contracts import TaskStatus
from tests.fake_game import FakeGame, FakeMCP


async def run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        game = FakeGame()
        mk = lambda agent: FakeMCP(game)
        db, prefix = str(Path(tmp) / 'coord.sqlite3'), str(Path(tmp) / 'w')

        # Run 1 stops after 6 tasks (as if the coordinator was killed), run 2 is a fresh process on the same DBs.
        agent, store, workers = build(db, ['pilot-a'], 6, mcp_factory=mk, worker_db_prefix=prefix)
        await agent.run()
        kinds = [t['kind'] for t in reversed(store.recent_tasks(50))]
        assert kinds[:3] == ['observe', 'accept_mission', 'mine'], kinds
        store.close(); [w.store.close() for w in workers]

        agent, store, workers = build(db, ['pilot-a'], 40, mcp_factory=mk, worker_db_prefix=prefix)
        await agent.run()
        tasks = list(reversed(store.recent_tasks(200)))
        kinds = [t['kind'] for t in tasks]
        print('task sequence:', ' > '.join(kinds))

        done = store.completed_templates('pilot-a')
        assert {'market_participation_selling', 'iron_supply_run'} <= done, done
        sells = [t for t in tasks if t['kind'] == 'sell']
        game_sells = sum(1 for _, a, _ in game.calls if a == 'sell')
        assert sells and game_sells == len([t for t in sells if t['status'] in ('completed', 'partial')]), \
            (game_sells, [t['status'] for t in sells])
        assert 'scan_market' in kinds and kinds.index('scan_market') < kinds.index('sell')
        assert 'market_prime' in store.visited_systems('pilot-a'), store.visited_systems('pilot-a')
        assert game.credits > 250 + 1000 + 1500 - 1, game.credits
        statuses = {t['status'] for t in tasks}
        assert 'abandoned' not in statuses, statuses
        print(f'[PASS] full loop: selling mission + iron mission turned in, {game_sells} sale(s) == sell tasks, '
              f'explored market_prime; credits 250 -> {game.credits}')
        print('[PASS] coordinator restart mid-plan: second process continued from SQLite without repeating effects')
        store.close(); [w.store.close() for w in workers]
    print('FULL LOOP TESTS PASS')


if __name__ == '__main__':
    asyncio.run(run())
