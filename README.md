# Moltingthespace — SpaceMolt Multi-Agent System

Group project for the FAST-NUCES Agentic AI SpaceMolt assignment. **Due Friday 2026-11-20.**
The instructor's starter guide is in [README_START_HERE.md](README_START_HERE.md); this file is **our** status page.
The day-by-day task list is in [TODO.md](TODO.md) — tick items there when you finish them.

---

## Current status (updated 2026-11-17)

| Area | State |
|---|---|
| Environment (`.venv`, pinned requirements) | ✅ working |
| Starter checks: `verify_local`, `preflight`, MCP discovery, A2A demo | ✅ all pass |
| Practice pilot registered (password in Windows Credential Manager) | ✅ |
| **Our MCP client** — `mas/mcp_client.py` | ✅ logs in, validates calls, re-logs-in on expiry, logs with secrets masked |
| First real game actions over MCP (accept mission, undock, travel, mine) | ✅ confirmed by the game |
| A ↔ B contract — `mas/contracts.py` | ✅ |
| Coordinator memory (SQLite) — `mas/store.py` | ✅ tested offline (`python -m tests.test_store`) |
| A2A transport — `mas/a2a_transport.py` (worker server helper + client) | ✅ |
| Coordinator loop + rule planner — `mas/coordinator.py`, `mas/planner.py` | ✅ tested against the stub worker: full plan, crash/restart, missing worker |
| Test stub worker — `mas/stub_worker.py` (no game calls; reference for idempotency) | ✅ |
| Real mining / trading workers (B) | ⬜ |
| LLM planner (A) — `mas/llm_planner.py` | ✅ offline tests + live Groq run vs stub (~570 tokens per decision) |
| Mining / trading workers | ⬜ not started |
| Scored pilots `AI26-Gxx-A` / `AI26-Gxx-B` | ⬜ register only once the full loop works |

---

## Setup (Windows CMD)

```cmd
cd /d <path-to-repo>
py -3.11 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m scripts.verify_local
```

### Your own practice pilot
Each of us uses **our own** practice pilot for testing — never the scored pilots.

```cmd
python examples\pilot_setup.py register --username <your-practice-name> --empire nebula
python examples\pilot_setup.py status --username <your-practice-name>
```
Replace `<your-practice-name>` completely, **including the `< >`** (CMD treats `<` / `>` as file redirection).
The password is stored in Windows Credential Manager; our code reads it from there. Never put it in a file.

### Groq key (LLM)
Set it with **hidden input** (PowerShell), saved for your Windows user so every terminal has it:
```powershell
$k = Read-Host "Groq key" -AsSecureString; [Environment]::SetEnvironmentVariable('GROQ_API_KEY', [Net.NetworkCredential]::new('', $k).Password, 'User')
```
Open a new terminal, then `python -m examples.groq_plan`.
⚠️ `set /p GROQ_API_KEY=...` **echoes the key on screen** — never copy/paste that terminal output anywhere (chat, report, screenshots). If a key is ever exposed, revoke it at console.groq.com/keys.

---

## Running what exists so far

```cmd
:: Read-only look at your pilot's situation (no state changes). Saves raw replies to logs\explore\
python -m mas.explore --pilot <your-practice-name>

:: Coordinator + TEST STUB worker (two terminals). The stub makes NO game calls.
python -m mas.stub_worker --role mining --port 9101
python -m mas.coordinator --pilot test-pilot --mining-url http://127.0.0.1:9101

:: Planner choice: --planner llm (default; Groq decides at decision points, rule fallback)
::                 --planner rule (deterministic baseline)
:: Keep dev LLM usage out of the assessed ledger:
python -m mas.coordinator --pilot test-pilot --planner llm --budget-db logs\budget_dev.sqlite3

:: Offline tests
python -m tests.test_store
python -m tests.test_llm_planner
```

**When does the LLM decide?** Only at real decision points, to stay inside 300 requests / 250k tokens:
1. **Which mission next** (no active mission) — options are built by the rules from known, reachable missions.
2. **How to recover** after a mining task ends partial/failed/rejected — retry here, move to another known belt, or pause.

Routine steps (turn in a finished mission, keep mining an active one) are deterministic. The LLM can only pick an option id the rules offered; anything else, no key, API error or budget exhausted → rule fallback, logged as `rule-fallback`.

**Try the failure cases:**
- Start the stub with `--delay 6`, press Ctrl+C on the coordinator mid-task, start it again → it resumes the unfinished task with the same key and the worker does **not** run it twice.
- Run the coordinator with no worker started → 3 attempts per task with backoff, task abandoned, pilot paused after 3 failures.

## For B: building a real worker
Use the same helper the stub uses — you only write `handle(req) -> TaskResult`:
```python
from mas.a2a_transport import run_worker
from mas.contracts import TaskRequest, TaskResult

async def handle(req: TaskRequest) -> TaskResult:
    ...   # MCP calls via mas.mcp_client, then return a TaskResult

run_worker('mining', 9101, handle, description='Mining worker', skills=[('mine', 'Mine ore at a POI')])
```
Copy the idempotency part of `mas/stub_worker.py` (`IdempotencyLog` + the in-flight check in `handle`).

---

## Code layout

```
mas/                    ← OUR code
  mcp_client.py         shared authenticated MCP client (used by every agent)
  explore.py            read-only exploration script
examples/, scripts/,    ← instructor starter (only two small bug fixes, below)
templates/
logs/                   ← runtime output, NOT committed (events, DBs, raw game replies)
TODO.md                 ← day-by-day task list
```

