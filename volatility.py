"""
volatility.py — dnevno beleženje volatilnosti za delnice nad MIN_MARKET_CAP

Every trading day, after the growth scan, records per stock:
  - from daily prices: realized volatility (HV), ATR and Bollinger width, with the
    one-year percentiles of HV20 and of the width (a squeeze shows as a low one);
  - from Yahoo's option chains: our own implied volatility (IV30, IV90), the
    25-delta skew, put/call volume and open interest, and the implied earnings move;
  - once per day: VIX, VIX3M and the 13-week T-bill rate.
Yahoo keeps no history of option prices, so a day that is not recorded is lost
for good, and IV Rank (where today's IV sits in its own one-year range) needs
that history.

Stored in SQLite (DB_FILE). Volatilities are annualized decimals (0.30 = 30 %),
ATR, Bollinger width and the earnings move are fractions of the price,
percentiles are 0–100.
"""
import math
import os
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.optimize import brentq

import data_provider as dp

DB_FILE   = "vol_history.db"
COPY_FILE = "vol_history_kopija.db"   # consistent snapshot written after each run; the PC copies it weekly
ET        = ZoneInfo("America/New_York")

TRADING_DAYS     = 252
MAX_REL_SPREAD   = 0.25   # quotes whose bid/ask spread is over 25 % of the mid are not priced
ATM_BAND         = 0.10   # at-the-money figures come from strikes within 10 % of the forward
MIN_DTE_NEAR     = 7      # an expiry closer than this is too noisy to anchor IV30
EARNINGS_HORIZON = 45     # days ahead within which an earnings move is priced
SKEW_DELTA       = 0.25
DEFAULT_RATE     = 0.04   # only if the T-bill rate can't be fetched; moves IV by a hair

_state: dict = {"running": False, "last": None}   # last = summary of the latest run in this process

SCHEMA = """
CREATE TABLE IF NOT EXISTS vol_daily (
    ticker             TEXT NOT NULL,
    date               TEXT NOT NULL,      -- trading day (New York) the closes and quotes belong to
    close              REAL,
    hv10               REAL,               -- Yang-Zhang realized volatility over 10/20/60 days
    hv20               REAL,
    hv60               REAL,
    hv20_cc            REAL,               -- close-to-close over 20 days, the classic figure to set against IV
    hv20_pctl          REAL,               -- where hv20 sits among the previous 252 days
    atr14_pct          REAL,
    bbw20              REAL,               -- Bollinger band width (4 sd / 20-day mean)
    bbw20_pctl         REAL,
    iv30               REAL,               -- at-the-money IV, interpolated to 30 / 90 days
    iv90               REAL,
    iv30_yahoo         REAL,               -- the same from Yahoo's own IV field, for comparison
    skew25             REAL,               -- IV of the 25-delta put minus that of the 25-delta call
    call_volume        INTEGER,            -- volume / open interest in the expiries fetched that day
    put_volume         INTEGER,
    call_oi            INTEGER,
    put_oi             INTEGER,
    earnings_date      TEXT,
    earnings_estimated INTEGER,            -- 1 when Yahoo marks the date as an estimate
    earnings_expiry    TEXT,
    earnings_move      REAL,               -- ATM straddle of the first expiry after earnings / price
    expiries           TEXT,               -- the expiries fetched, for checking
    recorded_at        TEXT NOT NULL,
    PRIMARY KEY (ticker, date)
);
CREATE TABLE IF NOT EXISTS market_daily (
    date        TEXT PRIMARY KEY,
    vix         REAL,
    vix3m       REAL,
    irx         REAL,                      -- 13-week T-bill yield in percent
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    date             TEXT,
    started_at       TEXT,
    finished_at      TEXT,
    tickers          INTEGER,
    rows             INTEGER,
    with_iv          INTEGER,
    yahoo_calls      INTEGER,
    yahoo_failed     INTEGER,
    rate_limit_waits INTEGER,
    skipped          TEXT,
    note             TEXT
);
"""


