"""Summarise a run from its coordinator SQLite DB (MAS or baseline) — for the report / comparison.

    python -m scripts.run_summary --db logs/coordinator.sqlite3
    python -m scripts.run_summary --db logs/coordinator.sqlite3 --db logs/baseline.sqlite3   # side by side
    python -m scripts.run_summary --db logs/coordinator.sqlite3 --since 2026-11-19T08:00

Everything is computed from stored TaskResults, i.e. from what the game confirmed. The public
profile pages remain the graded source of truth.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict


def summarise(path: str, since: str | None = None) -> dict:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    q = 'SELECT * FROM tasks' + (' WHERE created_at >= ?' if since else '') + ' ORDER BY created_at'
    rows = db.execute(q, (since,) if since else ()).fetchall()
    pilots: dict[str, dict] = defaultdict(lambda: {
        'tasks': Counter(), 'game_actions': 0, 'failed_actions': 0, 'ore_mined': Counter(), 'units_sold': 0,
        'sale_credits': 0, 'missions_completed': [], 'mission_rewards': 0, 'credits_first': None,
        'credits_last': None, 'systems': [], 'first_task': None, 'last_task': None})
    for r in rows:
        p = pilots[r['pilot']]
        p['tasks'][f"{r['kind']}:{r['status']}"] += 1
        p['first_task'] = p['first_task'] or r['created_at']
        p['last_task'] = r['finished_at'] or r['created_at']
        if not r['result_json']:
            continue
        res = json.loads(r['result_json'])
        if res.get('status') == 'duplicate':
            continue                                  # the game effect was counted the first time
        for a in res.get('actions', []):
            if a['action'] in ('get_status',):
                continue
            p['game_actions'] += 1
            p['failed_actions'] += 0 if a['ok'] else 1
        d = res.get('data', {})
        if r['kind'] == 'mine':
            p['ore_mined'].update(d.get('mined', {}))
        if r['kind'] == 'sell':
            p['units_sold'] += int(d.get('quantity_sold') or 0)
            p['sale_credits'] += int(d.get('total_earned') or 0)
        if r['kind'] == 'complete_mission' and res.get('status') == 'completed':
            p['missions_completed'].append(d.get('template_id'))
            p['mission_rewards'] += int(d.get('reward_credits') or 0)
        st = res.get('state_after') or {}
        if st.get('credits') is not None:
            p['credits_first'] = p['credits_first'] if p['credits_first'] is not None else st['credits']
            p['credits_last'] = st['credits']
        if st.get('system_id') and st['system_id'] not in p['systems']:
            p['systems'].append(st['system_id'])
    decisions = Counter(r[0] for r in db.execute(
        'SELECT planner FROM decisions' + (' WHERE at >= ?' if since else ''), (since,) if since else ()))
    db.close()
    out = {}
    for name, p in pilots.items():
        p['ore_mined_total'] = sum(p['ore_mined'].values())
        p['tasks'], p['ore_mined'] = dict(p['tasks']), dict(p['ore_mined'])
        out[name] = p
    return {'db': path, 'since': since, 'pilots': out, 'decisions_by_planner': dict(decisions)}


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', action='append', required=True)
    ap.add_argument('--since', default=None, help='ISO time; only tasks created after it')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    runs = [summarise(p, a.since) for p in a.db]
    if a.json:
        print(json.dumps(runs, indent=2))
        return
    for run in runs:
        print(f"=== {run['db']}  (decisions: {run['decisions_by_planner']})")
        for name, p in run['pilots'].items():
            print(f"  {name}: credits {p['credits_first']} -> {p['credits_last']} | ore mined {p['ore_mined_total']} "
                  f"{p['ore_mined']} | sold {p['units_sold']} units for {p['sale_credits']} cr | missions "
                  f"{p['missions_completed']} (+{p['mission_rewards']} cr) | systems {p['systems']} | game actions "
                  f"{p['game_actions']} ({p['failed_actions']} refused by game) | {p['first_task']} .. {p['last_task']}")
            print(f"     tasks: {p['tasks']}")


if __name__ == '__main__':
    main()
