"""Shared machinery for the real game workers (mining_worker.py, trading_worker.py).

Per task:
  idempotency check (mas/idempotency.py) -> log in over MCP -> FRESH observation -> the kind's handler
  -> fresh observation again for `state_after` -> TaskResult.

TaskContext gives handlers three things:
  ctx.act(...)    one state-changing game call: allow-listed, counted against max_game_actions,
                  bounded by the task deadline, recorded with the game's own confirmation text;
  ctx.query(...)  a read-only query (not counted, not rate limited by the game);
  ctx.goto(...)   route + jumps + travel + dock, with fuel/hull/constraint checks before each move.

Workers never report what the game did not confirm: every ActionRecord quotes the reply, and the
final `state_after` is re-read from the game, not computed.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from mas.contracts import (ActionRecord, PilotState, TaskError, TaskKind, TaskRequest, TaskResult, TaskStatus,
                           WORKER_FOR_KIND, _now)
from mas.game_state import apply_action_reply, hull_of, nearby_pirates, observe, parse_route
from mas.idempotency import IdempotencyStore, IdempotentRunner
from mas.mcp_client import GameError, SpaceMoltMCP, ValidationError
from mas.safety import (STATE_CHANGING, SafetyError, check_allowed, check_danger, check_fuel, check_hull)
from scripts.evidence import record

SESSION_ATTEMPTS = 3      # MCP session setup is retried only while no game action has succeeded
RATE_LIMIT_CODES = ('rate_limited', 'cooldown', 'action_pending', 'busy', 'too_fast')


class ActionLimit(SafetyError):
    """The task used all of constraints.max_game_actions."""


@dataclass
class Outcome:
    status: TaskStatus
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    error: TaskError | None = None


def _confirmation(action: str, data: dict) -> str:
    """A short quote of what the game said, for ActionRecord.confirmation."""
    d = data.get('details') if isinstance(data.get('details'), dict) else {}
    if msg := (d.get('message') or data.get('message')):
        return str(msg)[:200]
    loc = data.get('location') if isinstance(data.get('location'), dict) else {}
    if action == 'mine' and d.get('kind') == 'yield':
        return f"+{d.get('quantity')} {d.get('resource_id')} (deposit remaining {d.get('remaining')})"
    if action in ('travel', 'jump', 'undock'):
        return f"{d.get('action', action)}: system={loc.get('system_id')} poi={loc.get('poi_id')}"
    if action == 'dock':
        return f"docked at {loc.get('docked_at')} ({d.get('base', '')})"
    if 'text' in data:
        return str(data['text'])[:200]
    return f'{action} ok'


class TaskContext:
    def __init__(self, req: TaskRequest, mcp, store: IdempotencyStore, role: str):
        self.req, self.mcp, self.store, self.role = req, mcp, store, role
        self.c = req.constraints
        self.state = PilotState()
        self.extras: dict[str, Any] = {}
        self.partial_data: dict[str, Any] = {}   # handlers fill this as they go; kept if interrupted
        self.actions: list[ActionRecord] = []
        self.deadline = time.monotonic() + req.constraints.timeout_seconds

    # ------------------------------------------------------------ game calls
    @property
    def actions_used(self) -> int:
        return sum(1 for a in self.actions if a.action in STATE_CHANGING)

    async def query(self, tool: str, action: str, **params) -> dict:
        check_allowed(tool, action)
        return await self.mcp.call(tool, action, task_id=self.req.task_id, **params)

    async def act(self, tool: str, action: str, **params) -> dict:
        check_allowed(tool, action)
        if self.actions_used >= self.c.max_game_actions:
            raise ActionLimit('action_limit', f'max_game_actions={self.c.max_game_actions} reached')
        if time.monotonic() > self.deadline:
            raise asyncio.TimeoutError()
        args = {k: v for k, v in params.items() if v is not None}
        for attempt in range(3):
            try:
                data = await self.mcp.call(tool, action, task_id=self.req.task_id, **args)
                break
            except GameError as e:
                if any(c in e.code for c in RATE_LIMIT_CODES) and attempt < 2:
                    await asyncio.sleep(10)          # one tick; the game allows one action per tick
                    continue
                self.actions.append(ActionRecord(tool=tool, action=action, args=args, ok=False,
                                                 confirmation=f'{e.code}: {e.message}'[:200]))
                raise
        apply_action_reply(self.state, data)
        if (h := hull_of(data)) is not None:
            self.extras['hull'] = h
        self.extras['pirates'] = nearby_pirates(data)
        if isinstance(data.get('location'), dict) and data['location'].get('security_status'):
            self.extras['security'] = data['location']['security_status']
        self.actions.append(ActionRecord(tool=tool, action=action, args=args, ok=True,
                                         confirmation=_confirmation(action, data)))
        return data

    async def refresh(self) -> PilotState:
        self.state, extras = await observe(self.mcp, self.req.task_id, prev=self.state)
        if extras.get('stale'):
            record('worker.stale_query', agent=self.role, task_id=self.req.task_id, data={'failed': extras['stale']})
        self.extras.update(extras)
        return self.state

    async def try_refresh(self) -> bool:
        """Mid-task refresh that must not kill the task: action replies already keep ship/cargo/location
        current, so a server error here (seen live at Haven's belt) is logged and skipped."""
        try:
            await self.refresh()
            return True
        except Exception as e:
            record('worker.refresh_skipped', agent=self.role, task_id=self.req.task_id, data={'error': repr(e)[:200]})
            return False

    def checkpoint(self, data: dict) -> None:
        """Save what a resumed run needs to verify, BEFORE an irreversible step."""
        self.store.checkpoint(self.req.idempotency_key, data)

    # ------------------------------------------------------------ navigation
    def at(self, target: str) -> bool:
        return target in (self.state.poi_id, self.state.docked_at)

    async def goto(self, target: str, dock: bool = False, is_system: bool = False) -> None:
        """Move to a system / POI / station (base id), docking if asked. Refuses moves that break constraints."""
        s = self.state
        if (is_system and s.system_id == target) or (not is_system and self.at(target)):
            if dock and not s.docked_at:
                await self.act('spacemolt', 'dock')
            return

        route = parse_route((await self.query('spacemolt', 'find_route', id=target)).get('text', ''))
        dest_system = route['systems'][-1] if route['systems'] else s.system_id
        if dest_system and dest_system != s.system_id:
            hops = route['systems'][1:] or [dest_system]
            if not self.c.allow_jump:
                raise SafetyError('constraint', f'{target} is in {dest_system} ({len(hops)} jump(s)) '
                                                f'but constraints.allow_jump is false')
            check_fuel(s, route['fuel_total'] or len(hops), self.c, f'{len(hops)} jump(s) to {dest_system}')
            check_hull(self.extras.get('hull'), 'jump')
            if s.docked_at:
                await self.act('spacemolt', 'undock')
            for hop in hops:
                await self.act('spacemolt', 'jump', id=hop)
        if is_system:
            return

        if not self.at(target):
            check_hull(self.extras.get('hull'), 'travel')
            check_fuel(s, 2, self.c, f'travel to {target}')
            if s.docked_at:
                await self.act('spacemolt', 'undock')
            try:
                await self.act('spacemolt', 'travel', id=target)
            except GameError as e:
                if 'already' not in f'{e.code} {e.message}'.lower():
                    raise
        if dock and not s.docked_at:
            await self.act('spacemolt', 'dock')

    async def undock_if_docked(self) -> None:
        if self.state.docked_at:
            check_hull(self.extras.get('hull'), 'undock')
            await self.act('spacemolt', 'undock')

    def check_danger(self) -> None:
        check_danger(self.extras.get('pirates', 0), self.extras.get('security'))


Handler = Callable[[TaskContext, dict | None], Awaitable[Outcome]]
McpFactory = Callable[[str], Any]


class PilotSession:
    """One long-lived, logged-in MCP session for one pilot, reused across tasks.

    Why: a new session + login per task got us HTTP 429 / MCP -32603 from the game server. And the MCP
    transport is an anyio context that must be closed in the SAME asyncio task that opened it, while A2A
    requests arrive on different tasks - so a dedicated owner task opens it, holds it, and closes it."""

    def __init__(self, factory: McpFactory, agent: str, pilot: str):
        self.factory, self.agent, self.pilot = factory, agent, pilot
        self.mcp = None
        self._ready, self._closing = asyncio.Event(), asyncio.Event()
        self._error: BaseException | None = None
        self._owner: asyncio.Task | None = None

    async def start(self):
        self._owner = asyncio.create_task(self._hold())
        await self._ready.wait()
        if self._error is not None:
            raise self._error
        return self.mcp

    async def _hold(self) -> None:
        try:
            async with self.factory(self.agent) as mcp:
                await mcp.login(self.pilot)
                self.mcp = mcp
                self._ready.set()
                await self._closing.wait()
        except BaseException as e:      # noqa: BLE001 - handed to start() or dropped on close
            self._error = e
        finally:
            self._ready.set()

    async def close(self) -> None:
        self._closing.set()
        if self._owner:
            try:
                await asyncio.wait_for(asyncio.shield(self._owner), timeout=15)
            except Exception:
                pass


class GameWorker:
    """Subclasses set `role` and fill `handlers` {TaskKind: async (ctx, resumed) -> Outcome}."""
    role = 'worker'

    def __init__(self, db: str | None = None, mcp_factory: McpFactory | None = None):
        self.store = IdempotencyStore(db or f'logs/worker_{self.role}.sqlite3')
        self.runner = IdempotentRunner(self.store, self._execute)
        self.mcp_factory = mcp_factory or (lambda agent: SpaceMoltMCP(agent=agent))
        self.locks: dict[str, asyncio.Lock] = {}
        self.sessions: dict[str, PilotSession] = {}
        self.handlers: dict[TaskKind, Handler] = {TaskKind.OBSERVE: self.observe}

    async def _mcp_for(self, pilot: str):
        sess = self.sessions.get(pilot)
        if sess is None or sess.mcp is None or sess._error is not None:
            sess = PilotSession(self.mcp_factory, self.role, pilot)
            self.sessions[pilot] = sess
            try:
                await sess.start()
            except BaseException:
                self.sessions.pop(pilot, None)
                raise
            record('worker.session_opened', agent=self.role, data={'pilot': pilot})
        return sess.mcp

    async def _drop_session(self, pilot: str) -> None:
        if (sess := self.sessions.pop(pilot, None)) is not None:
            await sess.close()

    async def handle(self, req: TaskRequest) -> TaskResult:
        return await self.runner.handle(req)

    def skills(self) -> list[tuple[str, str]]:
        return [(k.value, (h.__doc__ or k.value).strip().splitlines()[0]) for k, h in self.handlers.items()]

    # ------------------------------------------------------------------ core
    async def _execute(self, req: TaskRequest, resumed: dict | None) -> TaskResult:
        result = TaskResult(task_id=req.task_id, idempotency_key=req.idempotency_key, worker=self.role,
                            pilot=req.pilot, status=TaskStatus.FAILED, started_at=_now())
        handler = self.handlers.get(req.kind)
        if handler is None or WORKER_FOR_KIND[req.kind] not in ('any', self.role):
            return self._finish(result, Outcome(TaskStatus.REJECTED, f'{req.kind.value} is not a {self.role} task',
                                                error=TaskError(code='wrong_worker', message=req.kind.value)))
        if req.constraints.allow_combat:
            return self._finish(result, Outcome(TaskStatus.REJECTED, 'combat is never allowed',
                                                error=TaskError(code='constraint', message='allow_combat=true')))
        if resumed:
            record('worker.resume', agent=self.role, task_id=req.task_id,
                   data={'idempotency_key': req.idempotency_key, 'checkpoint': resumed.get('checkpoint')})

        lock = self.locks.setdefault(req.pilot, asyncio.Lock())
        async with lock:                      # one game action stream per pilot
            for attempt in range(1, SESSION_ATTEMPTS + 1):
                ctx, outcome = await self._session(req, handler, resumed, result)
                nothing_done = ctx is None or not any(a.ok for a in ctx.actions)
                if outcome.error and outcome.error.code == 'connection' and nothing_done and attempt < SESSION_ATTEMPTS:
                    # Session setup / a query failed before the game changed anything: safe to start over.
                    record('worker.session_retry', agent=self.role, task_id=req.task_id,
                           data={'attempt': attempt, 'error': outcome.error.message[:200]})
                    await asyncio.sleep(5 * attempt)
                    # If the handler saved a checkpoint before an irreversible step (e.g. the sale went through
                    # and only the reply was lost), the retry must reconcile from it, never repeat the step.
                    resumed = self.store.running(req.idempotency_key) or resumed
                    continue
                break
            result.actions = ctx.actions if ctx else []
        return self._finish(result, outcome)

    async def _session(self, req: TaskRequest, handler: Handler, resumed: dict | None,
                       result: TaskResult) -> tuple['TaskContext | None', Outcome]:
        """One MCP session: login -> fresh state -> handler -> fresh state_after."""
        ctx, outcome = None, None
        try:
            # Pooled per pilot (PilotSession); dropped below on connection errors.
            mcp = await self._mcp_for(req.pilot)
            ctx = TaskContext(req, mcp, self.store, self.role)
            await ctx.refresh()
            try:
                remaining = max(ctx.deadline - time.monotonic(), 1)
                outcome = await asyncio.wait_for(handler(ctx, resumed), timeout=remaining)
            except asyncio.TimeoutError:
                outcome = self._stopped(ctx, 'timeout', f'timeout_seconds={req.constraints.timeout_seconds}'
                                                        ' reached', retryable=True)
            except ActionLimit as e:
                outcome = self._stopped(ctx, e.code, e.message)
            except SafetyError as e:
                outcome = self._stopped(ctx, e.code, e.message)
            except GameError as e:
                outcome = self._stopped(ctx, e.code, f'{e.action}: {e.message}')
            except ValidationError as e:
                outcome = Outcome(TaskStatus.REJECTED, f'blocked by schema check: {e}',
                                  error=TaskError(code='validation', message=str(e)[:300]))
            try:
                await ctx.refresh()   # contract rule 4: always a fresh state_after
            except Exception as e:     # keep the outcome; state comes from the last game replies
                record('worker.refresh_failed', agent=self.role, task_id=req.task_id,
                       data={'error': repr(e)[:200]})
            result.state_after = ctx.state
        except Exception as e:   # login/connection problems before the handler finished
            if ctx is not None and outcome is not None:
                result.state_after = ctx.state
            elif ctx is None and 'Credential Manager' in str(e):
                outcome = Outcome(TaskStatus.REJECTED, 'no stored password for this pilot',
                                  error=TaskError(code='no_credentials', message=str(e)[:300]))
            else:
                record('worker.exception', agent=self.role, task_id=req.task_id, data={'error': repr(e)[:300]})
                await self._drop_session(req.pilot)        # next attempt opens a fresh session
                outcome = Outcome(TaskStatus.FAILED, f'connection/game session error: {type(e).__name__}',
                                  ctx.partial_data if ctx else {},
                                  TaskError(code='connection', message=repr(e)[:300], retryable=True))
        return ctx, outcome

    def _stopped(self, ctx: TaskContext, code: str, message: str, retryable: bool = False) -> Outcome:
        """A handler was interrupted: partial if the game confirmed any action, else rejected/failed."""
        did = ctx.actions_used > 0 and any(a.ok for a in ctx.actions)
        refused_before_acting = code in ('constraint', 'fuel_low', 'hull_low', 'danger', 'blocked_action') and not did
        status = TaskStatus.PARTIAL if did else (TaskStatus.REJECTED if refused_before_acting else TaskStatus.FAILED)
        data = dict(ctx.partial_data)
        got = {k: v for k, v in (data.get('mined') or {}).items() if v}
        extra = f" after mining {sum(got.values())} ({', '.join(f'{k}x{v}' for k, v in got.items())})" if got else ''
        return Outcome(status, f'stopped: {code}: {message}{extra}'[:300], data,
                       TaskError(code=code, message=message[:300], retryable=retryable))

    def _finish(self, result: TaskResult, outcome: Outcome) -> TaskResult:
        result.status, result.summary, result.error = outcome.status, outcome.summary, outcome.error
        result.data.update(outcome.data)
        result.finished_at = _now()
        record('worker.result', agent=self.role, task_id=result.task_id,
               data={'status': result.status.value, 'summary': result.summary,
                     'actions': len(result.actions), 'error': result.error.model_dump() if result.error else None})
        return result

    # ------------------------------------------------------------ shared kinds
    async def observe(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Read-only snapshot of the pilot (no game actions)."""
        s = ctx.state
        return Outcome(TaskStatus.COMPLETED,
                       f'Observed {ctx.req.pilot}: {s.credits} cr, {s.system_id}/{s.docked_at or s.poi_id}, '
                       f'fuel {s.fuel}/{s.fuel_max}, cargo {s.cargo_used}/{s.cargo_capacity}, '
                       f'{len(s.active_missions)} active mission(s)',
                       {'poi': ctx.extras.get('poi'), 'security': ctx.extras.get('security')})
