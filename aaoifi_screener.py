"""
AAOIFI Shariah Standard No. 21 — Stock Screener (Phase 2 of the halal trading AI)

Two-stage screen:
  1) Business-activity screen  (prohibited core business -> NOT_COMPLIANT)
  2) Financial ratios, all must pass (denominator = market cap, point-in-time):
       interest-bearing debt                      / market cap  < 30%
       cash + interest-bearing deposits/securities / market cap  < 30%
       impermissible income                        / total revenue < 5%

Design rule: FAIL-SAFE. Missing or doubtful data never yields COMPLIANT;
it yields NEEDS_REVIEW, and the trading engine must treat NEEDS_REVIEW as "do not buy".

Usage:
  python aaoifi_screener.py --csv sample_companies.csv
  python aaoifi_screener.py --yf AAPL MSFT PTT.BK CPALL.BK      # needs internet + yfinance
  python aaoifi_screener.py --csv sample_companies.csv --out results.csv --json results.json

Not a fatwa. Have the methodology reviewed by a qualified Shariah advisor.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Iterable, Optional


# --------------------------------------------------------------------------- config
@dataclass(frozen=True)
class AAOIFIConfig:
    max_debt_ratio: float = 0.30
    max_cash_ratio: float = 0.30
    max_impermissible_ratio: float = 0.05
    # Ratios use market cap, which moves daily with price. Flag stocks close to the limit.
    warn_at_fraction_of_limit: float = 0.85  # warn above 85% of a limit (25.5% / 4.25%)


DEFAULT_CONFIG = AAOIFIConfig()

# Keywords matched against sector / industry / business description (lower-case).
PROHIBITED_KEYWORDS: dict[str, list[str]] = {
    "conventional_finance": [
        "banks", "bank", "banking", "insurance", "reinsurance", "mortgage", "credit services",
        "consumer finance", "capital markets", "asset management", "financial data & stock exchanges",
        "leasing", "pawn",
    ],
    "alcohol": ["beverages - wineries", "brewers", "distillers", "wine", "beer", "alcohol", "liquor", "spirits"],
    "gambling": ["gambling", "casino", "casinos", "lottery", "betting"],
    "tobacco": ["tobacco", "cigarette"],
    "pork": ["pork", "swine", "hog"],
    "weapons": ["aerospace & defense", "defense", "weapons", "firearms", "ammunition"],
    "adult_entertainment": ["adult entertainment", "pornography"],
}
# Phrases removed before keyword matching, e.g. Yahoo's "Beverages - Non-Alcoholic"
# (energy drinks like CBG / OSP) must not match "alcohol".
SAFE_PHRASES = ["non-alcoholic", "non alcoholic", "nonalcoholic"]
# Sectors that are not prohibited but often contain mixed revenue -> human review.
REVIEW_KEYWORDS = ["entertainment", "hotels", "resorts", "restaurants", "lodging", "media", "reit"]


def load_exclusions(path: Optional[str] = None) -> dict[str, str]:
    """Human-maintained list of prohibited businesses that industry labels miss.
    File format: one symbol per line, optional '# reason'. Lines starting with # are comments."""
    import os
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "exclusions.txt")
    out: dict[str, str] = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            sym, _, reason = line.partition("#")
            out[sym.strip().upper()] = reason.strip() or "manual exclusion"
    return out


EXCLUSIONS = load_exclusions()


# --------------------------------------------------------------------------- models
class Status(str, Enum):
    COMPLIANT = "COMPLIANT"
    NOT_COMPLIANT = "NOT_COMPLIANT"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass
class FinancialSnapshot:
    symbol: str
    name: str = ""
    sector: str = ""
    industry: str = ""
    as_of: str = ""                                   # date of financial statements
    market_cap: Optional[float] = None
    interest_bearing_debt: Optional[float] = None
    cash_and_interest_securities: Optional[float] = None
    total_revenue: Optional[float] = None
    impermissible_revenue: Optional[float] = None     # interest income + haram revenue lines
    impermissible_is_partial: bool = False            # True if only interest income was available
    manual_business_override: Optional[str] = None    # "PASS" / "FAIL" set by a human reviewer