# ═══════════════════════════════════════════════════════════════════════════════
# FROM PRICES
# ═══════════════════════════════════════════════════════════════════════════════

def _pctl(series: pd.Series) -> float | None:
    """Percentile (0–100) of the last value among the previous TRADING_DAYS values."""
    s = series.dropna()
    if len(s) < 100:
        return None
    past = s.iloc[-TRADING_DAYS - 1:-1]
    return float((past < s.iloc[-1]).mean() * 100)


def price_metrics(df: pd.DataFrame) -> dict:
    """HV, ATR and Bollinger width from daily Open/High/Low/Close (2 years of
    rows gives the one-year percentiles a full year). {} under 80 usable rows."""
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df = df[(df > 0).all(axis=1)]
    if len(df) < 80:
        return {}
    o, h, l, c = (np.log(df[k]) for k in ("Open", "High", "Low", "Close"))
    overnight  = o - c.shift(1)
    open_close = c - o
    rogers_satchell = (h - c) * (h - o) + (l - c) * (l - o)

    def yang_zhang(n: int) -> pd.Series:
        k = 0.34 / (1.34 + (n + 1) / (n - 1))
        var = (overnight.rolling(n).var() + k * open_close.rolling(n).var()
               + (1 - k) * rogers_satchell.rolling(n).mean())
        return np.sqrt(var.clip(lower=0) * TRADING_DAYS)

    hv20 = yang_zhang(20)
    close = df["Close"]
    prev = close.shift(1)
    true_range = pd.concat([df["High"] - df["Low"], (df["High"] - prev).abs(),
                            (df["Low"] - prev).abs()], axis=1).max(axis=1)
    atr14 = true_range.ewm(alpha=1 / 14, adjust=False).mean()          # Wilder
    bbw = 4 * close.rolling(20).std(ddof=0) / close.rolling(20).mean()

    def last(s):
        v = s.iloc[-1]
        return None if pd.isna(v) else round(float(v), 6)

    return {
        "close":      round(float(close.iloc[-1]), 4),
        "hv10":       last(yang_zhang(10)),
        "hv20":       last(hv20),
        "hv60":       last(yang_zhang(60)),
        "hv20_cc":    last(c.diff().rolling(20).std() * math.sqrt(TRADING_DAYS)),
        "hv20_pctl":  _pctl(hv20),
        "atr14_pct":  last(atr14 / close),
        "bbw20":      last(bbw),
        "bbw20_pctl": _pctl(bbw),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# FROM OPTIONS
# ═══════════════════════════════════════════════════════════════════════════════
# Black's model on the forward price. The forward comes from put-call parity, so
# dividends need no separate input. Strikes are priced on their out-of-the-money
# side where it matters (skew), which keeps the early-exercise premium of these
# American options out of the way; at the money it is small for short expiries.

def _ncdf(x: float) -> float:
    # erfc, not 1 + erf: keeps its precision far in the left tail, where cheap
    # out-of-the-money options are priced
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def black_price(F: float, K: float, T: float, r: float, sigma: float, call: bool) -> float:
    sd = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    disc = math.exp(-r * T)
    if call:
        return disc * (F * _ncdf(d1) - K * _ncdf(d2))
    return disc * (K * _ncdf(-d2) - F * _ncdf(-d1))


def implied_vol(price: float, F: float, K: float, T: float, r: float, call: bool) -> float | None:
    """σ for which Black's price equals `price`; None outside the no-arbitrage bounds."""
    disc = math.exp(-r * T)
    lower = disc * max(F - K, 0.0) if call else disc * max(K - F, 0.0)
    upper = disc * F if call else disc * K
    if not (lower < price < upper):
        return None
    try:
        return brentq(lambda s: black_price(F, K, T, r, s, call) - price, 1e-4, 5.0, xtol=1e-7)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def forward_delta(F: float, K: float, T: float, sigma: float, call: bool) -> float:
    sd = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sd * sd) / sd
    return _ncdf(d1) if call else _ncdf(d1) - 1.0