### Using the MCP client
```python
from mas.mcp_client import SpaceMoltMCP, GameError

async with SpaceMoltMCP(agent='mining') as mcp:
    await mcp.login(username)                       # password comes from Credential Manager
    status = await mcp.call('spacemolt', 'get_status')
    await mcp.call('spacemolt', 'travel', id='commerce_fields', task_id='T-001')
```
- Every call is checked against the game's tool schema **before** it is sent (wrong parameter name/type → `ValidationError`).
- Game rejections raise `GameError` with `.code` and `.message`.
- Expired session → logs in again once and retries.
- Every call is logged to `logs/events.jsonl` with `password`, `session_id`, `token` masked.

### Changes we made to the starter (and why)
| File | Change | Why |
|---|---|---|
| `scripts/verify_local.py` | Skip `.venv`, `.git`, caches when parsing `.py` files | It parsed third-party packages in `.venv`; one starts with a BOM character and crashed the check. |
| `examples/mcp_discover.py` | Print as UTF-8 | Game tool descriptions contain characters like `↔` that crash the Windows console (`UnicodeEncodeError`). |

---

## What we've learned about the game

**How the API behaves**
- 1 tick = **10 seconds**; most actions are limited to one per tick.
- State-changing actions **block until done** and return structured data (undock ≈ 9 s, travel within a system ≈ 40 s, mine ≈ 10 s).
- Query actions (`get_status`, `get_system`, `get_missions`, …) return **text tables**, not JSON → agents must parse text.
- MCP login replies in plain text (`Session ID: …`); the client handles this.

**Economy — missions beat selling ore**
- Selling raw ore on the market pays almost nothing (iron ≈ 4 cr, copper ≈ 6 cr, and no buyers for either at Grand Exchange).
- Starter missions at Grand Exchange (Haven) pay well, at difficulty 1:

| Mission | Task | Reward |
|---|---|---|
| `iron_supply_run` | mine 30 iron ore | 1,500 cr |
| `first_cargo` | mine 15 copper ore | 1,000 cr |
| `copper_requisition` | copper delivery | 1,800 cr |
| `market_participation_selling` | sell 10 units on the exchange (a buyer must fill it) | 1,000 cr |

  → A few of these together cover the grading targets (≥ 2,000 cr earned, ≥ 30 ore, 1 genuine sale) with very little spending.

**⚠️ The Haven belt (`commerce_fields`) is almost mined out**
- Each mine cycle yields **1 unit** of a *randomly chosen* deposit (iron, copper, nickel, silicon, trade crystal).
- Only ~8–10 units of iron and copper are left; in a test, only 1 of 4 cycles hit iron.
- **Next step:** check belts in neighbouring systems (`market_prime` 407 GU, `traders_rest` 514 GU) for richer deposits. A jump there also counts toward "Systems Explored ≥ 2".

---

## Work split

| | Who | Owns |
|---|---|---|
| **A — coordinator side** | Ahsan | coordinator service, LLM planner + budget limits, SQLite task store, restart recovery, missing-worker handling, baseline |
| **B — game side** | teammate | MCP client (`mas/mcp_client.py`), mining worker, trading worker, ship safety checks |
| **Both** | | the contract below, logging, live runs, report |

## The A ↔ B contract — `mas/contracts.py`

This is **the only place the two halves meet**. Build against it; change it only by agreement (bump `CONTRACT_VERSION`).

```
coordinator ──A2A message: TaskRequest JSON──▶ worker
            ◀──A2A artifact: TaskResult JSON── 
```

**TaskRequest** (coordinator → worker): `task_id`, `idempotency_key`, `kind`, `pilot`, `params`, `constraints`, `rationale`.

| `kind` | Worker | `params` |
|---|---|---|
| `observe` | any | – (read-only snapshot) |
| `accept_mission` | mining | `template_id`, `station_id` |
| `mine` | mining | `poi_id`, `system_id`?, `ore_item_id`, `target_quantity` |
| `complete_mission` | mining | `mission_id`, `station_id` |
| `scan_market` | trading | `station_id`, `item_ids` |
| `sell` | trading | `station_id`, `item_id`, `quantity`, `min_price_each` |
| `travel` | trading | `system_id`, `poi_id`? |

`constraints`: `max_game_actions`, `max_credits_spent`, `min_fuel_after`, `allow_jump`, `allow_combat` (always false), `timeout_seconds`.

**TaskResult** (worker → coordinator): `status` (`completed` / `partial` / `failed` / `rejected` / `duplicate`), `summary`, `actions` (each MCP call + the game's confirmation), `state_after` (fresh credits/location/fuel/cargo/missions), `data`, `error` (`code`, `message`, `retryable`).

**Rules for workers (B):**
1. Never report success the game didn't confirm — `confirmations` quote the game.
2. Same `idempotency_key` twice → return the stored result, do **nothing** in the game (no double sale).
3. Stay inside `constraints`; if a step would break one, stop with `status="rejected"`.
4. Always return a fresh `state_after` so the coordinator never plans from stale data.

---

## Rules we follow

- **Never commit secrets**: Groq key, pilot passwords, registration codes, session IDs. `.env` and `logs/` are git-ignored.
- **Practice on practice pilots.** Scored pilots must be fresh; their stats are lifetime counters.
- **Don't invent game results.** If an action fails, log it, re-read game state, and stop unsafe retries.
- If you change starter code, write down **what and why** in the table above.
