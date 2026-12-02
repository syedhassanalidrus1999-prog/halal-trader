"""
Copy local paper-trading history (SQLite) into Postgres (Railway), so nothing is lost.

  python migrate_to_postgres.py --url "postgresql://..."                 # both paper.db and paper_us.db
  python migrate_to_postgres.py --url "postgresql://..." --market us     # only one
  (or set DATABASE_URL instead of --url)

Refuses to overwrite a Postgres portfolio that already has data unless --replace is given.
"""
from __future__ import annotations

import argparse
import os
import sys

from paper_trader import PROFILES
from storage import TABLES, Store


def migrate(sqlite_path: str, url: str, schema: str, replace: bool = False) -> dict[str, int]:
    src = Store(sqlite_path)
    if src.get("cash") is None:
        raise SystemExit(f"{sqlite_path}: no portfolio found.")
    dst = Store(url, schema=schema)
    if dst.get("cash") is not None:
        if not replace:
            raise SystemExit(f"Postgres schema '{schema}' already has a portfolio. Use --replace to overwrite.")
    dst.reset()
    counts = {}
    for table, (cols, pk) in TABLES.items():
        names = [c for c, _ in cols if not (c == "id" and pk == ["id"])]   # let Postgres number the rows
        order = " ORDER BY id" if pk == ["id"] else ""
        rows = src.query(f"SELECT {', '.join(names)} FROM {table}{order}")
        for r in rows:
            dst.insert(table, dict(zip(names, r)))
        counts[table] = len(rows)
    dst.commit()
    src.close()
    dst.close()
    return counts


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Migrate SQLite paper portfolios to Postgres")
    p.add_argument("--url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--market", choices=list(PROFILES))
    p.add_argument("--replace", action="store_true")
    a = p.parse_args(argv)
    if not a.url:
        print("Give --url postgresql://... or set DATABASE_URL")
        return 1
    markets = [a.market] if a.market else list(PROFILES)
    for m in markets:
        f = PROFILES[m].db
        if not os.path.exists(f):
            print(f"[{m}] {f} not found, skipped")
            continue
        counts = migrate(f, a.url, m, a.replace)
        print(f"[{m}] {f} -> Postgres schema '{m}': " + ", ".join(f"{t} {n}" for t, n in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
