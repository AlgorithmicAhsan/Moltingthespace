"""Offline tests for the real mining/trading workers against tests/fake_game.py (no network).
Run: python -m tests.test_workers"""
import asyncio
import tempfile
from pathlib import Path

from mas.contracts import Constraints, TaskKind, TaskRequest, TaskStatus
from mas.mining_worker import MiningWorker
from mas.trading_worker import TradingWorker
from tests.fake_game import FakeGame, FakeMCP

GE = 'grand_exchange_station'


def req(kind, key, pilot='pilot-a', **params) -> TaskRequest:
    c = params.pop('constraints', None) or Constraints()
    return TaskRequest(kind=kind, pilot=pilot, params=params, idempotency_key=key, constraints=c)


def n_calls(game: FakeGame, action: str) -> int:
    return sum(1 for _, a, _ in game.calls if a == action)


async def run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        game = FakeGame()
        mk = lambda agent: FakeMCP(game)
        mining = MiningWorker(str(Path(tmp) / 'm.sqlite3'), mcp_factory=mk)
        trading = TradingWorker(str(Path(tmp) / 't.sqlite3'), mcp_factory=mk)

        # 1. observe: fresh state parsed from the text replies
        r = await mining.handle(req(TaskKind.OBSERVE, 'obs-1'))
        s = r.state_after
        assert r.status == TaskStatus.COMPLETED and s.credits == 250 and s.docked_at == GE and s.system_id == 'haven'
        assert s.fuel == 130 and s.cargo_capacity == 110 and r.actions == []
        print('[PASS] observe returns a fresh, parsed state and makes no game actions')

        # 2. accept_mission -> confirmed id; same key again -> duplicate, no second accept
        r = await mining.handle(req(TaskKind.ACCEPT_MISSION, 'acc-1', template_id='iron_supply_run', station_id=GE))
        assert r.status == TaskStatus.COMPLETED and r.data['mission_id'], r
        mid = r.data['mission_id']
        r2 = await mining.handle(req(TaskKind.ACCEPT_MISSION, 'acc-1', template_id='iron_supply_run', station_id=GE))
        assert r2.status == TaskStatus.DUPLICATE and n_calls(game, 'accept_mission') == 1
        # a NEW key for an already-active template is answered from game state, not accepted twice
        r3 = await mining.handle(req(TaskKind.ACCEPT_MISSION, 'acc-2', template_id='iron_supply_run', station_id=GE))
        assert r3.status == TaskStatus.COMPLETED and r3.data.get('already_active') and n_calls(game, 'accept_mission') == 1
        print('[PASS] accept_mission: confirmed id, duplicate key and already-active mission do not re-accept')

        # 3. mine: undock -> travel -> mine; belt has only 40 iron + 5 copper -> stops on target
        game.deposits['commerce_fields'] = {'iron_ore': 40, 'copper_ore': 5}
        r = await mining.handle(req(TaskKind.MINE, 'mine-1', poi_id='commerce_fields', system_id='haven',
                                    ore_item_id='iron_ore', target_quantity=30,
                                    constraints=Constraints(max_game_actions=60)))
        assert r.status == TaskStatus.COMPLETED, r.summary
        assert r.data['progress'] == '30/30' and r.state_after.active_missions[0]['complete']
        assert [a.action for a in r.actions[:2]] == ['undock', 'travel']
        assert all(a.confirmation for a in r.actions)
        print(f'[PASS] mine: reached the target with game-confirmed yields ({r.summary})')

        # 4. complete_mission -> reward from the game; then the mission is gone
        r = await mining.handle(req(TaskKind.COMPLETE_MISSION, 'done-1', mission_id=mid, station_id=GE))
        assert r.status == TaskStatus.COMPLETED and r.data['reward_credits'] == 1500, r
        assert r.state_after.docked_at == GE and not r.state_after.active_missions
        print('[PASS] complete_mission: travels back, docks, reward read from the game (+1500)')

        # 4b. the re-read fails right after a confirmed turn-in (seen live): state_after must not show it active
        game.missions.append({'mission_id': 'mx', 'template_id': 'first_cargo', 'have': 15})
        game.break_queries_after = 'complete_mission'
        r = await mining.handle(req(TaskKind.COMPLETE_MISSION, 'done-x', mission_id='mx', station_id=GE))
        game.broken_queries = set()
        assert r.status == TaskStatus.COMPLETED and all(m['mission_id'] != 'mx' for m in r.state_after.active_missions), r
        print('[PASS] confirmed turn-in + failed re-read -> state_after already reflects the turn-in')

        # 5. depletion: a belt that runs dry -> partial with code "depleted" (not a fake success)
        await mining.handle(req(TaskKind.ACCEPT_MISSION, 'acc-3', template_id='first_cargo', station_id=GE))
        game.deposits['commerce_fields'] = {'copper_ore': 3}
        r = await mining.handle(req(TaskKind.MINE, 'mine-2', poi_id='commerce_fields', ore_item_id='copper_ore',
                                    target_quantity=15))
        assert r.status == TaskStatus.PARTIAL and r.error.code == 'depleted' and r.data['mined'] == {'copper_ore': 3}, r
        print('[PASS] mine: depleted belt -> partial, error.code=depleted, 3/15 reported honestly')

        # 6. constraints: target in another system without allow_jump -> rejected before acting
        before = len(game.calls)
        r = await mining.handle(req(TaskKind.MINE, 'mine-3', poi_id='prime_belt', system_id='market_prime',
                                    ore_item_id='copper_ore', target_quantity=15))
        assert r.status == TaskStatus.REJECTED and r.error.code == 'constraint' and not r.actions, r
        assert not any(a in ('jump', 'travel') for _, a, _ in game.calls[before:])
        print('[PASS] constraints: a jump without allow_jump is refused before any move')

        # 7. safety: low hull and pirates in low-sec, and allow_combat
        game.hull = 30
        r = await mining.handle(req(TaskKind.MINE, 'mine-4', poi_id='commerce_fields', ore_item_id='copper_ore',
                                    target_quantity=15))
        assert r.error and r.error.code == 'hull_low', r
        game.hull = 95
        r = await mining.handle(req(TaskKind.MINE, 'mine-5', poi_id='commerce_fields', ore_item_id='copper_ore',
                                    target_quantity=15, constraints=Constraints(allow_combat=True)))
        assert r.status == TaskStatus.REJECTED and r.error.code == 'constraint'
        print('[PASS] safety: hull below 50% stops mining; allow_combat=true is refused')

        # 8. action budget: max_game_actions stops the task as partial
        game.deposits['commerce_fields'] = {'copper_ore': 50}
        r = await mining.handle(req(TaskKind.MINE, 'mine-6', poi_id='commerce_fields', ore_item_id='copper_ore',
                                    target_quantity=15, constraints=Constraints(max_game_actions=3)))
        assert r.status == TaskStatus.PARTIAL and r.error.code == 'action_limit' and len(r.actions) == 3, r
        print('[PASS] constraints: max_game_actions caps state-changing calls (partial, action_limit)')

        # 8b. server error on get_system (seen live at Haven's belt): task still completes, system kept from replies
        game.broken_queries = {'get_system'}
        r = await mining.handle(req(TaskKind.MINE, 'mine-7', poi_id='commerce_fields', ore_item_id='any',
                                    target_quantity=2))
        assert r.status == TaskStatus.COMPLETED and r.state_after.system_id == 'haven', (r.summary, r.state_after)
        game.broken_queries = set()
        print('[PASS] get_system server error -> observation keeps last known system; task not failed')

        # 8c. server error on a `mine` call (seen live): counted as an empty cycle, mining continues
        game.mine_server_errors = 2
        r = await mining.handle(req(TaskKind.MINE, 'mine-8', poi_id='commerce_fields', ore_item_id='any',
                                    target_quantity=r.state_after.cargo_used + 3))
        assert r.status == TaskStatus.COMPLETED and game.mine_server_errors == 0, r.summary
        assert sum(1 for a in r.actions if a.action == 'mine' and not a.ok) == 2
        print('[PASS] server error on mine -> recorded as unknown-outcome cycle, task still completes')

        # 9. sell: reads the book, never below min_price_each
        game.cargo = {'copper_ore': 10}
        r = await trading.handle(req(TaskKind.SELL, 'sell-1', item_id='copper_ore', quantity=10, station_id=GE,
                                     min_price_each=5))
        assert r.status == TaskStatus.PARTIAL and r.data['quantity_sold'] == 4 and r.data['total_earned'] == 24, r
        assert game.cargo['copper_ore'] == 6
        print('[PASS] sell: only filled the 4 units bid at >= 5 cr (did not walk down to 2 cr)')

        # 10. duplicate sale guard (a): same key -> stored result, no second sell call
        sells = n_calls(game, 'sell')
        r = await trading.handle(req(TaskKind.SELL, 'sell-1', item_id='copper_ore', quantity=10, station_id=GE,
                                     min_price_each=5))
        assert r.status == TaskStatus.DUPLICATE and n_calls(game, 'sell') == sells
        print('[PASS] duplicate sale guard: same idempotency_key -> stored result, game not called')

        # 11. duplicate sale guard (b): connection dies right AFTER the game executed the sale.
        #     The worker retries the session, finds the checkpoint saved before the sale, and reconciles.
        game.cargo = {'iron_ore': 20}
        game.crash_after = 'sell'
        r = await trading.handle(req(TaskKind.SELL, 'sell-2', item_id='iron_ore', quantity=20, station_id=GE))
        assert r.status == TaskStatus.COMPLETED and r.data.get('reconciled') and 'iron_ore' not in game.cargo, r
        assert n_calls(game, 'sell') == sells + 1, 'sold twice!'
        r = await trading.handle(req(TaskKind.SELL, 'sell-2', item_id='iron_ore', quantity=20, station_id=GE))
        assert r.status == TaskStatus.DUPLICATE and n_calls(game, 'sell') == sells + 1
        print('[PASS] duplicate sale guard: reply lost after the sale -> retry reconciles from cargo, no second sale')

        # 11b. transient server error at session setup (seen live: MCPError -32603) -> retried, task completes
        await trading._drop_session('pilot-a')       # sessions are pooled; force a fresh connect + login
        game.fail_logins = 1
        r = await trading.handle(req(TaskKind.OBSERVE, 'obs-retry'))
        assert r.status == TaskStatus.COMPLETED and game.fail_logins == 0, r
        print('[PASS] transient session error before any game action -> session retried')

        # 12. sell with no buyers -> rejected, nothing sold
        game.cargo = {'gold_ore': 5}
        r = await trading.handle(req(TaskKind.SELL, 'sell-3', item_id='gold_ore', quantity=5, station_id=GE))
        assert r.status == TaskStatus.REJECTED and r.error.code == 'no_buyers' and game.cargo == {'gold_ore': 5}
        print('[PASS] sell: no buy orders -> rejected, cargo untouched')

        # 13. travel with allow_jump, and wrong-worker routing
        r = await trading.handle(req(TaskKind.TRAVEL, 'trv-1', system_id='market_prime',
                                     poi_id='market_prime_exchange', constraints=Constraints(allow_jump=True)))
        assert r.status == TaskStatus.COMPLETED and r.state_after.system_id == 'market_prime'
        assert r.state_after.docked_at == 'market_prime_exchange', r.summary
        r = await trading.handle(req(TaskKind.MINE, 'x-1', poi_id='a', ore_item_id='b', target_quantity=1))
        assert r.status == TaskStatus.REJECTED and r.error.code == 'wrong_worker'
        print('[PASS] travel: jump + travel + dock at a station; wrong worker kind is rejected')

        # 14. pilot with no stored password -> rejected cleanly
        r = await trading.handle(req(TaskKind.OBSERVE, 'obs-2', pilot='nobody'))
        assert r.status == TaskStatus.REJECTED and r.error.code == 'no_credentials'
        print('[PASS] missing credentials -> rejected with no_credentials')

        # 15. restart: a NEW worker process (same DB) still knows completed keys
        mining2 = MiningWorker(str(Path(tmp) / 'm.sqlite3'), mcp_factory=mk)
        accepts = n_calls(game, 'accept_mission')
        r = await mining2.handle(req(TaskKind.ACCEPT_MISSION, 'acc-1', template_id='iron_supply_run', station_id=GE))
        assert r.status == TaskStatus.DUPLICATE and n_calls(game, 'accept_mission') == accepts
        print('[PASS] worker restart: completed keys survive in SQLite')
        for w in (mining, trading, mining2):
            w.store.close()
    print('WORKER TESTS PASS')


if __name__ == '__main__':
    asyncio.run(run())
