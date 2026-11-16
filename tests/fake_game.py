"""A small in-memory SpaceMolt for offline worker tests. NOT the real game.

Replies copy the shapes we captured from the live MCP server (2026-11-17):
queries return text tables, state-changing actions return JSON with ship/cargo/location/player.
"""
from __future__ import annotations

from mas.mcp_client import GameError

SYSTEMS = {
    'haven': {'name': 'Haven', 'security': 'Maximum Security (empire capital)', 'connections': ['market_prime'],
              'pois': [('grand_exchange', 'Grand Exchange', 'station', 'grand_exchange_station'),
                       ('commerce_fields', 'Commerce Fields', 'asteroid_belt', None)]},
    'market_prime': {'name': 'Market Prime', 'security': 'High Security (active police patrols)',
                     'connections': ['haven'],
                     'pois': [('market_prime_exchange', 'Market Prime Exchange', 'station', 'market_prime_exchange'),
                              ('prime_belt', 'Prime Belt', 'asteroid_belt', None)]},
}
TEMPLATES = {'iron_supply_run': ('Iron Supply Run', 'iron_ore', 30, 1500),
             'first_cargo': ('First Cargo', 'copper_ore', 15, 1000),
             'market_participation_selling': ('Market Participation: Selling', None, 10, 1000)}


def title(item: str) -> str:
    return item.replace('_', ' ').title()