def _usable_quotes(df: pd.DataFrame) -> pd.DataFrame:
    """Rows with a two-sided quote tight enough to price, indexed by strike, with a mid."""
    d = df[["strike", "bid", "ask", "impliedVolatility"]].dropna(subset=["strike", "bid", "ask"])
    d = d[(d["bid"] > 0) & (d["ask"] >= d["bid"])].copy()
    d["mid"] = (d["bid"] + d["ask"]) / 2
    d = d[(d["ask"] - d["bid"]) / d["mid"] <= MAX_REL_SPREAD]
    d = d.drop_duplicates("strike").set_index("strike").sort_index()
    return d


def _interp_at(x: float, x1: float, y1: float, x2: float, y2: float) -> float:
    return y1 if x2 == x1 else y1 + (y2 - y1) * (x - x1) / (x2 - x1)


def chain_metrics(calls: pd.DataFrame, puts: pd.DataFrame, spot: float, T: float, r: float) -> dict | None:
    """For one expiry: forward, ATM IV (ours and Yahoo's), ATM straddle and the
    25-delta skew. None when not a single quote is usable."""
    c, p = _usable_quotes(calls), _usable_quotes(puts)
    both = c.index.intersection(p.index)
    if c.empty and p.empty:
        return None

    # Forward from put-call parity, only at strikes within 5 % of the price: far
    # from the money one side is tiny and the other mostly intrinsic, and a stale
    # quote there once put the forward 4 % off (SONY, TPR on 2026-11-27: IV 130 %
    # instead of 30–50 %). It must also fit carry: rate minus at most ~10 %/year
    # of dividends, plus 3 % for a dividend paid inside a short window.
    F = spot * math.exp(r * T)
    near = [k for k in both if abs(k / spot - 1) <= 0.05]
    if near:
        diff = c.loc[near, "mid"] - p.loc[near, "mid"]
        k0 = float(diff.abs().idxmin())
        parity = k0 + math.exp(r * T) * float(diff[k0])
        if parity > 0 and abs(math.log(parity / spot) - r * T) <= 0.03 + 0.10 * T:
            F = parity

    # Drop strikes whose call and put disagree with that forward: adjusted
    # contracts after a spin-off or special dividend share the expiry with the
    # standard ones but deliver more (SONY's Jan-2027 chain after the Sony
    # Financial spin-off: strikes 26–29 at ~5 $ over the standard 25/27.5/30,
    # which made the ATM IV 131 %). Checked within ATM_BAND × 1.5 of the forward;
    # further out an American put's early-exercise value would trip the check.
    grow = math.exp(r * T)
    bad = [k for k in both if abs(k / F - 1) <= 1.5 * ATM_BAND and
           abs(k + grow * (c.at[k, "mid"] - p.at[k, "mid"]) - F)
           > 0.01 * F + grow * (c.at[k, "ask"] - c.at[k, "bid"] + p.at[k, "ask"] - p.at[k, "bid"]) / 2]
    if bad:
        c, p = c.drop(index=bad), p.drop(index=bad)
        both = c.index.intersection(p.index)

    def iv(k: float, call: bool) -> float | None:
        q = c if call else p
        return implied_vol(float(q.at[k, "mid"]), F, k, T, r, call) if k in q.index else None

    def mean(vals):
        vals = [v for v in vals if v is not None and not pd.isna(v) and v > 0]
        return sum(vals) / len(vals) if vals else None

    def at_forward(value_at, pool) -> float | None:
        """value_at(strike) interpolated linearly to F between the nearest strikes
        of pool around it that have a value: up to 3 strikes out on each side, and
        none further than ATM_BAND from F (an illiquid chain gets no ATM figure
        rather than one bridged from far-off strikes: L, EQNR on 2026-11-27)."""
        strikes = sorted(k for k in pool if abs(k / F - 1) <= ATM_BAND)
        below = [k for k in reversed(strikes) if k <= F][:3]
        above = [k for k in strikes if k >= F][:3]
        lo = next(((k, v) for k in below if (v := value_at(k)) is not None), None)
        hi = next(((k, v) for k in above if (v := value_at(k)) is not None), None)
        if lo is None or hi is None:
            return None
        return _interp_at(F, lo[0], lo[1], hi[0], hi[1])

    def atm(value_at) -> float | None:
        """Prefer strikes whose call and put both passed the parity check. A
        one-sided quote can't be checked (SONY's adjusted 28 call had no usable
        put), so those only count when no checked strike brackets F, and only
        within 2× of the nearest checked strike's value when there is one."""
        got = at_forward(value_at, both)
        if got is not None:
            return got
        checked = sorted((abs(k - F), v) for k in both
                         if abs(k / F - 1) <= ATM_BAND and (v := value_at(k)) is not None)
        ref = checked[0][1] if checked else None

        def plausible(k):
            v = value_at(k)
            return v if v is None or ref is None or 0.5 * ref <= v <= 2 * ref else None

        return at_forward(plausible, set(c.index) | set(p.index))

    def out_of_money(value):
        """value(k, call) from the strike's out-of-the-money side only: puts below
        F, calls above, both within 1 % of F (as Cboe's VIX does). In-the-money
        quotes are mostly intrinsic, so their IV swings on any stale price (on
        2026-11-27 ACGL's 120 put sat at 30 $ against 10 $ intrinsic: IV 143 %)."""
        def at(k):
            if abs(k / F - 1) <= 0.01:
                return mean([value(k, True), value(k, False)])
            return value(k, k > F)
        return at

    def yahoo_iv(k, call):
        q = c if call else p
        return q["impliedVolatility"].get(k) if k in q.index else None

    atm_iv = atm(out_of_money(iv))
    atm_iv_yahoo = atm(out_of_money(lambda k, call: mean([yahoo_iv(k, call)])))
    straddle = at_forward(lambda k: float(c.at[k, "mid"] + p.at[k, "mid"]), both)

    def iv_at_delta(call: bool) -> float | None:
        """IV where |delta| = SKEW_DELTA on the out-of-the-money side, walking out from F."""
        q = c if call else p
        ks = [k for k in q.index if (k > F if call else k < F)]
        ks = ks if call else list(reversed(ks))
        prev = None
        for k in ks[:60]:
            v = iv(k, call)
            if v is None:
                continue
            d = abs(forward_delta(F, k, T, v, call))
            if d <= SKEW_DELTA:
                if prev is None:                     # no strike between the money and 25Δ:
                    return v if d >= 0.20 else None  # take this one only if it's close to 25Δ
                return _interp_at(SKEW_DELTA, prev[0], prev[1], d, v)
            prev = (d, v)
        return None

    put25, call25 = iv_at_delta(False), iv_at_delta(True)
    return {
        "forward":      F,
        "atm_iv":       atm_iv,
        "atm_iv_yahoo": atm_iv_yahoo,
        "straddle":     straddle,
        "skew25":       (put25 - call25) if put25 is not None and call25 is not None else None,
        "call_volume":  int(calls["volume"].fillna(0).sum()),
        "put_volume":   int(puts["volume"].fillna(0).sum()),
        "call_oi":      int(calls["openInterest"].fillna(0).sum()),
        "put_oi":       int(puts["openInterest"].fillna(0).sum()),
    }


