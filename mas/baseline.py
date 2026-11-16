"""Single-agent baseline (for the comparison the assignment asks for).

ONE process, ONE agent, no delegation: the deterministic RulePlanner drives the same game code
directly in-process (no A2A services, no LLM). It keeps the coordinator's SQLite memory so its
results can be summarised the same way, but its whole "team" is one loop.

What the multi-agent system adds on top of this, and what the comparison measures:
  - an LLM coordinator that chooses missions / recovery from fresh state (baseline: fixed order);
  - separate mining and trading services over A2A (independent restarts, a worker can be down);
  - recovery across process crashes with worker-side idempotency.

    python -m mas.baseline --pilot <practice-or-scored-pilot> --max-tasks 30
    python -m scripts.run_summary --db logs/baseline.sqlite3 --db logs/coordinator.sqlite3
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from mas.coordinator import Coordinator
from mas.env import load_env, pilots_from_env
from mas.local_transport import LocalWorkerClient
from mas.mining_worker import MiningWorker
from mas.planner import RulePlanner
from mas.store import Store
from mas.trading_worker import TradingWorker


def build(db: str, pilots: list[str], max_tasks: int, mcp_factory=None, worker_db_prefix: str = 'logs/baseline'):
    mining = MiningWorker(f'{worker_db_prefix}_mining_keys.sqlite3', mcp_factory=mcp_factory)
    trading = TradingWorker(f'{worker_db_prefix}_trading_keys.sqlite3', mcp_factory=mcp_factory)
    workers = {'mining': LocalWorkerClient(mining, 'mining'), 'trading': LocalWorkerClient(trading, 'trading')}
    store = Store(db)
    agent = Coordinator(store, RulePlanner(trading=True), workers, pilots, max_tasks=max_tasks,
                        max_attempts=1, retry_wait=0)
    return agent, store, (mining, trading)


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--pilot', action='append', help='default: PILOT_1_USERNAME from .env')
    ap.add_argument('--db', default='logs/baseline.sqlite3')
    ap.add_argument('--max-tasks', type=int, default=30)
    a = ap.parse_args()
    pilots = a.pilot or pilots_from_env()[:1]
    if not pilots:
        ap.error('pass --pilot')
    agent, store, workers = build(a.db, pilots, a.max_tasks)
    try:
        asyncio.run(agent.run())
    finally:
        store.close()
        for w in workers:
            w.store.close()


if __name__ == '__main__':
    main()