@dataclass
class ScreenResult:
    symbol: str
    name: str
    status: Status
    business_screen: str                    # PASS / FAIL / REVIEW
    business_reason: str = ""
    debt_ratio: Optional[float] = None
    cash_ratio: Optional[float] = None
    impermissible_ratio: Optional[float] = None
    purification_rate: Optional[float] = None   # share of each dividend to give to charity
    warnings: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    as_of: str = ""

    def to_row(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        d["warnings"] = "; ".join(self.warnings)
        d["reasons"] = "; ".join(self.reasons)
        return d


# --------------------------------------------------------------------------- screening
def business_screen(snap: FinancialSnapshot) -> tuple[str, str]:
    if snap.symbol.upper() in EXCLUSIONS:
        return "FAIL", f"manual exclusion: {EXCLUSIONS[snap.symbol.upper()]}"
    if snap.manual_business_override in ("PASS", "FAIL"):
        return snap.manual_business_override, "manual reviewer override"
    text = f"{snap.sector} | {snap.industry}".lower()
    # Remove phrases that contain a prohibited word but mean the opposite
    for safe in SAFE_PHRASES:
        text = text.replace(safe, " ")
    if not text.strip(" |"):
        return "REVIEW", "no sector/industry data"
    for category, words in PROHIBITED_KEYWORDS.items():
        for w in words:
            if w in text:
                return "FAIL", f"prohibited business: {category} ('{w}')"
    for w in REVIEW_KEYWORDS:
        if w in text:
            return "REVIEW", f"mixed-revenue sector ('{w}') — check revenue breakdown"
    return "PASS", ""


def _ratio(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if num is None or den is None or den <= 0:
        return None
    return max(num, 0.0) / den


def screen(snap: FinancialSnapshot, cfg: AAOIFIConfig = DEFAULT_CONFIG) -> ScreenResult:
    biz, biz_reason = business_screen(snap)
    res = ScreenResult(symbol=snap.symbol, name=snap.name, status=Status.NEEDS_REVIEW,
                       business_screen=biz, business_reason=biz_reason, as_of=snap.as_of)

    res.debt_ratio = _ratio(snap.interest_bearing_debt, snap.market_cap)
    res.cash_ratio = _ratio(snap.cash_and_interest_securities, snap.market_cap)
    res.impermissible_ratio = _ratio(snap.impermissible_revenue, snap.total_revenue)
    res.purification_rate = res.impermissible_ratio

    checks = [
        ("debt/market cap", res.debt_ratio, cfg.max_debt_ratio),
        ("cash+interest securities/market cap", res.cash_ratio, cfg.max_cash_ratio),
        ("impermissible income/revenue", res.impermissible_ratio, cfg.max_impermissible_ratio),
    ]
    failed, missing = False, False
    for label, value, limit in checks:
        if value is None:
            missing = True
            res.reasons.append(f"missing data: {label}")
        elif value >= limit:
            failed = True
            res.reasons.append(f"{label} = {value:.1%} ≥ {limit:.0%}")
        elif value > limit * cfg.warn_at_fraction_of_limit:
            res.warnings.append(f"{label} = {value:.1%}, close to {limit:.0%} limit")

    if snap.impermissible_is_partial:
        res.warnings.append("impermissible income = interest income only; non-interest haram revenue not verified")

    # Decision order: any hard fail wins, then any uncertainty -> review.
    if biz == "FAIL" or failed:
        res.status = Status.NOT_COMPLIANT
        if biz == "FAIL":
            res.reasons.insert(0, biz_reason)
    elif biz == "REVIEW" or missing:
        res.status = Status.NEEDS_REVIEW
        if biz == "REVIEW":
            res.reasons.insert(0, biz_reason)
    else:
        res.status = Status.COMPLIANT
    return res


def purification_amount(dividend_received: float, result: ScreenResult) -> Optional[float]:
    """Amount of a dividend to give away to charity (purification)."""
    if result.purification_rate is None:
        return None
    return round(dividend_received * result.purification_rate, 2)


# --------------------------------------------------------------------------- data providers
def _f(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s == "" or s.lower() in ("nan", "none", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def load_csv(path: str) -> list[FinancialSnapshot]:
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out.append(FinancialSnapshot(
                symbol=r["symbol"].strip(),
                name=r.get("name", "").strip(),
                sector=r.get("sector", "").strip(),
                industry=r.get("industry", "").strip(),
                as_of=r.get("as_of", "").strip(),
                market_cap=_f(r.get("market_cap")),
                interest_bearing_debt=_f(r.get("interest_bearing_debt")),
                cash_and_interest_securities=_f(r.get("cash_and_interest_securities")),
                total_revenue=_f(r.get("total_revenue")),
                impermissible_revenue=_f(r.get("impermissible_revenue")),
                impermissible_is_partial=str(r.get("impermissible_is_partial", "")).lower() in ("1", "true", "yes"),
                manual_business_override=(r.get("manual_business_override") or "").strip().upper() or None,
            ))
    return out


def read_symbol_file(path: str) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]


def load_yfinance(symbols: Iterable[str]) -> list[FinancialSnapshot]:
    """Best-effort free source. Thai stocks use the .BK suffix (e.g. PTT.BK).
    Limitations: 'Total Debt' may include lease liabilities (conservative);
    impermissible revenue = interest income only -> flagged as partial."""
    import yfinance as yf  # lazy import

    def pick(df, *keys):
        if df is None or df.empty:
            return None, ""
        for k in keys:
            if k in df.index:
                col = df.columns[0]  # most recent period
                return _f(df.loc[k, col]), str(col)[:10]
        return None, ""

    out = []
    symbols = list(symbols)
    for n, sym in enumerate(symbols, 1):
        print(f"  fetching {n}/{len(symbols)} {sym}...", file=sys.stderr)
        t = yf.Ticker(sym)
        try:
            info = t.info or {}
        except Exception:
            info = {}
        try:
            bs = t.balance_sheet
            inc = t.financials
        except Exception:
            bs = inc = None   # -> missing data -> NEEDS_REVIEW (fail-safe)
        debt, as_of = pick(bs, "Total Debt")
        cash, _ = pick(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents")
        rev, _ = pick(inc, "Total Revenue", "Operating Revenue")
        interest, _ = pick(inc, "Interest Income", "Interest Income Non Operating")
        out.append(FinancialSnapshot(
            symbol=sym, name=info.get("shortName", ""), sector=info.get("sector", ""),
            industry=info.get("industry", ""), as_of=as_of, market_cap=_f(info.get("marketCap")),
            interest_bearing_debt=debt, cash_and_interest_securities=cash, total_revenue=rev,
            impermissible_revenue=interest if interest is not None else None,
            impermissible_is_partial=True,
        ))
    return out


# --------------------------------------------------------------------------- CLI
def _pct(v: Optional[float]) -> str:
    return "  n/a " if v is None else f"{v:6.1%}"


def print_table(results: list[ScreenResult]) -> None:
    print(f"{'SYMBOL':<10}{'STATUS':<15}{'BIZ':<8}{'DEBT':>8}{'CASH':>8}{'IMPURE':>8}  NOTES")
    print("-" * 100)
    for r in results:
        notes = "; ".join(r.reasons + r.warnings)
        print(f"{r.symbol:<10}{r.status.value:<15}{r.business_screen:<8}"
              f"{_pct(r.debt_ratio):>8}{_pct(r.cash_ratio):>8}{_pct(r.impermissible_ratio):>8}  {notes}")
    counts = {s: sum(r.status == s for r in results) for s in Status}
    print("-" * 100)
    print("  ".join(f"{s.value}: {n}" for s, n in counts.items()))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="AAOIFI Std. 21 stock screener")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", help="CSV of financial snapshots")
    src.add_argument("--yf", nargs="+", metavar="SYMBOL", help="fetch from Yahoo Finance via yfinance")
    src.add_argument("--yf-file", metavar="FILE", help="text file with one symbol per line (# = comment)")
    p.add_argument("--out", help="write results CSV")
    p.add_argument("--json", help="write results JSON")
    a = p.parse_args(argv)

    if a.csv:
        snaps = load_csv(a.csv)
    else:
        symbols = a.yf or read_symbol_file(a.yf_file)
        snaps = load_yfinance(symbols)
    results = [screen(s) for s in snaps]
    print_table(results)

    rows = [r.to_row() for r in results]
    if a.out and rows:
        with open(a.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
