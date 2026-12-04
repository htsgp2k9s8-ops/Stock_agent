"""
options_ideas.py — predlogi poslov z opcijami in dnevnik predlogov

A trade idea answers two questions:
  1. Which way? From OGM: a Growth Radar BUY, STRONG BUY or SUPER-GROWTH TARGET
     means up (a slow signal: months), a Sell Radar SELL or BLOW-OFF TOP means
     down. With neither, two volatility setups count as a bet on a big move either
     way: options that are cheap before an earnings report compared with the
     stock's past moves, and a Bollinger squeeze while options are not dear. On
     the stock page the user can set the view by hand instead.
  2. Are options cheap or dear? volatility.option_signal.
Only single options are bought (the user's choice, 2026-11-28): a call, a put, or
a call and a put at one strike (straddle). Dear options mean "don't buy". The
expiry follows how fast the signal plays out, the strike a target delta, and the
size the user's money for options and the most they will lose: one trade's
premium at most half of that loss and at most 20 % of the money.

Every trading day, after the volatility recording, the ideas for every stock with
a signal are stored (ideas_daily) and each new "buy" opens an entry in the journal
(idea_journal), valued daily from Yahoo's quotes until an exit rule closes it, so
after some months it shows whether the rules make money. Both tables live in
vol_history.db, so the weekly copy to the PC carries them.
"""
import json
import math
import sqlite3
import time
from datetime import date, datetime, timedelta

import pandas as pd

import data_provider as dp
import volatility as vol
from auth import DEFAULT_SETTINGS

UP_STATUSES   = ("STRONG BUY", "BUY", "SUPER-GROWTH TARGET")   # only when no OGM score comes with it
OGM_BUY, OGM_STRONG = 65, 80     # the stock page's badges: BUY from 65 (also the Growth Radar's floor), STRONG BUY from 80
DOWN_STATUSES = ("BLOW-OFF TOP", "SELL — KLIMAKS PADEC", "SELL — ZLOM 10w MA")

MAX_SPREAD  = 0.10         # a contract's bid/ask spread at most 10 % of its mid: what a trade really costs
MIN_OI      = 100          # open contracts, expiries up to 90 days
MIN_OI_LONG = 10           # beyond: in-the-money calls months out rarely have many (CRM May-2027 180 call on
                           # 2026-11-27: 6 open, quoted 35.65/37.55), and Yahoo's count comes and goes
                           # between requests; when a chain has none at all it is left out of the check
IV_SANITY   = (0.6, 1.6)   # its IV within this multiple of the chain's ATM IV, else the quote is likely stale
MIN_DTE    = 30            # directional and squeeze trades never expire sooner
HORIZONS = {
    # Growth signal: plays out over months → 4–9 months, an option that tracks the stock
    # Every call (growth signal, the user's Bullish view): 12–16 months, an option that tracks the stock
    # (the user's choice on 2026-11-30; was 4–9 months for growth, 2–5 for Bullish)
    "leaps":   {"dte": (365, 490), "target": 425, "delta": 0.70, "delta_range": (0.55, 0.85)},
    # 4–9 months: the fallback when no 12–16 month call is liquid
    "long":    {"dte": (120, 270), "target": 180, "delta": 0.70, "delta_range": (0.55, 0.85)},
    # Sell signal, or the user's own view
    "medium":  {"dte": (60, 150),  "target": 90,  "delta": 0.60, "delta_range": (0.45, 0.80)},
    # Squeeze: a straddle at the money
    "squeeze": {"dte": (45, 75),   "target": 60},
}
QUOTED_SHARE = 0.3    # an expiry counts as quoted when this share of its strikes near the price has a quote
INDICATIVE_DAYS = 3   # no quotes (before the open): last trades from up to this many days before the latest one
INDICATIVE_MAX_AGE = 5   # …and only when that latest trade is at most this many days before the price data's day
ALT_HORIZON = {"leaps": "long", "medium": "long", "long": "medium"}   # no liquid contract in one: look in this one
HORIZON_TXT = {"leaps": "12–16 mesecev", "medium": "2–5 mesecev", "long": "4–9 mesecev"}
EVENT_DAYS        = (1, 14)   # earnings this many days ahead allow an event straddle…
EVENT_CHEAP_RATIO = 0.85      # …when the move priced in is at most this share of the past average
EVENT_MIN_MOVES   = 4
EXITS = {
    "single":   {"take_profit": 1.00, "stop": 0.50, "days_left": 21},
    "straddle": {"take_profit": 0.50, "stop": 0.40, "days_left": 21},
}
TRADE_SHARE_OF_LOSS   = 0.5
TRADE_SHARE_OF_BUDGET = 0.2
MAX_CONTRACTS         = 20
REENTRY_DAYS          = 14    # the journal doesn't reopen a stock in the same direction this soon after closing it
FX_TTL, FX_FALLBACK   = 6 * 3600, 1.15
CHAIN_TTL             = 1800  # stock page: chains reused this long while the user switches views

SCHEMA = """
CREATE TABLE IF NOT EXISTS ideas_daily (
    date      TEXT NOT NULL,       -- trading day of the recorded figures
    ticker    TEXT NOT NULL,
    view      TEXT,                -- up | down | move
    horizon   TEXT,                -- long | medium | squeeze | event
    source    TEXT,                -- growth | sell | event | squeeze
    verdict   TEXT NOT NULL,       -- buy | avoid
    structure TEXT,                -- call | put | straddle
    reason    TEXT,                -- why this view
    why_not   TEXT,                -- for avoid: the first reason
    legs      TEXT,                -- JSON
    entry     REAL,                -- premium per share (sum of the legs' mids)
    contracts INTEGER,             -- with the default size rules
    spot      REAL,
    PRIMARY KEY (date, ticker)
);
CREATE TABLE IF NOT EXISTS idea_journal (
    id          INTEGER PRIMARY KEY,
    opened      TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    view        TEXT NOT NULL,
    horizon     TEXT NOT NULL,
    source      TEXT NOT NULL,
    structure   TEXT NOT NULL,
    legs        TEXT NOT NULL,     -- JSON [{right, strike, expiry, symbol}]
    expiry      TEXT NOT NULL,
    entry       REAL NOT NULL,     -- premium per share at the open (mids)
    contracts   INTEGER,
    spot_open   REAL,
    iv_open     REAL,
    earnings_at TEXT,              -- event trades: the report, "YYYY-MM-DD[THH:MM]" New York
    take_profit REAL,
    stop        REAL,
    days_left   INTEGER,
    status      TEXT NOT NULL DEFAULT 'open',
    closed      TEXT,
    exit_value  REAL,
    exit_reason TEXT,
    last_date   TEXT,
    last_value  REAL,
    last_spot   REAL,
    pnl         REAL               -- value / entry − 1, latest or final
);
CREATE TABLE IF NOT EXISTS idea_marks (
    journal_id INTEGER NOT NULL,
    date       TEXT NOT NULL,
    value      REAL,
    spot       REAL,
    note       TEXT,
    PRIMARY KEY (journal_id, date)
);
"""


# ═══════════════════════════════════════════════════════════════════════════════
# SMALL HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def _num(x: float, digits: int = 2) -> str:
    """Slovene number: 1.234,56"""
    return f"{x:,.{digits}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(x: float, digits: int = 1) -> str:
    return _num(x * 100, digits) + " %"


def _usd(x: float) -> str:
    return _num(x, 2) + " $"


def _eur(x: float) -> str:
    return _num(x, 0) + " €"


def _d(s) -> str:
    d = s if isinstance(s, date) else date.fromisoformat(str(s)[:10])
    return f"{d.day}. {d.month}. {d.year}"


def _int(x) -> int:
    try:
        return 0 if x is None or pd.isna(x) else int(x)
    except (TypeError, ValueError):
        return 0


def _leg_label(ticker: str, q: dict) -> str:
    strike = f"{q['strike']:g}".replace(".", ",")
    return f"{ticker} {strike} {'call' if q['right'] == 'C' else 'put'} {_d(q['expiry'])}"


_fx: dict = {"t": 0.0, "rate": None}


def eurusd() -> tuple[float, bool]:
    """(dollars per euro, fetched?) — Yahoo's EURUSD=X, cached FX_TTL."""
    if _fx["rate"] and time.time() - _fx["t"] < FX_TTL:
        return _fx["rate"], True
    df = dp.get_history_daily("EURUSD=X", period="5d")
    if df is not None and not df.empty:
        rate = float(df["Close"].dropna().iloc[-1])
        if 0.5 < rate < 2.5:
            _fx.update(t=time.time(), rate=rate)
            return rate, True
    return (_fx["rate"] or FX_FALLBACK), False


def trade_cap_eur(settings: dict) -> float:
    """The most one trade may cost: the user's own limit (max_trade_eur, never more
    than their money for options); without one, half of the loss limit and at most
    20 % of the money."""
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    if s.get("max_trade_eur"):
        return round(min(float(s["max_trade_eur"]), float(s["budget_eur"])), 2)
    return round(min(float(s["max_loss_eur"]) * TRADE_SHARE_OF_LOSS,
                     float(s["budget_eur"]) * TRADE_SHARE_OF_BUDGET), 2)


