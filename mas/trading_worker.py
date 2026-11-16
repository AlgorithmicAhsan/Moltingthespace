"""Trading / logistics worker (B): an A2A service that reads markets, sells cargo and moves the ship.

    python -m mas.trading_worker --port 9102

Kinds: observe, scan_market, sell, travel (see mas/contracts.py).

Duplicate-sale guard (the one irreversible action here), in three layers:
  1. idempotency_key already done              -> stored result returned, nothing sold (mas/idempotency.py);
  2. same key re-sent while the sale is running -> joins the running sale;
  3. worker crashed mid-sale (key still 'running') -> before selling we saved a checkpoint with the
     cargo count; on resume we compare it with the cargo NOW and only sell what is still missing.
Sales only fill buy orders at or above `min_price_each`: we read the order book first and cap the
quantity to what those bids can absorb, so `sell` can never walk down to a worse price.
"""
from __future__ import annotations

import argparse
import sys

from mas.a2a_transport import run_worker
from mas.contracts import TaskError, TaskKind, TaskStatus
from mas.env import load_env
from mas.game_state import parse_market_item
from mas.game_worker import GameWorker, Outcome, TaskContext


class TradingWorker(GameWorker):
    role = 'trading'

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.handlers.update({TaskKind.SCAN_MARKET: self.scan_market, TaskKind.SELL: self.sell,
                              TaskKind.TRAVEL: self.travel})

    async def _book(self, ctx: TaskContext, item: str) -> dict:
        return parse_market_item((await ctx.query('spacemolt_market', 'view_market', item_id=item)).get('text', ''))

    # ------------------------------------------------------- scan market
    async def scan_market(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Read buy/sell prices for items at a station (docks there; read-only otherwise)."""
        station, items = ctx.req.params['station_id'], ctx.req.params.get('item_ids') or list(ctx.state.cargo)
        await ctx.goto(station, dock=True)
        prices = {}
        for item in items:
            b = await self._book(ctx, item)
            prices[item] = {k: b[k] for k in ('best_buy', 'best_sell', 'buy_total', 'sell_total')}
            prices[item]['bids'] = b['bids'][:5]
        best = max(prices.items(), key=lambda kv: kv[1]['best_buy'] or 0, default=(None, {}))
        return Outcome(TaskStatus.COMPLETED,
                       f'Market at {station}: ' + ', '.join(f"{k} bid {v['best_buy']}" for k, v in prices.items()),
                       {'station_id': station, 'prices': prices, 'best_bid_item': best[0]})

    # -------------------------------------------------------------- sell
    async def sell(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Sell cargo into existing buy orders at a station, never below min_price_each."""
        p = ctx.req.params
        item, qty, station = p['item_id'], int(p['quantity']), p['station_id']
        min_price = int(p.get('min_price_each', 1))
        have = ctx.state.cargo.get(item, 0)
        cp = (resumed or {}).get('checkpoint') or {}

        already = 0
        if cp.get('step') == 'sell':
            # Crashed mid-sale earlier: whatever left the hold since the checkpoint was sold.
            already = max(0, int(cp['cargo_before']) - have)
            if already >= qty:
                return Outcome(TaskStatus.COMPLETED, f'Sale of {qty} {item} already happened before the restart '
                                                     f'(cargo {cp["cargo_before"]} -> {have}); nothing sold again',
                               {'item_id': item, 'quantity_sold': already, 'reconciled': True})
        want = qty - already
        if have <= 0:
            return Outcome(TaskStatus.REJECTED, f'no {item} in cargo', {'cargo': ctx.state.cargo},
                           TaskError(code='not_in_cargo', message=item))

        await ctx.goto(station, dock=True)
        book = await self._book(ctx, item)
        absorbable = sum(q for price, q in book['bids'] if price >= min_price)
        n = min(want, have, absorbable)
        ctx.partial_data = {'item_id': item, 'best_buy': book['best_buy'], 'bids': book['bids'][:5]}
        if n <= 0:
            return Outcome(TaskStatus.REJECTED, f'no buy orders for {item} at >= {min_price} cr at {station} '
                                                f'(best bid {book["best_buy"]})', ctx.partial_data,
                           TaskError(code='no_buyers', message=f'best_buy={book["best_buy"]}'))

        if not cp:
            ctx.checkpoint({'step': 'sell', 'cargo_before': have, 'item_id': item, 'quantity': qty,
                            'credits_before': ctx.state.credits})
        reply = await ctx.act('spacemolt', 'sell', id=item, quantity=n)
        d = reply.get('details', {}) if isinstance(reply.get('details'), dict) else {}
        sold = int(d.get('quantity_sold') or 0)
        earned = int(d.get('total_earned') or 0)
        data = {**ctx.partial_data, 'quantity_sold': sold + already, 'total_earned': earned,
                'fills': d.get('fills', []), 'avg_price': round(earned / sold, 1) if sold else None,
                'station_id': station}
        line = f"Sold {sold} {item} at {station} for {earned} cr" + (f' (+{already} before restart)' if already else '')
        if sold + already >= qty:
            return Outcome(TaskStatus.COMPLETED, line, data)
        if sold == 0:
            return Outcome(TaskStatus.FAILED, f'{line}; game filled nothing', data,
                           TaskError(code='unfilled', message=str(d)[:200]))
        return Outcome(TaskStatus.PARTIAL, f'{line} of {qty} requested (buyers/cargo ran out)', data,
                       TaskError(code='partial_fill', message=f'{sold + already}/{qty}'))

    # ------------------------------------------------------------ travel
    async def travel(self, ctx: TaskContext, resumed: dict | None) -> Outcome:
        """Move to a system and optionally a POI or station (docks if the target is a station)."""
        p = ctx.req.params
        system, poi = p.get('system_id'), p.get('poi_id')
        if system and system != ctx.state.system_id:
            await ctx.goto(system, is_system=True)
        if poi:
            await ctx.goto(poi)
            await ctx.try_refresh()
            poi_info = ctx.extras.get('poi', {})
            if p.get('dock', poi_info.get('type') == 'station') and not ctx.state.docked_at:
                await ctx.act('spacemolt', 'dock')
        s = ctx.state
        return Outcome(TaskStatus.COMPLETED, f'Now at {s.system_id}/{s.docked_at or s.poi_id} (fuel {s.fuel}/{s.fuel_max})',
                       {'system_id': s.system_id, 'poi_id': s.poi_id, 'docked_at': s.docked_at})


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=9102)
    ap.add_argument('--db', default='logs/worker_trading.sqlite3', help='idempotency DB (survives restarts)')
    a = ap.parse_args()
    w = TradingWorker(a.db)
    run_worker('trading', a.port, w.handle, description='SpaceMolt trading/logistics worker: markets, sales, travel',
               skills=w.skills())


if __name__ == '__main__':
    main()
