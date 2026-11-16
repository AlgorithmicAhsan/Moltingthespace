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

# Missions the pilot works through, in order. Values from the real Grand Exchange board (2026-11-16).
MISSION_PLAN = [
    {'template_id': 'iron_supply_run', 'ore': 'iron_ore', 'qty': 30, 'reward': 1500,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station'},
    {'template_id': 'first_cargo', 'ore': 'copper_ore', 'qty': 15, 'reward': 1000,
     'system': 'haven', 'poi': 'commerce_fields', 'station': 'grand_exchange_station'},
]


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
        self.by_template = {m['template_id']: m for m in self.plan}
        self.constraints = constraints or Constraints()

    def _task(self, pilot: str, kind: TaskKind, params: dict, key: str, why: str) -> TaskRequest:
        return TaskRequest(kind=kind, pilot=pilot, params=params, idempotency_key=key, rationale=why,
                           constraints=self.constraints.model_copy())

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
                   f"(home system, no jump needed) until {spec['qty']}.")
            return Decision(self._task(pilot, TaskKind.MINE,
                                       {'system_id': spec['system'], 'poi_id': spec['poi'],
                                        'ore_item_id': spec['ore'], 'target_quantity': spec['qty']},
                                       f"{pilot}:mine:{m['mission_id']}:{m.get('progress')}", why),
                            why, self.name, inputs)

        # 2. Nothing active: accept the next mission in the plan we have not completed yet.
        done = store.completed_templates(pilot)
        for spec in self.plan:
            if spec['template_id'] not in done:
                # Key includes how many times we've completed it, so a repeatable mission can be
                # accepted again later, but the SAME acceptance is never sent twice.
                times = store.times_completed(pilot, spec['template_id'])
                why = (f"No active mission. Next in plan: {spec['template_id']} ({spec['qty']} {spec['ore']} "
                       f"-> {spec['reward']} cr); mining missions pay ~10x more than selling ore.")
                return Decision(self._task(pilot, TaskKind.ACCEPT_MISSION,
                                           {'template_id': spec['template_id'], 'station_id': spec['station']},
                                           f"{pilot}:accept:{spec['template_id']}:{times}", why),
                                why, self.name, inputs)

        return Decision(None, 'All planned missions completed.', self.name, inputs)


def observe_task(pilot: str, why: str) -> TaskRequest:
    return TaskRequest(kind=TaskKind.OBSERVE, pilot=pilot, idempotency_key=f'{pilot}:observe:{uuid.uuid4().hex[:8]}',
                       rationale=why, constraints=Constraints(max_game_actions=0, timeout_seconds=120))