class FakeGame:
    def __init__(self):
        self.system, self.poi, self.docked = 'haven', 'grand_exchange', 'grand_exchange_station'
        self.credits, self.fuel, self.hull = 250, 130, 95
        self.cargo: dict[str, int] = {}
        self.capacity = 110
        self.deposits = {'commerce_fields': {'iron_ore': 40, 'copper_ore': 40},
                         'prime_belt': {'iron_ore': 100}}
        self.bids = {'grand_exchange_station': {'iron_ore': [(3, 1000)], 'copper_ore': [(6, 4), (2, 100)]},
                     'market_prime_exchange': {'iron_ore': [(4, 50)]}}
        self.missions: list[dict] = []
        self.pirates = 0
        self.calls: list[tuple[str, str, dict]] = []
        self.crash_after: str | None = None      # simulate a connection drop AFTER the game executed this action
        self.broken_queries: set[str] = set()    # queries that answer with a server error (seen live: get_system)
        self.fail_logins = 0                     # next N logins fail with a server error (seen live)
        self.mine_server_errors = 0              # next N `mine` calls fail with MCPError -32603 (seen live)
        self.break_queries_after: str | None = None   # after this action, get_status starts failing (seen live)
        self.passwords = {'pilot-a', 'pilot-b'}
        self._n = 0

    # ----------------------------------------------------------- helpers
    def poi_of_station(self, base: str) -> tuple[str, str] | None:
        for sid, s in SYSTEMS.items():
            for pid, _, _, b in s['pois']:
                if b == base:
                    return sid, pid
        return None

    def system_of(self, target: str) -> str | None:
        if target in SYSTEMS:
            return target
        for sid, s in SYSTEMS.items():
            for pid, _, _, b in s['pois']:
                if target in (pid, b):
                    return sid
        return None

    def reply(self, details: dict) -> dict:
        used = sum(self.cargo.values())
        return {'details': details,
                'cargo': [{'item_id': k, 'item_name': title(k), 'quantity': v, 'size': 1} for k, v in self.cargo.items()],
                'ship': {'fuel': self.fuel, 'max_fuel': 130, 'cargo_used': used, 'cargo_capacity': self.capacity,
                         'hull': self.hull, 'max_hull': 95},
                'location': {'system_id': self.system, 'poi_id': self.poi, 'docked_at': self.docked,
                             'security_status': SYSTEMS[self.system]['security'], 'nearby_pirate_count': self.pirates},
                'player': {'credits': self.credits}}

    def err(self, action: str, code: str, msg: str):
        raise GameError('spacemolt', action, code, msg)

    # ----------------------------------------------------------- queries
    def text(self, action: str, p: dict) -> str:
        s = SYSTEMS[self.system]
        if action == 'get_status':
            used = sum(self.cargo.values())
            lines = [f'pilot [nebula] | {self.credits}cr | {s["name"]}',
                     f'Ship: Prospect (prospect) | Hull: {self.hull}/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1',
                     f'Fuel: {self.fuel}/130 | Cargo: {used}/{self.capacity} | CPU: 4/13 | Power: 10/26']
            if self.docked:
                lines.append(f'Docked at: {self.docked}')
            lines.append(f'Security: {s["security"]}')
            if self.cargo:
                lines += [f'Cargo ({len(self.cargo)} items):', 'item\tqty\tsize'] + \
                         [f'{title(k)}\t{v}\t1' for k, v in self.cargo.items()]
            return '\n'.join(lines) + '\nSkills (1):\nskill\tlevel\nmining\t0\n'
        if action == 'get_system':
            rows = '\n'.join(f'{pid}\t{n}\t{t}\t\t{(b or "")}\t' for pid, n, t, b in s['pois'])
            return (f'System: {s["name"]} ({self.system}) | Empire: nebula | Security: {s["security"]}\nDesc\n'
                    f'POIs ({len(s["pois"])}):\nid\tname\ttype\tclass\tbase\tbase_type\n{rows}\n'
                    'Connections (1):\nsystem_id\tname\tdistance\n' +
                    '\n'.join(f'{c}\t{c}\t400 GU' for c in s['connections']) + '\n')
        if action == 'get_poi':
            pid, name, typ, base = next(x for x in s['pois'] if x[0] == self.poi)
            out = f'POI: {name} ({pid}) | Type: {typ}\nSome description.\n'
            if base:
                out += f'Station: {name} Station ({base})\nServices: market, missions\n'
            if pid in self.deposits:
                out += f'Resources ({len(self.deposits[pid])}):\nresource\trichness\tremaining\tsupports_power\tworkable\n'
                out += '\n'.join(f'{title(k)}\t50\t{v}\t0\tyes' for k, v in self.deposits[pid].items()) + '\n'
            return out
        if action == 'get_active_missions':
            if not self.missions:
                return 'Fixer network: debt 0cr.\nNo active missions.'
            out = f'Fixer network: debt 0cr.\nActive missions ({len(self.missions)}/5):\n'
            for m in self.missions:
                t, ore, need, reward = TEMPLATES[m['template_id']]
                obj = f'Mine {need} units of {title(ore)}' if ore else f'Sell {need} units of any item on the exchange'
                out += (f'--- {t} [{m["mission_id"]}] (mining, difficulty 1) ---\nBlurb.\nObjectives:\n'
                        f'  - {obj}: {m["have"]}/{need}\nRewards: {reward:,}cr\nExpires in: 100 ticks\n\n')
            return out
        if action == 'find_route':
            dest = self.system_of(p['id'])
            if dest is None:
                self.err(action, 'not_found', 'unknown destination')
            path = [self.system] if dest == self.system else [self.system, dest]
            return (f'Route to {p["id"]} ({len(path) - 1} jumps):\n' +
                    '\n'.join(f'  {i + 1}. {SYSTEMS[x]["name"]} ({x})' for i, x in enumerate(path)) +
                    f'\nFuel: 1/jump, {len(path) - 1} total ({self.fuel} available)')
        if action == 'view_market':
            if not self.docked:
                self.err(action, 'not_docked', 'Must be docked')
            item = p['item_id']
            bids = self.bids.get(self.docked, {}).get(item, [])
            best = max((b[0] for b in bids), default=None)
            return (f'Exchange at X (1 items):\n{title(item)} ({item}) cat=ore ' +
                    (f'best_buy={best}cr ' if best else '') + f'buy_total={sum(q for _, q in bids)}\n'
                    'side\tprice\tqty\tsource\n' + '\n'.join(f'buy\t{pr}cr\t{q}\tstation' for pr, q in bids) + '\n')
        raise AssertionError(f'fake game has no query {action}')

    # ----------------------------------------------------------- actions
    def act(self, action: str, p: dict) -> dict:
        if action == 'undock':
            if not self.docked:
                self.err(action, 'not_docked', 'You are not docked')
            self.docked = None
            return self.reply({'action': 'undock'})
        if action == 'dock':
            base = next((b for pid, _, _, b in SYSTEMS[self.system]['pois'] if pid == self.poi), None)
            if not base:
                self.err(action, 'no_base', 'No station here')
            self.docked = base
            return self.reply({'action': 'dock', 'base': base})
        if action == 'jump':
            if self.docked:
                self.err(action, 'docked', 'Undock first')
            self.system, self.poi, self.fuel = p['id'], SYSTEMS[p['id']]['pois'][0][0], self.fuel - 1
            return self.reply({'action': 'arrived'})
        if action == 'travel':
            if self.docked:
                self.err(action, 'docked', 'Undock first')
            target = p['id']
            st = self.poi_of_station(target)
            pid = st[1] if st else target
            if pid not in [x[0] for x in SYSTEMS[self.system]['pois']]:
                self.err(action, 'invalid_poi', 'not in this system')
            self.poi, self.fuel = pid, self.fuel - 1
            return self.reply({'action': 'arrived'})
        if action == 'mine':
            dep = self.deposits.get(self.poi)
            if not dep:
                self.err(action, 'no_resources', 'Nothing to mine here')
            avail = [k for k, v in dep.items() if v > 0]
            if not avail:
                self.err(action, 'depleted', 'Resources depleted')
            self._n += 1
            ore = avail[self._n % len(avail)]
            dep[ore] -= 1
            self.cargo[ore] = self.cargo.get(ore, 0) + 1
            for m in self.missions:
                if TEMPLATES[m['template_id']][1] == ore:
                    m['have'] += 1
            return self.reply({'kind': 'yield', 'quantity': 1, 'resource_id': ore, 'remaining': dep[ore]})
        if action == 'sell':
            if not self.docked:
                self.err(action, 'not_docked', 'Must be docked')
            item, q = p['id'], int(p['quantity'])
            if self.cargo.get(item, 0) < q:
                self.err(action, 'insufficient', 'not enough in cargo')
            sold = earned = 0
            fills = []
            for i, (price, avail) in enumerate(sorted(self.bids[self.docked].get(item, []), reverse=True)):
                take = min(avail, q - sold)
                if take <= 0:
                    break
                sold, earned = sold + take, earned + take * price
                fills.append({'price_each': price, 'quantity': take})
            self.cargo[item] -= sold
            if not self.cargo[item]:
                del self.cargo[item]
            self.credits += earned
            for m in self.missions:
                if m['template_id'] == 'market_participation_selling':
                    m['have'] += sold
            return self.reply({'action': 'sell', 'quantity_sold': sold, 'total_earned': earned, 'fills': fills,
                               'message': f'Sold {sold}x {title(item)} for {earned} credits.'})
        if action == 'accept_mission':
            if not self.docked:
                self.err(action, 'not_docked', 'Must be docked')
            self._n += 1
            m = {'mission_id': f'm{self._n:04d}', 'template_id': p['id'], 'have': 0}
            self.missions.append(m)
            return self.reply({'mission_id': m['mission_id'], 'template_id': p['id'], 'title': TEMPLATES[p['id']][0]})
        if action == 'complete_mission':
            m = next((x for x in self.missions if x['mission_id'] == p['id']), None)
            if not m:
                self.err(action, 'mission_not_found', 'no such mission')
            t, _, need, reward = TEMPLATES[m['template_id']]
            if m['have'] < need:
                self.err(action, 'mission_incomplete', 'objectives not met')
            self.missions.remove(m)
            self.credits += reward
            return self.reply({'message': f'Mission complete: {t}. +{reward}cr'})
        raise AssertionError(f'fake game has no action {action}')