def _latest_rate(db: sqlite3.Connection | None = None, as_of: str | None = None) -> float:
    own = db is None
    db = db or vol._ro()
    if db is None:
        return vol.DEFAULT_RATE
    try:
        q = "SELECT irx FROM market_daily WHERE irx IS NOT NULL"
        args: list = []
        if as_of:
            q += " AND date <= ?"
            args.append(as_of)
        r = db.execute(q + " ORDER BY date DESC LIMIT 1", args).fetchone()
        return r[0] / 100 if r else vol.DEFAULT_RATE
    except sqlite3.Error:
        return vol.DEFAULT_RATE
    finally:
        if own:
            db.close()


def _earnings_at(quote: dict | None, row: dict | None) -> str | None:
    """The report's date, with the New York time when Yahoo's timestamp is for that date."""
    ed = (row or {}).get("earnings_date")
    if not ed:
        return None
    ts = (quote or {}).get("earningsTimestamp")
    if ts:
        when = datetime.fromtimestamp(ts, tz=vol.ET)
        if when.date().isoformat() == ed:
            return when.replace(tzinfo=None).isoformat(timespec="minutes")
    return ed


def reaction_day(earnings_at: str) -> date:
    """The first session that trades on the report: that day when it comes before
    the open, else the next weekday (the time is often unknown: then the next day)."""
    if len(earnings_at) > 10:
        when = datetime.fromisoformat(earnings_at)
        if when.hour and (when.hour, when.minute) < (9, 30):
            return when.date()
        d = when.date()
    else:
        d = date.fromisoformat(earnings_at)
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


# ═══════════════════════════════════════════════════════════════════════════════
# WHAT TO TRADE
# ═══════════════════════════════════════════════════════════════════════════════

def event_info(row: dict, as_of: str, moves: dict | None) -> dict | None:
    """Earnings within EVENT_DAYS, with the move priced in (ATM straddle of the
    first expiry after it) set against the stock's average move on its last
    reports. None without a date, a priced move or enough history."""
    ed, priced = row.get("earnings_date"), row.get("earnings_move")
    if not ed or not priced:
        return None
    days = (date.fromisoformat(ed) - date.fromisoformat(as_of)).days
    if not EVENT_DAYS[0] <= days <= EVENT_DAYS[1]:
        return None
    m = moves or {}
    avg, n = m.get("avg_abs_move"), len(m.get("moves") or [])
    if not avg or n < EVENT_MIN_MOVES:
        return None
    ratio = priced / avg
    return {"date": ed, "days": days, "priced": priced, "avg": avg, "n": n, "ratio": round(ratio, 2),
            "ok": ratio <= EVENT_CHEAP_RATIO,
            "text": (f"Earnings {_d(ed)} (čez {days} dni): trg pričakuje premik ±{_pct(priced)}, "
                     f"zadnjih {n} objav je bilo v povprečju ±{_pct(avg)}.")}


def growth_up(g) -> bool:
    """Does a Growth Radar entry count as a buy? g: {"status", "ogm"} or a bare status.
    The OGM score decides (≥ OGM_BUY, as the stock page's own BUY badge does): it
    outranks the status label (the user, 2026-11-30: AVGO at OGM 76.6 with "WARNING
    (FALLING PHASE)" is a BUY)."""
    if isinstance(g, dict):
        if g.get("ogm") is not None:
            return g["ogm"] >= OGM_BUY
        g = g.get("status")
    return g in UP_STATUSES


def growth_text(g) -> str:
    """"OGM 76,6 (BUY; oznaka WARNING (FALLING PHASE))" for the reasons."""
    if isinstance(g, dict):
        ogm, status = g.get("ogm"), g.get("status")
        if ogm is None:
            return status or "—"
        level = "STRONG BUY" if ogm >= OGM_STRONG else "BUY" if ogm >= OGM_BUY else None
        extra = [x for x in (level, f"oznaka {status}" if status and status != level else None) if x]
        return f"OGM {_num(ogm, 1)}" + (f" ({'; '.join(extra)})" if extra else "")
    return g or "—"


def plan(view: str, growth_status, sell_status: str | None, row: dict | None,
         signal: dict | None, as_of: str, moves: dict | None = None) -> dict:
    """{"view": up | down | move | None, "horizon", "source", "reason", "event"}.
    view "auto" decides from the signals; "up", "down" or "move" is the user's own.
    growth_status: the stock's Growth Radar entry ({"status", "ogm"}) or its status."""
    up, down = growth_up(growth_status), sell_status in DOWN_STATUSES
    ev = event_info(row, as_of, moves) if row else None
    sig = (signal or {}).get("signal")
    base = {"event": ev}
    if view == "up":
        return {**base, "view": "up", "horizon": "leaps", "source": "user",
                "reason": "Tvoje mnenje: rast. Rok 12–16 mesecev." + (
                    f" Delnica je tudi v Growth Radarju ({growth_text(growth_status)})." if up else "")}
    if view == "down":
        return {**base, "view": "down", "horizon": "medium", "source": "user",
                "reason": "Tvoje mnenje: padec. Rok 2–5 mesecev." + (f" Sell Radar: {sell_status}." if down else "")}
    if view == "move":
        if ev:
            return {**base, "view": "move", "horizon": "event", "source": "user",
                    "reason": "Tvoje mnenje: velik premik. " + ev["text"]}
        return {**base, "view": "move", "horizon": "squeeze", "source": "user",
                "reason": "Tvoje mnenje: velik premik v katero koli smer. Straddle z rokom 6–10 tednov."}
    if up and not down:
        return {**base, "view": "up", "horizon": "leaps", "source": "growth",
                "reason": (f"Delnica je v Growth Radarju: {growth_text(growth_status)}. Ta signal se razvija mesece, "
                           "zato rok 12–16 mesecev in opcija, ki sledi delnici (delta okoli 0,70).")}
    if down and not up:
        return {**base, "view": "down", "horizon": "medium", "source": "sell",
                "reason": f"Sell Radar: {sell_status}. Stava na padec z rokom 2–5 mesecev."}
    if ev and ev["ok"]:
        return {**base, "view": "move", "horizon": "event", "source": "event",
                "reason": ev["text"] + " Opcije čez objavo so poceni glede na zgodovino."}
    if (signal or {}).get("squeeze") and sig in ("cheap", "fair") and not ev:
        p = row.get("bbw20_pctl") or 0
        return {**base, "view": "move", "horizon": "squeeze", "source": "squeeze",
                "reason": (f"Stiskanje: Bollingerjevi pasovi so ožji kot v {100 - round(p)} % dni zadnjega leta, "
                           "opcije pa niso drage. Pogosto sledi večji premik, smer ni znana.")}
    if up and down:
        reason = "Growth Radar in Sell Radar si nasprotujeta, zato samodejnega predloga ni."
    else:
        where = (f"v Growth Radarju ima {growth_text(growth_status)}, kar ni BUY" if growth_status
                 else "delnica ni v Growth Radarju (OGM 65 ali več)")
        reason = f"Ni signala za posel: {where}, ni v Sell Radarju (SELL), ni stiskanja in ni ugodnih earnings."
    return {**base, "view": None, "horizon": None, "source": None, "reason": reason}


def pick_expiries(expiries: list[str], trade_date: date, horizon: str, earnings_date: date | None = None) -> list[str]:
    """Expiries to look at, best first. Event: the first two after the report. Otherwise
    the monthly nearest the horizon's target, then the shortest monthly in its window
    (cheaper); any expiry when there is no monthly; the nearest beyond MIN_DTE when
    none falls in the window."""
    dated = sorted(((date.fromisoformat(e) - trade_date).days, e) for e in expiries)
    dated = [(d, e) for d, e in dated if d >= 1]
    if horizon == "event":
        if not earnings_date:
            return []
        return [e for _, e in dated if date.fromisoformat(e) > earnings_date][:2]
    h = HORIZONS[horizon]
    lo, hi = h["dte"]
    monthly = vol._monthlies([e for _, e in dated])
    inside = [(d, e) for d, e in dated if lo <= d <= hi]
    pool = [(d, e) for d, e in inside if e in monthly] or inside
    if not pool:
        later = [(d, e) for d, e in dated if d >= MIN_DTE]
        return [min(later, key=lambda x: abs(x[0] - h["target"]))[1]] if later else []
    best = min(pool, key=lambda x: abs(x[0] - h["target"]))[1]
    shortest = min(pool)[1]
    return [best] if shortest == best else [best, shortest]


# ═══════════════════════════════════════════════════════════════════════════════
# CONTRACTS
# ═══════════════════════════════════════════════════════════════════════════════

def _quoted_share(df: pd.DataFrame, spot: float) -> tuple[int, int]:
    """(strikes within 15 % of the price, how many of them have a two-sided quote)."""
    if df is None or len(df) == 0 or "bid" not in df:
        return 0, 0
    near = (df["strike"] / spot - 1).abs() <= 0.15
    quoted = near & (df["bid"].fillna(0) > 0) & (df["ask"].fillna(0) > 0)
    return int(near.sum()), int(quoted.sum())


def _has_quotes(calls: pd.DataFrame, puts: pd.DataFrame, spot: float) -> bool:
    """Is the market quoting this expiry? Before the open Yahoo shows 0 nearly
    everywhere but leaves old quotes on a few strikes: deep in-the-money ones
    (NVDA's Apr-2027 15 call, 2026-11-30) and, after a split, adjusted ones near the
    money (BKNG's Jun-2027 151.6 / 152.4 … puts, last traded in October). So at
    least QUOTED_SHARE of the strikes near the price must be quoted."""
    n_c, q_c = _quoted_share(calls, spot)
    n_p, q_p = _quoted_share(puts, spot)
    n = n_c + n_p
    return n > 0 and (q_c + q_p) / n >= QUOTED_SHARE


