-- SQLite cannot change a CHECK constraint, so the orders table is rebuilt.
-- Foreign keys are off while migrations run (see SQLiteStorage).

CREATE TABLE orders_new (
    client_order_id TEXT PRIMARY KEY,
    broker_order_id TEXT UNIQUE,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES strategy_runs(run_id),
    session_date TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type   TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET', 'STOP', 'STOP_LIMIT')),
    qty          TEXT NOT NULL,
    limit_price  TEXT,
    filled_qty   TEXT NOT NULL DEFAULT '0',
    status       TEXT NOT NULL,
    reason       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    stop_price    TEXT,
    time_in_force TEXT NOT NULL DEFAULT 'DAY' CHECK (time_in_force IN ('DAY', 'GTC')),
    purpose       TEXT NOT NULL CHECK (purpose IN ('ENTRY', 'STOP', 'EXIT')),
    CHECK ((order_type IN ('LIMIT', 'STOP_LIMIT')) = (limit_price IS NOT NULL)),
    CHECK ((order_type IN ('STOP', 'STOP_LIMIT')) = (stop_price IS NOT NULL)),
    CHECK ((purpose = 'ENTRY') = (side = 'BUY'))
);

INSERT INTO orders_new
SELECT client_order_id, broker_order_id, strategy_id, run_id, session_date, symbol, side,
       order_type, qty, limit_price, filled_qty, status, reason, created_at, updated_at,
       NULL, 'DAY', CASE side WHEN 'BUY' THEN 'ENTRY' ELSE 'EXIT' END
FROM orders ORDER BY rowid;

DROP TABLE orders;
ALTER TABLE orders_new RENAME TO orders;

CREATE INDEX idx_orders_strategy_status ON orders (strategy_id, status);
CREATE UNIQUE INDEX idx_orders_one_working_sell ON orders (strategy_id, symbol)
    WHERE side = 'SELL'
      AND status IN ('PENDING_SUBMIT', 'UNKNOWN', 'ACCEPTED', 'PARTIALLY_FILLED');
