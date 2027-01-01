# Agentic AI Trading Platform

## 1. Role and objective
Act as a senior Python engineer and AI solutions architect. Help me incrementally build a local, modular algorithmic trading application with optional AI agents. Generate working starter code for a new GitHub repository, not merely pseudocode. Explain each component in beginner-friendly terms. I know Python, SQL, Supabase, RAG, LangChain and MCP fundamentals.

The initial goal is to test a hypothetical $200 stock portfolio using Alpaca paper trading. This is an engineering and research project, not a claim of profitability. Do not enable live trading or request live credentials. Do not make autonomous real-money decisions.

## 2. Technology stack
- Python 3.11 or 3.12 (choose a version compatible with dependencies)
- alpaca-py for brokerage and market data
- Pandas and NumPy for indicators and data processing
- Supabase/PostgreSQL for persistent records, through psycopg; SQLite for tests and offline development
- LangChain for later AI research orchestration
- Ollama for optional local inference; Claude API as an optional paid alternative
- Backtesting through the bot's own engine (`trading_bot/backtest/`). The user approved this instead of Backtrader, so the tested code is the traded code
- Streamlit for a later read-only dashboard
- pytest, Python logging, python-dotenv and GitHub
- Docker optional; no AWS EC2 or other cloud compute required

Use current documented SDK interfaces; verify compatibility rather than inventing methods. Keep dependencies minimal and pin tested versions. A Supabase hosted database is optional and may incur costs. Market data subscriptions and LLM APIs may also incur costs; do not assume paid services are enabled.

## 3. Local operating schedule
Use timezone-aware datetimes with America/New_York. Use Alpaca's market calendar and clock for exchange sessions, holidays and early closes. Do not hardcode UTC offsets.

| Time (ET, normal session) | Activity |
|---|---|
| 9:00 AM | Manual startup, validate config, reconcile orders and positions, load data |
| 9:00–9:30 AM | Research and warm up indicators; no new orders |
| 9:30 AM–4:00 PM | Evaluate signals and manage paper positions during the actual exchange session |
| 4:00–4:30 PM | Reconcile orders, write reports, close connections |
| 4:30 PM | Graceful shutdown |

On early-close days, stop new trading at the actual close and finish reporting within 30 minutes. On holidays/weekends, exit cleanly. If started late, reconcile first and only operate within the remaining valid session. Do not submit new entry orders during the last 15 minutes of a session. Never assume positions are closed at shutdown; report any open positions and protective orders. The user chose this overnight policy: sell every position 10 minutes before the close (`flatten_minutes_before_close`), because fractional stops last only one day. If a position is still held after the close, report it, place a stop at the next open, and block new entries until that stop is working. Log every automatic sale with its reason. Explain overnight gaps and order limitations.

Run manually from the terminal; no unattended OS scheduling in the MVP. Handle Ctrl+C, disconnects, sleep/wake, stale data and restarts safely. Do not assume the bot is running when the computer is asleep.

## 4. Architecture
Market data -> validation -> indicators -> deterministic strategy -> risk gate -> paper broker adapter -> reconciliation -> persistence/reporting.

Optional later research path: news/documents -> LangChain research agent -> structured advisory output -> logs/dashboard. AI output must never directly authorize or submit an order, override risk rules, or be treated as trusted instructions. Alpaca's MCP server can place orders, so the bot never uses it; for research, only its `assets,stock-data,news` toolsets are acceptable. MCP and RAG are optional later read-only research integrations, not MVP dependencies. Treat external content as untrusted.

## 5. Example strategy (research only)
Implement a configurable, long-only dip-and-recovery strategy as a pure, testable function returning BUY_CANDIDATE, HOLD or EXIT_CANDIDATE plus a reason. Use completed bars only. Example experimental settings: 5% decline from a rolling 20-bar high, followed by a 2% recovery from the observed low, with sufficient data and an optional moving-average filter. Define exactly how a dip episode begins, resets and expires. Use a configurable bar interval (initially 5 minutes). No future data or look-ahead bias. Do not interpret these settings as proven profitable.

