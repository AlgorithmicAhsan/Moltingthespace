# Architecture — Moltingthespace SpaceMolt MAS

Three independent processes per run, talking A2A; only the workers touch the game (over MCP).

![Architecture diagram](architecture.png)

(The same diagram as a PNG, for viewers that do not render Mermaid. The Mermaid source follows.)

```mermaid
flowchart LR
    subgraph COORD["Coordinator process  (python -m mas.coordinator)"]
        direction TB
        LOOP["Coordinator loop<br/>mas/coordinator.py<br/>round-robin over pilots"]
        LLM["LLM planner<br/>mas/llm_planner.py<br/>Groq gpt-oss-20b<br/>picks from rule-built options"]
        RULE["Rule planner<br/>mas/planner.py<br/>valid options, routine steps,<br/>fallback + baseline"]
        BUDGET[("LLM budget ledger<br/>scripts/budget.py<br/>300 req / 250k tok / 2 per min")]
        STORE[("Coordinator memory  SQLite<br/>mas/store.py<br/>tasks · observations ·<br/>missions · decisions")]
        LOOP --> LLM --> RULE
        LLM --> BUDGET
        LOOP <--> STORE
    end

    subgraph MW["Mining worker  :9101  (mas/mining_worker.py)"]
        MH["observe · accept_mission ·<br/>mine · complete_mission"]
        MK[("idempotency keys<br/>SQLite + checkpoints")]
    end

    subgraph TW["Trading worker  :9102  (mas/trading_worker.py)"]
        TH["observe · scan_market ·<br/>sell · travel"]
        TK[("idempotency keys<br/>SQLite + checkpoints")]
    end

    SHARED["shared game layer<br/>mas/game_worker.py  (TaskContext: act / query / goto)<br/>mas/safety.py  (allow-list, fuel, hull, cargo, pirates)<br/>mas/game_state.py  (text tables + JSON -> PilotState)<br/>mas/mcp_client.py  (login via keyring, schema check, re-login)"]

    GAME[("SpaceMolt<br/>MCP v2<br/>game.spacemolt.com")]
    LOG[["logs/events.jsonl<br/>(secrets scrubbed)"]]

    LOOP -- "A2A message: TaskRequest JSON" --> MH
    MH -- "A2A artifact: TaskResult JSON<br/>(actions + game confirmations + fresh state_after)" --> LOOP
    LOOP -- "A2A message: TaskRequest JSON" --> TH
    TH -- "A2A artifact: TaskResult JSON" --> LOOP
    MH --- MK
    TH --- TK
    MH --> SHARED
    TH --> SHARED
    SHARED -- "MCP tools/call (spacemolt, spacemolt_market, spacemolt_auth)" --> GAME
    COORD -.-> LOG
    MW -.-> LOG
    TW -.-> LOG
```

## One task, end to end

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant S as SQLite (store)
    participant W as Worker (A2A server)
    participant K as Worker key store
    participant G as SpaceMolt (MCP)
    C->>S: latest observation fresh? (else plan an observe task)
    C->>C: planner.decide() -> TaskRequest + rationale (LLM or rule)
    C->>S: create_task (pending) -> mark_sent (attempt n)
    C->>W: A2A send_message(TaskRequest JSON)
    W->>K: key done? -> return stored result (duplicate). running here? -> join it
    W->>G: login (password from Windows Credential Manager)
    W->>G: get_status / get_system / get_poi / get_active_missions  (fresh state)
    W->>K: checkpoint before irreversible steps (sell, accept, complete)
    W->>G: travel / jump / dock / mine / sell ... (each allow-listed, counted, safety-checked)
    W->>G: re-read state for state_after
    W->>K: store result under idempotency_key
    W-->>C: A2A artifact(TaskResult JSON)
    C->>S: record_result (task status, observation, mission changes) in one transaction
```

## Memory and recovery

| Where | What | Survives |
|---|---|---|
| `logs/coordinator.sqlite3` | every task (request, status, attempts, result), every observation, missions (active / parked / completed + reward), every decision with its rationale | coordinator crash: open tasks (`pending`/`sent`) are re-sent with the **same** idempotency key |
| `logs/worker_mining.sqlite3`, `logs/worker_trading.sqlite3` | idempotency key -> stored result; `running` keys with a checkpoint | worker crash: a re-sent key reconciles with the game first (e.g. sale: cargo now vs. checkpoint) and only does what is missing |
| `logs/budget.sqlite3` | every LLM request and its tokens | process restarts; separate `logs/budget_dev.sqlite3` for development |
| `logs/events.jsonl` | structured event log of every MCP call/result/error, A2A send/receive, decision, fallback | append-only |

## Failure handling

| Failure | Behaviour |
|---|---|
| Worker not running / timed out | retry same task (same key) with back-off up to `--max-attempts`, then abandon the task; 3 failures in a row pause that pilot |
| Coordinator killed mid-task | on restart, unfinished tasks are resumed first; a worker that already finished returns its stored result (`duplicate`) |
| Worker killed mid-task | key stays `running` with its checkpoint; the resend reconciles from fresh game state |
| Game rejects an action | quoted in `actions[].confirmation`, task ends `partial`/`failed` with the game's error code — never reported as success |
| Belt depleted | 4 empty cycles in a row -> `partial`/`failed` with `depleted`; LLM chooses retry / move / **park** (take another mission) / pause |
| LLM unavailable, invalid reply, over budget | rule planner's choice is used and logged as `rule-fallback` |
| Unsafe step (fuel, hull, pirates in low-sec, jump not allowed, combat) | refused before acting (`rejected`) or stopped mid-task (`partial`) |
| Game server errors / HTTP 429 | one pooled MCP session per pilot per worker; session setup retried while nothing changed in the game; read-only queries retried once; a failed re-read keeps last known values; `failed`+`retryable` results re-sent with the same key |
| Worker still busy when A2A answers | coordinator re-sends the same key, which joins the run in progress (no second run) |
| Stored state contradicts reality (planned an intent that already ran) | duplicate guard refuses it; coordinator forces a fresh `observe` before planning again |
