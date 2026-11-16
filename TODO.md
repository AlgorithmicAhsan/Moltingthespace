# TODO — SpaceMolt MAS

**Deadline: Friday 2026-11-20.** Owners: **A** = coordinator/planning, **B** = MCP execution/workers (see [decisions.md](decisions.md) D-004).
Mark items `[x]` when done; put your initial after the item if you pick up something unassigned.

## Setup
- [x] Python 3.11 `.venv` + pinned requirements installed
- [x] `verify_local`, `preflight`, MCP discovery and A2A demo all pass
- [x] MCP tool schemas dumped to `logs/mcp_tools.json` (local, untracked)
- [x] Register a **practice** pilot and log in through MCP
- [x] Shared MCP client `mas/mcp_client.py` (schema validation, re-login, masked logging)
- [x] Read-only exploration `mas/explore.py`; findings written up in README.md
- [x] First state-changing actions confirmed by the game: accept mission, undock, travel, mine
- [ ] Partner: set up `.venv` and register your own practice pilot (see README.md)
- [ ] Fill in group number everywhere `Gxx` appears
- [x] Groq key works (`python -m examples.groq_plan` → 1 request, 205 tokens recorded)
- [ ] Track assessed-run LLM usage separately from development usage (fresh budget DB before scored runs)
- [ ] Find a richer asteroid belt than Haven's `commerce_fields` (nearly mined out)
- [ ] Both: decide the open questions in [decisions.md](decisions.md)

## Mon 11-16 — Shared formats (both)
- [x] Task + result message formats → `mas/contracts.py` (TaskRequest / TaskResult, documented in README)
- [ ] **B:** Read `mas/contracts.py` and agree / propose changes before building workers
- [x] **A:** Coordinator SQLite store `mas/store.py`: `tasks`, `observations`, `missions`, `decisions` + restart recovery (tests: `python -m tests.test_store`)
- [ ] **B:** Worker idempotency store: completed `idempotency_key` → stored TaskResult

## Tue 11-17 — First real handoff
- [x] **A:** Coordinator service sends a real task over A2A and saves it to SQLite
- [x] **A:** Task status changes (pending → sent → completed/failed/…) are persisted
- [x] **A:** Shared A2A transport `mas/a2a_transport.py` + test stub worker `mas/stub_worker.py`
- [x] **A:** Rule planner (mission plan; also the deterministic baseline) `mas/planner.py`
- [x] **A:** Tested vs stub: full plan, coordinator crash → restart (no double execution), missing worker
- [ ] **B:** MCP client: login, session refresh, `get_status`/location query
- [ ] **B:** Validate parameters against the tool schemas before each call
- [ ] **B:** Mining worker: travel to a belt, mine, report what the game confirmed

## Wed 11-18 — Full loop
- [x] **A:** LLM planner picks the next goal from fresh game state (not stale plans) — `mas/llm_planner.py`
- [x] **A:** Budget limits enforced (300 requests / 250k tokens / 2 requests per minute) via `scripts/budget.py`
- [x] **A:** Live Groq run of the LLM planner against the stub worker — 2 decisions, 1,132 tokens; chose copper_requisition (1,800 cr) over the rule plan's first_cargo (1,000 cr)
- [x] **A:** Restart recovery: rerun unfinished tasks, never repeat completed ones
- [x] **A:** Missing worker / timeout handling (retry with backoff → abandon → pause pilot)
- [ ] **B:** Trading worker: find a market, sell ore, confirm the sale in game state
- [ ] **B:** Duplicate-sale guard using `idempotency_key`
- [ ] **B:** Safety checks: fuel, cargo, hull; no combat
- [ ] **Both:** First full loop on the practice pilot: coordinator → A2A → MCP → confirmed result → SQLite
- [ ] **Both:** Test killing and restarting each process mid-task

## Thu 11-19 — Assessed runs
- [ ] Register the two scored pilots `AI26-Gxx-A` / `AI26-Gxx-B` (nebula) — **only once the loop works**
- [ ] Record each assessed session's start/stop (8 h cap total)
- [ ] Watch the profile stats against the targets: earned ≥ 2000, ore ≥ 30, ≥ 1 trade, ≥ 2 systems, spent ≤ 1500, distance ≤ 1500 AU
- [ ] **A:** Single-agent baseline: build it and run it for comparison
- [ ] **B:** Fix whatever breaks live

## Fri 11-20 — Submission
- [ ] README with exact Windows commands and safe key setup
- [ ] Architecture diagram: agents, A2A tasks, MCP calls, memory
- [ ] Report: strategy, real outcomes, baseline comparison
- [ ] Cleaned event logs + LLM usage summary (check that no secrets appear)
- [ ] Public profile URLs of both pilots + any exchange-sale evidence
- [ ] Each member rehearses explaining the **other** member's modules
- [ ] Build the submission ZIP
