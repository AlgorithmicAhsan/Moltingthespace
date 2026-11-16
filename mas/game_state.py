"""Turn SpaceMolt replies into a PilotState (mas/contracts.py).

The game answers in two shapes:
  - query actions (get_status, get_poi, get_system, get_active_missions, view_market, find_route)
    return TEXT with tab-separated tables;
  - state-changing actions (mine, travel, jump, dock, sell, ...) return structured JSON with
    `ship`, `cargo`, `location` and sometimes `player` blocks.
Both are parsed here so workers never plan from guesses. All parsers are tolerant: a field we
cannot read stays None instead of raising.

observe(mcp) runs the four read-only queries (no rate limit) and returns a fresh PilotState.
"""
from __future__ import annotations

import re
from typing import Any

from mas.contracts import PilotState


def slug(name: str) -> str:
    """'Copper Ore' -> 'copper_ore'; 'Market Participation: Selling' -> 'market_participation_selling'."""
    return re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')


def _int(s: str | None) -> int | None:
    if s is None:
        return None
    s = s.replace(',', '').strip()
    return int(s) if re.fullmatch(r'-?\d+', s) else None


def _table(text: str, header_start: str) -> list[dict[str, str]]:
    """Rows of the tab-separated table whose header line starts with `header_start`."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(header_start) and '\t' in line:
            cols = line.split('\t')
            rows = []
            for row in lines[i + 1:]:
                if '\t' not in row:
                    break
                rows.append(dict(zip(cols, row.split('\t'))))
            return rows
    return []


# --------------------------------------------------------------- text queries
def parse_status(text: str, state: PilotState | None = None) -> PilotState:
    """get_status: credits, fuel, cargo totals and items, docked station."""
    s = state or PilotState()
    if m := re.search(r'\|\s*([\d,]+)cr\s*\|', text):
        s.credits = _int(m.group(1))
    if m := re.search(r'Fuel:\s*(\d+)/(\d+)', text):
        s.fuel, s.fuel_max = int(m.group(1)), int(m.group(2))
    if m := re.search(r'Cargo:\s*(\d+)/(\d+)', text):
        s.cargo_used, s.cargo_capacity = int(m.group(1)), int(m.group(2))
    m = re.search(r'^Docked at:\s*(\S+)', text, re.M)
    s.docked_at = m.group(1) if m else None
    s.cargo = {slug(r['item']): _int(r.get('qty')) or 0 for r in _table(text, 'item\tqty')}
    return s


def parse_hull(text: str) -> tuple[int, int] | None:
    m = re.search(r'Hull:\s*(\d+)/(\d+)', text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def parse_system(text: str) -> dict[str, Any]:
    """get_system: {'system_id', 'name', 'security', 'pois': [{id,name,type,base}], 'connections': [...]}."""
    out: dict[str, Any] = {'system_id': None, 'name': None, 'security': None, 'pois': [], 'connections': []}
    if m := re.search(r'^System:\s*(.+?)\s*\(([a-z0-9_]+)\)', text, re.M):
        out['name'], out['system_id'] = m.group(1), m.group(2)
    if m := re.search(r'Security:\s*([^\n|]+)', text):
        out['security'] = m.group(1).strip()
    out['pois'] = [{'id': r.get('id'), 'name': r.get('name'), 'type': r.get('type'), 'base': r.get('base') or None}
                   for r in _table(text, 'id\tname\ttype')]
    out['connections'] = [r.get('system_id') for r in _table(text, 'system_id\tname\tdistance')]
    return out


def parse_poi(text: str) -> dict[str, Any]:
    """get_poi: {'poi_id', 'name', 'type', 'station_id', 'resources': [{item_id, richness, remaining, workable}]}."""
    out: dict[str, Any] = {'poi_id': None, 'name': None, 'type': None, 'station_id': None, 'resources': []}
    if m := re.search(r'^POI:\s*(.+?)\s*\(([a-z0-9_]+)\)\s*\|\s*Type:\s*(\S+)', text, re.M):
        out['name'], out['poi_id'], out['type'] = m.group(1), m.group(2), m.group(3)
    if m := re.search(r'^Station:\s*.+?\(([a-z0-9_]+)\)', text, re.M):
        out['station_id'] = m.group(1)
    out['resources'] = [{'item_id': slug(r['resource']), 'richness': _int(r.get('richness')),
                         'remaining': _int(r.get('remaining')), 'workable': r.get('workable') == 'yes'}
                        for r in _table(text, 'resource\trichness')]
    return out


_MISSION_HEAD = re.compile(r'^---\s*(.+?)\s*\[([^\]]+)\]\s*\(([^,)]+)', re.M)
_PROGRESS = re.compile(r'^\s*-\s*(.+?):\s*(\d+)/(\d+)\b[^\n]*$', re.M)   # finished ones end in ' [DONE]'


def parse_active_missions(text: str) -> list[dict[str, Any]]:
    """get_active_missions -> [{"mission_id", "template_id", "title", "type", "progress", "complete", "objectives"}].

    The game shows the mission's title and id; the template id is the slug of the title
    ('Iron Supply Run' -> iron_supply_run), which matches the ids on the mission board."""
    heads = list(_MISSION_HEAD.finditer(text))
    out = []
    for i, h in enumerate(heads):
        body = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        objectives = [{'text': m.group(1), 'have': int(m.group(2)), 'need': int(m.group(3))}
                      for m in _PROGRESS.finditer(body)]
        have, need = sum(o['have'] for o in objectives), sum(o['need'] for o in objectives)
        out.append({'mission_id': h.group(2), 'template_id': slug(h.group(1)), 'title': h.group(1),
                    'type': h.group(3).strip(), 'objectives': objectives,
                    'progress': f'{have}/{need}' if objectives else None,
                    'complete': bool(objectives) and all(o['have'] >= o['need'] for o in objectives)})
    return out


def parse_market_item(text: str) -> dict[str, Any]:
    """view_market(item_id=...) -> {'item_id', 'best_buy', 'best_sell', 'buy_total', 'sell_total', 'bids': [(price, qty)]}.
    `bids` are buy orders (what we can sell into), best first."""
    out: dict[str, Any] = {'item_id': None, 'best_buy': None, 'best_sell': None, 'buy_total': 0, 'sell_total': 0,
                           'bids': []}
    if m := re.search(r'\(([a-z0-9_]+)\)\s*cat=', text):
        out['item_id'] = m.group(1)
    for key in ('best_buy', 'best_sell', 'buy_total', 'sell_total'):
        if m := re.search(rf'\b{key}=([\d,]+)', text):
            out[key] = _int(m.group(1))
    for m in re.finditer(r'^buy\t([\d,]+)cr\t([\d,]+)', text, re.M):
        out['bids'].append((_int(m.group(1)), _int(m.group(2))))
    out['bids'].sort(reverse=True)
    return out


def parse_route(text: str) -> dict[str, Any]:
    """find_route -> {'systems': ['haven', 'market_prime'], 'jumps': 1, 'fuel_total': 1, 'fuel_available': 130}."""
    systems = re.findall(r'^\s*\d+\.\s*.+?\(([a-z0-9_]+)\)\s*$', text, re.M)
    out: dict[str, Any] = {'systems': systems, 'jumps': max(len(systems) - 1, 0), 'fuel_total': None,
                           'fuel_available': None}
    if m := re.search(r'\((\d+)\s+jumps?\)', text):
        out['jumps'] = int(m.group(1))
    if m := re.search(r'([\d,]+)\s+total\s*\(([\d,]+)\s+available\)', text):
        out['fuel_total'], out['fuel_available'] = _int(m.group(1)), _int(m.group(2))
    return out


# ------------------------------------------------------- structured replies
def apply_action_reply(state: PilotState, data: dict) -> PilotState:
    """Update `state` in place from a state-changing action's JSON reply (ship/cargo/location/player)."""
    ship, loc, player = data.get('ship'), data.get('location'), data.get('player')
    if isinstance(ship, dict):
        state.fuel = ship.get('fuel', state.fuel)
        state.fuel_max = ship.get('max_fuel', state.fuel_max)
        state.cargo_used = ship.get('cargo_used', state.cargo_used)
        state.cargo_capacity = ship.get('cargo_capacity', state.cargo_capacity)
    if isinstance(data.get('cargo'), list):
        state.cargo = {c['item_id']: int(c.get('quantity', 0)) for c in data['cargo'] if c.get('item_id')}
    if isinstance(loc, dict):
        state.system_id = loc.get('system_id', state.system_id)
        state.poi_id = loc.get('poi_id', state.poi_id)
        if 'docked_at' in loc:
            state.docked_at = loc.get('docked_at')
    if isinstance(player, dict) and isinstance(player.get('credits'), int):
        state.credits = player['credits']
    return state