def _last_session(*dfs) -> date | None:
    """New York day of the latest trade in the chains."""
    days = []
    for df in dfs:
        if df is None or "lastTradeDate" not in df:
            continue
        s = pd.to_datetime(df["lastTradeDate"], errors="coerce", utc=True).dropna()
        if len(s):
            days.append(s.max().tz_convert(vol.ET).date())
    return max(days) if days else None


def _quotes(df: pd.DataFrame, F: float, T: float, r: float, call: bool, expiry: str, dte: int,
            since: date | None = None) -> list[dict]:
    """Every contract with a two-sided quote that prices to an IV. since: the chain has
    no quotes at all (Yahoo before the open on 2026-11-30: bid, ask and open interest 0
    everywhere), so price each contract from its last trade instead, when that trade
    was on or after since: "indicative", spread unknown."""
    out = []
    if df is None or len(df) == 0:
        return out
    for q in df.to_dict("records"):
        traded = None
        try:
            K = float(q.get("strike"))
            if since is None:
                bid, ask = float(q.get("bid")), float(q.get("ask"))
            else:
                mid = float(q.get("lastPrice"))
        except (TypeError, ValueError):
            continue
        if since is None:
            if not (K > 0 and bid > 0 and ask >= bid):
                continue
            mid = (bid + ask) / 2
            spread = (ask - bid) / mid
        else:
            when = pd.to_datetime(q.get("lastTradeDate"), errors="coerce", utc=True)
            if not (K > 0 and mid > 0) or pd.isna(when):
                continue
            traded = when.tz_convert(vol.ET).date()
            if traded < since:
                continue
            bid = ask = spread = None
        iv = vol.implied_vol(mid, F, K, T, r, call)
        if iv is None:
            continue
        out.append({"right": "C" if call else "P", "strike": K, "expiry": expiry, "dte": dte,
                    "bid": bid, "ask": ask, "mid": mid, "spread": spread, "iv": iv,
                    "delta": vol.forward_delta(F, K, T, iv, call), "oi": _int(q.get("openInterest")),
                    "volume": _int(q.get("volume")), "symbol": q.get("contractSymbol"), "F": F, "T": T,
                    "indicative": since is not None, "traded": traded.isoformat() if traded else None})
    return out


def _liquid(q: dict, atm: float | None, oi_known: bool = True) -> bool:
    if q.get("indicative"):          # spread and open interest unknown: only the IV can be checked
        return atm is not None and IV_SANITY[0] * atm <= q["iv"] <= IV_SANITY[1] * atm
    if q["spread"] > MAX_SPREAD:
        return False
    if oi_known and q["oi"] < (MIN_OI if q["dte"] <= 90 else MIN_OI_LONG):
        return False
    return atm is None or IV_SANITY[0] * atm <= q["iv"] <= IV_SANITY[1] * atm


