"""Parser tests on replies captured from the live game (2026-11-17, practice pilot; other players' rows trimmed).
Run: python -m tests.test_game_state"""
from mas.contracts import PilotState
from mas.game_state import (apply_action_reply, parse_active_missions, parse_market_item, parse_poi, parse_route,
                            parse_status, parse_system)

STATUS = """Sobi-Practice-1 [nebula] | 250cr | Market Prime
Ship: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1
Fuel: 128/130 | Cargo: 3/110 | CPU: 4/13 | Power: 10/26
Personnel: crew 1 fit + 0 injured / 1 (minimum 1) | marines 0 fit + 0 injured / 0 | efficiency 100% | operational speed 1.00
Security: High Security (active police patrols)
Connections: cargo_lanes, gold_run, haven
Nearby players (6):
name\tship\tfaction\tcombat\tstatus
Modules (2):
id\ttype\tslot\tsize\tstats
Cargo (3 items):
item\tqty\tsize
Copper Ore\t1\t1
Trade Crystal\t1\t1
Silicon Ore\t1\t1
Skills (4):
skill\tlevel\txp\tnext_level
navigation\t0\t4\t60
"""
STATUS_DOCKED = """Sobi-Practice-1 [nebula] | 1,250cr | Haven
Ship: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1
Fuel: 130/130 | Cargo: 0/110 | CPU: 4/13 | Power: 10/26
Docked at: grand_exchange_station
Security: Maximum Security (empire capital)
"""
SYSTEM = """System: Haven (haven) | Empire: nebula | Security: Maximum Security (empire capital)
Haven is the commercial heart of the Federation.
POIs (7):
id\tname\ttype\tclass\tbase\tbase_type
haven_star\tHaven Star\tsun\tG5V\t\t
grand_exchange\tGrand Exchange\tstation\t\tGrand Exchange Station\tstation
commerce_fields\tCommerce Fields\tasteroid_belt\tmetallic\t\t
Connections (2):
system_id\tname\tdistance
market_prime\tMarket Prime\t407 GU
traders_rest\tTrader's Rest\t514 GU
"""
POI = """POI: Commerce Fields (commerce_fields) | Type: asteroid_belt (metallic)
Metallic rock thick with iron, copper, nickel, and silicon.
Resources (5):
resource\trichness\tremaining\tsupports_power\tworkable
Iron Ore\t75\t0\t0\tyes
Copper Ore\t65\t0\t0\tyes
Trade Crystal\t20\t24\t1\tyes
"""
POI_STATION = """POI: Grand Exchange (grand_exchange) | Type: station
The largest market in the known galaxy.
Station: Grand Exchange Station (grand_exchange_station)
Services: crafting, market, missions, refuel, repair, storage
Fuel: 15 cr/unit (10 fuel + 5 empire tax)
"""
MISSIONS = """Fixer network: debt 0cr; allowance 2,500cr; exposure 0cr; available 2,500cr.
Active missions (1/5):
--- Iron Supply Run [a0054413e6987fbdf008d8a8790bab1d] (mining, difficulty 1) ---
The station needs a steady supply of iron ore to maintain its infrastructure. Mine some and bring it back.
Objectives:
  - Mine 30 units of Iron Ore: 0/30
Rewards: 1,500cr, +15 mining XP, +20 piloting XP for flying the route
Expires in: 17279 ticks
"""
MISSIONS_DONE = """Fixer network: debt 0cr; allowance 2,500cr; exposure 0cr; available 2,500cr.
Active missions (1/5):
--- Copper Requisition [9bc5a245dc2663276550985e24eeeb45] (mining, difficulty 1) ---
Copper ore is essential for electronics manufacturing. Mine a batch for the station workshops.
Progress: 100%
Objectives:
  - Mine 25 units of Copper Ore: 25/25 [DONE]
Rewards: 1,800cr, +15 mining XP, +20 piloting XP for flying the route
Expires in: 17127 ticks
"""
MARKET = """Exchange at Grand Exchange Station (1 items):
Iron Ore (iron_ore) cat=ore best_sell=5cr best_buy=3cr spread=2cr sell_total=45445 buy_total=8193
side\tprice\tqty\tsource
sell\t5cr\t43893\tplayer
sell\t5,000cr\t1\tplayer
side\tprice\tqty\tsource
buy\t3cr\t8193\tstation

current_tick=2422142 (pass as 'since' to view_market for the next diff)
"""
ROUTE = """Route to market_prime (1 jumps):
  1. Haven (haven)
  2. Market Prime (market_prime)
Fuel: 1/jump, 1 total (130 available)"""
MINE_REPLY = {'cargo': [{'item_id': 'copper_ore', 'quantity': 1}, {'item_id': 'trade_crystal', 'quantity': 1}],
              'details': {'kind': 'yield', 'quantity': 1, 'resource_id': 'trade_crystal', 'remaining': 16},
              'location': {'docked_at': None, 'poi_id': 'commerce_fields', 'system_id': 'haven'},
              'ship': {'cargo_capacity': 110, 'cargo_used': 2, 'fuel': 129, 'max_fuel': 130, 'hull': 95}}