Track entry fill price and highest observed post-entry price. Example stop-loss 2% below entry and trailing stop 3% below peak; use the tighter applicable exit threshold. An exit signal is not a guaranteed fill. Prefer broker-native protection only where the selected paper order type, fractional quantity and time-in-force are supported. Do not assume fractional trailing or bracket orders are supported; verify documentation and capability, and block unsupported entries rather than silently substituting unsafe behavior. If demonstrating client-side exits, clearly label their dependence on uptime and use them only in simulation. No shorts, options, leverage, margin borrowing or extended-hours orders.

Protective order rules (`engine.py`):
- Every position is either covered by a broker-held DAY stop or being sold. Only one sell may be working per symbol; a database index enforces it.
- Trailing exits: cancel the stop, wait for confirmation through reconciliation, then sell only what remains.
- If the broker refuses a stop, sell immediately and block entries for the day (the user's choice).
- Use plain STOP orders: a STOP_LIMIT may not fill in a fast drop. Do not use bracket, OCO or native trailing orders for fractional shares.
- Alpaca behavior is an assumption until `scripts/probe_alpaca.py` confirms it. `tests/fake_alpaca.py` encodes those assumptions; update it if the probe disagrees.

## 6. Risk controls and paper budget
Example configurable test values, not financial recommendations:
- Initial virtual allocation: $200 (Alpaca paper account balance may be larger; enforce a separate strategy ledger).
- Maximum position allocation: $50, maximum 3 open positions, minimum cash reserve $50.
- Daily loss threshold: $5 including realized and unrealized strategy P&L, with a clearly defined session baseline.
- Maximum new entries per day: 3; exits are not blocked by entry limits.
- Limit to a configurable watchlist of liquid, eligible, fractionable US equities/ETFs; no default investment recommendations required.
- Use actual fills, reserved buying power, outstanding orders and conservative cash accounting. Never use margin buying power or assume unsettled proceeds are reusable. Simulate cash settlement constraints where applicable.
- Daily loss threshold blocks new entries and alerts; it is not a guaranteed maximum loss. Continue risk monitoring and permitted exits.
- Reject stale/missing data, invalid prices, unknown order states, duplicate signals and unsupported order types.
- Persist unique client order IDs before submission; reconcile ambiguous submissions before retrying. Handle partial fills, cancellations and rejected orders.
- Kill switch blocks new entries, cancels outstanding entry orders when possible, preserves protective exits, and reports remaining exposure. Do not automatically cancel all orders or flatten positions without a separately specified policy.
- Paper endpoint only, enforced at startup and in the broker adapter. No live mode toggle in MVP. Default to dry-run/mock broker; paper order submission requires explicit opt-in and validated paper credentials.

## 7. Data and persistence
Supabase PostgreSQL is the system of record; the trading engine runs locally. Rules for this layer:
- Connect directly with psycopg through the session pooler (port 5432). Do not use supabase-py for ledger data: its JSON numbers lose decimal precision and it has no multi-statement transactions.
- The bot logs in as `trading_bot` and switches to `service_role`. RLS is on for all eight tables with no policies. `anon` and `authenticated` get nothing. `service_role` gets SELECT, INSERT and column-limited UPDATE, never DELETE.
- Save an order in its own committed write before submitting it. Save fills and the matching order status in one transaction. Change the in-memory ledger only after the commit.
- Never retry a failed write blindly. On a database outage, send no orders (cancelling waiting purchases is allowed), keep retrying until the session's shutdown time, then reconnect and rebuild state from storage. Never switch to SQLite automatically.
- Put shared queries in `SqlStorage` in `storage.py`. Any schema change needs a new numbered file in both `migrations/sqlite/` and `migrations/postgres/`; never edit an applied migration.
- The user runs PostgreSQL migrations in the Supabase SQL Editor. The bot has no rights to change the schema.
- Tests run on SQLite, and also on a local PostgreSQL when `TEST_DATABASE_URL` is set. Never point tests at Supabase.
- Supabase MCP access is read-only and project-scoped. Never read, print or request the contents of `.env`, and never give database credentials to an LLM or frontend.

Provide SQL migrations for tables: strategy_runs, market_bars (optional retention), signals, orders, fills, positions_snapshots, daily_performance, risk_events. Include timestamps in UTC, strategy/run IDs, unique broker/client order IDs, status and numeric monetary fields. Store no credentials or sensitive account details in logs. Use Decimal or appropriately precise numeric handling for money and fractional quantities. Use a dedicated database role and appropriate access controls. Keep database operations behind an interface so local tests require no external service.

## 8. Suggested repository layout
```text
agentic-ai-trading-platform/
  CLAUDE.md
  README.md
  .env.example
  .gitignore
  pyproject.toml
  config/
    settings.yaml
  src/trading_bot/
    __init__.py
    main.py
    config.py
    scheduler.py
    market_data.py
    strategy.py
    risk.py
    portfolio.py
    broker.py
    reconciliation.py
    storage.py
    postgres_storage.py     # Supabase
    engine.py
    models.py
    alpaca_broker.py        # Alpaca paper adapter
    paper.py                # real-time paper session
    backtest/               # history, replay, comparisons, fixed test rules
    reporting.py
    dashboard/              # read-only Streamlit page: data.py loads, app.py displays
    agents/                 # optional AI news notes; cannot trade
  scripts/
    probe_alpaca.py         # places paper orders only with --place-orders
  migrations/
    sqlite/
    postgres/               # run in the Supabase SQL Editor
  tests/
  data/                     # local, gitignored
```

Use a clean module layout and provide an executable entry point. Do not commit .env, API keys, local databases or logs. Include an .env.example with placeholder names only, such as ALPACA_API_KEY, ALPACA_SECRET_KEY, SUPABASE_DB_URL and optional LLM configuration. Do not print secrets. Use least-privilege credentials.

## 9. Development phases
Status: Phases 1 and 2 are complete; the order probe and first paper session succeeded on 2026-12-28. Phase 3: all four ideas tested so far failed (the last two on 2026-12-30, at the user's request). The user left research decisions to Claude, who chose to keep 2022-2026 unseen. Phase 5 (dashboard) was built before Phase 4. Phase 6 (reliability review) is done offline and awaits a paper session. Phase 4 (AI notes on news) is built and tested with fake models; the user chose Claude Opus 5.6 on 2026-12-30.

AI rules: `agents/` never imports the broker, engine or storage, and no trading code imports `agents/` or reads `data/research/` (`tests/test_research.py` enforces the imports). The model gets no tools, and its output has no buy or sell field. Show its text as plain text, never Markdown. Every call goes through the limits in `agents/model.py`. Do not make a paid call, or raise a limit, without the user's approval.

Dashboard rules: it stays read-only (`read_only=True` storage), bound to 127.0.0.1, and gets no broker or AI keys. Never add a control that trades, cancels or changes settings. The user asked for its one button, Run research (`dashboard/actions.py`): a fixed command in a separate process that reads its own keys.

Backtest rules: tune settings on `develop` (2016-2021) only. Do not download, run or inspect `validate` or `final` without the user's go-ahead, and run `final` once. Never change `backtest/plan.py` pass marks, periods or groups in response to results. Report failures plainly.

Backtest results so far: dip-and-recovery failed on 2016-2021; monthly sector rotation failed on 2016-2021 and 2000-2015 and is dropped. Do not retune it or pick one of its neighbor settings. On 2026-12-30 two more failed on `develop`: dips in an uptrend (dropped) and machine learning entries (`backtest/learn.py`), which beat all random sets but lost 0.02% per trade after base costs. Do not retune the model or loosen the cost assumptions because of that. Nothing has been run on `validate` or `final`.

Machine learning rules: train only on days before the ones being judged, and keep it out of the trading code (`tests/test_learn.py` checks this) unless an approach passes every mark and the user approves. Shadow mode (`backtest/shadow.py`) records what the model would buy on new days, after the close; `main.py` updates it when a paper session has ended. There are two trials, v1 (5 stocks) and v2 (10 stocks), each with its own folder and count. Never edit a running trial, its fixed rules or its recorded guesses; a new idea is a new trial with a stricter percentile. Judge each once, at `SHADOW_TRADES`. They train on 2022 onwards: never report or score results for those years with them.

Scanner roadmap (user's plan, 2026-12-30; details in README.md): Stage 1 is 10 fixed stocks, Stage 2 is 25-50 filtered, Stage 3 is a 100-500 stock scanner, Stage 4 is 1,000+. The user approved switching the bot to the 40 filtered stocks on 2027-01-01. Stage 1 is done. In Stage 2 only 2A, the stock filter (`scanner.py`), is approved and built; 2B (smaller dips) and 2C (ML trial v3) were proposed and are not approved. The filter only suggests: the trading code never reads it, and the bot's list changes only when the user says so. Do not loosen its rules to get a particular stock in. Before each stage, present the architecture, files, database changes, API limits and costs, validation method and steps, then wait for the user's approval. Keep the $200 allocation, position limits and risk controls. Avoid look-ahead, survivorship bias and overfitting, count every trial, and include spreads, slippage and fees. No paid data, and no promoted model or changed trading setting, without the user's approval. A finished stage is not evidence of profit.

User's later goal, not approved work: real money some day. Real money still needs a strategy that passes, months of matching paper results, and a separate reviewed design.

Price sources: the user approved Tiingo (free plan, personal use, never share or commit the data) for historical research. Alpaca's dividend-adjusted prices lack some payouts, such as XLF on 2016-09-19; do not use them for strategies that hold overnight.

1. MVP scaffold: config validation, timezone-aware session scheduling, mock market data, mock broker, deterministic strategy, virtual portfolio, risk controls, local persistence, CLI, logging and unit tests.
2. Alpaca paper integration: verify SDK, market data entitlement, order support, reconciliation, persistent idempotency, paper-only enforcement, calendar and clock integration. (Supabase migration and adapter: done.)
3. Backtesting: historical data, fees/spread/slippage assumptions, out-of-sample testing, benchmark comparison, drawdown, turnover and trade metrics. Paper results and backtests do not guarantee real results.
4. Optional AI research: LangChain + Ollama or Claude, structured outputs, rate limits, caching, cost limits and prompt-injection defenses. No AI order authority.
5. Streamlit dashboard: read-only portfolio, signals, orders, fills, realized/unrealized P&L, risk events, session status and estimated operating costs.
6. Reliability review: restart recovery, disconnections, early closes, partial fills, stale quotes, kill switch, duplicate order prevention and overnight exposure. Real-money trading is explicitly out of scope; it would require a separate reviewed design and user decision.

## 10. First response / coding instructions
Start with Phase 1 only. If working in Claude Code in an empty repo, inspect the directory and create the files; otherwise provide complete file contents with paths. Do not overwrite unrelated files. Include a concise architecture explanation, dependency setup, README commands for Windows PowerShell and macOS/Linux, and a deterministic simulated session that can run outside market hours without waiting for a live session. Make dry-run the default. Include tests for budget enforcement, daily loss entry lock, exits remaining available, trailing stop calculations, duplicate orders, stale data, timezone/calendar behavior, and restart reconciliation where implemented. Clearly mark integration stubs and untested assumptions; do not claim tests passed unless actually run. Run tests if tools are available and report results. End with exact startup commands and a checklist for Phase 2. Do not install paid services, create brokerage orders, or deploy anything without explicit approval.