def interp_iv(points: list[tuple[int, float | None]], target_days: int) -> float | None:
    """ATM IV at target_days from (days, iv) points: linear in total variance
    (σ²·t) between the nearest points on either side, flat beyond the last one."""
    pts = sorted((d, v) for d, v in points if v)
    if not pts:
        return None
    below = [pt for pt in pts if pt[0] <= target_days]
    above = [pt for pt in pts if pt[0] >= target_days]
    if not below or not above:
        return (above[0] if above else below[-1])[1]
    (d1, v1), (d2, v2) = below[-1], above[0]
    if d1 == d2:
        return v1
    w = _interp_at(target_days, d1, v1 * v1 * d1, d2, v2 * v2 * d2)
    return math.sqrt(w / target_days) if w > 0 else None


def _monthlies(expiries: list[str]) -> set[str]:
    """The standard monthly expiries: third Fridays, or the Thursday before when
    that Friday is a market holiday (Good Friday). These are where single-stock
    options trade; on 2026-11-27 the weeklies around 30 days had no usable quote
    for a third of the stocks (CMCSA, GM, DAL, LOW…) while the monthlies did."""
    days = [date.fromisoformat(e) for e in expiries]
    fridays = {(d.year, d.month) for d in days if d.weekday() == 4 and 15 <= d.day <= 21}
    return {d.isoformat() for d in days
            if (d.weekday() == 4 and 15 <= d.day <= 21)
            or (d.weekday() == 3 and 14 <= d.day <= 20 and (d.year, d.month) not in fridays)}


