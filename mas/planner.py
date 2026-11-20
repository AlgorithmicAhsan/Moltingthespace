"""Planners decide the NEXT task for a pilot from its latest observed state.

RulePlanner  — deterministic mission plan. Used as the fallback when the LLM is unavailable or
               over budget, and as the deterministic baseline the assignment asks us to compare against.
LLMPlanner   — mas/llm_planner.py: same decide() interface; Groq chooses at decision points, from
               options built here.

Idempotency keys are derived from the intent (pilot + action + mission + progress), so the same
intent planned twice — e.g. after a restart — maps to the same key and is never executed twice.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from mas.contracts import Constraints, PilotState, TaskKind, TaskRequest
from mas.store import Store

# Missions from the real Grand Exchange board (2026-11-16/17). `poi` = where we know the ore is;
# None = location unknown, so the mission is not offered until we find it.
# `alt_pois` = other known (system, poi) spots with the same ore, offered to the LLM for recovery.
# kind 'sell' = trading mission: sell `qty` units of anything on the exchange (needs the trading worker).
#   Its stock comes from mining 'any' ore at `poi`: Haven's belt still drops mixed ore when iron is gone.
# Live finding 2026-11-17: Haven commerce_fields and Gold Run mineral fields show iron/copper at ~0
# remaining (many groups mine there), so the selling mission is the most reliable first earner.
MISSION_CATALOG = [
    {'template_id': 'market_participation_selling', 'kind': 'sell', 'ore': 'any', 'qty': 10, 'reward': 1000,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station', 'alt_pois': []},
    {'template_id': 'iron_supply_run', 'ore': 'iron_ore', 'qty': 30, 'reward': 1500,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station', 'alt_pois': []},
    {'template_id': 'first_cargo', 'ore': 'copper_ore', 'qty': 15, 'reward': 1000,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station', 'alt_pois': []},
    {'template_id': 'copper_requisition', 'ore': 'copper_ore', 'qty': 25, 'reward': 1800,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station', 'alt_pois': []},
    {'template_id': 'titanium_extraction_contract', 'ore': 'titanium_ore', 'qty': 20, 'reward': 3500,
     'system': None, 'poi': None, 'station': 'grand_exchange_station', 'alt_pois': []},
]
# The rule planner's fixed order (the deterministic baseline): cheapest-to-reach first.
PLAN_ORDER = ('market_participation_selling', 'iron_supply_run', 'first_cargo')
MISSION_PLAN = [next(m for m in MISSION_CATALOG if m['template_id'] == t) for t in PLAN_ORDER]
# One short exploration trip (graded: systems explored >= 2). Market Prime is 1 jump / 1 fuel from Haven.
EXPLORE_TARGET = {'system': 'market_prime', 'poi': 'market_prime_exchange'}
MINE_ANY_BATCH = 10      # units of mixed ore added per stock-up mining task
# Cash-in: sell cargo whose best bid is worth it (live 2026-11-17: trade_crystal bid ~299 cr at Grand Exchange,
# iron 3 cr). Done when the hold is CASH_IN_FILL full, and between missions.
HOME_STATION = 'grand_exchange_station'
MIN_SALE_PRICE = 20
CASH_IN_FILL = 0.8
NOT_ANSWERED = ('failed', 'abandoned')   # attempts the game never answered don't block a retry


@dataclass
class Decision:
    task: TaskRequest | None          # None = nothing left to do for this pilot
    rationale: str
    planner: str
    inputs: dict = field(default_factory=dict)


def state_summary(state: PilotState) -> dict:
    """The compact view of state a planner looks at (also stored with each decision)."""
    return {'credits': state.credits, 'system': state.system_id, 'poi': state.poi_id, 'docked_at': state.docked_at,
            'fuel': f'{state.fuel}/{state.fuel_max}', 'cargo': state.cargo,
            'missions': [{k: m.get(k) for k in ('template_id', 'progress', 'complete')} for m in state.active_missions]}


class RulePlanner:
    name = 'rule'

    def __init__(self, plan: list[dict] | None = None, constraints: Constraints | None = None,
                 trading: bool = True, explore: bool | set[str] = True):
        # explore: True = every pilot makes the one trip, False = none, a set = only those pilots.
        # Distance is summed over both pilots (graded <= 1,500): one round trip is ~830, two would exceed it.
        # trading=False: no trading worker is running, so 'sell' missions and market tasks are skipped.
        self.trading, self.explore = trading, explore
        self.plan = [m for m in (plan or MISSION_PLAN) if trading or m.get('kind') != 'sell']
        self.by_template = {m['template_id']: m for m in MISSION_CATALOG}
        self.by_template.update({m['template_id']: m for m in self.plan})
        self.constraints = constraints or Constraints()

    def _task(self, pilot: str, kind: TaskKind, params: dict, key: str, why: str) -> TaskRequest:
        return TaskRequest(kind=kind, pilot=pilot, params=params, idempotency_key=key, rationale=why,
                           constraints=self.constraints.model_copy())

    # Task builders, shared with the LLM planner so both produce identical, valid tasks.
    def accept_task(self, pilot: str, spec: dict, store: Store, why: str) -> TaskRequest:
        # Key includes how many times we've completed it, so a repeatable mission can be
        # accepted again later, but the SAME acceptance is never sent twice.
        times = store.times_completed(pilot, spec['template_id'])
        return self._home(store, pilot, spec, self._task(
            pilot, TaskKind.ACCEPT_MISSION, {'template_id': spec['template_id'], 'station_id': spec['station']},
            f"{pilot}:accept:{spec['template_id']}:{times}", why))

    @staticmethod
    def _home(store: Store, pilot: str, spec: dict, task: TaskRequest) -> TaskRequest:
        """Allow the jump back if the mission's station is in another system than the pilot is now."""
        if spec.get('system') and spec['system'] != state_system(store, pilot):
            task.constraints.allow_jump = True
        return task

    def mine_task(self, pilot: str, mission: dict, spec: dict, store: Store, why: str,
                  system: str | None = None, poi: str | None = None) -> TaskRequest:
        # Key includes progress AND how many mine tasks we've already sent for this mission,
        # so a retry after a failure (same progress) is a new task, not a "duplicate".
        prefix = f"{pilot}:mine:{mission['mission_id']}:"
        n = store.count_keys(prefix)
        task = self._task(pilot, TaskKind.MINE,
                          {'system_id': system or spec['system'], 'poi_id': poi or spec['poi'],
                           'ore_item_id': spec['ore'], 'target_quantity': spec['qty']},
                          f"{prefix}{mission.get('progress')}:{n}", why)
        if (system or spec['system']) != state_system(store, pilot):
            task.constraints.allow_jump = True
        task.constraints.max_game_actions = max(task.constraints.max_game_actions, spec['qty'] + 10)
        return task

    # Trading-mission steps ("sell N units of anything on the exchange"): read bids -> sell -> restock.
    def sell_mission_step(self, pilot: str, state: PilotState, mission: dict, spec: dict, store: Store) -> Decision:
        inputs = state_summary(state)
        have, need = _progress(mission)
        prefix = f"{pilot}:{mission['mission_id']}:"
        scan = store.latest_result(pilot, 'scan_market')
        prices = scan['data'].get('prices', {}) if scan else {}
        fresh = bool(scan) and scan['cargo'] == state.cargo and scan['data'].get('station_id') == spec['station']
        if state.cargo and not fresh:
            why = (f"{spec['template_id']} at {have}/{need}: reading bids for our cargo ({', '.join(sorted(state.cargo))}) "
                   f"at {spec['station']} before selling.")
            return Decision(self._task(pilot, TaskKind.SCAN_MARKET,
                                       {'station_id': spec['station'], 'item_ids': sorted(state.cargo)},
                                       f'{prefix}scan:{store.count_keys(prefix + "scan:")}', why), why, self.name, inputs)
        sellable = sorted(((prices.get(i, {}).get('best_buy') or 0, i, q) for i, q in state.cargo.items()
                           if (prices.get(i, {}).get('best_buy') or 0) >= 1
                           and not store.count_keys(f'{prefix}sell:{i}:{have}:', NOT_ANSWERED)), reverse=True)
        if sellable:
            price, item, q = sellable[0]
            n = min(q, need - have)
            why = (f"{spec['template_id']} at {have}/{need}: selling {n} {item} into the best bid ({price} cr) at "
                   f"{spec['station']} - a genuine exchange sale that also advances the mission.")
            return Decision(self._task(pilot, TaskKind.SELL,
                                       {'station_id': spec['station'], 'item_id': item, 'quantity': n, 'min_price_each': 1},
                                       f'{prefix}sell:{item}:{have}:{store.count_keys(prefix + "sell:")}', why),
                            why, self.name, inputs)
        target = sum(state.cargo.values()) + MINE_ANY_BATCH
        why = (f"{spec['template_id']} at {have}/{need} and no cargo with buyers at {spec['station']}; mining any ore "
               f"at {spec['poi']} until the hold has {target} units.")
        mprefix = f"{pilot}:mine:{mission['mission_id']}:"
        task = self._task(pilot, TaskKind.MINE, {'system_id': spec['system'], 'poi_id': spec['poi'],
                                                 'ore_item_id': 'any', 'target_quantity': target},
                          f'{mprefix}{target}:{store.count_keys(mprefix)}', why)
        task.constraints.max_game_actions = MINE_ANY_BATCH + 15
        return Decision(task, why, self.name, inputs)

    def _fresh_prices(self, state: PilotState, store: Store, pilot: str, station: str) -> dict | None:
        scan = store.latest_result(pilot, 'scan_market')
        if scan and scan['cargo'] == state.cargo and scan['data'].get('station_id') == station:
            return scan['data'].get('prices', {})
        return None

    def cash_in_step(self, pilot: str, state: PilotState, store: Store, why_now: str) -> Decision | None:
        """Sell the most valuable cargo stack into bids >= MIN_SALE_PRICE at the home station (scan first)."""
        if not (self.trading and state.cargo):
            return None
        prices = self._fresh_prices(state, store, pilot, HOME_STATION)
        prefix = f'{pilot}:cashin:'
        if prices is None:
            why = f'{why_now}: reading bids for our cargo ({", ".join(sorted(state.cargo))}) at {HOME_STATION}.'
            t = self._task(pilot, TaskKind.SCAN_MARKET, {'station_id': HOME_STATION, 'item_ids': sorted(state.cargo)},
                           f'{prefix}scan:{store.count_keys(prefix + "scan:")}', why)
            t.constraints.allow_jump = state.system_id not in (None, 'haven')
            return Decision(t, why, self.name, state_summary(state))
        # A stack we already tried to sell (same item, same quantity) is not retried until the cargo changes.
        worth = sorted(((prices.get(i, {}).get('best_buy') or 0) * q, prices[i]['best_buy'], i, q)
                       for i, q in state.cargo.items() if (prices.get(i, {}).get('best_buy') or 0) >= MIN_SALE_PRICE
                       and not store.count_keys(f'{prefix}sell:{i}:{q}:', NOT_ANSWERED))
        if not worth:
            return None
        value, bid, item, q = worth[-1]
        floor = max(1, int(bid * 0.8))
        why = (f'{why_now}: selling {q} {item} at {HOME_STATION} (best bid {bid} cr, ~{value} cr total; '
               f'never below {floor} cr each).')
        t = self._task(pilot, TaskKind.SELL, {'station_id': HOME_STATION, 'item_id': item, 'quantity': q,
                                              'min_price_each': floor},
                       f'{prefix}sell:{item}:{q}:{store.count_keys(prefix + "sell:")}', why)
        t.constraints.allow_jump = state.system_id not in (None, 'haven')
        return Decision(t, why, self.name, state_summary(state))

    def explore_step(self, pilot: str, state: PilotState, store: Store) -> Decision | None:
        """One trip to a neighbouring system's station, once per pilot, if we have only seen one system."""
        visited = store.visited_systems(pilot)
        key = f"{pilot}:explore:{EXPLORE_TARGET['system']}"
        may_explore = pilot in self.explore if isinstance(self.explore, set) else self.explore
        if not (may_explore and self.trading) or len(visited) >= 2 or store.count_keys(key):
            return None
        why = (f"Only {len(visited)} system visited ({', '.join(visited) or '-'}); one 1-jump trip to "
               f"{EXPLORE_TARGET['system']} counts toward 'systems explored >= 2'.")
        t = self._task(pilot, TaskKind.TRAVEL, {'system_id': EXPLORE_TARGET['system'],
                                                'poi_id': EXPLORE_TARGET['poi']}, key, why)
        t.constraints.allow_jump = True
        return Decision(t, why, self.name, state_summary(state))

    def decide(self, pilot: str, state: PilotState, store: Store) -> Decision:
        inputs = state_summary(state)

        # 1. Finish what we started: an active mission is either ready to turn in, or needs ore.
        #    Missions the LLM parked (e.g. ore depleted) are only turned in if they happen to be complete.
        parked = store.parked_missions(pilot)
        full = (state.cargo_capacity or 0) and (state.cargo_used or 0) >= CASH_IN_FILL * state.cargo_capacity
        if full and (d := self.cash_in_step(pilot, state, store, f'Hold {state.cargo_used}/{state.cargo_capacity}')):
            return d
        for m in state.active_missions:
            spec = self.by_template.get(m.get('template_id'))
            if spec is None or (m['mission_id'] in parked and not m.get('complete')):
                continue  # no recipe for it, or parked: leave it alone
            if spec.get('kind') == 'sell' and not m.get('complete'):
                if not self.trading:
                    continue
                return self.sell_mission_step(pilot, state, m, spec, store)
            if m.get('complete'):
                why = (f"{spec['template_id']} objectives met ({m.get('progress')}); turning in at "
                       f"{spec['station']} for {spec['reward']} cr.")
                return Decision(self._home(store, pilot, spec, self._task(
                    pilot, TaskKind.COMPLETE_MISSION, {'mission_id': m['mission_id'], 'station_id': spec['station']},
                    f"{pilot}:complete:{m['mission_id']}", why)), why, self.name, inputs)
            why = (f"{spec['template_id']} at {m.get('progress')}; mining {spec['ore']} at {spec['poi']} "
                   f"until {spec['qty']}.")
            return Decision(self.mine_task(pilot, m, spec, store, why), why, self.name, inputs)

        # 2. Nothing active. After the first turn-in, make the one exploration trip (cheap, graded),
        #    so a later mission that stalls cannot keep the pilot from ever leaving its home system.
        if (d := self.cash_in_step(pilot, state, store, 'Between missions, cash in valuable cargo')) is not None:
            return d
        done = store.completed_templates(pilot)
        if done and (d := self.explore_step(pilot, state, store)) is not None:
            return d
        #    Then accept the next mission in the plan we have not completed (and do not hold) yet.
        held = {m.get('template_id') for m in state.active_missions}
        for spec in self.plan:
            if spec['template_id'] not in done | held:
                why = (f"No active mission. Next in plan: {spec['template_id']} ({spec['qty']} {spec['ore']} "
                       f"-> {spec['reward']} cr); mining missions pay ~10x more than selling ore.")
                return Decision(self.accept_task(pilot, spec, store, why), why, self.name, inputs)

        if (d := self.explore_step(pilot, state, store)) is not None:
            return d
        return Decision(None, 'All planned missions completed.', self.name, inputs)


def _progress(mission: dict) -> tuple[int, int]:
    try:
        have, need = (int(x) for x in str(mission.get('progress') or '0/0').split('/'))
    except ValueError:
        have, need = 0, 0
    return have, need


def state_system(store: Store, pilot: str) -> str | None:
    s = store.latest_state(pilot)
    return s.system_id if s else None


def observe_task(pilot: str, why: str) -> TaskRequest:
    return TaskRequest(kind=TaskKind.OBSERVE, pilot=pilot, idempotency_key=f'{pilot}:observe:{uuid.uuid4().hex[:8]}',
                       rationale=why, constraints=Constraints(max_game_actions=0, timeout_seconds=120))
