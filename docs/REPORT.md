# Report — Moltingthespace SpaceMolt MAS (Group TeamSpirit)

**Group ID:** TeamSpirit · **Scored pilots (nebula):** `TeamSpirit-P1-A` (https://spacemolt.com/player/TeamSpirit-P1-A),
`TeamSpirit-P2-A` (https://spacemolt.com/player/TeamSpirit-P2-A) · group ID chosen by the group as the instructor allowed.

**Result in one line:** one 56-minute assessed run, 9 LLM requests, every competition target met on both live profiles
(**25/25**: ≈ 8,000 cr earned, 208 ore, 2 trades, 2 systems, 0 spent, 12 distance).
Numbers come from the public profiles, `python -m scripts.run_summary --db logs\coordinator.sqlite3 --db logs\baseline.sqlite3`,
`python -m scripts.budget` and `python -m scripts.runtime status`; cleaned logs are in `submission/logs/`.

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

## 4. Results (assessed run, 2026-11-20)
One assessed session, **10:06:28 → 11:02:48 UTC (56.3 min of the 8 h cap)**, both scored pilots driven by the
coordinator + both A2A workers. Numbers are from the **public profile Service Records** (what the TA grades), read
right after the run:

| Platform statistic | Target | TeamSpirit-P1-A | TeamSpirit-P2-A | **Combined** | Marks |
|---|---|---|---|---|---|
| Credits earned | ≥ 2,000 | 6.4K | 1.6K | **≈ 8,000** | 8 / 8 |
| Ore mined | ≥ 30 | 99 | 109 | **208** | 4 / 4 |
| Trades completed | ≥ 1 | 1 | 1 | **2** | 4 / 4 |
| Systems explored | ≥ 2 | 1 | 1 | **2** | 3 / 3 |
| Credits spent | ≤ 1,500 | 0 | 0 | **0** (nothing bought, no refuel) | 3 / 3 |
| Distance traveled | ≤ 1,500 | 8 | 4 | **12** | 3 / 3 |
| | | | | **Competition** | **25 / 25** |

Productive gate met (earned ≥ 500, ore ≥ 10, ≥ 1 genuine sale). Systems explored is summed like the worked example in
the assignment (§4.1: 1 + 1 = 2), so the planned exploration jump (`--explore first`) was not needed and the run was
stopped as soon as both profiles showed every target — which kept distance at 12.

Where the credits came from (game-confirmed, from the task results):

| Source | Pilot | Credits | Game confirmation |
|---|---|---|---|
| `iron_supply_run` turn-in | P2 | +1,500 | "Turned in iron_supply_run at grand_exchange_station: +1500 cr" |
| `copper_requisition` turn-in | P1 | +1,800 | "Turned in copper_requisition at grand_exchange_station: +1800 cr" |
| Exchange sale: 17 trade crystals | P1 | +4,624 | "Sold 17 trade_crystal at grand_exchange_station for 4624 cr" (bids ≥ 217 cr only) |
| Exchange sale: 5 silicon ore | P2 | +50 | "Sold 5 silicon_ore at grand_exchange_station for 50 cr" |

Run statistics (coordinator DB + event log): 31 decisions (8 by the LLM, 23 routine/rule), 33 tasks
(4 accept, 2 turn-in, 8 mine, 5 sell, 4 market scans, 8 observations), ~254 game actions, 1,922 logged events.
**LLM (assessed ledger): 9 requests / 5,625 tokens** of 300 / 250,000.

Profile URLs: `https://spacemolt.com/player/TeamSpirit-P1-A`, `https://spacemolt.com/player/TeamSpirit-P2-A`.
Sale evidence: the `sell` task results with the game's confirmation text in `submission/logs/events_clean.jsonl`
and `submission/logs/run_summary.json`.

### What the LLM decided in the assessed run (verbatim rationale from the decisions table)
| UTC | Pilot | Decision |
|---|---|---|
| 10:08 | P1 | chose `copper_requisition`: "Provides 25 ore and 1800 credits, moving toward the 2000-credit and 30-ore goals…" |
| 10:08 | P2 | chose `iron_supply_run`: "Provides 30 ore and 1500 credits, meeting ore and credit goals…" |
| 10:16 | P1 | recovery **park** (copper stalled): "Leave the copper mission active and take a new mission to earn credits…" → cash-in of trade crystals |
| 10:24–10:51 | P2/P1 | recovery `retry_here` ×4 on the iron missions (each mining task stops at its 40-action limit) |
| 10:43 | P1 | chose `iron_supply_run` |
| 10:51 | P2 | chose `market_participation_selling`: "Completes the required market sale and boosts credits above 2000." |

The parked copper mission later completed by itself (copper picked up while mining for iron) and was turned in for
1,800 cr — the park decision cost nothing and freed P1 to sell its crystals while the bids were there.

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

## 5. Baseline comparison
`mas/baseline.py`: **one agent in one process** — the deterministic rule planner drives the same game code
in-process: no A2A services, no LLM, no worker separation, one attempt per task. It ran on practice pilot `jeyron1`
(not a scored pilot) right after the assessed run, in a similar time window, under the same market.

| Metric | MAS (assessed, 2 pilots) | Baseline (1 pilot) |
|---|---|---|
| Wall time | 56.3 min | 47.6 min |
| Credits earned | ≈ 8,000 (profiles) → **≈ 4,000 per pilot** | **3,753** (250 → 4,003: sales 2,753 + 1 mission 1,000) |
| Missions turned in | 2 (iron 1,500, copper 1,800) | 1 (market_participation_selling 1,000) |
| Exchange sales | 2 sales (4,624 + 50 cr); 3 refused for lack of bids ≥ floor | 5 sales (2,753 cr) |
| Ore mined | 208 (profiles) | 118 |
| Systems / distance | 2 / **12** (one system each; no jump needed) | 2 / one Haven ↔ Market Prime round trip (~830) |
| LLM requests / tokens | 9 / 5,625 | 0 / 0 |
| Game actions (task results) | ~254 | 191 |
| **How it ended** | stopped by us once both profiles met every target | **paused itself after 3 consecutive failures** |

**What the comparison shows**
- **Earning per pilot was about the same (~4,000 vs 3,753).** In this market the money comes from selling trade
  crystals while buy orders exist, and both systems use the same cash-in rule (sell into bids ≥ 20 cr, never below
  80 % of the best bid). The baseline happened to meet steady crystal bids at 11:03–11:11 and sold four times.
- **The difference is adaptivity.** At 11:42 the baseline's hold was full (110/110) while its fixed plan wanted 30 iron
  (7/30) and nobody was buying: it re-sent the same mining task, got `cargo_full` three times and paused — the
  pilot was idle for the rest of the window. The MAS hit the same situation (P2 at 109/110 with no buyers): the
  LLM chose `market_participation_selling`, which needs only *some* bid, and the pilot kept making progress. Earlier
  the LLM **parked** a stalled copper mission instead of retrying it; that mission later completed by itself and paid
  1,800 cr. The rule baseline has no park and no "choose a different mission" step.
- **Mission choice:** the LLM went for `copper_requisition` (1,800 cr) and `iron_supply_run` (1,500 cr); the baseline's
  fixed order starts with the 1,000 cr selling mission.
- **Distance:** the baseline made its exploration jump (it explores by default); the MAS kept both scored pilots in
  Haven, because the profiles sum "systems explored" — 12 distance instead of ~830.
- **Fault tolerance:** in the MAS a worker or the coordinator can be restarted while the other processes keep their
  state — demonstrated live (§6). The baseline is a single process: a crash stops everything.
- **Cost:** the MAS spent 9 LLM requests (≈ 1 per 6 minutes); the baseline none.

**Caveats (honest limits of this comparison):** different pilots (the baseline pilot was not fresh: it held
4 units of cargo and an expired mission from development), slightly different windows of the same market, and one
pilot vs two. Market availability of crystal bids dominated income in both runs, so the clearest difference is in
behaviour under a stall, not in raw credits.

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
| **Assessed run:** pilot starved — P1 only ever observed. Pilots take turns; P2's mining task (~7 min) made P1's state older than `--stale-after` (300 s) on every turn, and the refresh used up P1's turn | fixed live (commit `93c434c`): an `observe` no longer ends a pilot's turn — the real task is planned and sent right after it. Regression tests re-run before restarting |
| **Assessed run:** coordinator restarted mid-task (to load that fix) while P2's mining task was running in the worker | `Recovering 1 unfinished task(s)`; same task id + key re-sent; worker: "joined the in-flight run; nothing executed twice" — the run finished and `iron_supply_run` reached 30/30. This is our live restart drill on a scored pilot |
| **Assessed run:** trade-crystal bids (293 cr) vanished between the market scan and the sale (other players filled them) | sale refused before acting (`rejected`, "no buy orders … at ≥ 234 cr"), cargo kept; when bids returned (272 cr) the next cash-in sold 17 crystals for 4,624 cr and stopped when the bids ran out (`partial`) instead of selling lower |
| **Assessed run:** MCP session setup / read errors from the game server (51 `mcp.error` events, mostly depleted mine cycles and server errors) | 6 session retries before any game action, 9 read-only query retries, 1 retryable task re-sent with the same key, 1 `worker.resume` — no task was lost or duplicated |

## 7. LLM usage
| Ledger | Requests | Tokens (in + out) | Cap |
|---|---|---|---|
| **Assessed** (`logs/budget.sqlite3`, started empty for the run) | **9** | **5,625** | 300 / 250,000 |
| Development (`logs/budget_dev.sqlite3`, separate) | see `submission/logs/llm_usage.json` | | – |

About 625 tokens per decision; the 2-per-minute limit was enforced by `scripts/budget.py` (the planner waits for a
slot instead of exceeding it). The 9 requests are 9 decisions: 4 mission choices and 5 recoveries (1 park,
4 retry_here) — see §4. No request fell back to the rules (no invalid reply, API error or budget stop). Every decision — options shown, choice, reason, tokens — is in
`submission/logs/llm_usage.json`. Assessed runtime used: **56.3 of 480 minutes** (`python -m scripts.runtime status`).

## 8. Limitations / next steps
- Mission template ids are derived from mission titles (the game shows titles, not template ids, for active missions).
- Belt intelligence is limited to POIs we have mined; no survey scanner.
- Distance unit (GU vs AU) on the profile not verified yet; we keep to one exploration jump.