def choose_expiries(expiries: list[str], trade_date: date, earnings_date: date | None) -> dict:
    """Which expiries to fetch: "lo" (the last at 7–30 days) and "hi" (the first
    beyond 30) for IV30, "e90" (nearest 90 days) for IV90, each a monthly expiry
    when there is one, else any; and "earn" (the first expiry of any kind after
    the earnings date, so it holds the reaction whether the report comes before
    the open or after the close)."""
    dated = sorted(((date.fromisoformat(e) - trade_date).days, e) for e in expiries)
    dated = [(d, e) for d, e in dated if d >= 1]
    monthly = _monthlies([e for _, e in dated])

    def best(rule, key):
        """The expiry with the smallest key(days) among the monthlies that satisfy
        rule, else among all expiries that do."""
        for pool in ([(d, e) for d, e in dated if e in monthly], dated):
            candidates = [(key(d), e) for d, e in pool if rule(d)]
            if candidates:
                return min(candidates)[1]
        return None

    after_earnings = [e for _, e in dated if earnings_date and date.fromisoformat(e) > earnings_date]
    return {
        "lo":   best(lambda d: MIN_DTE_NEAR <= d <= 30, lambda d: -d),   # the latest
        "hi":   best(lambda d: d > 30, lambda d: d),                    # the earliest
        "e90":  best(lambda d: d > 30, lambda d: abs(d - 90)),
        "earn": after_earnings[0] if after_earnings else None,
    }


def upcoming_earnings(quote: dict, trade_date: date) -> tuple[date | None, bool]:
    """(earnings date in New York, estimated?) when it falls after today's close
    and within EARNINGS_HORIZON days; (None, False) otherwise."""
    ts = quote.get("earningsTimestamp")
    if not ts:
        return None, False
    when = datetime.fromtimestamp(ts, tz=ET)
    close = datetime(trade_date.year, trade_date.month, trade_date.day, 16, tzinfo=ET)
    if not (close < when <= close + timedelta(days=EARNINGS_HORIZON)):
        return None, False
    return when.date(), bool(quote.get("isEarningsDateEstimate"))


# ═══════════════════════════════════════════════════════════════════════════════
# ONE STOCK, ONE DAY
# ═══════════════════════════════════════════════════════════════════════════════

