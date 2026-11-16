"""Build the submission's cleaned logs + LLM usage summary, and refuse if a secret is found.

    python -m scripts.clean_logs                       # -> submission/logs/
    python -m scripts.clean_logs --since 2026-11-19    # only events from the assessed runs

Writes:
  submission/logs/events_clean.jsonl  every event, re-scrubbed, with bulky raw game text trimmed
  submission/logs/llm_usage.json      requests/tokens per ledger (dev vs assessed) + each LLM decision
  submission/logs/run_summary.json    per-pilot outcomes from the coordinator DBs (scripts/run_summary.py)
Secret check: the Groq key and pilot passwords (from .env / Credential Manager, never printed) and
generic patterns (gsk_..., session ids, password=...) must not appear in anything written.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import keyring

from mas.env import load_env, pilots_from_env
from mas.mcp_client import VAULT
from scripts.evidence import scrub
from scripts.run_summary import summarise

OUT = Path('submission/logs')
PATTERNS = [re.compile(r'gsk_[A-Za-z0-9_-]{15,}'), re.compile(r'Session ID:\s*[A-Za-z0-9_-]{8,}'),
            re.compile(r'"(password|session_id|registration_code|token)"\s*:\s*"(?!\*\*\*|\[REDACTED)[^"]+"')]
# Deliberately fake values used by the starter's own redaction self-test (scripts/self_test.py).
TEST_FAKES = {'gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345'}


def pattern_hits(text: str) -> list[str]:
    return [p.pattern[:30] for p in PATTERNS for m in p.finditer(text) if m.group(0) not in TEST_FAKES]


def known_secrets(pilots: list[str]) -> list[str]:
    out = [os.environ.get('GROQ_API_KEY', '')]
    for p in pilots:
        try:
            out.append(keyring.get_password(VAULT, p) or '')
        except Exception:
            pass
    return [s for s in out if len(s) >= 8]


def trim(obj, limit: int = 600):
    if isinstance(obj, dict):
        return {k: trim(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [trim(v, limit) for v in obj[:50]]
    if isinstance(obj, str) and len(obj) > limit:
        return obj[:limit] + f'... [{len(obj) - limit} chars trimmed]'
    return obj


def ledger(path: str) -> dict | None:
    if not Path(path).exists():
        return None
    db = sqlite3.connect(path)
    r = db.execute("SELECT COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), MIN(t), MAX(t) "
                   "FROM usage WHERE status IN ('ok','failed','reserved')").fetchone()
    by = dict(db.execute('SELECT status, COUNT(*) FROM usage GROUP BY status').fetchall())
    db.close()
    return {'requests': r[0], 'input_tokens': r[1], 'output_tokens': r[2], 'total_tokens': r[1] + r[2],
            'by_status': by, 'caps': {'requests': 300, 'tokens': 250000, 'per_minute': 2}}


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--events', default='logs/events.jsonl')
    ap.add_argument('--since', default=None, help='ISO date/time; keep only events at or after it')
    ap.add_argument('--db', action='append', default=None, help='coordinator DB(s) to summarise')
    ap.add_argument('--pilot', action='append', default=None, help='pilots whose passwords must not appear')
    a = ap.parse_args()
    pilots = (a.pilot or []) + pilots_from_env()
    OUT.mkdir(parents=True, exist_ok=True)

    events, decisions = [], []
    for line in Path(a.events).read_text(encoding='utf-8').splitlines() if Path(a.events).exists() else []:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if a.since and e.get('time_utc', '') < a.since:
            continue
        e = trim(scrub(e))
        events.append(e)
        if e.get('event') == 'llm.decision':
            decisions.append({'time_utc': e['time_utc'], **{k: e['data'].get(k) for k in
                              ('model', 'situation', 'options', 'choice', 'reason', 'usage_in', 'usage_out', 'valid')}})
    (OUT / 'events_clean.jsonl').write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in events) + '\n',
                                            encoding='utf-8')
    usage = {'assessed_ledger (logs/budget.sqlite3)': ledger('logs/budget.sqlite3'),
             'development_ledger (logs/budget_dev.sqlite3)': ledger('logs/budget_dev.sqlite3'),
             'llm_decisions_in_events': decisions}
    (OUT / 'llm_usage.json').write_text(json.dumps(usage, indent=2, ensure_ascii=False), encoding='utf-8')
    dbs = a.db or [p for p in ('logs/coordinator.sqlite3', 'logs/baseline.sqlite3') if Path(p).exists()]
    (OUT / 'run_summary.json').write_text(json.dumps([summarise(d, a.since) for d in dbs], indent=2), encoding='utf-8')

    secrets, leaks = known_secrets(pilots), []
    for f in OUT.iterdir():
        text = f.read_text(encoding='utf-8')
        leaks += [f'{f.name}: known secret #{i}' for i, s in enumerate(secrets) if s in text]
        leaks += [f'{f.name}: pattern {h}' for h in pattern_hits(text)]
    if leaks:
        for f in OUT.iterdir():
            f.unlink()
        raise SystemExit('SECRET FOUND - outputs deleted:\n  ' + '\n  '.join(leaks))
    print(f'[PASS] {len(events)} events, {len(decisions)} LLM decisions, {len(dbs)} run DB(s) -> {OUT}/ '
          f'(checked against {len(secrets)} known secret(s) + patterns: none found)')


if __name__ == '__main__':
    main()
