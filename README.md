# Moltingthespace — SpaceMolt Multi-Agent System

Group project for the FAST-NUCES Agentic AI SpaceMolt assignment. **Due Friday 2026-11-20.**

| Group ID | Scored pilot 1 | Scored pilot 2 | Empire |
|---|---|---|---|
| **TeamSpirit** | [`TeamSpirit-P1-A`](https://spacemolt.com/player/TeamSpirit-P1-A) | [`TeamSpirit-P2-A`](https://spacemolt.com/player/TeamSpirit-P2-A) | nebula |

(Group ID chosen by the group, as the instructor allowed; both pilot usernames carry it.)

The instructor's starter guide is in [README_START_HERE.md](README_START_HERE.md); this file is **our** status page.
Day-by-day task list: [TODO.md](TODO.md). **How to run: [USAGE.md](USAGE.md).** Architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
([PNG](docs/architecture.png)). **Report: [docs/REPORT.md](docs/REPORT.md).**

---

## Current status (updated 2026-11-20)

| Area | State |
|---|---|
| Environment (`.venv`, pinned requirements), starter checks | ✅ |
| MCP client `mas/mcp_client.py` — keyring login, schema validation, re-login, game error codes, safe read retry | ✅ |
| A ↔ B contract `mas/contracts.py`, A2A transport `mas/a2a_transport.py` | ✅ |
| Coordinator + SQLite memory + restart recovery (`mas/coordinator.py`, `mas/store.py`) | ✅ |
| Rule planner (baseline + fallback) and LLM planner with budget limits | ✅ |
| **Mining worker** `mas/mining_worker.py` — accept / mine / turn in | ✅ live on a practice pilot |
| **Trading worker** `mas/trading_worker.py` — scan market / sell / travel | ✅ offline; live sale confirmed by probe |
| Worker idempotency + duplicate-sale guard `mas/idempotency.py` | ✅ incl. crash after the sale |
| Ship safety checks `mas/safety.py` (allow-list = no combat, fuel, hull, cargo, pirates) | ✅ |
| Single-agent baseline `mas/baseline.py` + comparison `scripts/run_summary.py` | ✅ run on practice pilot `jeyron1` (REPORT §5) |
| Kill/restart of coordinator **and** worker mid-task (live) | ✅ resumed with the same key, no double run |
| Cleaned logs + LLM usage + secret check `scripts/clean_logs.py`; ZIP `scripts/build_zip.py` | ✅ |
| **Assessed run** on `TeamSpirit-P1-A` / `TeamSpirit-P2-A` (2026-11-20, 56 min, 9 LLM requests) | ✅ profiles: earned ≈ 8.0K, ore 208, trades 2, systems 2, spent 0, distance 12 → **25/25** |

---

## Setup (Windows CMD)

```cmd
cd /d <path-to-repo>
py -3.11 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m scripts.verify_local
```
(`uv venv` + `uv pip install -r requirements.txt` works too.)

### Settings: `.env`
Copy the template and fill it in. `.env` is git-ignored and never goes into the ZIP.
```cmd
copy .env.example .env
notepad .env
```
| Key | Meaning |
|---|---|
| `GROQ_API_KEY` | your **own** Groq key (or leave it out and set it in the shell, below) |
| `GROQ_MODEL` | default `openai/gpt-oss-20b` |
| `SPACEMOLT_MCP_URL` | default `https://game.spacemolt.com/mcp/v2` |
| `PILOT_1_USERNAME`, `PILOT_2_USERNAME` | pilots the coordinator runs when no `--pilot` is given |

Variables already set in the shell win over `.env`. **Pilot passwords never go in `.env`** — they live in Windows
Credential Manager (below).

### Groq key without a file (optional, hidden input)
```powershell
$k = Read-Host "Groq key" -AsSecureString; [Environment]::SetEnvironmentVariable('GROQ_API_KEY', [Net.NetworkCredential]::new('', $k).Password, 'User')
```
⚠️ `set /p GROQ_API_KEY=...` **echoes the key** — never screenshot/paste that terminal. Exposed key → revoke at console.groq.com/keys.

### Pilots
Each of us tests on **our own practice pilot** — never on the scored pilots.
```cmd
python examples\pilot_setup.py register --username <your-practice-name> --empire nebula
python examples\pilot_setup.py status --username <your-practice-name>
```
Replace `<your-practice-name>` completely, **including `< >`** (CMD treats them as redirection). The registration
code is typed hidden; the generated password goes straight into Windows Credential Manager (service
`spacemolt-course-test`) and our code reads it from there. An existing pilot: run `status` once, type the password
(hidden) and answer `y` to store it.

---

## Running the system (three terminals, `.venv` active in each)

```cmd
:: 1. mining worker (A2A server)          2. trading worker (A2A server)
python -m mas.mining_worker --port 9101    python -m mas.trading_worker --port 9102

:: 3. coordinator (LLM planner, rule fallback) — pilots from .env, or repeat --pilot
python -m mas.coordinator --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102
python -m mas.coordinator --pilot <practice-pilot> --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102 --db logs\coordinator_dev.sqlite3 --budget-db logs\budget_dev.sqlite3
```
Useful flags: `--planner rule` (deterministic), `--max-tasks N`, `--stale-after S`, `--max-attempts N`.
**Development runs must use `--db logs\coordinator_dev.sqlite3 --budget-db logs\budget_dev.sqlite3`** so the assessed
ledgers (`logs\coordinator.sqlite3`, `logs\budget.sqlite3`) only contain scored runs.
If you switch to a **new** coordinator DB for the same pilot, also give the workers new key stores
(`--db logs\worker_mining_new.sqlite3` etc.), otherwise intent keys that already ran come back as `duplicate`.

Workers keep **one MCP session per pilot** open and reuse it — the game answered HTTP 429 / MCP -32603 when we
opened a new session per task. Avoid running probes/explore against a pilot while its workers are busy.

### Assessed runs (Thursday)
```cmd
python -m scripts.runtime start                         :: 8 h cap is tracked here
python -m mas.coordinator --pilot TeamSpirit-P1-A --pilot TeamSpirit-P2-A --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102 --explore first --max-tasks 80
python -m scripts.runtime stop
python -m scripts.budget                                :: assessed LLM usage
python -m scripts.run_summary --db logs\coordinator.sqlite3
```

### Single-agent baseline (comparison)
One process, no A2A, no LLM — the rule planner drives the same game code in-process:
```cmd
python -m mas.baseline --pilot <pilot> --max-tasks 30            :: -> logs\baseline.sqlite3
python -m scripts.run_summary --db logs\baseline.sqlite3 --db logs\coordinator.sqlite3
```

### Failure drills (for the demo)
- **Coordinator crash**: Ctrl+C the coordinator mid-task, start it again → `Recovering 1 unfinished task(s)`; the
  task is re-sent with the same `idempotency_key`; the worker returns the stored result or joins/resumes the run.
- **Worker crash**: close a worker window mid-task, start it again → the coordinator retries with back-off; the worker
  logs `worker.resume` and reconciles with the game before acting (a sale is never repeated).
- **Worker missing**: start the coordinator without a worker → 3 attempts with back-off → task abandoned → pilot paused.

### Read-only tools
```cmd
python -m mas.explore --pilot <pilot>         :: raw replies -> logs\explore\
python -m mas.stub_worker --role mining --port 9101   :: TEST STUB (no game calls) for coordinator-only testing
```

### Offline tests (no network, no game, no Groq)
```cmd
python -m tests.test_game_state     :: parsers on replies captured from the live game
python -m tests.test_workers        :: real worker code vs. a fake game: idempotency, duplicate-sale guard, safety
python -m tests.test_full_loop      :: coordinator + planner + workers + fake game, incl. restart
python -m tests.test_store
python -m tests.test_llm_planner
```

### Submission
```cmd
python -m scripts.clean_logs --since 2026-11-19     :: -> submission\logs\ (events, LLM usage, run summary); refuses on secrets
python -m scripts.build_zip --group TeamSpirit       :: -> dist\Moltingthespace_TeamSpirit.zip (secret-scanned; no .env/logs/DBs)
```

---

## Code layout

```
mas/
  contracts.py        A <-> B contract (TaskRequest / TaskResult)
  coordinator.py      coordinator loop: fresh state -> plan -> dispatch over A2A -> store result; recovery
  planner.py          rule planner (baseline + fallback + option builder); mission catalogue
  llm_planner.py      Groq decides at decision points; budget-limited; rule fallback
  store.py            coordinator SQLite memory
  a2a_transport.py    A2A worker server helper + client
  local_transport.py  in-process client (baseline, tests)
  mcp_client.py       authenticated MCP client
  game_state.py       game text/JSON -> PilotState
  game_worker.py      shared worker base: TaskContext (act/query/goto), result building
  mining_worker.py    A2A mining worker
  trading_worker.py   A2A trading/logistics worker
  idempotency.py      worker idempotency store + runner
  safety.py           ship safety checks
  baseline.py         single-agent baseline
  env.py              .env loader
  explore.py, stub_worker.py
scripts/  run_summary.py, clean_logs.py, build_zip.py  (+ instructor starter scripts)
tests/    offline tests + fake_game.py
docs/     ARCHITECTURE.md, REPORT.md
logs/     runtime output — NOT committed
```

### MCP client in one glance
```python
from mas.mcp_client import SpaceMoltMCP, GameError
async with SpaceMoltMCP(agent='mining') as mcp:
    await mcp.login(username)                       # password from Credential Manager
    await mcp.call('spacemolt', 'travel', id='commerce_fields', task_id='T-001')
```
Schema-checked before sending; game errors raise `GameError(code, message)` with the game's own code
(e.g. `depleted`); expired session → one re-login; read-only queries retried once on a server error;
default timeout 400 s because jumps block for over a minute.

### Changes we made to the starter (and why)
| File | Change | Why |
|---|---|---|
| `scripts/verify_local.py` | Skip `.venv`, `.git`, caches when parsing `.py` files | It parsed third-party packages; one has a BOM and crashed the check. |
| `examples/mcp_discover.py` | Print as UTF-8 | Tool descriptions contain `↔` etc. → `UnicodeEncodeError` on Windows. |
| `scripts/evidence.py` | `record()` honours `MAS_EVENTS_PATH` (default unchanged) | Offline tests write their events to a temp file instead of the real run log. |
| `requirements.txt` | Ranges (`a2a-sdk>=1.0,<2.0`, …) pinned to the exact tested versions; starter ranges kept as comments | The submission requires a **pinned** `requirements.txt`; ranges could install untested versions. |

---

## The A ↔ B contract — `mas/contracts.py`

```
coordinator ──A2A message: TaskRequest JSON──▶ worker
            ◀──A2A artifact: TaskResult JSON──
```

| `kind` | Worker | `params` |
|---|---|---|
| `observe` | any | – (read-only snapshot) |
| `accept_mission` | mining | `template_id`, `station_id` |
| `mine` | mining | `poi_id`, `system_id`?, `ore_item_id` (or `"any"`), `target_quantity` |
| `complete_mission` | mining | `mission_id`, `station_id` |
| `scan_market` | trading | `station_id`, `item_ids` |
| `sell` | trading | `station_id`, `item_id`, `quantity`, `min_price_each` |
| `travel` | trading | `system_id`, `poi_id`? |

`constraints`: `max_game_actions`, `max_credits_spent`, `min_fuel_after`, `allow_jump`, `allow_combat` (always false),
`timeout_seconds`. Result `status`: `completed` / `partial` / `failed` / `rejected` / `duplicate`.

Worker rules: (1) never report what the game did not confirm — `actions[].confirmation` quotes the game;
(2) same key twice → stored result, nothing done; interrupted key → reconcile first; (3) stay inside constraints
(else `rejected`); (4) always a fresh `state_after`.

---

## What we've learned about the game (live, 2026-11-16/17)

**API**
- 1 tick = 10 s; one action per tick. State-changing actions **block** (undock ≈ 9 s, in-system travel ≈ 40 s,
  mine ≈ 10 s, **jump > 60 s**) and return JSON with `ship`, `cargo`, `location`, `player`.
- Queries return **text tables** (`get_status`, `get_system`, `get_poi`, `get_active_missions`, `view_market`,
  `find_route`); `get_status` has no POI id → we also call `get_poi`/`get_system`.
- Errors come as text `Error: <code>: <message>` (e.g. `depleted`, `poi_not_visible`).
- `find_route(id=<system|poi|base>)` gives the hop list and fuel; Haven → Market Prime is 1 jump, 1 fuel.

**Economy**
- Mission progress counts ore mined **after** accepting. Starter mining missions: iron_supply_run 30 iron → 1,500 cr;
  first_cargo 15 copper → 1,000; copper_requisition 25 copper → 1,800. `market_participation_selling`: sell 10
  units of anything → 1,000 cr (also our "genuine sale").
- Bids at Grand Exchange: **trade_crystal ~299 cr**, iron 3 cr, copper none. Gold Run Extraction Hub bought
  **silicon at 345 cr** (sold 1 in a probe).
- Each mine cycle draws one deposit at random, weighted by richness.

**Belts**
- Haven `commerce_fields` shows iron/copper `remaining` near 0 but **regenerates**: one 40-action task mined
  33 units (15 trade crystal, 9 iron, 8 copper, 1 silicon) with only 5 `depleted` cycles. Copper for a mission is slow.
- Gold Run `gold_run_mineral_fields` (2 jumps): carbon/vanadium/palladium/gold, nearly empty when probed.
- Market Prime has no asteroid belt (gas plume only, needs a gas harvester).

---

## Work split

| | Who | Owns |
|---|---|---|
| **A — coordinator side** | Ahsan | coordinator, LLM planner + budget, SQLite store, recovery, missing-worker handling, baseline |
| **B — game side** | teammate | MCP client, mining worker, trading worker, idempotency, ship safety checks |
| **Both** | | contract, logging, live runs, report |

## Rules we follow
- **Never commit secrets**: Groq key, pilot passwords, registration codes, session IDs. `.env` and `logs/` are git-ignored;
  `scripts/clean_logs.py` and `scripts/build_zip.py` refuse to write output that contains one.
- **Practice on practice pilots.** Scored pilots must be fresh; their stats are lifetime counters.
- **Don't invent game results.** Failures are logged with the game's code; state is re-read; unsafe retries stop.
