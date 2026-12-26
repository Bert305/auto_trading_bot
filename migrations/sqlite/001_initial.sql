-- Money and quantities are TEXT holding exact decimal strings, because SQLite
-- has no exact decimal type. The Phase 2 PostgreSQL version should use NUMERIC.
-- All *_at / bar_* timestamps are UTC ISO-8601; session_date is the ET date.

CREATE TABLE strategy_runs (
    run_id       TEXT PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    mode         TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL
);

CREATE TABLE market_bars (
    symbol       TEXT NOT NULL,
    bar_start    TEXT NOT NULL,
    bar_end      TEXT NOT NULL,
    open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
    volume       INTEGER NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    PRIMARY KEY (run_id, symbol, bar_start)
);

CREATE TABLE signals (
    id           INTEGER PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    symbol       TEXT NOT NULL,
    bar_end      TEXT NOT NULL,
    action       TEXT NOT NULL,
    price        TEXT NOT NULL,
    reason       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (strategy_id, symbol, bar_end, action)
);

CREATE TABLE orders (
    client_order_id TEXT PRIMARY KEY,
    broker_order_id TEXT UNIQUE,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    session_date TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type   TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET')),
    qty          TEXT NOT NULL,
    limit_price  TEXT,
    filled_qty   TEXT NOT NULL DEFAULT '0',
    status       TEXT NOT NULL,
    reason       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX idx_orders_strategy_status ON orders (strategy_id, status);

CREATE TABLE fills (
    fill_id         TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL REFERENCES orders(client_order_id),
    strategy_id  TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    qty          TEXT NOT NULL,
    price        TEXT NOT NULL,
    filled_at    TEXT NOT NULL
);

CREATE TABLE positions_snapshots (
    id           INTEGER PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    symbol       TEXT NOT NULL,
    qty          TEXT NOT NULL,
    avg_price    TEXT NOT NULL,
    mark_price   TEXT NOT NULL,
    peak_price   TEXT NOT NULL,
    opened_at    TEXT NOT NULL,
    captured_at  TEXT NOT NULL
);
CREATE INDEX idx_snapshots_symbol ON positions_snapshots (strategy_id, symbol, id);

CREATE TABLE daily_performance (
    strategy_id     TEXT NOT NULL,
    session_date    TEXT NOT NULL,
    baseline_equity TEXT NOT NULL,
    ending_equity   TEXT NOT NULL,
    realized_pnl    TEXT NOT NULL,
    unrealized_pnl  TEXT NOT NULL,
    loss_locked     INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (strategy_id, session_date)
);

CREATE TABLE risk_events (
    id           INTEGER PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    kind         TEXT NOT NULL,
    severity     TEXT NOT NULL,
    symbol       TEXT,
    message      TEXT NOT NULL,
    occurred_at  TEXT NOT NULL
);
