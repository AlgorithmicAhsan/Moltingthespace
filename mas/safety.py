"""Ship safety checks, applied by workers BEFORE each risky game action.

Rules (any failure -> the step is refused with SafetyError, the task ends 'rejected' or 'partial'):
  - no combat, ever: only actions on ALLOWED_ACTIONS may be sent (attack/hunt/scan/... are not on it);
  - fuel: a jump or travel must leave at least constraints.min_fuel_after in the tank;
  - hull: do not undock / travel / jump / mine below HULL_MIN_FRACTION of max hull;
  - cargo: stop mining when the hold is full (mining would waste the cycle);
  - danger: pirates at our POI outside high-security space -> stop and leave, do not fight.
"""
from __future__ import annotations

from mas.contracts import Constraints, PilotState

HULL_MIN_FRACTION = 0.5

# Every (tool, action) a worker may send. Anything else is blocked locally, so a bug or a bad
# planner output can never start combat or spend credits on something unplanned.
ALLOWED_ACTIONS = {
    ('spacemolt', a) for a in (
        'get_status', 'get_state', 'get_player', 'get_location', 'get_system', 'get_poi', 'get_ship', 'get_cargo',
        'get_nearby', 'get_queue', 'get_missions', 'get_active_missions', 'find_route', 'get_map', 'inspect',
        'travel', 'jump', 'dock', 'undock', 'mine', 'sell', 'refuel', 'accept_mission', 'complete_mission')
} | {('spacemolt_market', 'view_market'), ('spacemolt_market', 'view_orders')}

STATE_CHANGING = {'travel', 'jump', 'dock', 'undock', 'mine', 'sell', 'refuel', 'accept_mission',
                  'complete_mission'}


class SafetyError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code, self.message = code, message


def check_allowed(tool: str, action: str) -> None:
    if (tool, action) not in ALLOWED_ACTIONS:
        raise SafetyError('blocked_action', f'{tool}.{action} is not on the worker allow-list (no combat).')


def check_hull(hull: tuple[int, int] | None, doing: str) -> None:
    if hull and hull[1] and hull[0] < hull[1] * HULL_MIN_FRACTION:
        raise SafetyError('hull_low', f'Hull {hull[0]}/{hull[1]} below {HULL_MIN_FRACTION:.0%}; refusing to {doing}.')


def check_fuel(state: PilotState, cost: int, c: Constraints, doing: str) -> None:
    if state.fuel is None:
        return
    if state.fuel - cost < c.min_fuel_after:
        raise SafetyError('fuel_low', f'{doing} needs ~{cost} fuel; have {state.fuel}, must keep '
                                      f'{c.min_fuel_after} (constraints.min_fuel_after).')


def cargo_full(state: PilotState) -> bool:
    return (state.cargo_used is not None and state.cargo_capacity is not None
            and state.cargo_capacity > 0 and state.cargo_used >= state.cargo_capacity)


def check_danger(pirates: int, security: str | None) -> None:
    high = security and ('maximum' in security.lower() or 'high' in security.lower())
    if pirates > 0 and not high:
        raise SafetyError('danger', f'{pirates} pirate(s) at this POI in {security or "unknown"} space; '
                                    'leaving instead of fighting.')
