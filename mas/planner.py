"""Planners decide the NEXT task for a pilot from its latest observed state.

RulePlanner  — deterministic mission plan. Used as the fallback when the LLM is unavailable or
               over budget, and as the deterministic baseline the assignment asks us to compare against.
(LLMPlanner  — next step: same decide() interface, asks Groq to choose, validated against the rules.)

Idempotency keys are derived from the intent (pilot + action + mission + progress), so the same
intent planned twice — e.g. after a restart — maps to the same key and is never executed twice.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from mas.contracts import Constraints, PilotState, TaskKind, TaskRequest
from mas.store import Store

# Mining missions from the real Grand Exchange board (2026-11-16). `poi` = where we know the ore is;
# None = location unknown, so the mission is not offered until we find it.
# `alt_pois` = other known (system, poi) spots with the same ore, offered to the LLM for recovery.
MISSION_CATALOG = [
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
MISSION_PLAN = [m for m in MISSION_CATALOG if m['template_id'] in ('iron_supply_run', 'first_cargo')]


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

    def __init__(self, plan: list[dict] | None = None, constraints: Constraints | None = None):
        self.plan = plan or MISSION_PLAN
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
        return self._task(pilot, TaskKind.ACCEPT_MISSION,
                          {'template_id': spec['template_id'], 'station_id': spec['station']},
                          f"{pilot}:accept:{spec['template_id']}:{times}", why)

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
        return task

    def decide(self, pilot: str, state: PilotState, store: Store) -> Decision:
        inputs = state_summary(state)

        # 1. Finish what we started: an active mission is either ready to turn in, or needs ore.
        for m in state.active_missions:
            spec = self.by_template.get(m.get('template_id'))
            if spec is None:
                continue  # a mission we don't have a recipe for; leave it alone
            if m.get('complete'):
                why = (f"{spec['template_id']} objectives met ({m.get('progress')}); turning in at "
                       f"{spec['station']} for {spec['reward']} cr.")
                return Decision(self._task(pilot, TaskKind.COMPLETE_MISSION,
                                           {'mission_id': m['mission_id'], 'station_id': spec['station']},
                                           f"{pilot}:complete:{m['mission_id']}", why), why, self.name, inputs)
            why = (f"{spec['template_id']} at {m.get('progress')}; mining {spec['ore']} at {spec['poi']} "
                   f"until {spec['qty']}.")
            return Decision(self.mine_task(pilot, m, spec, store, why), why, self.name, inputs)

        # 2. Nothing active: accept the next mission in the plan we have not completed yet.
        done = store.completed_templates(pilot)
        for spec in self.plan:
            if spec['template_id'] not in done:
                why = (f"No active mission. Next in plan: {spec['template_id']} ({spec['qty']} {spec['ore']} "
                       f"-> {spec['reward']} cr); mining missions pay ~10x more than selling ore.")
                return Decision(self.accept_task(pilot, spec, store, why), why, self.name, inputs)

        return Decision(None, 'All planned missions completed.', self.name, inputs)


def state_system(store: Store, pilot: str) -> str | None:
    s = store.latest_state(pilot)
    return s.system_id if s else None


def observe_task(pilot: str, why: str) -> TaskRequest:
    return TaskRequest(kind=TaskKind.OBSERVE, pilot=pilot, idempotency_key=f'{pilot}:observe:{uuid.uuid4().hex[:8]}',
                       rationale=why, constraints=Constraints(max_game_actions=0, timeout_seconds=120))