def _chain(fetch, expiry: str, trade_date: date, spot: float, r: float):
    """(calls, puts, dte, T, forward, ATM IV, open interest known?, since) for one
    expiry. since is set when Yahoo has no quotes: then the forward is spot·e^rT and
    the ATM IV the median IV of the last trades within 5 % of it (out of the money)."""
    ch = fetch(expiry)
    if ch is None:
        return None
    calls, puts = ch
    dte = (date.fromisoformat(expiry) - trade_date).days
    T = dte / 365.0
    if _has_quotes(calls, puts, spot):
        m = vol.chain_metrics(calls, puts, spot, T, r)
        F = m["forward"] if m else spot * math.exp(r * T)
        oi_known = sum(_int(x) for df in (calls, puts) for x in df.get("openInterest", [])) > 0
        return calls, puts, dte, T, F, (m or {}).get("atm_iv"), oi_known, None
    F = spot * math.exp(r * T)
    last = _last_session(calls, puts)
    if last is None or (trade_date - last).days > INDICATIVE_MAX_AGE:
        return calls, puts, dte, T, F, None, False, date.max     # no quotes and no recent trade: nothing to price
    since = last - timedelta(days=INDICATIVE_DAYS)
    near = sorted(q["iv"] for side, call in ((calls, True), (puts, False))
                  for q in _quotes(side, F, T, r, call, expiry, dte, since)
                  if abs(q["strike"] / F - 1) <= 0.05 and (q["strike"] >= F) == call)
    return calls, puts, dte, T, F, (near[len(near) // 2] if near else None), False, since


def _pick_single(order, fetch, view, horizon, cap_usd, trade_date, spot, r) -> tuple[list[dict], str | None]:
    """The liquid contract nearest the target delta that one trade can afford (a
    tighter spread and more open contracts break near-ties), in the first expiry
    that has one; else the cheapest liquid one ("expensive"); "closed" when no chain
    had quotes and the last trades gave nothing either."""
    h = HORIZONS[horizon]
    lo, hi = h["delta_range"]
    call = view == "up"
    seen, fetched, quoted = [], 0, 0
    for e in order:
        got = _chain(fetch, e, trade_date, spot, r)
        if got is None:
            continue
        calls, puts, dte, T, F, atm, oi_known, since = got
        fetched += 1
        quoted += since is None
        qs = [dict(q, atm_iv=atm, oi_known=oi_known)
              for q in _quotes(calls if call else puts, F, T, r, call, e, dte, since)
              if _liquid(q, atm, oi_known) and lo <= abs(q["delta"]) <= hi]
        seen += qs
        fits = [q for q in qs if q["mid"] * 100 <= cap_usd]
        if fits:
            return [min(fits, key=lambda q: abs(abs(q["delta"]) - h["delta"]) + 0.5 * (q["spread"] or 0)
                        + (0.03 if oi_known and q["oi"] < MIN_OI else 0))], None
    if seen:
        return [min(seen, key=lambda q: q["mid"])], "expensive"
    return [], "closed" if fetched and not quoted else "illiquid"


def _pick_straddle(order, fetch, cap_usd, trade_date, spot, r) -> tuple[list[dict], str | None]:
    """A call and a put at the liquid strike nearest the forward (within 5 %)."""
    seen, fetched, quoted = [], 0, 0
    for e in order:
        got = _chain(fetch, e, trade_date, spot, r)
        if got is None:
            continue
        calls, puts, dte, T, F, atm, oi_known, since = got
        fetched += 1
        quoted += since is None
        c = {q["strike"]: dict(q, atm_iv=atm, oi_known=oi_known)
             for q in _quotes(calls, F, T, r, True, e, dte, since) if _liquid(q, atm, oi_known)}
        p = {q["strike"]: dict(q, atm_iv=atm, oi_known=oi_known)
             for q in _quotes(puts, F, T, r, False, e, dte, since) if _liquid(q, atm, oi_known)}
        common = [k for k in c if k in p and abs(k / F - 1) <= 0.05]
        if not common:
            continue
        k = min(common, key=lambda k: abs(k - F))
        pair = [c[k], p[k]]
        if (c[k]["mid"] + p[k]["mid"]) * 100 <= cap_usd:
            return pair, None
        seen.append(pair)
    if seen:
        return min(seen, key=lambda pr: pr[0]["mid"] + pr[1]["mid"]), "expensive"
    return [], "closed" if fetched and not quoted else "illiquid"


def _p_above(F: float, X: float, T: float, sigma: float) -> float:
    """Probability, at the prices of the options (lognormal), that the stock ends above X."""
    if X <= 0:
        return 1.0
    sd = sigma * math.sqrt(T)
    return vol._ncdf((math.log(F / X) - 0.5 * sd * sd) / sd)


def _metrics(legs: list[dict], spot: float, r: float, contracts: int, structure: str) -> dict:
    premium = sum(q["mid"] for q in legs)
    T, F = legs[0]["T"], legs[0]["F"]
    ivs = [q["iv"] for q in legs]
    sigma = legs[0].get("atm_iv") or sum(ivs) / len(ivs)
    if structure == "call":
        be = [legs[0]["strike"] + premium]
        pop = _p_above(F, be[0], T, legs[0]["iv"])
    elif structure == "put":
        be = [legs[0]["strike"] - premium]
        pop = 1 - _p_above(F, be[0], T, legs[0]["iv"])
    else:
        k, s = legs[0]["strike"], sum(ivs) / len(ivs)
        be = [k - premium, k + premium]
        pop = _p_above(F, be[1], T, s) + 1 - _p_above(F, be[0], T, s)

    def price(q, t, sig, fwd=F):
        return vol.black_price(fwd, q["strike"], t, r, sig, q["right"] == "C")

    day = 1 / 365
    theta = sum(price(q, max(T - day, day / 24), q["iv"]) - price(q, T, q["iv"]) for q in legs) * 100
    vega = sum(price(q, T, q["iv"] + 0.01) - price(q, T, q["iv"]) for q in legs) * 100
    move = sigma * math.sqrt(T)
    n = max(contracts, 1)
    k_ = min(0.6, max(0.25, 2.5 * move))
    lo, hi = spot * (1 - k_), spot * (1 + k_)
    prices = [lo + (hi - lo) * i / 60 for i in range(61)]

    def intrinsic(S, q):
        return max(0.0, S - q["strike"]) if q["right"] == "C" else max(0.0, q["strike"] - S)

    return {
        "premium": round(premium, 4),
        "breakeven": [round(b, 2) for b in be],
        "breakeven_move": [round(b / spot - 1, 4) for b in be],
        "expected_move": round(move, 4),
        "pop": round(min(max(pop, 0.0), 1.0), 3),
        "theta_day_usd": round(theta, 2),
        "vega_usd": round(vega, 2),
        "delta_shares": round(sum(q["delta"] for q in legs) * 100, 1),
        "payoff": {"prices": [round(p, 2) for p in prices], "contracts": n,
                   "expiry": [round((sum(intrinsic(S, q) for q in legs) - premium) * 100 * n, 2) for S in prices],
                   "halfway": [round((sum(price(q, T / 2, q["iv"], F * S / spot) for q in legs) - premium) * 100 * n, 2)
                               for S in prices],
                   "halfway_days": round(T * 365 / 2)},
    }


def _exit_plan(structure: str, source: str | None, premium: float, expiry: str,
               earnings_at: str | None, horizon: str) -> dict:
    if horizon == "event":
        day = reaction_day(earnings_at) if earnings_at else None
        return {"kind": "event", "take_profit": None, "stop": None, "days_left": 0,
                "close_on": day.isoformat() if day else None,
                "text": [f"Prodaj obe opciji prvi trgovalni dan po objavi{f' ({_d(day)})' if day else ''}, "
                         "ne glede na izid.",
                         "Takrat IV pade, zato se nadaljnje čakanje ne izplača."]}
    kind = "straddle" if structure == "straddle" else "single"
    x = EXITS[kind]
    tp, sl = premium * (1 + x["take_profit"]), premium * (1 - x["stop"])
    close_by = date.fromisoformat(expiry) - timedelta(days=x["days_left"])
    while close_by.weekday() >= 5:                 # a weekend: the Friday before
        close_by -= timedelta(days=1)
    both = kind == "straddle"
    text = [f"Cilj: prodaj {'obe opciji, ko skupaj dosežeta' if both else 'opcijo, ko doseže'} {_usd(tp)} "
            f"(+{x['take_profit'] * 100:.0f} %).",
            f"Stop: prodaj, če {'skupaj padeta' if both else 'pade'} na {_usd(sl)} (−{x['stop'] * 100:.0f} %).",
            f"Čas: zapri najkasneje {_d(close_by)}, {x['days_left']} dni pred rokom, ker opcija takrat "
            "najhitreje izgublja vrednost."]
    if source == "growth":
        text.append("Zapri tudi, če delnica v Growth Radarju izgubi oznako BUY.")
    elif source == "sell":
        text.append("Zapri tudi, če Sell Radar umakne signal.")
    return {"kind": kind, "take_profit": x["take_profit"], "stop": x["stop"], "days_left": x["days_left"],
            "close_by": close_by.isoformat(), "tp_price": round(tp, 2), "sl_price": round(sl, 2), "text": text}


def _warnings(ticker, legs, signal, row, as_of, structure, horizon, fx_live) -> list[str]:
    w = []
    if (signal or {}).get("basis") == "iv_hv":
        w.append("Oceno, ali so opcije poceni, zaenkrat daje primerjava IV z dejansko volatilnostjo. "
                 "IV Rank bo zanesljiv po 60 dneh beleženja ali z zgodovino iz IBKR.")
    for q in legs:
        if q.get("indicative"):          # no quotes: one warning about that instead (build)
            continue
        if not q.get("oi_known", True):
            w.append(f"Yahoo za {_leg_label(ticker, q)} ni vrnil števila odprtih pogodb: preveri ga v IBKR.")
        elif q["oi"] < 500:
            w.append(f"Pri {_leg_label(ticker, q)} je odprtih le {q['oi']} pogodb: izhod je lahko dražji.")
        if q["spread"] > 0.05:
            w.append(f"Razmik med bid in ask pri {_leg_label(ticker, q)} je {_pct(q['spread'], 0)}: "
                     "kupuj z limitom na sredini, ne po ask.")
    ed = row.get("earnings_date")
    if structure in ("call", "put"):
        if ed:
            days = (date.fromisoformat(ed) - date.fromisoformat(as_of)).days
            if days <= EVENT_DAYS[1]:
                w.append(f"Earnings {_d(ed)} (čez {days} dni): po objavi IV običajno pade, zato opcija lahko izgubi "
                         "vrednost tudi ob ugodnem premiku. Razmisli o nakupu po objavi.")
            elif legs and date.fromisoformat(ed) < date.fromisoformat(legs[0]["expiry"]):
                w.append(f"Pozicija bo odprta čez objavo earnings {_d(ed)}.")
        elif horizon in ("leaps", "long"):
            w.append("Do roka bodo vmes objave earnings: ob njih IV pade, premik pa je lahko v katero koli smer.")
    if not fx_live:
        w.append("Tečaj EUR/USD ni bil dosegljiv: zneski v evrih so približni.")
    return w


def _leg_out(q: dict) -> dict:
    r2 = lambda v, n: None if v is None else round(v, n)
    return {"right": q["right"], "strike": q["strike"], "expiry": q["expiry"], "dte": q["dte"],
            "bid": r2(q["bid"], 2), "ask": r2(q["ask"], 2), "mid": round(q["mid"], 4),
            "iv": round(q["iv"], 4), "delta": round(q["delta"], 3), "oi": q["oi"], "volume": q["volume"],
            "spread": r2(q["spread"], 4), "symbol": q.get("symbol"),
            "indicative": bool(q.get("indicative")), "traded": q.get("traded")}


NO_IV = "Za to delnico ni zanesljive cene opcij: blizu trenutne cene ni dovolj likvidnih opcij."
ILLIQUID = ("Ni dovolj likvidnih pogodb: v primernem roku iščem razmik med bid in ask do 10 % in dovolj "
            "odprtih pogodb.")
CLOSED = ("Borza je zaprta in Yahoo trenutno ne daje cen opcij, niti zadnjih poslov za primerne pogodbe. "
          "Predlog bo na voljo po odprtju borze ob 15.30 po našem času.")


def _dear_text(signal: dict, row: dict) -> str:
    if signal.get("basis") == "iv_rank":
        basis = "IV Rank je v zgornji tretjini leta"
    else:
        parts = [f"IV30 {_pct(row['iv30'])}"]
        if row.get("hv20_cc"):
            parts.append(f"HV20 {_pct(row['hv20_cc'])}")
        if row.get("hv60"):
            parts.append(f"HV60 {_pct(row['hv60'])}")
        basis = parts[0] + (" proti " + " in ".join(parts[1:]) if len(parts) > 1 else "")
    return (f"Opcije so drage ({basis}). Kupec bi preplačal pričakovano gibanje: raje počakaj, "
            "da se pocenijo, ali kupi delnico.")


def _event_dear_text(ev: dict | None) -> str:
    if not ev:
        return "Za earnings ni dovolj podatkov, da bi ceno opcij primerjal z zgodovino."
    return (f"Opcije čez earnings {_d(ev['date'])} so drage: trg pričakuje ±{_pct(ev['priced'])}, zadnjih "
            f"{ev['n']} objav je bilo v povprečju ±{_pct(ev['avg'])}. Po objavi IV pade in straddle izgubi vrednost.")


def build(ticker: str, plan_: dict, row: dict | None, signal: dict | None, as_of: str, settings: dict | None,
          r: float, source, *, full: bool = True, fx: tuple[float, bool] | None = None,
          earnings_at: str | None = None) -> dict:
    """The idea for one plan: verdict (buy | avoid | none), the reasons, the
    contracts, size, figures and exit plan. source(ticker) → (expiries, fetch).
    full=False (the daily run) skips Yahoo when the verdict is already "avoid";
    the stock page still shows the contract it would have been."""
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    cap_eur = trade_cap_eur(settings)
    view, horizon = plan_.get("view"), plan_.get("horizon")
    earnings_at = earnings_at or (row or {}).get("earnings_date")
    out = {"ticker": ticker, "as_of": as_of, "spot": (row or {}).get("close"), "view": view, "horizon": horizon,
           "source": plan_.get("source"), "reason": plan_.get("reason"), "event": plan_.get("event"),
           "signal": signal, "verdict": "none", "reasons": [], "structure": None, "legs": [], "contracts": 0,
           "earnings_at": earnings_at,
           "rules": {"budget_eur": settings["budget_eur"], "max_loss_eur": settings["max_loss_eur"],
                     "max_trade_eur": settings.get("max_trade_eur"),
                     "cap_eur": cap_eur, "share_of_loss": TRADE_SHARE_OF_LOSS,
                     "share_of_budget": TRADE_SHARE_OF_BUDGET, "max_spread": MAX_SPREAD, "min_oi": MIN_OI,
                     "min_oi_long": MIN_OI_LONG}}
    if view is None or not row:
        return out
    spot = float(row["close"])
    sig = (signal or {}).get("signal")
    ev = plan_.get("event")
    avoid: list[str] = []
    if view in ("up", "down"):
        structure = "call" if view == "up" else "put"
        if sig is None:
            avoid.append(NO_IV)
        elif sig == "rich":
            avoid.append(_dear_text(signal, row))
    else:
        structure = "straddle"
        if horizon == "event" or (ev and not ev["ok"]):
            if not ev or not ev["ok"]:
                avoid.append(_event_dear_text(ev))
        elif sig is None:
            avoid.append(NO_IV)
        elif sig == "rich":
            avoid.append("Opcije so drage, zato se stava na velik premik ne izplača.")
        elif sig == "fair" and not (signal or {}).get("squeeze"):
            avoid.append("Opcije niso poceni in ni stiskanja: za stavo na velik premik ni prednosti.")
    out["structure"] = structure
    if avoid and not full:
        out.update(verdict="avoid", reasons=avoid)
        return out

    trade_date = date.fromisoformat(as_of)
    expiries, fetch = source(ticker)
    if not expiries:
        out.update(verdict="avoid", reasons=avoid + ["Yahoo za to delnico ne vrne opcij."])
        return out
    ed = date.fromisoformat(row["earnings_date"]) if row.get("earnings_date") else None
    order = pick_expiries(expiries, trade_date, horizon, ed)
    if not order:
        out.update(verdict="avoid", reasons=avoid + ["Ni primernega roka zapadlosti."])
        return out
    rate_fx, fx_live = fx or eurusd()
    cap_usd = cap_eur * rate_fx
    horizon_note = []
    if structure == "straddle":
        legs, why = _pick_straddle(order, fetch, cap_usd, trade_date, spot, r)
    else:
        legs, why = _pick_single(order, fetch, view, horizon, cap_usd, trade_date, spot, r)
        alt = ALT_HORIZON.get(horizon)
        if why in ("illiquid", "closed") and alt:
            # BKNG on 2026-11-27: every Feb-2027 call spread 11–29 %, the Jun-2027 150 call 6 %
            alt_legs, alt_why = _pick_single(pick_expiries(expiries, trade_date, alt, ed), fetch, view, alt,
                                             cap_usd, trade_date, spot, r)
            if alt_legs:
                legs, why = alt_legs, alt_why
                horizon_note.append(f"V roku {HORIZON_TXT[horizon]} ni likvidnih pogodb, zato je izbran rok "
                                    f"{HORIZON_TXT[alt]}.")
                out["horizon"] = horizon = alt
    if not legs:
        out.update(verdict="avoid", reasons=avoid + [CLOSED if why == "closed" else ILLIQUID])
        return out
    indicative = any(q.get("indicative") for q in legs)
    if indicative:
        last = max(q["traded"] for q in legs if q.get("traded"))
        horizon_note.insert(0, f"Borza je zaprta in Yahoo trenutno ne daje ponudb za opcije, zato je cena pogodbe "
                               f"zadnji posel (do {_d(last)}) in predlog okviren: razmika in likvidnosti ni mogoče "
                               "preveriti. Po odprtju borze ob 15.30 po našem času preveri ceno v IBKR.")
    premium = sum(q["mid"] for q in legs)
    per_contract = premium * 100
    contracts = min(MAX_CONTRACTS, int(cap_usd // per_contract)) if per_contract > 0 else 0
    if why == "expensive" or contracts < 1:
        contracts = 0
        avoid.append(f"Najcenejša primerna pogodba stane {_eur(per_contract / rate_fx)}, tvoje pravilo pa dovoli "
                     f"največ {_eur(cap_eur)} na posel. Za ta proračun je ta delnica predraga.")
    total_eur = per_contract * contracts / rate_fx
    over_loss = []
    if contracts and total_eur > float(settings["max_loss_eur"]):
        over_loss.append(f"Ta posel stane {_eur(total_eur)}, več kot je tvoja največja izguba "
                         f"({_eur(float(settings['max_loss_eur']))}). Izstop pri −50 % omeji načrtovano izgubo na okoli "
                         f"{_eur(total_eur / 2)}, a če opcija izgubi vso vrednost, izgubiš ves vložek.")
    out.update(verdict="avoid" if avoid else "buy", reasons=avoid, legs=[_leg_out(q) for q in legs],
               contracts=contracts, eurusd=round(rate_fx, 4), fx_live=fx_live, indicative=indicative,
               per_contract_usd=round(per_contract, 2), per_contract_eur=round(per_contract / rate_fx, 2),
               total_usd=round(per_contract * contracts, 2), total_eur=round(per_contract * contracts / rate_fx, 2),
               exit=_exit_plan(structure, plan_.get("source"), premium, legs[0]["expiry"], earnings_at, horizon),
               warnings=horizon_note + over_loss + _warnings(ticker, legs, signal, row, as_of, structure, horizon,
                                                             fx_live),
               **_metrics(legs, spot, r, contracts, structure))
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# DEBIT SPREADS (2026-11-30: the user asked for them next to the single option,
# with their own strikes, e.g. BKNG 180/230): buy one option, sell a further
# out-of-the-money one in the same expiry. Cheaper, less hurt by dear IV, profit
# capped at the sold strike. Bull call spread for a rise, bear put spread for a fall.
# ═══════════════════════════════════════════════════════════════════════════════

SPREAD_LONG_DELTA = 0.60            # the bought leg, auto pick…
SPREAD_LONG_RANGE = (0.40, 0.80)    # …within this |delta|
SPREAD_TP_SHARE   = 0.75            # take profit at 75 % of the maximum profit
SPREAD_STOP       = 0.50            # stop when the spread has lost half its cost
SPREAD_DAYS_LEFT  = 21


def build_spread(ticker: str, view: str, row: dict, as_of: str, settings: dict | None, r: float, source,
                 expiry: str | None = None, horizon: str | None = None, buy: float | None = None,
                 sell: float | None = None, fx: tuple[float, bool] | None = None) -> dict:
    """A debit spread for view up (calls) or down (puts) in one expiry. buy / sell:
    the user's strikes; without them the bought leg sits nearest 0.60 delta and the
    sold one nearest the price one standard deviation away at expiry."""
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    call = view == "up"
    kind = "bull_call" if call else "bear_put"
    out = {"kind": kind, "view": view, "verdict": "avoid", "reasons": [], "legs": [], "strikes": [],
           "expiry": expiry, "contracts": 0, "warnings": []}
    trade_date = date.fromisoformat(as_of)
    spot = float(row["close"])
    expiries, fetch = source(ticker)
    if not expiries:
        out["reasons"].append("Yahoo za to delnico ne vrne opcij.")
        return out
    if expiry not in expiries:
        hz = horizon or ("leaps" if call else "medium")
        order = pick_expiries(expiries, trade_date, hz) or pick_expiries(expiries, trade_date, ALT_HORIZON.get(hz, "long"))
        expiry = order[0] if order else None
    if not expiry:
        out["reasons"].append("Ni primernega roka zapadlosti.")
        return out
    out["expiry"] = expiry
    got = _chain(fetch, expiry, trade_date, spot, r)
    if got is None:
        out["reasons"].append("Yahoo za ta rok ne vrne verige opcij.")
        return out
    calls, puts, dte, T, F, atm, oi_known, since = got
    quotes = {q["strike"]: dict(q, atm_iv=atm, oi_known=oi_known)
              for q in _quotes(calls if call else puts, F, T, r, call, expiry, dte, since)}
    liquid = {k for k, q in quotes.items() if _liquid(q, atm, oi_known)}
    out["strikes"] = [{"strike": k, "mid": round(q["mid"], 2), "delta": round(q["delta"], 2), "liquid": k in liquid}
                      for k, q in sorted(quotes.items())]
    if not quotes:
        out["reasons"].append(CLOSED if since is not None else ILLIQUID)
        return out
    if buy is not None or sell is not None:
        if buy not in quotes or sell not in quotes:
            missing = [f"{k:g}" for k in (buy, sell) if k not in quotes]
            out["reasons"].append(f"Za strike {', '.join(missing)} v tem roku ni cene.")
            return out
        if (buy >= sell) if call else (buy <= sell):
            out["reasons"].append("Pri bull call spreadu kupiš nižji strike in prodaš višjega."
                                  if call else "Pri bear put spreadu kupiš višji strike in prodaš nižjega.")
            return out
        long_q, short_q = quotes[buy], quotes[sell]
    else:
        lo, hi = SPREAD_LONG_RANGE
        cand = [q for k, q in quotes.items() if k in liquid and lo <= abs(q["delta"]) <= hi]
        if not cand:
            out["reasons"].append(CLOSED if since is not None and not liquid else ILLIQUID)
            return out
        long_q = min(cand, key=lambda q: abs(abs(q["delta"]) - SPREAD_LONG_DELTA))
        sd = (atm or long_q["iv"]) * math.sqrt(T)
        target = F * math.exp(sd if call else -sd)
        beyond = [q for k, q in quotes.items() if k in liquid and (k > long_q["strike"] if call else k < long_q["strike"])]
        if not beyond:
            out["reasons"].append("Za prodano nogo ni likvidnega strika dlje od kupljenega.")
            return out
        # the sold strike nearest that price among the spreads one trade can afford
        # and that can win at least what they cost; else the nearest (shown as too dear)
        cap_usd0 = trade_cap_eur(settings) * (fx or eurusd())[0]
        fits = [q for q in beyond
                if 0 < (long_q["mid"] - q["mid"]) * 100 <= cap_usd0
                and abs(q["strike"] - long_q["strike"]) >= 2 * (long_q["mid"] - q["mid"])]
        short_q = min(fits or beyond, key=lambda q: abs(q["strike"] - target))
    debit = long_q["mid"] - short_q["mid"]
    if debit <= 0:
        out["reasons"].append("Cene teh dveh pogodb niso smiselne (prodana je dražja od kupljene): preveri ju v IBKR.")
        return out
    k1, k2 = long_q["strike"], short_q["strike"]
    width = abs(k2 - k1)
    max_profit = width - debit
    rate_fx, fx_live = fx or eurusd()
    cap_eur = trade_cap_eur(settings)
    cap_usd = cap_eur * rate_fx
    contracts = min(MAX_CONTRACTS, int(cap_usd // (debit * 100)))
    be = k1 + debit if call else k1 - debit
    p_be = _p_above(F, be, T, long_q["iv"])
    pop = p_be if call else 1 - p_be
    n = max(contracts, 1)

    def price(q, t, fwd):
        return vol.black_price(fwd, q["strike"], t, r, q["iv"], call)

    day = 1 / 365
    theta = ((price(long_q, max(T - day, day / 24), F) - price(long_q, T, F))
             - (price(short_q, max(T - day, day / 24), F) - price(short_q, T, F))) * 100
    sdev = (atm or long_q["iv"]) * math.sqrt(T)
    k_ = min(0.6, max(0.25, 2.5 * sdev))
    lo_p, hi_p = spot * (1 - k_), spot * (1 + k_)
    lo_p, hi_p = (lo_p, max(hi_p, k2 * 1.12)) if call else (min(lo_p, k2 * 0.88), hi_p)
    prices = [lo_p + (hi_p - lo_p) * i / 60 for i in range(61)]

    def at_expiry(S):
        v = (max(0.0, S - k1) - max(0.0, S - k2)) if call else (max(0.0, k1 - S) - max(0.0, k2 - S))
        return (v - debit) * 100 * n

    def halfway(S):
        fwd = F * S / spot
        return (price(long_q, T / 2, fwd) - price(short_q, T / 2, fwd) - debit) * 100 * n

    tp, sl = debit + SPREAD_TP_SHARE * max_profit, debit * (1 - SPREAD_STOP)
    close_by = date.fromisoformat(expiry) - timedelta(days=SPREAD_DAYS_LEFT)
    while close_by.weekday() >= 5:
        close_by -= timedelta(days=1)
    total_usd = debit * 100 * contracts
    reasons = []
    if contracts < 1:
        reasons.append(f"En spread stane {_eur(debit * 100 / rate_fx)}, tvoje pravilo pa dovoli največ "
                       f"{_eur(cap_eur)} na posel.")
    warnings = ["Za spread potrebuješ v IBKR dovoljenje za trgovanje s spreadi (višja stopnja opcij)."]
    if any(q.get("indicative") for q in (long_q, short_q)):
        warnings.insert(0, "Borza je zaprta in Yahoo trenutno ne daje ponudb, zato sta ceni zadnja posla in "
                           "izračun okviren. Po odprtju borze ob 15.30 preveri neto ceno v IBKR.")
    for q in (long_q, short_q):
        if q.get("indicative"):
            continue
        if q["strike"] not in liquid:
            warnings.append(f"{_leg_label(ticker, q)} ni likvidna (razmik ali malo odprtih pogodb): neto ceno "
                            "postavi na sredino in bodi potrpežljiv.")
        elif q["spread"] > 0.05:
            warnings.append(f"Razmik med bid in ask pri {_leg_label(ticker, q)} je {_pct(q['spread'], 0)}.")
    if contracts and total_usd / rate_fx > float(settings["max_loss_eur"]):
        warnings.append(f"Ta posel stane {_eur(total_usd / rate_fx)}, več kot je tvoja največja izguba "
                        f"({_eur(float(settings['max_loss_eur']))}).")
    label = "call" if call else "put"
    out.update(
        verdict="buy" if contracts >= 1 else "avoid", reasons=reasons, dte=dte,
        legs=[dict(_leg_out(long_q), side="buy"), dict(_leg_out(short_q), side="sell")],
        buy=k1, sell=k2, debit=round(debit, 4), width=width, contracts=contracts,
        per_spread_usd=round(debit * 100, 2), per_spread_eur=round(debit * 100 / rate_fx, 2),
        total_usd=round(total_usd, 2), total_eur=round(total_usd / rate_fx, 2),
        max_profit_usd=round(max_profit * 100 * n, 2), max_profit_eur=round(max_profit * 100 * n / rate_fx, 2),
        ratio=round(max_profit / debit, 2), breakeven=round(be, 2), breakeven_move=round(be / spot - 1, 4),
        pop=round(min(max(pop, 0.0), 1.0), 3), theta_day_usd=round(theta, 2), eurusd=round(rate_fx, 4),
        spot=spot, indicative=any(q.get("indicative") for q in (long_q, short_q)), cap_eur=cap_eur,
        payoff={"prices": [round(p, 2) for p in prices], "contracts": n,
                "expiry": [round(at_expiry(S), 2) for S in prices],
                "halfway": [round(halfway(S), 2) for S in prices], "halfway_days": round(T * 365 / 2)},
        exit={"tp_value": round(tp, 2), "sl_value": round(sl, 2), "close_by": close_by.isoformat(),
              "text": [f"Cilj: zapri spread, ko je vreden {_usd(tp)} ({SPREAD_TP_SHARE * 100:.0f} % največjega "
                       f"dobička; največ je vreden {_usd(width)}).",
                       f"Stop: zapri, če njegova vrednost pade na {_usd(sl)} (−{SPREAD_STOP * 100:.0f} %).",
                       f"Čas: zapri najkasneje {_d(close_by)}, {SPREAD_DAYS_LEFT} dni pred rokom.",
                       "Zapiraš z enim nalogom za cel spread, ne nogo po nogo."]},
        warnings=warnings,
        name=f"{ticker} {f'{k1:g}'.replace('.', ',')}/{f'{k2:g}'.replace('.', ',')} {label} spread")
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# THE STOCK PAGE
# ═══════════════════════════════════════════════════════════════════════════════

_src_cache: dict = {}     # ticker → (time, expiries, fetch)
_chain_cache: dict = {}   # (ticker, expiry) → (time, (calls, puts))


def cached_source(ticker: str):
    """dp.option_chain_source with the list and each chain kept CHAIN_TTL, so
    switching views on the page doesn't ask Yahoo again."""
    now = time.time()
    for cache in (_src_cache, _chain_cache):
        for k, v in list(cache.items()):
            if now - v[0] > CHAIN_TTL:
                cache.pop(k, None)
    hit = _src_cache.get(ticker)
    if hit:
        return hit[1], hit[2]
    expiries, fetch = dp.option_chain_source(ticker)

    def cached_fetch(e):
        h = _chain_cache.get((ticker, e))
        if h:
            return h[1]
        ch = fetch(e)
        if ch is not None:
            _chain_cache[(ticker, e)] = (time.time(), ch)
        return ch

    if expiries:
        _src_cache[ticker] = (now, expiries, cached_fetch)
    return expiries, cached_fetch


def _rank(ticker: str) -> dict | None:
    db = vol._ro()
    if db is None:
        return None
    try:
        last = db.execute("SELECT max(date) FROM vol_daily WHERE ticker = ? AND iv30 IS NOT NULL", (ticker,)).fetchone()[0]
        return vol.iv_ranks(db, last, [ticker]).get(ticker) if last else None
    except sqlite3.Error:
        return None
    finally:
        db.close()


IV_FIELDS = ("iv30", "iv90", "iv30_yahoo", "skew25")


def recorded_row(ticker: str) -> dict | None:
    """The latest recorded day with an IV30 for the stock."""
    db = vol._ro()
    if db is None:
        return None
    try:
        r = db.execute("SELECT * FROM vol_daily WHERE ticker = ? AND iv30 IS NOT NULL ORDER BY date DESC LIMIT 1",
                       (ticker,)).fetchone()
        return dict(r) if r else None
    except sqlite3.Error:
        return None
    finally:
        db.close()


def with_recorded_iv(ticker: str, row: dict) -> tuple[dict, str | None]:
    """(row, date the IV is from): when the live chains gave no IV (Yahoo has no
    quotes before the open), the IV figures of the latest recorded day."""
    if row.get("iv30") is not None:
        return row, None
    rec = recorded_row(ticker)
    if not rec:
        return row, None
    fill = {k: rec[k] for k in IV_FIELDS if rec.get(k) is not None}
    if rec.get("earnings_move") is not None and rec.get("earnings_date") == row.get("earnings_date"):
        fill["earnings_move"] = rec["earnings_move"]
    return {**row, **fill}, rec["date"]


def idea_for(ticker: str, view: str, settings: dict | None, growth_status,
             sell_status: str | None, min_mcap: float) -> dict:
    """The stock page's trade idea, sized with the user's settings. Uses the
    Volatilnost tab's live figures (cached) plus the option list and 1–2 chains.
    growth_status: the Growth Radar entry ({"status", "ogm"}) or None."""
    ticker = ticker.upper().strip()
    view = view if view in ("auto", "up", "down", "move") else "auto"
    live = vol.live_snapshot(ticker, min_mcap)
    row = live.get("row")
    if not row:
        return {"ticker": ticker, "view": None, "verdict": "none", "legs": [], "reasons": [],
                "view_requested": view, "reason": "Za to delnico ni dovolj podatkov o cenah."}
    as_of = live.get("trade_date") or row["date"]
    row, iv_from = with_recorded_iv(ticker, row)
    signal = vol.option_signal(row, _rank(ticker), as_of)
    p = plan(view, growth_status, sell_status, row, signal, as_of, live.get("earnings"))
    fallback = False
    if view == "auto" and p["view"] is None:
        # No signal: show the call the user would buy on a bullish view rather than
        # nothing (the user's wish, 2026-11-29, for BKNG: dropped from the Growth
        # Radar by its EPS-growth filter, still a stock they would buy calls on).
        # The page marks it "BULLISH VIEW", not a "BUY" from the signals.
        why_none = p["reason"]
        p = plan("up", growth_status, sell_status, row, signal, as_of, live.get("earnings"))
        p["reason"] = (f"{why_none} Zato to ni samodejni predlog: prikazujem nakup calla, če pričakuješ rast. "
                       "Za drugačno mnenje izberi Bearish ali Big Move.")
        fallback = True
    quote = dp.saved_universe_quotes(min_mcap).get(ticker)
    out = build(ticker, p, row, signal, as_of, settings, _latest_rate(), cached_source,
                full=True, earnings_at=_earnings_at(quote, row))
    out.update(view_requested=view, growth_status=growth_status, sell_status=sell_status, auto_fallback=fallback,
               iv_from=iv_from)
    if iv_from and out.get("legs"):
        out["warnings"] = [f"IV in signal sta z zadnjega posnetega dne ({_d(iv_from)}), ker Yahoo zdaj ne daje "
                           "cen opcij."] + out.get("warnings", [])
    if out.get("view") in ("up", "down"):
        try:
            out["spread"] = build_spread(ticker, out["view"], row, as_of, settings, _latest_rate(), cached_source,
                                         expiry=(out.get("legs") or [{}])[0].get("expiry"), horizon=out.get("horizon"))
        except Exception as e:                       # the single-option idea must not fail because of it
            print(f"[IDEAS] {ticker} spread: {type(e).__name__}: {e}")
            out["spread"] = None
    return out


def spread_for(ticker: str, view: str, settings: dict | None, expiry: str | None, buy: float | None,
               sell: float | None, min_mcap: float) -> dict:
    """The stock page's spread with the user's own strikes (or the auto ones)."""
    ticker = ticker.upper().strip()
    view = "down" if view == "down" else "up"
    live = vol.live_snapshot(ticker, min_mcap)
    row = live.get("row")
    if not row:
        return {"verdict": "avoid", "reasons": ["Za to delnico ni dovolj podatkov o cenah."], "legs": [], "strikes": []}
    row, _ = with_recorded_iv(ticker, row)
    return build_spread(ticker, view, row, live.get("trade_date") or row["date"], settings, _latest_rate(),
                        cached_source, expiry=expiry, buy=buy, sell=sell)


# ═══════════════════════════════════════════════════════════════════════════════
# THE DAILY RUN AND THE JOURNAL
# ═══════════════════════════════════════════════════════════════════════════════

_state: dict = {"running": False, "last": None}


def _connect() -> sqlite3.Connection:
    db = vol._connect()
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def _save_idea(db: sqlite3.Connection, session: str, idea: dict) -> None:
    legs = [{"right": q["right"], "strike": q["strike"], "expiry": q["expiry"]} for q in idea.get("legs") or []]
    with db:
        db.execute("INSERT OR REPLACE INTO ideas_daily (date, ticker, view, horizon, source, verdict, structure, "
                   "reason, why_not, legs, entry, contracts, spot) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (session, idea["ticker"], idea["view"], idea["horizon"], idea["source"], idea["verdict"],
                    idea["structure"], idea["reason"], (idea["reasons"] or [None])[0], json.dumps(legs),
                    idea.get("premium"), idea.get("contracts"), idea.get("spot")))


def _open_entry(db: sqlite3.Connection, session: str, idea: dict) -> int | None:
    """A journal entry for a new "buy", unless the stock already has one open in
    that direction or closed one within REENTRY_DAYS."""
    t, view = idea["ticker"], idea["view"]
    # the AI Analysis's entries (source "ai") are a track of their own: they don't block these
    if db.execute("SELECT 1 FROM idea_journal WHERE ticker = ? AND view = ? AND status = 'open' AND source != 'ai'",
                  (t, view)).fetchone():
        return None
    since = (date.fromisoformat(session) - timedelta(days=REENTRY_DAYS)).isoformat()
    if db.execute("SELECT 1 FROM idea_journal WHERE ticker = ? AND view = ? AND status = 'closed' AND closed >= ? "
                  "AND source != 'ai'", (t, view, since)).fetchone():
        return None
    ex = idea["exit"]
    legs = [{"right": q["right"], "strike": q["strike"], "expiry": q["expiry"], "symbol": q.get("symbol")}
            for q in idea["legs"]]
    entry = idea["premium"]
    with db:
        cur = db.execute(
            "INSERT INTO idea_journal (opened, ticker, view, horizon, source, structure, legs, expiry, entry, "
            "contracts, spot_open, iv_open, earnings_at, take_profit, stop, days_left, status, last_date, "
            "last_value, last_spot, pnl) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?,?,0)",
            (session, t, view, idea["horizon"], idea["source"], idea["structure"], json.dumps(legs),
             idea["legs"][0]["expiry"], entry, idea["contracts"], idea["spot"],
             sum(q["iv"] for q in idea["legs"]) / len(idea["legs"]),
             idea.get("earnings_at") if idea["horizon"] == "event" else None,
             ex.get("take_profit"), ex.get("stop"), ex.get("days_left"), session, entry, idea["spot"]))
        jid = cur.lastrowid
        db.execute("INSERT OR REPLACE INTO idea_marks (journal_id, date, value, spot, note) VALUES (?,?,?,?,?)",
                   (jid, session, entry, idea["spot"], "opened"))
    return jid


def open_ai_entry(pick: dict, session: str) -> int | None:
    """An Option Log entry for a pick of the AI Analysis (analyses.py): a call or a
    bull call spread at the platform's mid prices, closed by its own exit rules
    (no "signal gone"). None when the same trade on the stock is already open."""
    legs = [{"right": l["right"], "strike": l["strike"], "expiry": l["expiry"], "symbol": l.get("symbol"),
             "side": l.get("side") or "buy"} for l in pick["legs"]]
    ex = pick.get("exit") or {}
    entry = float(pick["premium"])
    db = _connect()
    try:
        if db.execute("SELECT 1 FROM idea_journal WHERE ticker = ? AND structure = ? AND source = 'ai' AND status = 'open'",
                      (pick["ticker"], pick["structure"])).fetchone():
            return None
        bought = [l for l in pick["legs"] if (l.get("side") or "buy") == "buy"]
        with db:
            cur = db.execute(
                "INSERT INTO idea_journal (opened, ticker, view, horizon, source, structure, legs, expiry, entry, "
                "contracts, spot_open, iv_open, earnings_at, take_profit, stop, days_left, status, last_date, "
                "last_value, last_spot, pnl) VALUES (?,?,'up',?,'ai',?,?,?,?,?,?,?,NULL,?,?,?,'open',?,?,?,0)",
                (session, pick["ticker"], pick.get("horizon") or "leaps", pick["structure"], json.dumps(legs),
                 pick["expiry"], entry, pick.get("contracts"), pick.get("spot"),
                 sum(l["iv"] for l in bought) / len(bought) if bought and all(l.get("iv") for l in bought) else None,
                 ex.get("take_profit"), ex.get("stop"), ex.get("days_left"), session, entry, pick.get("spot")))
            jid = cur.lastrowid
            db.execute("INSERT OR REPLACE INTO idea_marks (journal_id, date, value, spot, note) VALUES (?,?,?,?,?)",
                       (jid, session, entry, pick.get("spot"), "opened (AI Analysis)"))
        return jid
    finally:
        db.close()


def _sign(leg: dict) -> int:
    return -1 if leg.get("side") == "sell" else 1


def _value(legs: list[dict], chains: dict) -> float | None:
    """Today's value per share at the mids (a sold leg counts against); None when
    any leg has no usable quote."""
    total = 0.0
    for leg in legs:
        ch = chains.get(leg["expiry"])
        if ch is None:
            return None
        df = ch[0] if leg["right"] == "C" else ch[1]
        m = df[(df["strike"] - leg["strike"]).abs() < 1e-6]
        if m.empty:
            return None
        bid, ask = m.iloc[0]["bid"], m.iloc[0]["ask"]
        if pd.isna(bid) or pd.isna(ask):
            return None
        bid, ask = float(bid), float(ask)
        if bid > 0 and ask >= bid:
            total += _sign(leg) * (bid + ask) / 2
        elif bid == 0 and 0 < ask <= 0.10:          # nearly worthless: no bid, a token ask
            total += _sign(leg) * ask / 2
        else:
            return None
    return total


def _intrinsic(legs: list[dict], spot: float) -> float:
    return sum(_sign(l) * (max(0.0, spot - l["strike"]) if l["right"] == "C" else max(0.0, l["strike"] - spot))
               for l in legs)


def _close(db, e: dict, session: str, value: float, reason: str) -> None:
    with db:
        db.execute("UPDATE idea_journal SET status = 'closed', closed = ?, exit_value = ?, exit_reason = ?, "
                   "last_date = ?, last_value = ?, pnl = ? WHERE id = ?",
                   (session, value, reason, session, value, value / e["entry"] - 1, e["id"]))


def _mark_open(db, session: str, rows: dict, growth: dict | None, sell: dict | None, skip: set) -> dict:
    """Value every open entry at today's quotes and close those an exit rule hits."""
    sess = date.fromisoformat(session)
    entries = [dict(e) for e in db.execute("SELECT * FROM idea_journal WHERE status = 'open'") if e["id"] not in skip]
    by_ticker: dict[str, list] = {}
    for e in entries:
        by_ticker.setdefault(e["ticker"], []).append(e)
    marked = closed = 0
    for t, es in by_ticker.items():
        spot = (rows.get(t) or {}).get("close")
        if spot is None:
            df = dp.get_history_daily(t, period="5d")
            spot = float(df["Close"].dropna().iloc[-1]) if df is not None and not df.empty else None
        needed = sorted({l["expiry"] for e in es for l in json.loads(e["legs"]) if date.fromisoformat(l["expiry"]) > sess})
        chains: dict = {}
        if needed:
            expiries, fetch = dp.option_chain_source(t)
            for ex in needed:
                chains[ex] = fetch(ex) if ex in expiries else None
        for e in es:
            legs = json.loads(e["legs"])
            expiry = date.fromisoformat(e["expiry"])
            if sess >= expiry:
                r = db.execute("SELECT close FROM vol_daily WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 1",
                               (t, e["expiry"])).fetchone()
                s_exp = r[0] if r else spot
                if s_exp is None:
                    continue
                value = _intrinsic(legs, s_exp)
                with db:
                    db.execute("INSERT OR REPLACE INTO idea_marks VALUES (?,?,?,?,?)",
                               (e["id"], session, value, s_exp, "expired"))
                _close(db, e, session, value, "expired")
                marked += 1
                closed += 1
                continue
            value = _value(legs, chains)
            reason = None
            if value is not None:
                if e["source"] == "event" and e["earnings_at"] and sess >= reaction_day(e["earnings_at"]):
                    reason = "after earnings"
                elif e["take_profit"] is not None and value >= e["entry"] * (1 + e["take_profit"]):
                    reason = "target hit"
                elif e["stop"] is not None and value <= e["entry"] * (1 - e["stop"]):
                    reason = "stop"
                elif e["days_left"] and (expiry - sess).days <= e["days_left"]:
                    reason = f"time ({e['days_left']} days left)"
                elif e["source"] == "growth" and growth is not None and not growth_up(growth.get(t)):
                    reason = "signal gone"
                elif e["source"] == "sell" and sell is not None and sell.get(t) not in DOWN_STATUSES:
                    reason = "signal gone"
            with db:
                db.execute("INSERT OR REPLACE INTO idea_marks VALUES (?,?,?,?,?)",
                           (e["id"], session, value, spot, None if value is not None else "no quote"))
                if value is not None:
                    db.execute("UPDATE idea_journal SET last_date = ?, last_value = ?, last_spot = ?, pnl = ? "
                               "WHERE id = ?", (session, value, spot, value / e["entry"] - 1, e["id"]))
            marked += 1
            if reason:
                _close(db, e, session, value, reason)
                closed += 1
    return {"marked": marked, "closed": closed}


def run_daily(session: str | None, min_mcap: float, growth: dict | None, sell: dict | None) -> dict:
    """After volatility.record_day, on the scheduler's thread, inside patient Yahoo
    mode. session: the trading day just recorded (None: nothing recorded, nothing
    to do). growth / sell: {ticker: status} from scans fresh enough to trust, else
    None (their ideas and their "signal gone" exits are then skipped)."""
    summary = {"date": session, "candidates": 0, "buy": 0, "avoid": 0, "opened": 0, "marked": 0, "closed": 0,
               "open": 0, "note": None}
    if not session:
        summary["note"] = "no session recorded today"
        print("[IDEAS] Skipped: no session recorded today")
        return summary
    if _state["running"]:
        summary["note"] = "already running"
        return summary
    _state["running"] = True
    started = time.time()
    stats: dict = {}
    db = None
    try:
        db = _connect()
        rows = {r["ticker"]: dict(r) for r in db.execute("SELECT * FROM vol_daily WHERE date = ?", (session,))}
        ranks = vol.iv_ranks(db, session)
        rate = _latest_rate(db, session)
        quotes = dp.saved_universe_quotes(min_mcap)
        with dp.patient_yahoo() as stats:
            fx = eurusd()
            opened: set = set()
            for t, row in rows.items():
                g, s = (growth or {}).get(t), (sell or {}).get(t)
                signal = vol.option_signal(row, ranks.get(t), session)
                up, down = growth_up(g), s in DOWN_STATUSES
                moves = None
                if up == down:                       # no direction (or a conflict): only the setups count
                    ed = row.get("earnings_date")
                    days = (date.fromisoformat(ed) - date.fromisoformat(session)).days if ed else None
                    near = bool(days is not None and EVENT_DAYS[0] <= days <= EVENT_DAYS[1] and row.get("earnings_move"))
                    squeeze = bool(signal.get("squeeze") and signal.get("signal") in ("cheap", "fair"))
                    if not near and not squeeze:
                        continue
                    if near:
                        prices = dp.get_history_daily(t, period="2y")
                        if prices is not None and not prices.empty:
                            moves = vol.earnings_moves(t, prices)
                p = plan("auto", g, s, row, signal, session, moves)
                if p["view"] is None:
                    continue
                summary["candidates"] += 1
                try:
                    idea = build(t, p, row, signal, session, DEFAULT_SETTINGS, rate, dp.option_chain_source,
                                 full=False, fx=fx, earnings_at=_earnings_at(quotes.get(t), row))
                except Exception as e:               # one odd chain must not end the run
                    print(f"[IDEAS] {t}: {type(e).__name__}: {e}")
                    continue
                _save_idea(db, session, idea)
                if idea["verdict"] == "buy":
                    summary["buy"] += 1
                    jid = None if idea.get("indicative") else _open_entry(db, session, idea)   # no quotes: no entry price
                    if jid:
                        opened.add(jid)
                        summary["opened"] += 1
                else:
                    summary["avoid"] += 1
            summary.update(_mark_open(db, session, rows, growth, sell, opened))
        summary["open"] = db.execute("SELECT count(*) FROM idea_journal WHERE status = 'open'").fetchone()[0]
    except dp.YahooBlocked as e:
        summary["note"] = f"stopped: {e}"
    except Exception as e:
        summary["note"] = f"failed: {type(e).__name__}: {e}"
    finally:
        if db is not None:
            db.close()
        vol._snapshot_copy()
        _state.update(running=False, last=summary)
        print(f"[IDEAS] {session}: {summary['candidates']} stocks with a signal, {summary['buy']} buy, "
              f"{summary['avoid']} avoid; journal: {summary['opened']} opened, {summary['closed']} closed, "
              f"{summary['open']} open; Yahoo {stats.get('calls')} calls, {stats.get('failed')} failed; "
              f"{(time.time() - started) / 60:.0f} min" + (f"; {summary['note']}" if summary["note"] else ""))
    return summary


def latest_ideas() -> dict[str, dict]:
    """{ticker: idea} of the latest daily run, for the Options Radar."""
    db = vol._ro()
    if db is None:
        return {}
    try:
        d = db.execute("SELECT max(date) FROM ideas_daily").fetchone()[0]
        if not d:
            return {}
        return {r["ticker"]: {"date": d, "verdict": r["verdict"], "structure": r["structure"], "view": r["view"],
                              "source": r["source"], "reason": r["reason"], "why_not": r["why_not"]}
                for r in db.execute("SELECT * FROM ideas_daily WHERE date = ?", (d,))}
    except sqlite3.OperationalError:          # no daily run yet: the tables don't exist
        return {}
    finally:
        db.close()


def journal(limit: int = 400) -> dict:
    """The journal page: entries (open first), totals over every closed entry,
    and the latest day's ideas."""
    empty = {"entries": [], "stats": None, "today": [], "today_date": None, "rules": _rules()}
    db = vol._ro()
    if db is None:
        return empty
    try:
        entries = [dict(r) for r in db.execute(
            "SELECT * FROM idea_journal ORDER BY status = 'open' DESC, opened DESC, id DESC LIMIT ?", (limit,))]
        agg = db.execute("SELECT count(*), sum(pnl > 0), avg(pnl), min(pnl), max(pnl), "
                         "sum((exit_value - entry) * 100 * coalesce(contracts, 1)) "
                         "FROM idea_journal WHERE status = 'closed' AND pnl IS NOT NULL").fetchone()
        by = [dict(r) for r in db.execute(
            "SELECT structure, count(*) AS n, sum(pnl > 0) AS wins, avg(pnl) AS avg_pnl FROM idea_journal "
            "WHERE status = 'closed' AND pnl IS NOT NULL GROUP BY structure ORDER BY structure")]
        opn = db.execute("SELECT count(*), avg(pnl) FROM idea_journal WHERE status = 'open'").fetchone()
        td = db.execute("SELECT max(date) FROM ideas_daily").fetchone()[0]
        today = [dict(r) for r in db.execute(
            "SELECT * FROM ideas_daily WHERE date = ? ORDER BY verdict = 'buy' DESC, ticker", (td,))] if td else []
    except sqlite3.OperationalError:
        return empty
    finally:
        db.close()
    for e in entries:
        e["legs"] = json.loads(e["legs"] or "[]")
    for t in today:
        t["legs"] = json.loads(t["legs"] or "[]")
    n, wins, avg, worst, best, usd = agg
    return {"entries": entries, "today": today, "today_date": td, "rules": _rules(),
            "stats": {"closed": n or 0, "wins": wins or 0, "win_rate": (wins / n) if n else None,
                      "avg_pnl": avg, "best": best, "worst": worst, "sum_usd": usd,
                      "open": opn[0] or 0, "open_avg_pnl": opn[1], "by_structure": by}}


def _rules() -> dict:
    return {"exits": EXITS, "reentry_days": REENTRY_DAYS, "default_settings": DEFAULT_SETTINGS,
            "cap_eur": trade_cap_eur(DEFAULT_SETTINGS)}
