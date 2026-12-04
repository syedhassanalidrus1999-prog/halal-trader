"""
Storage for paper trading: SQLite (local file) or PostgreSQL (Railway).

  Store("paper.db")                                  -> SQLite file
  Store("postgresql://user:pass@host/db", schema="us") -> Postgres, tables inside schema "us"

Each market (th / us) gets its own schema in Postgres, so one database holds both portfolios.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date
from typing import Any, Iterable, Optional

# table -> (columns with SQLite types, primary key columns; "id" = auto increment)
TABLES: dict[str, tuple[list[tuple[str, str]], list[str]]] = {
    "meta": ([("key", "TEXT"), ("value", "TEXT")], ["key"]),
    "holdings": ([("book", "TEXT"), ("symbol", "TEXT"), ("qty", "REAL")], ["book", "symbol"]),
    "trades": ([("id", "SERIAL"), ("date", "TEXT"), ("symbol", "TEXT"), ("side", "TEXT"),
                ("qty", "REAL"), ("price", "REAL"), ("fee", "REAL")], ["id"]),
    "rejected": ([("id", "SERIAL"), ("date", "TEXT"), ("symbol", "TEXT"), ("side", "TEXT"),
                  ("qty", "REAL"), ("reasons", "TEXT")], ["id"]),
    "screenings": ([("date", "TEXT"), ("symbol", "TEXT"), ("status", "TEXT"), ("debt_ratio", "REAL"),
                    ("cash_ratio", "REAL"), ("impermissible_ratio", "REAL"), ("reasons", "TEXT")],
                   ["date", "symbol"]),
    "rebalances": ([("month", "TEXT"), ("date", "TEXT"), ("targets", "TEXT")], ["month"]),
    "dividends": ([("date", "TEXT"), ("book", "TEXT"), ("symbol", "TEXT"), ("qty", "REAL"), ("dps", "REAL"),
                   ("net_amount", "REAL"), ("purification_rate", "REAL"), ("purification_amount", "REAL"),
                   ("donated", "INTEGER")], ["date", "book", "symbol"]),
    "equity": ([("date", "TEXT"), ("cash", "REAL"), ("holdings_value", "REAL"), ("total", "REAL"),
                ("benchmark", "REAL"), ("contrib", "REAL")], ["date"]),
    "deposits": ([("month", "TEXT"), ("date", "TEXT"), ("amount", "REAL")], ["month"]),
    "prices": ([("date", "TEXT"), ("symbol", "TEXT"), ("close", "REAL")], ["date", "symbol"]),
}


def _ddl(table: str, pg: bool) -> str:
    cols, pk = TABLES[table]
    parts = []
    for name, typ in cols:
        if typ == "SERIAL":
            parts.append(f"{name} SERIAL PRIMARY KEY" if pg else f"{name} INTEGER PRIMARY KEY AUTOINCREMENT")
        else:
            t = "DOUBLE PRECISION" if (pg and typ == "REAL") else typ
            default = " DEFAULT 0" if name == "donated" else ""
            parts.append(f"{name} {t}{default}")
    if pk != ["id"]:
        parts.append(f"PRIMARY KEY ({', '.join(pk)})")
    return f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(parts)})"


def is_postgres_url(s: Optional[str]) -> bool:
    return bool(s) and s.startswith(("postgres://", "postgresql://"))


class Store:
    def __init__(self, target: str = "paper.db", schema: Optional[str] = None):
        self.target = target
        self.pg = is_postgres_url(target)
        self.schema = schema or "public"
        if self.pg:
            import psycopg
            url = target.replace("postgres://", "postgresql://", 1)
            self.db = psycopg.connect(url)
            with self.db.cursor() as c:
                c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
                c.execute(f'SET search_path TO "{self.schema}"')
        else:
            self.db = sqlite3.connect(target)
        self._create()

    # ------------------------------------------------------------------ low level
    def _create(self):
        for t in TABLES:
            self.execute(_ddl(t, self.pg))
        self._add_missing_columns()
        self.commit()

    def _columns(self, table: str) -> set[str]:
        if self.pg:
            rows = self.query("SELECT column_name FROM information_schema.columns "
                              "WHERE table_schema=? AND table_name=?", (self.schema, table))
            return {r[0] for r in rows}
        return {r[1] for r in self.query(f"PRAGMA table_info({table})")}

    def _add_missing_columns(self):
        """Databases created by older versions get new columns added (e.g. equity.contrib)."""
        for t, (cols, _) in TABLES.items():
            have = self._columns(t)
            for name, typ in cols:
                if name not in have and typ != "SERIAL":
                    t2 = "DOUBLE PRECISION" if (self.pg and typ == "REAL") else typ
                    self.execute(f"ALTER TABLE {t} ADD COLUMN {name} {t2}")

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def execute(self, sql: str, params: Iterable[Any] = ()):
        cur = self.db.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[tuple]:
        return list(self.execute(sql, params).fetchall())

    def scalar(self, sql: str, params: Iterable[Any] = ()):
        r = self.execute(sql, params).fetchone()
        return r[0] if r else None

    def upsert(self, table: str, row: dict) -> None:
        cols = list(row)
        ph = ", ".join(["?"] * len(cols))
        if self.pg:
            pk = TABLES[table][1]
            upd = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in pk) or f"{pk[0]}=EXCLUDED.{pk[0]}"
            sql = (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph}) "
                   f"ON CONFLICT ({', '.join(pk)}) DO UPDATE SET {upd}")
        else:
            sql = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})"
        self.execute(sql, row.values())

    def insert_ignore(self, table: str, row: dict) -> bool:
        cols = list(row)
        ph = ", ".join(["?"] * len(cols))
        if self.pg:
            sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph}) ON CONFLICT DO NOTHING"
        else:
            sql = f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({ph})"
        return self.execute(sql, row.values()).rowcount > 0

    def insert(self, table: str, row: dict) -> None:
        cols = list(row)
        self.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['?'] * len(cols))})",
                     row.values())

    def read_df(self, sql: str):
        import pandas as pd
        cur = self.execute(sql)
        cols = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def has_table(self, table: str, schema: Optional[str] = None) -> bool:
        """True if the table exists (schema defaults to this store's; SQLite has no schemas)."""
        if self.pg:
            return self.scalar("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=? AND table_name=?",
                               (schema or self.schema, table)) > 0
        if schema and schema != self.schema:
            return False
        return self.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)) > 0

    def close(self):
        self.db.close()

    def reset(self) -> None:
        """Delete all data of this portfolio."""
        if self.pg:
            self.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
            self.execute(f'CREATE SCHEMA "{self.schema}"')
            self.execute(f'SET search_path TO "{self.schema}"')
        else:
            for t in TABLES:
                self.execute(f"DROP TABLE IF EXISTS {t}")
        self.commit()
        self._create()

    # ------------------------------------------------------------------ domain helpers
    def get(self, key, default=None):
        r = self.scalar("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(r) if r is not None else default

    def set(self, key, value):
        self.upsert("meta", {"key": key, "value": json.dumps(value)})

    def holdings(self, book: str) -> dict[str, float]:
        return {s: q for s, q in self.query(
            "SELECT symbol, qty FROM holdings WHERE book=? AND qty > 1e-9", (book,))}

    def save_holdings(self, book: str, h: dict[str, float]):
        self.execute("DELETE FROM holdings WHERE book=?", (book,))
        for s, q in h.items():
            if q > 1e-9:
                self.insert("holdings", {"book": book, "symbol": s, "qty": round(q, 6)})

    def latest_screens(self) -> dict[str, tuple[str, date, Optional[float]]]:
        r = self.scalar("SELECT MAX(date) FROM screenings")
        if not r:
            return {}
        rows = self.query("SELECT symbol, status, impermissible_ratio FROM screenings WHERE date=?", (r,))
        return {s: (st, date.fromisoformat(r), imp) for s, st, imp in rows}

    def has_deposit(self, month: str) -> bool:
        return self.scalar("SELECT 1 FROM deposits WHERE month=?", (month,)) is not None

    def has_rebalance(self, month: str) -> bool:
        return self.scalar("SELECT 1 FROM rebalances WHERE month=?", (month,)) is not None

    def last_price_dates(self) -> dict[str, str]:
        return {s: d for s, d in self.query("SELECT symbol, MAX(date) FROM prices GROUP BY symbol")}

    def count(self, table: str) -> int:
        return int(self.scalar(f"SELECT COUNT(*) FROM {table}"))


def default_target(market_db_file: str, override: Optional[str] = None) -> str:
    """--db flag wins, then DATABASE_URL (Railway), then the local SQLite file."""
    return override or os.environ.get("DATABASE_URL") or market_db_file
