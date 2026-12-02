-- PostgreSQL schema for the halal trading system (screening history + purification ledger)

CREATE TABLE IF NOT EXISTS screening_results (
    id                   BIGSERIAL PRIMARY KEY,
    symbol               TEXT        NOT NULL,
    screened_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    financials_as_of     DATE,
    methodology          TEXT        NOT NULL DEFAULT 'AAOIFI-21',
    status               TEXT        NOT NULL CHECK (status IN ('COMPLIANT','NOT_COMPLIANT','NEEDS_REVIEW')),
    business_screen      TEXT        NOT NULL CHECK (business_screen IN ('PASS','FAIL','REVIEW')),
    business_reason      TEXT,
    debt_ratio           NUMERIC(8,5),
    cash_ratio           NUMERIC(8,5),
    impermissible_ratio  NUMERIC(8,5),
    warnings             TEXT,
    reasons              TEXT,
    source               TEXT        -- 'csv', 'yfinance', 'musaffa', ...
);
CREATE INDEX IF NOT EXISTS idx_screen_symbol_time ON screening_results (symbol, screened_at DESC);

-- Latest verdict per symbol: the trading engine may only BUY where status = 'COMPLIANT'.
CREATE OR REPLACE VIEW latest_screening AS
SELECT DISTINCT ON (symbol) *
FROM screening_results
ORDER BY symbol, screened_at DESC;

-- Human decisions for NEEDS_REVIEW stocks (audit trail).
CREATE TABLE IF NOT EXISTS manual_reviews (
    id           BIGSERIAL PRIMARY KEY,
    symbol       TEXT        NOT NULL,
    decision     TEXT        NOT NULL CHECK (decision IN ('PASS','FAIL')),
    reviewer     TEXT        NOT NULL,
    note         TEXT,
    reviewed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Dividend purification ledger.
CREATE TABLE IF NOT EXISTS purification_ledger (
    id                  BIGSERIAL PRIMARY KEY,
    symbol              TEXT          NOT NULL,
    dividend_date       DATE          NOT NULL,
    dividend_amount     NUMERIC(18,2) NOT NULL,
    purification_rate   NUMERIC(8,5)  NOT NULL,
    purification_amount NUMERIC(18,2) GENERATED ALWAYS AS (round(dividend_amount * purification_rate, 2)) STORED,
    donated             BOOLEAN       NOT NULL DEFAULT FALSE,
    donated_at          TIMESTAMPTZ
);

-- Total still owed to charity.
CREATE OR REPLACE VIEW purification_outstanding AS
SELECT COALESCE(SUM(purification_amount), 0) AS amount_to_donate
FROM purification_ledger WHERE NOT donated;
