"""Read-only exploration of the pilot's situation. Makes NO state-changing calls.

    python -m mas.explore --pilot <username>
    (or set SPACEMOLT_PILOT and omit --pilot)

Saves each raw response to logs/explore/<name>.json and prints a short summary.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mas.mcp_client import GameError, SpaceMoltMCP

OUT = Path('logs/explore')


def save(name: str, data: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f'{name}.json').write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str),
                                      encoding='utf-8')


async def query(mcp: SpaceMoltMCP, name: str, tool: str, action: str, **params) -> dict | None:
    try:
        data = await mcp.call(tool, action, **params)
        save(name, data)
        print(f'[OK]   {name}')
        return data
    except GameError as e:
        print(f'[SKIP] {name}: {e.code}: {e.message[:150]}')
        return None


async def main(pilot: str) -> None:
    async with SpaceMoltMCP(agent='explorer') as mcp:
        print(f'MCP initialized; {len(mcp.schemas)} tools')
        await mcp.login(pilot)
        print('Logged in\n')

        await query(mcp, 'status', 'spacemolt', 'get_status')
        await query(mcp, 'location', 'spacemolt', 'get_location')
        await query(mcp, 'system', 'spacemolt', 'get_system')
        await query(mcp, 'poi', 'spacemolt', 'get_poi')
        await query(mcp, 'ship', 'spacemolt', 'get_ship')
        await query(mcp, 'cargo', 'spacemolt', 'get_cargo')
        await query(mcp, 'guides', 'spacemolt', 'get_guide')
        # Station-only queries; they fail harmlessly if we are not docked.
        await query(mcp, 'base', 'spacemolt', 'get_base')
        await query(mcp, 'missions', 'spacemolt', 'get_missions')
        await query(mcp, 'market', 'spacemolt_market', 'view_market')

    print(f'\nRaw responses saved under {OUT}/')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser()
    p.add_argument('--pilot', default=os.environ.get('SPACEMOLT_PILOT'))
    a = p.parse_args()
    if not a.pilot:
        raise SystemExit('Pass --pilot <username> or set SPACEMOLT_PILOT')
    asyncio.run(main(a.pilot))