def main() -> None:
    s = parse_status(STATUS)
    assert (s.credits, s.fuel, s.fuel_max, s.cargo_used, s.cargo_capacity, s.docked_at) == (250, 128, 130, 3, 110, None)
    assert s.cargo == {'copper_ore': 1, 'trade_crystal': 1, 'silicon_ore': 1}, s.cargo
    d = parse_status(STATUS_DOCKED)
    assert d.credits == 1250 and d.docked_at == 'grand_exchange_station' and d.cargo == {}
    print('[PASS] get_status: credits (with thousands separator), fuel, cargo items, docked station')

    sy = parse_system(SYSTEM)
    assert sy['system_id'] == 'haven' and sy['connections'] == ['market_prime', 'traders_rest']
    assert {p['id'] for p in sy['pois']} == {'haven_star', 'grand_exchange', 'commerce_fields'}
    assert sy['security'].startswith('Maximum Security')
    print('[PASS] get_system: id, POIs, connections, security')

    p = parse_poi(POI)
    assert p['poi_id'] == 'commerce_fields' and p['type'] == 'asteroid_belt'
    assert p['resources'][2] == {'item_id': 'trade_crystal', 'richness': 20, 'remaining': 24, 'workable': True}
    ps = parse_poi(POI_STATION)
    assert ps['poi_id'] == 'grand_exchange' and ps['station_id'] == 'grand_exchange_station' and ps['resources'] == []
    print('[PASS] get_poi: belt deposits and station base id')

    m = parse_active_missions(MISSIONS)
    assert m == [{'mission_id': 'a0054413e6987fbdf008d8a8790bab1d', 'template_id': 'iron_supply_run',
                  'title': 'Iron Supply Run', 'type': 'mining',
                  'objectives': [{'text': 'Mine 30 units of Iron Ore', 'have': 0, 'need': 30}],
                  'progress': '0/30', 'complete': False}], m
    assert parse_active_missions('Fixer network: ...\nNo active missions.') == []
    done = parse_active_missions(MISSIONS_DONE)[0]
    assert done['progress'] == '25/25' and done['complete'] and done['template_id'] == 'copper_requisition', done
    print('[PASS] get_active_missions: id, template id from title, progress, complete flag')

    mk = parse_market_item(MARKET)
    assert mk['item_id'] == 'iron_ore' and mk['best_buy'] == 3 and mk['bids'] == [(3, 8193)] and mk['buy_total'] == 8193
    print('[PASS] view_market: bids (what we can sell into) separated from asks')

    r = parse_route(ROUTE)
    assert r == {'systems': ['haven', 'market_prime'], 'jumps': 1, 'fuel_total': 1, 'fuel_available': 130}
    print('[PASS] find_route: systems, jumps, fuel')

    st = apply_action_reply(PilotState(credits=250, docked_at='x'), MINE_REPLY)
    assert st.docked_at is None and st.poi_id == 'commerce_fields' and st.cargo['trade_crystal'] == 1 and st.fuel == 129
    print('[PASS] structured action reply updates location/cargo/fuel')
    print('GAME STATE PARSER TESTS PASS')


if __name__ == '__main__':
    main()