def ticker_row(ticker: str, quote: dict, trade_date: date, r: float) -> tuple[dict | None, str]:
    """(row for vol_daily, "") or (None, why it was skipped)."""
    prices = dp.get_history_daily(ticker, period="2y")
    if prices is None or prices.empty:
        return None, "no prices"
    if prices.index[-1].date() != trade_date:
        return None, "no price for today"
    pm = price_metrics(prices)
    if not pm:
        return None, "too little price history"
    spot = pm["close"]

    earn_date, earn_est = upcoming_earnings(quote, trade_date)
    picked: dict = {}

    def choose(expiries):
        picked.update(choose_expiries(expiries, trade_date, earn_date))
        return sorted({e for e in picked.values() if e})

    chains = dp.get_option_chains(ticker, choose)
    per: dict[str, tuple[int, dict]] = {}
    for e, (calls, puts) in chains.items():
        days = (date.fromisoformat(e) - trade_date).days
        m = chain_metrics(calls, puts, spot, days / 365.0, r)
        if m:
            per[e] = (days, m)

    def points(keys, field):
        return [(per[e][0], per[e][1][field]) for e in {picked.get(k) for k in keys} if e in per]

    near = sorted((abs(per[e][0] - 30), e) for e in {picked.get("lo"), picked.get("hi")} if e in per)
    skew = next((per[e][1]["skew25"] for _, e in near if per[e][1]["skew25"] is not None), None)
    earn_e = picked.get("earn")
    straddle = per[earn_e][1]["straddle"] if earn_e in per else None

    def rnd(v, n=6):
        return None if v is None else round(float(v), n)

    return {
        "ticker": ticker, "date": trade_date.isoformat(), **pm,
        "iv30":        rnd(interp_iv(points(("lo", "hi"), "atm_iv"), 30)),
        "iv90":        rnd(interp_iv(points(("hi", "e90"), "atm_iv"), 90)),
        "iv30_yahoo":  rnd(interp_iv(points(("lo", "hi"), "atm_iv_yahoo"), 30)),
        "skew25":      rnd(skew),
        "call_volume": sum(m["call_volume"] for _, m in per.values()) if per else None,
        "put_volume":  sum(m["put_volume"] for _, m in per.values()) if per else None,
        "call_oi":     sum(m["call_oi"] for _, m in per.values()) if per else None,
        "put_oi":      sum(m["put_oi"] for _, m in per.values()) if per else None,
        "earnings_date":      earn_date.isoformat() if earn_date else None,
        "earnings_estimated": int(earn_est) if earn_date else None,
        "earnings_expiry":    earn_e if earn_date else None,
        "earnings_move":      rnd(straddle / spot) if straddle else None,
        "expiries":    ",".join(sorted(chains)) or None,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, ""


# ═══════════════════════════════════════════════════════════════════════════════
# THE DAILY RUN
# ═══════════════════════════════════════════════════════════════════════════════

def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_FILE, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")       # status reads don't block the recorder
    db.executescript(SCHEMA)
    return db


def _upsert(db: sqlite3.Connection, table: str, row: dict) -> None:
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    with db:
        db.execute(f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({marks})", list(row.values()))


def market_snapshot() -> dict:
    """{"date": last session's date, "vix", "vix3m", "irx"} from daily bars."""
    out: dict = {}
    for key, sym in (("vix", "^VIX"), ("vix3m", "^VIX3M"), ("irx", "^IRX"), ("spy", "SPY")):
        if key == "spy" and out.get("date"):
            break                                   # SPY only dates the session when VIX can't
        df = dp.get_history_daily(sym, period="5d")
        if df is None or df.empty:
            out.setdefault(key, None)
            continue
        if key != "spy":
            out[key] = round(float(df["Close"].iloc[-1]), 4)
        out.setdefault("date", df.index[-1].date())
    out.pop("spy", None)
    return out


def _snapshot_copy() -> None:
    """Consistent copy of the database for the PC's weekly download (the backup
    API copies a live WAL database safely; replace keeps a reader from ever
    seeing half a file)."""
    tmp = COPY_FILE + ".tmp"
    try:
        src, dst = sqlite3.connect(DB_FILE), sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        os.replace(tmp, COPY_FILE)
    except (sqlite3.Error, OSError) as e:
        print(f"[VOL] Could not write {COPY_FILE}: {e}")


def record_day(min_mcap: float, session: date | None = None) -> None:
    """Record today's row for every stock ≥ min_mcap. Meant to run after the
    New York close on the scheduler's thread; does nothing when the market had
    no session today. A Yahoo block stops the run; the rows written so far stay.

    session: record that past session instead (say, on a weekend after a failed
    Friday run). Only right until the next session opens: Yahoo serves the
    latest quotes, which until then are still that session's closing ones."""
    if _state["running"]:
        return
    _state["running"] = True
    started = datetime.now(timezone.utc)
    summary = {"date": None, "tickers": 0, "rows": 0, "with_iv": 0, "skipped": Counter(), "note": None}
    stats: dict = {}
    db = None
    try:
        with dp.patient_yahoo() as stats:
            market = market_snapshot()
            today = session or datetime.now(ET).date()
            if market.get("date") != today:
                summary["note"] = (f"no session {'on' if session else 'today'} ({today}, "
                                   f"last session {market.get('date')})")
                return
            summary["date"] = today.isoformat()
            rate = market["irx"] / 100 if market.get("irx") is not None else DEFAULT_RATE
            quotes = dp.get_universe_quotes(min_mcap)
            summary["tickers"] = len(quotes)
            if not quotes:
                summary["note"] = "no ticker list: Yahoo's screener failed and no list is saved"
                return
            print(f"[VOL] Recording {today}: {len(quotes)} stocks, VIX {market.get('vix')}, "
                  f"VIX3M {market.get('vix3m')}, T-bill {market.get('irx')} %")
            db = _connect()
            _upsert(db, "market_daily", {"date": today.isoformat(), "vix": market.get("vix"),
                                         "vix3m": market.get("vix3m"), "irx": market.get("irx"),
                                         "recorded_at": started.isoformat(timespec="seconds")})
            for i, (ticker, quote) in enumerate(quotes.items(), 1):
                try:
                    row, why = ticker_row(ticker, quote, today, rate)
                except Exception as e:                  # one odd chain must not end the run
                    row, why = None, f"error ({type(e).__name__})"
                    print(f"[VOL] {ticker}: {e}")
                if row:
                    _upsert(db, "vol_daily", row)
                    summary["rows"] += 1
                    summary["with_iv"] += row["iv30"] is not None
                else:
                    summary["skipped"][why] += 1
                if i % 100 == 0:
                    print(f"  [VOL {i}/{len(quotes)}] rows={summary['rows']} with IV={summary['with_iv']}")
    except dp.YahooBlocked as e:
        summary["note"] = f"stopped: {e}"
    except Exception as e:
        summary["note"] = f"failed: {e}"
    finally:
        finished = datetime.now(timezone.utc)
        mins = (finished - started).total_seconds() / 60
        skipped = dict(summary["skipped"])
        run = {"date": summary["date"], "started_at": started.isoformat(timespec="seconds"),
               "finished_at": finished.isoformat(timespec="seconds"), "tickers": summary["tickers"],
               "rows": summary["rows"], "with_iv": summary["with_iv"],
               "yahoo_calls": stats.get("calls"), "yahoo_failed": stats.get("failed"),
               "rate_limit_waits": stats.get("rate_limit_waits"),
               "skipped": ", ".join(f"{k}: {v}" for k, v in skipped.items()) or None,
               "note": summary["note"]}
        print(f"[VOL] {summary['date'] or '-'}: {summary['rows']}/{summary['tickers']} stocks recorded, "
              f"{summary['with_iv']} with IV30; skipped {skipped or 'none'}; "
              f"Yahoo {stats.get('calls')} calls, {stats.get('failed')} failed, "
              f"{stats.get('rate_limit_waits')} rate-limit waits; {mins:.0f} min"
              + (f"; {summary['note']}" if summary["note"] else ""))
        try:
            db = db or _connect()
            _upsert(db, "runs", run)
            db.close()
            if summary["rows"]:
                _snapshot_copy()
        except sqlite3.Error as e:
            print(f"[VOL] Could not log the run: {e}")
        _state["last"] = run
        _state["running"] = False


def status() -> dict:
    """What has been recorded so far, and the latest run."""
    out = {"running": _state["running"], "last_run": _state["last"], "days": 0}
    if not os.path.exists(DB_FILE):
        return out
    try:
        db = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        first, last, days, rows = db.execute(
            "SELECT min(date), max(date), count(DISTINCT date), count(*) FROM vol_daily").fetchone()
        out.update(first_day=first, last_day=last, days=days, rows=rows)
        if out["last_run"] is None:
            r = db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            out["last_run"] = dict(r) if r else None
        db.close()
    except sqlite3.Error as e:
        out["error"] = str(e)
    return out
