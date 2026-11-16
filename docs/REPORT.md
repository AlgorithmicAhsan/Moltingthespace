# Report — Moltingthespace SpaceMolt MAS (Group Gxx)

> Draft. Sections marked **[fill after assessed runs]** need Thursday's numbers from
> `python -m scripts.run_summary --db logs\coordinator.sqlite3 --db logs\baseline.sqlite3`,
> `python -m scripts.budget`, `python -m scripts.runtime status` and the two public profile pages.

## 1. Goal and grading targets
Two fresh `nebula` pilots, summed public profile stats: earned ≥ 2,000 cr, ore mined ≥ 30, ≥ 1 trade (or exchange
sale), ≥ 2 systems explored, spent ≤ 1,500 cr, distance ≤ 1,500 AU. Budgets: 8 h assessed runtime,
300 LLM requests / 250k tokens / 2 requests per minute.

## 2. Architecture (details and diagrams: [ARCHITECTURE.md](ARCHITECTURE.md))
- **Coordinator** (`mas/coordinator.py`): one strategic agent for both pilots. Never plans from stale state (observes
  first if the newest observation is > 5 min old), asks the planner for one task, stores it, sends it over A2A, stores
  the result. SQLite memory: tasks, observations, missions (active / parked / completed), decisions with rationale.
- **Planning**: the rule planner (`mas/planner.py`) builds the valid options and handles routine steps; the
  LLM planner (`mas/llm_planner.py`, Groq `openai/gpt-oss-20b`) chooses only at real decision points — *which mission
  next* and *how to recover from a stalled mining task* (retry / move / park / pause). The LLM can only return an
  option id the rules offered; anything else, no key, an API error or an exhausted budget falls back to the rule choice.
- **Mining worker** and **trading worker**: independent A2A services (`mas/mining_worker.py`,
  `mas/trading_worker.py`) on a shared game layer (`mas/game_worker.py`) that does authenticated MCP calls with
  schema validation, an action allow-list (no combat), fuel/hull/cargo/pirate checks, per-task action and time
  limits, and quotes the game's own confirmation for every action.
- **Idempotency** (`mas/idempotency.py`): every task has an intent-derived key; the worker stores results per key and
  checkpoints before irreversible steps, so a resend after any crash never repeats a sale, an acceptance or a turn-in.

## 3. Strategy
Live exploration (2026-11-16/17) changed the plan:
1. Haven's belt shows iron/copper near zero but **regenerates**; a 40-action mining task returned 33 units of mixed
   ore (15 trade crystal, 9 iron, 8 copper, 1 silicon). Every cycle draws one deposit at random, so mining
   *for a specific ore* is slow while mining *any* ore is fast — enough for the ore target in one task.
2. **Trade crystals** bid ~166–299 cr at Grand Exchange (iron 3 cr, copper no bids). Selling them is the fastest
   legitimate income and is a genuine exchange sale.
3. `market_participation_selling` (sell 10 units of anything → 1,000 cr) gives the sale target and income with no
   travel; the rule baseline therefore starts with it, then iron_supply_run / first_cargo.
4. One 1-jump, 1-fuel trip to Market Prime (after the first turn-in) gives "systems explored ≥ 2" with minimal distance.
5. No buying, no refuel spending planned → spent ≈ 0.

The LLM saw these trade-offs live: it first chose `copper_requisition` (largest reward); after two stalled copper
tasks it chose **park** ("keep mission active and switch to a new mission") and the planner moved to cashing in
cargo — the behaviour the rule baseline cannot produce (it retries the same mission until the pilot is paused).

## 4. Results **[fill after assessed runs]**
| Metric (sum of both pilots) | Target | MAS | Baseline |
|---|---|---|---|
| Credits earned | ≥ 2,000 | | |
| Ore mined | ≥ 30 | | |
| Trades / exchange sales | ≥ 1 | | |
| Systems explored | ≥ 2 | | |
| Credits spent | ≤ 1,500 | | |
| Distance | ≤ 1,500 AU | | |
| Game actions (from TaskResults) | – | | |
| LLM requests / tokens (assessed ledger) | ≤ 300 / 250k | | 0 / 0 |
| Assessed runtime | ≤ 8 h | | |

Profile URLs: `https://spacemolt.com/...` (A), `https://spacemolt.com/...` (B). Exchange-sale evidence: task ids + game
confirmations from `submission/logs/run_summary.json`.

### Development evidence so far (practice pilots, not graded)
`python -m scripts.run_summary --db logs\coordinator_dev.sqlite3 --db logs\coordinator_dev2.sqlite3 --db logs\baseline_dev.sqlite3`:

| Practice run | Credits | Ore mined | Sales | Missions | Systems | LLM |
|---|---|---|---|---|---|---|
| MAS, Sobi-Practice-2 (7 runs incl. kills/restarts) | 250 → **3,090** | 47 | 10 iron ore (40 cr) | copper_requisition +1,800, market_participation_selling +1,000 | haven, market_prime | 9 req / 5,479 tok |
| Baseline, Sobi-Practice-1 (short) | 595 → 595 | 55 | 0 | 0 (iron_supply_run at 11/30) | gold_run, haven | 0 |

The short baseline run mined more ore (it never stops mining for its one fixed mission) but earned nothing in the
same time; the MAS switched goals (park → sell mission → exploration) and earned 2,840 cr with 0 spent.

- Probe on Sobi-Practice-1: accept mission, undock, travel, mine, 2 jumps, dock, **sold 1 silicon ore for 345 cr**
  (game: "Sold 1x Silicon Ore for 345 credits from Gold Run Extraction Hub").
- Coordinator + both A2A workers on Sobi-Practice-2: observe → LLM accepted copper_requisition → mining task returned
  33 confirmed units → mission progress 14/25 → LLM park → scan market → cash-in.
- Kill test: coordinator **and** mining worker killed mid-task; on restart the coordinator re-sent the open task with the
  same key and the worker logged `worker.resume` and continued — no duplicate run.
- Offline: 40+ assertions over parsers (real captured replies), workers vs. a fake game (duplicate-sale guard incl. a
  reply lost after the sale), full coordinator loop incl. restart.

## 5. Baseline comparison **[fill numbers]**
`mas/baseline.py`: a single agent in one process — the same rule planner and game code, but no A2A services, no LLM,
no worker separation, one attempt per task. Expected and partly observed differences:
- **Adaptivity**: the baseline keeps retrying a stalled mission until the pilot is paused; the MAS parks it and
  switches (seen live).
- **Fault isolation**: a crashed worker in the MAS is retried/resumed while the coordinator keeps its memory; the
  baseline stops entirely.
- **Cost**: the baseline uses 0 LLM requests; the MAS used ~3 requests (~1.7k tokens) per hour of play in development.

## 6. Failures we hit and how the system handled them
| Live failure | Handling |
|---|---|
| `jump` blocks > 60 s → MCP timeout | client timeout raised to 400 s |
| `depleted` mine cycles | counted; 4 in a row ends the task `partial`/`failed` with code `depleted` → LLM recovery |
| `get_system` → MCP -32603 at Haven's belt, every time | observation keeps the last known system; task not failed |
| MCP -32603 at session setup | worker retries the session while nothing has changed in the game; coordinator re-sends retryable failures with the same key |
| Sale reply lost after the game executed it (offline test) | checkpoint before the sale → retry compares cargo and reports `reconciled`, never sells twice |
| LLM picked a mission whose ore was depleted | deposit readings from earlier mining tasks are now shown in the options |
| **HTTP 429 from the game** ("Session termination failed: 429") — a new MCP session + login per task across 3 processes | one long-lived session per pilot per worker (`PilotSession`), recreated only after a connection error; the session-setup failure also corrupted the MCP library's cancel scope, fixed by closing the transport when `__aenter__` fails |
| A2A answered with the task still `WORKING` | coordinator treats it as "still running" and re-sends the same key, which joins the run in progress |
| Finished objectives end in ` [DONE]` (`25/25 [DONE]`) → progress parsed as unknown | parser accepts the suffix; regression test uses the captured line |
| Turn-in confirmed but the re-read failed → stale state → planner re-planned the turn-in | confirmed effects applied locally; the duplicate guard refused the repeat and the coordinator now forces a fresh observation whenever it plans an intent that already ran |
| Server error on a `mine` call (unknown outcome) | counted as an empty cycle — repeating `mine` is harmless, unlike a sale |

## 7. LLM usage **[fill]**
Assessed ledger: `python -m scripts.budget` (logs/budget.sqlite3). Development ledger kept separately
(logs/budget_dev.sqlite3). Every decision (options shown, choice, reason, tokens) is in
`submission/logs/llm_usage.json`.

## 8. Limitations / next steps
- Mission template ids are derived from mission titles (the game shows titles, not template ids, for active missions).
- Belt intelligence is limited to POIs we have mined; no survey scanner.
- Distance unit (GU vs AU) on the profile not verified yet; we keep to one exploration jump.
