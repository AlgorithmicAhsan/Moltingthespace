"""LLM planner: Groq makes the strategic choices; rules keep it safe and cheap.

Where the LLM is used (genuine decisions):
  1. Which mission to take next — when the pilot has no active mission.
  2. How to recover — when the last mining task came back partial / failed / rejected
     (e.g. the belt is depleted): retry here, move to another known belt, or pause the pilot.
Everything else (turn in a finished mission, keep mining an active one) is routine and stays
deterministic, which the assignment allows. This keeps us far inside 300 requests / 250k tokens.

How it stays safe:
  - The rules build the list of VALID options first; the LLM only picks an option id from it.
    Anything else (bad JSON, unknown id) is rejected and the rule planner's choice is used.
  - Every call goes through scripts/budget.py: total caps + max 2 requests per rolling minute.
    Rate-limited -> wait for a slot (up to ~65 s). Caps exhausted / no key / API error -> rule fallback.
  - Each decision is logged with the options shown, the choice, the reason and token usage.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

from mas.contracts import PilotState, TaskKind
from mas.planner import MISSION_CATALOG, Decision, RulePlanner, state_summary
from mas.store import Store
from scripts import budget
from scripts.evidence import record

MODEL = 'openai/gpt-oss-20b'

SYSTEM_PROMPT = (
    'You are the strategic coordinator of a two-pilot mining company in the online game SpaceMolt. '
    'Company goals across both pilots: earn at least 2000 credits, mine at least 30 ore, make at least one '
    'genuine market sale, visit at least 2 star systems, while spending at most 1500 credits and travelling '
    'at most 1500 AU. Inter-system jumps cost fuel and add travel distance. Mining yields about 1 unit per '
    '10-second cycle and belts can run out. Choose exactly ONE option id from the list you are given. '
    'Reply with ONLY a JSON object: {"choice": "<option id>", "reason": "<one short sentence>"}.')


class LLMUnavailable(RuntimeError):
    pass


class LLMPlanner:
    name = 'llm'

    def __init__(self, rule: RulePlanner | None = None, model: str | None = None,
                 budget_db: str = 'logs/budget.sqlite3', max_wait: float = 65, completer=None):
        self.rule = rule or RulePlanner()
        self.model = model or os.environ.get('GROQ_MODEL') or MODEL
        self.budget_db, self.max_wait = budget_db, max_wait
        self._complete = completer or self._groq_complete   # injectable for offline tests

    # ------------------------------------------------------------------ public
    async def decide(self, pilot: str, state: PilotState, store: Store) -> Decision:
        base = self.rule.decide(pilot, state, store)
        if base.task is None and not self._mission_options(pilot, state, store):
            return base
        if base.task is None or base.task.kind == TaskKind.ACCEPT_MISSION:
            return await self._choose_mission(pilot, state, store, base)
        if base.task.kind == TaskKind.MINE:
            last = store.last_task(pilot)
            mission_key = base.task.idempotency_key.split(':')[2] if base.task.idempotency_key.count(':') >= 2 else ''
            stalled = last and last['kind'] == 'mine' and last['status'] in ('partial', 'failed', 'rejected')
            if stalled and mission_key and mission_key in last['idempotency_key']:   # THIS mission stalled
                return await self._recover(pilot, state, store, base, last)
        return base   # routine step -> deterministic, no LLM call

    # ------------------------------------------------------ decision point 1
    def _mission_options(self, pilot: str, state: PilotState, store: Store) -> list[dict]:
        parked = store.parked_missions(pilot)
        if any(m['mission_id'] not in parked for m in state.active_missions):
            return []
        skip = store.completed_templates(pilot) | {m.get('template_id') for m in state.active_missions}
        return [m for m in MISSION_CATALOG if m['poi'] and m['template_id'] not in skip
                and (self.rule.trading or m.get('kind') != 'sell')]

    @staticmethod
    def _describe(s: dict, state: PilotState, intel: dict | None = None) -> str:
        if s.get('kind') == 'sell':
            return (f"sell {s['qty']} units of anything on the exchange at {s['station']} (stock: cargo now holds "
                    f"{sum(state.cargo.values())} units; more from mining any ore at {s['poi']}), reward {s['reward']} cr; "
                    "also gives the required genuine market sale")
        out = (f"mine {s['qty']} {s['ore']} at {s['poi']} ({s['system']}), reward {s['reward']} cr; "
               f"cargo already holds {state.cargo.get(s['ore'], 0)}")
        if seen := (intel or {}).get((s['poi'], s['ore'])):
            out += (f"; last reading of that deposit: remaining {seen['remaining']}, our last task there got "
                    f"{seen['yield']} {s['ore']} in {seen['cycles']} cycles")
        return out

    async def _choose_mission(self, pilot: str, state: PilotState, store: Store, base: Decision) -> Decision:
        specs = self._mission_options(pilot, state, store)
        intel = store.deposit_intel()
        options = {s['template_id']: self._describe(s, state, intel) for s in specs}
        options['stop'] = 'take no new mission for this pilot'
        try:
            choice, reason = await self._ask('Pick the next mission for this pilot.', state, options)
        except LLMUnavailable as e:
            return self._fallback(base, str(e))
        if choice == 'stop':
            return Decision(None, f'LLM: stop — {reason}', 'llm', base.inputs)
        spec = next(s for s in specs if s['template_id'] == choice)
        why = f'LLM chose {choice}: {reason}'
        return Decision(self.rule.accept_task(pilot, spec, store, why), why, 'llm', base.inputs)

    # ------------------------------------------------------ decision point 2
    async def _recover(self, pilot: str, state: PilotState, store: Store, base: Decision, last: dict) -> Decision:
        mission = next(m for m in state.active_missions if m['mission_id'] in base.task.idempotency_key)
        spec = self.rule.by_template[mission['template_id']]
        options = {'retry_here': f"keep mining {spec['ore']} at {spec['poi']} ({spec['system']})"}
        for system, poi in spec.get('alt_pois', []):
            options[f'move:{system}:{poi}'] = f"mine {spec['ore']} at {poi} in {system}" + (
                ' (requires a jump)' if system != state.system_id else '')
        held = {m.get('template_id') for m in state.active_missions}
        if any(o['template_id'] not in held for o in
               self._mission_options(pilot, state.model_copy(update={'active_missions': []}), store)):
            options['park'] = ('leave this mission active (no penalty, can finish later) and take a different '
                               'mission now')
        options['pause'] = 'stop this pilot for now'
        situation = (f"Last mining task for {mission['template_id']} ended '{last['status']}' "
                     f"({last['error_code']}: {(last['error_message'] or '')[:160]}). Progress {mission.get('progress')}. "
                     'Decide how to recover.')
        try:
            choice, reason = await self._ask(situation, state, options)
        except LLMUnavailable as e:
            return self._fallback(base, str(e))
        why = f'LLM recovery {choice}: {reason}'
        if choice == 'pause':
            return Decision(None, why, 'llm', base.inputs)
        if choice == 'park':
            store.park_mission(pilot, mission['mission_id'], mission.get('template_id'))
            record('coordinator.mission_parked', agent='coordinator',
                   data={'pilot': pilot, 'mission_id': mission['mission_id'], 'reason': reason})
            nxt = await self.decide(pilot, state, store)        # re-plan without the parked mission
            nxt.rationale = f'{why} -> {nxt.rationale}'
            if nxt.task:
                nxt.task.rationale = nxt.rationale
            return nxt
        if choice.startswith('move:'):
            _, system, poi = choice.split(':', 2)
            return Decision(self.rule.mine_task(pilot, mission, spec, store, why, system, poi), why, 'llm', base.inputs)
        base.task.rationale = why
        return Decision(base.task, why, 'llm', base.inputs)

    # ------------------------------------------------------------- plumbing
    def _fallback(self, base: Decision, why: str) -> Decision:
        record('llm.fallback', agent='coordinator', data={'reason': why[:300]})
        base.rationale = f'{base.rationale} [rule fallback: {why[:120]}]'
        base.planner = 'rule-fallback'
        if base.task:
            base.task.rationale = base.rationale
        return base

    async def _ask(self, situation: str, state: PilotState, options: dict[str, str]) -> tuple[str, str]:
        user = json.dumps({'situation': situation, 'pilot_state': state_summary(state),
                           'options': [{'id': k, 'what': v} for k, v in options.items()]}, ensure_ascii=False)
        if self._complete == self._groq_complete and not os.environ.get('GROQ_API_KEY'):
            raise LLMUnavailable('GROQ_API_KEY not set')   # don't burn a budget slot on a call that can't work
        reservation = await self._reserve()
        t0 = time.monotonic()
        try:
            text, tokens_in, tokens_out = await self._complete(
                [{'role': 'system', 'content': SYSTEM_PROMPT}, {'role': 'user', 'content': user}])
        except Exception as e:
            budget.complete(reservation, 0, 0, ok=False, db_path=self.budget_db)
            raise LLMUnavailable(f'LLM call failed: {type(e).__name__}: {str(e)[:150]}') from e
        budget.complete(reservation, tokens_in, tokens_out, db_path=self.budget_db)

        choice, reason = self._parse(text)
        record('llm.decision', agent='coordinator',
               data={'model': self.model, 'situation': situation, 'options': list(options), 'choice': choice,
                     'reason': reason, 'usage_in': tokens_in, 'usage_out': tokens_out,   # 'token' keys get scrubbed
                     'seconds': round(time.monotonic() - t0, 2), 'valid': choice in options})
        if choice not in options:
            raise LLMUnavailable(f'LLM picked an invalid option {choice!r}')
        return choice, reason

    @staticmethod
    def _parse(text: str) -> tuple[str, str]:
        m = re.search(r'\{.*\}', text or '', re.S)
        try:
            obj = json.loads(m.group(0)) if m else {}
        except ValueError:
            obj = {}
        return str(obj.get('choice', '')).strip(), str(obj.get('reason', '')).strip()[:240]

    async def _reserve(self) -> int:
        """Reserve one request in the shared budget. Waits out the 2-per-minute limit; gives up on hard caps."""
        deadline = time.monotonic() + self.max_wait
        while True:
            try:
                return budget.reserve(self.model, db_path=self.budget_db)
            except RuntimeError:
                db = budget.connection(self.budget_db)
                used = budget.usage(db)
                db.close()
                if used['requests'] >= budget.CAP_REQUESTS or used['tokens'] >= budget.CAP_TOKENS:
                    raise LLMUnavailable(f'LLM budget exhausted: {used}')
                if time.monotonic() > deadline:
                    raise LLMUnavailable(f'LLM rate limit: no slot within {self.max_wait:.0f}s')
                await asyncio.sleep(5)

    async def _groq_complete(self, messages: list[dict]) -> tuple[str, int, int]:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=os.environ['GROQ_API_KEY'])
        resp = await client.chat.completions.create(model=self.model, messages=messages, temperature=0.2,
                                                    reasoning_effort='low', max_completion_tokens=500)
        use = resp.usage
        return resp.choices[0].message.content or '', use.prompt_tokens, use.completion_tokens
