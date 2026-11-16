"""Mining worker (B): an A2A service that mines, and accepts / turns in missions, over MCP.

    python -m mas.mining_worker --port 9101

Kinds: observe, accept_mission, mine, complete_mission (see mas/contracts.py).
Every handler is check-then-act against FRESH game state, so re-running it after a crash is safe:
  accept_mission    -> skipped if a mission with that template is already active;
  mine              -> target-based ("until progress reaches N"), so a re-run just continues;
  complete_mission  -> if the mission is gone and we had saved a checkpoint, the turn-in already
                       happened; reconcile from the credits instead of calling the game again.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter

from mas.a2a_transport import run_worker
from mcp.shared.exceptions import MCPError

from mas.contracts import ActionRecord, TaskError, TaskKind, TaskStatus
from mas.env import load_env
from mas.game_state import slug
from mas.game_worker import GameWorker, Outcome, TaskContext
from mas.mcp_client import GameError
from mas.safety import cargo_full, check_hull

# Consecutive mine cycles that return nothing (deposit depleted / too sparse) before we give up here.
MAX_EMPTY_CYCLES = 4
EMPTY_CODES = ('depleted', 'too_sparse', 'deposit_too_sparse', 'no_resources', 'nothing_to_mine')


ANY_ORE = 'any'   # ore_item_id='any': stock up on whatever the belt gives (e.g. goods to sell)


def mission_for_ore(missions: list[dict], ore: str) -> dict | None:
    """The active mission with an objective like 'Mine 30 units of Iron Ore' for this ore."""
    if ore == ANY_ORE:
        return None
    for m in missions:
        for o in m.get('objectives', []):
            if ore in slug(o['text']) and slug(o['text']).startswith('mine'):
                return m
    return None


def progress_of(m: dict, ore: str) -> tuple[int, int]:
    for o in m.get('objectives', []):
        if ore in slug(o['text']):
            return o['have'], o['need']
    return 0, 0


class MiningWorker(GameWorker):
    role = 'mining'

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.handlers.update({TaskKind.ACCEPT_MISSION: self.accept_mission, TaskKind.MINE: self.mine,
                              TaskKind.COMPLETE_MISSION: self.complete_mission})

    # ------------------------------------------------------------ accept
    async def accept_mission(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Accept a mission at a station (travels/docks there first)."""
        tid, station = ctx.req.params['template_id'], ctx.req.params['station_id']
        if existing := next((m for m in ctx.state.active_missions if m['template_id'] == tid), None):
            return Outcome(TaskStatus.COMPLETED, f'{tid} already active ({existing["mission_id"]}); not accepted again',
                           {'mission_id': existing['mission_id'], 'template_id': tid, 'already_active': True})
        if len(ctx.state.active_missions) >= 5:
            return Outcome(TaskStatus.REJECTED, 'already 5 active missions (game maximum)',
                           error=TaskError(code='mission_limit', message='max 5 active missions'))
        await ctx.goto(station, dock=True)
        ctx.checkpoint({'step': 'accept', 'template_id': tid})
        reply = await ctx.act('spacemolt', 'accept_mission', id=tid)
        d = reply.get('details', {})
        if d.get('mission_id'):
            ctx.state.active_missions.append({'mission_id': d['mission_id'], 'template_id': d.get('template_id', tid),
                                              'title': d.get('title'), 'objectives': [], 'progress': None,
                                              'complete': False})
        if not d.get('mission_id'):
            return Outcome(TaskStatus.FAILED, f'accept_mission replied without a mission_id',
                           error=TaskError(code='unconfirmed', message=str(reply)[:300]))
        return Outcome(TaskStatus.COMPLETED, f"Accepted {d.get('title', tid)} ({d['mission_id']}) at {station}",
                       {'mission_id': d['mission_id'], 'template_id': d.get('template_id', tid),
                        'expires_at': d.get('expires_at')})

    # -------------------------------------------------------------- mine
    async def mine(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Go to a POI and mine until the target is met or a limit is hit."""
        p = ctx.req.params
        ore, target, poi = p['ore_item_id'], int(p['target_quantity']), p['poi_id']
        system = p.get('system_id')

        def goal() -> tuple[int, int, str]:
            m = mission_for_ore(ctx.state.active_missions, ore)
            if m:
                have, need = progress_of(m, ore)
                return have, need, f"mission {m['template_id']}"
            if ore == ANY_ORE:
                return sum(ctx.state.cargo.values()), target, 'cargo (any ore)'
            return ctx.state.cargo.get(ore, 0), target, 'cargo'

        have, need, basis = goal()
        if have >= need:
            return Outcome(TaskStatus.COMPLETED, f'Target already met ({basis} {have}/{need}); nothing mined',
                           {'progress': f'{have}/{need}', 'basis': basis})

        if system and system != ctx.state.system_id:
            await ctx.goto(system, is_system=True)
        await ctx.goto(poi)
        await ctx.try_refresh()                               # deposit table of THIS poi
        deposits = ctx.extras.get('poi', {}).get('resources', [])
        mined: Counter = Counter()
        cycles = empty = 0
        ctx.partial_data = {'mined': mined, 'poi_resources': deposits}
        if ore != ANY_ORE and deposits and ore not in {r['item_id'] for r in deposits}:
            return Outcome(TaskStatus.REJECTED, f'{poi} has no {ore} deposit',
                           {'poi_resources': deposits}, TaskError(code='ore_not_here', message=f'{ore} not at {poi}'))

        stop: TaskError | None = None
        while have < need:
            if cargo_full(ctx.state):
                stop = TaskError(code='cargo_full', message=f'cargo {ctx.state.cargo_used}/{ctx.state.cargo_capacity}')
                break
            check_hull(ctx.extras.get('hull'), 'keep mining')
            ctx.check_danger()
            cycles += 1
            try:
                reply = await ctx.act('spacemolt', 'mine')
            except GameError as e:
                if not any(c in e.code for c in EMPTY_CODES):
                    raise
                empty += 1
                if empty >= MAX_EMPTY_CYCLES:
                    stop = TaskError(code='depleted', message=f'{empty} empty cycles in a row at {poi}: {e.message}')
                    break
                continue
            except MCPError as e:
                # Server error with unknown outcome (seen live: -32603). Unlike a sale, repeating `mine` is
                # harmless, so count it as an empty cycle, re-sync from the game and keep going.
                empty += 1
                ctx.actions.append(ActionRecord(tool='spacemolt', action='mine', ok=False,
                                                confirmation=f'server error, outcome unknown: {str(e)[:120]}'))
                if await ctx.try_refresh():
                    have, need, basis = goal()
                if empty >= MAX_EMPTY_CYCLES:
                    stop = TaskError(code='server_error', message=f'{empty} failed cycles in a row at {poi}: {e}',
                                     retryable=True)
                    break
                continue
            d = reply.get('details', {})
            if d.get('kind') == 'yield' and d.get('resource_id'):
                empty = 0
                mined[d['resource_id']] += int(d.get('quantity') or 0)
                if ore in (d['resource_id'], ANY_ORE):
                    have += int(d.get('quantity') or 0)
            else:
                empty += 1                                    # e.g. filtered / no-yield cycle
                if empty >= MAX_EMPTY_CYCLES:
                    stop = TaskError(code='depleted', message=f'{empty} cycles without yield at {poi}')
                    break
            if cycles % 5 == 0 and await ctx.try_refresh():  # re-sync with the game's own counter
                have, need, basis = goal()

        if await ctx.try_refresh():
            have, need, basis = goal()
        data = {'mined': dict(mined), 'cycles': cycles, 'empty_cycles': empty, 'progress': f'{have}/{need}',
                'basis': basis, 'poi': poi, 'poi_resources': deposits}
        total = sum(mined.values())
        line = f"Mined {total} unit(s) at {poi} ({', '.join(f'{k}x{v}' for k, v in mined.items()) or 'nothing'}); " \
               f"{basis} {have}/{need}"
        if have >= need:
            return Outcome(TaskStatus.COMPLETED, line, data)
        if stop is None:
            stop = TaskError(code='incomplete', message='stopped before target')
        return Outcome(TaskStatus.PARTIAL if total else TaskStatus.FAILED, f'{line}; stopped: {stop.code}', data, stop)

    # ---------------------------------------------------------- complete
    async def complete_mission(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Turn in a finished mission at its station."""
        mid, station = ctx.req.params['mission_id'], ctx.req.params['station_id']
        m = next((x for x in ctx.state.active_missions if x['mission_id'] == mid), None)
        cp = (resumed or {}).get('checkpoint') or {}
        if m is None:
            if cp.get('step') == 'complete':
                # We crashed after sending complete_mission: the mission is gone, so it went through.
                reward = (ctx.state.credits or 0) - cp.get('credits_before', ctx.state.credits or 0)
                return Outcome(TaskStatus.COMPLETED, f'{mid} was already turned in before the restart (reconciled)',
                               {'mission_id': mid, 'template_id': cp.get('template_id'), 'reward_credits': reward,
                                'reconciled': True})
            return Outcome(TaskStatus.REJECTED, f'{mid} is not an active mission',
                           error=TaskError(code='mission_not_active', message=mid))
        if not m['complete']:
            return Outcome(TaskStatus.REJECTED, f"{m['template_id']} objectives not met ({m['progress']})",
                           {'progress': m['progress']}, TaskError(code='mission_incomplete', message=str(m['progress'])))
        await ctx.goto(station, dock=True)
        before = ctx.state.credits
        ctx.checkpoint({'step': 'complete', 'credits_before': before, 'template_id': m['template_id']})
        reply = await ctx.act('spacemolt', 'complete_mission', id=mid)
        # Apply the confirmed effect locally first, so state_after is right even if the re-read fails.
        ctx.state.active_missions = [x for x in ctx.state.active_missions if x['mission_id'] != mid]
        await ctx.try_refresh()
        d = reply.get('details', {}) if isinstance(reply.get('details'), dict) else {}
        reward = d.get('reward_credits') or d.get('credits') or (
            (ctx.state.credits - before) if ctx.state.credits is not None and before is not None else None)
        return Outcome(TaskStatus.COMPLETED, f"Turned in {m['template_id']} at {station}: +{reward} cr",
                       {'mission_id': mid, 'template_id': m['template_id'], 'reward_credits': reward,
                        'unlocks': d.get('unlocks')})


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=9101)
    ap.add_argument('--db', default='logs/worker_mining.sqlite3', help='idempotency DB (survives restarts)')
    a = ap.parse_args()
    w = MiningWorker(a.db)
    run_worker('mining', a.port, w.handle, description='SpaceMolt mining worker: missions + mining over MCP',
               skills=w.skills())


if __name__ == '__main__':
    main()