def nearby_pirates(data: dict) -> int:
    loc = data.get('location')
    n = loc.get('nearby_pirate_count') if isinstance(loc, dict) else None
    return n if isinstance(n, int) else 0


def hull_of(data: dict) -> tuple[int, int] | None:
    ship = data.get('ship')
    if isinstance(ship, dict) and isinstance(ship.get('hull'), int) and ship.get('max_hull'):
        return ship['hull'], ship['max_hull']
    return None


# ------------------------------------------------------------- full refresh
async def observe(mcp, task_id: str | None = None, prev: PilotState | None = None) -> tuple[PilotState, dict]:
    """Fresh snapshot from four read-only queries. Returns (state, extras) where extras holds
    the parsed system/poi tables and hull, for safety checks and planning.

    get_status is essential (credits, fuel, cargo, docked). The other three are best-effort: live, the
    server answered get_system with an internal error (-32603) every time while we sat at Haven's belt,
    so a failure there keeps the last known value from `prev` (e.g. from the last action reply) and is
    listed in extras['stale'] instead of failing a task whose game actions already happened."""
    async def text(action: str) -> str | None:
        try:
            return (await mcp.call('spacemolt', action, task_id=task_id)).get('text', '')
        except Exception as e:            # MCPError / GameError on a read-only query
            stale.append(f'{action}: {type(e).__name__}: {str(e)[:120]}')
            return None

    stale: list[str] = []
    status = (await mcp.call('spacemolt', 'get_status', task_id=task_id)).get('text', '')
    state = parse_status(status)
    sys_txt, poi_txt, mis_txt = await text('get_system'), await text('get_poi'), await text('get_active_missions')
    system = parse_system(sys_txt) if sys_txt is not None else {'system_id': None, 'pois': [], 'connections': [],
                                                                  'security': None}
    poi = parse_poi(poi_txt) if poi_txt is not None else {'poi_id': None, 'type': None, 'resources': []}
    state.system_id = system['system_id'] or (prev.system_id if prev else None)
    if state.system_id is None and (m := re.match(r'.*\|\s*[\d,]+cr\s*\|\s*(.+)$', status.splitlines()[0] if status else '')):
        state.system_id = slug(m.group(1))       # last resort: system NAME from get_status, slugged
    state.poi_id = poi['poi_id'] or (prev.poi_id if prev else None)
    state.active_missions = parse_active_missions(mis_txt) if mis_txt is not None else (
        prev.active_missions if prev else [])
    return state, {'system': system, 'poi': poi, 'hull': parse_hull(status),
                   'security': system.get('security'), 'stale': stale}