class FakeMCP:
    """Stands in for mas.mcp_client.SpaceMoltMCP."""

    def __init__(self, game: FakeGame):
        self.game = game

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def login(self, username: str) -> dict:
        if self.game.fail_logins:
            self.game.fail_logins -= 1
            raise RuntimeError('MCPError(-32603, Server returned an error response)')
        if username not in self.game.passwords:
            raise RuntimeError('No password in Windows Credential Manager for this pilot')
        return {'text': 'Session ID: fake'}

    async def call(self, tool: str, action: str, *, task_id=None, **params) -> dict:
        g = self.game
        g.calls.append((tool, action, params))
        if action in g.broken_queries:
            raise RuntimeError(f'MCPError(-32603) on {action}')
        if action.startswith('get_') or action in ('find_route', 'view_market'):
            return {'text': g.text(action, params)}
        if action == 'mine' and g.mine_server_errors:
            g.mine_server_errors -= 1
            from mcp.shared.exceptions import MCPError
            raise MCPError(-32603, 'Server returned an error response', None)
        out = g.act(action, params)
        if g.break_queries_after == action:
            g.break_queries_after, g.broken_queries = None, {'get_status'}
        if g.crash_after == action:
            g.crash_after = None
            raise ConnectionError(f'connection dropped after {action}')
        return out
