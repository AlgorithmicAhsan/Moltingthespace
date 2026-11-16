"""The A <-> B contract: what the coordinator sends to workers, and what workers send back.

This is the ONLY interface between the coordinator side (A) and the game side (B).
Change it only by agreement, and bump CONTRACT_VERSION when you do.

Transport (same as the starter A2A demo):
  coordinator --A2A message, one text part = TaskRequest JSON-->  worker
  worker      --A2A artifact,  one text part = TaskResult JSON-->  coordinator
  A2A task state: COMPLETED when the worker produced a TaskResult (even status="failed"),
                  FAILED only when the worker crashed and could not produce one.

Rules both sides follow:
  1. Workers never report success the game did not confirm. `confirmations` must quote the game.
  2. `idempotency_key` is unique per intended game effect. A worker that receives a key it has
     already completed returns the stored result and does NOTHING in the game (no double sale).
     If the key is still RUNNING (re-sent after a coordinator restart), wait for that run and
     return its result — never start a second run. See mas/stub_worker.py for a reference.
     A result always echoes the request's task_id and idempotency_key.
  3. Workers stay inside `constraints`; if a step would break one, stop and return status="rejected".
  4. Every result carries a fresh `state_after`, so the coordinator never plans from stale data.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

CONTRACT_VERSION = '1.0'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Task kinds. Each says which worker handles it and what goes in `params`.
# ---------------------------------------------------------------------------
class TaskKind(str, Enum):
    # --- any worker ---
    OBSERVE = 'observe'
    """Read-only snapshot of the pilot. params: {}  -> fills state_after only."""

    # --- mining worker ---
    ACCEPT_MISSION = 'accept_mission'
    """params: {"template_id": "iron_supply_run", "station_id": "grand_exchange_station"}
    Worker travels/docks at station_id if needed, then accepts. data -> {"mission_id", "template_id"}"""

    MINE = 'mine'
    """Go to a POI and mine until a target is met or a limit is hit, then stop.
    params: {"poi_id": "commerce_fields",
             "system_id": "haven",            # optional; jump there first if different
             "ore_item_id": "iron_ore",       # what we want (other ores may also land in cargo)
             "target_quantity": 30}           # stop when cargo holds this much of ore_item_id
    """

    COMPLETE_MISSION = 'complete_mission'
    """params: {"mission_id": "<id from accept result>", "station_id": "grand_exchange_station"}
    Worker travels/docks at station_id if needed, then turns the mission in.
    data -> {"mission_id", "template_id", "reward_credits"}"""

    # --- trading worker ---
    SCAN_MARKET = 'scan_market'
    """Read-only. params: {"station_id": "...", "item_ids": ["iron_ore", ...]}  -> prices in data."""

    SELL = 'sell'
    """params: {"station_id": "...", "item_id": "...", "quantity": 10, "min_price_each": 1}
    Sells to existing buy orders on the station exchange; never below min_price_each."""

    TRAVEL = 'travel'
    """params: {"system_id": "market_prime", "poi_id": "..."}  (poi optional; dock if it's a station)"""


WORKER_FOR_KIND: dict[TaskKind, str] = {
    TaskKind.OBSERVE: 'any',
    TaskKind.ACCEPT_MISSION: 'mining',
    TaskKind.MINE: 'mining',
    TaskKind.COMPLETE_MISSION: 'mining',
    TaskKind.SCAN_MARKET: 'trading',
    TaskKind.SELL: 'trading',
    TaskKind.TRAVEL: 'trading',
}


# ---------------------------------------------------------------------------
# Coordinator -> worker
# ---------------------------------------------------------------------------
class Constraints(BaseModel):
    max_game_actions: int = 40        # state-changing MCP calls this task may make
    max_credits_spent: int = 0        # 0 = no buying/refuel spending allowed
    min_fuel_after: int = 30          # never leave the pilot with less fuel than this
    allow_jump: bool = False          # inter-system jumps cost fuel and distance (graded!)
    allow_combat: bool = False        # always False for this project
    timeout_seconds: int = 900        # worker gives up and reports status="failed" after this


class TaskRequest(BaseModel):
    contract_version: str = CONTRACT_VERSION
    task_id: str = Field(default_factory=lambda: f'T-{uuid.uuid4().hex[:10]}')
    idempotency_key: str = Field(default_factory=lambda: uuid.uuid4().hex)
    kind: TaskKind
    pilot: str                        # which pilot to act as (worker logs in with keyring)
    params: dict[str, Any] = Field(default_factory=dict)
    constraints: Constraints = Field(default_factory=Constraints)
    issued_by: str = 'coordinator'
    issued_at: str = Field(default_factory=_now)
    rationale: str = ''               # one or two sentences: WHY the coordinator chose this

    def to_text(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_text(cls, text: str) -> 'TaskRequest':
        return cls.model_validate_json(text)


# ---------------------------------------------------------------------------
# Worker -> coordinator
# ---------------------------------------------------------------------------
class TaskStatus(str, Enum):
    COMPLETED = 'completed'     # goal met, confirmed by the game
    PARTIAL = 'partial'         # some progress (e.g. mined 12/30) then hit a limit; see error
    FAILED = 'failed'           # nothing useful happened; see error
    REJECTED = 'rejected'       # refused before acting (bad params, would break a constraint)
    DUPLICATE = 'duplicate'     # idempotency_key already done; stored result returned, no action


class ActionRecord(BaseModel):
    tool: str                   # e.g. "spacemolt"
    action: str                 # e.g. "mine"
    args: dict[str, Any] = Field(default_factory=dict)   # sanitized: no session_id/password
    ok: bool
    confirmation: str = ''      # short quote of what the game said (e.g. "+1 iron_ore, remaining 7")
    at: str = Field(default_factory=_now)


class PilotState(BaseModel):
    """Fresh snapshot after the task. Fill what you can; None = unknown."""
    credits: int | None = None
    system_id: str | None = None
    poi_id: str | None = None
    docked_at: str | None = None
    fuel: int | None = None
    fuel_max: int | None = None
    cargo_used: int | None = None
    cargo_capacity: int | None = None
    cargo: dict[str, int] = Field(default_factory=dict)          # item_id -> quantity
    active_missions: list[dict[str, Any]] = Field(default_factory=list)
    # each: {"mission_id", "template_id", "progress": "1/30", "complete": bool}
    observed_at: str = Field(default_factory=_now)


class TaskError(BaseModel):
    code: str                   # game error code, or our own: "constraint", "timeout", "depleted", ...
    message: str
    retryable: bool = False     # True only if retrying the SAME task could succeed (e.g. timeout)


class TaskResult(BaseModel):
    contract_version: str = CONTRACT_VERSION
    task_id: str
    idempotency_key: str
    worker: str                 # "mining" / "trading"
    pilot: str
    status: TaskStatus
    summary: str = ''           # one line for logs/demo, e.g. "Mined 30/30 iron_ore at commerce_fields"
    actions: list[ActionRecord] = Field(default_factory=list)
    state_after: PilotState | None = None
    data: dict[str, Any] = Field(default_factory=dict)   # kind-specific output (e.g. mission_id, prices)
    error: TaskError | None = None
    started_at: str = ''
    finished_at: str = Field(default_factory=_now)

    def to_text(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_text(cls, text: str) -> 'TaskResult':
        return cls.model_validate_json(text)
