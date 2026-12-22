"""
dividends.py — Dividend Radar: US and European stocks for long-term dividend
income, ranked by a Dividend Score (0–100). It replaced the short-term Dividend
Capture scanner (the user, 2026-12-22); Europe was added the same day ("evropske
imajo močnejše dividende").

Universe: Yahoo's screener, market cap ≥ MIN_MCAP (US dollars) and forward
dividend yield ≥ MIN_YIELD %: US-listed stocks (dp.get_universe_quotes) and
home listings on the main exchanges of Western Europe and the Nordics
(dp.get_europe_quotes). A European company's US ADR is dropped when its home
listing was scored (the row carries the ADR's ticker). Four Yahoo calls per
stock (quote, weekly prices with dividends since 1960, annual cash-flow and
income statements): ~1,400 stocks take about 75 minutes at the scans' pace
(dp.patient_yahoo). It runs weekly on Saturday on the scheduler's thread
(scan_if_due) and when the admin presses Scan Now; the results are kept in
CACHE_FILE.

Dividend history (split-adjusted, as Yahoo reports it):
  - Special dividends are left out. In a monthly or quarterly rhythm, that is a
    payment over SPECIAL_RATIO× the median of the four payments before it and
    of the four after it (the latest payment: before it, and paid off-cycle).
    Semi-annual and annual payers are not checked: their interim and final
    payments differ by design.
  - The dividend rate on a date is the sum of the last N regular payments
    within RATE_WINDOW_DAYS, N being the payments a year in the rhythm of the
    time (12, 4, 2, 1). A payment that slips past New Year therefore makes no
    fake raise followed by a fake cut, as calendar-year sums would.
  - Streak = consecutive years whose year-end rate beats the year before. The
    current year counts once it shows a raise; a flat current year doesn't
    break the streak yet, a lower one does. The first year of payments is only
    the base (it is usually incomplete).
  - A cut = a year-end rate more than 10 % under the year before; a cut spread
    over New Year counts as one. 5-year growth back from a cut scores nothing.
  - Companies reporting in another currency (most ADRs) pay a dollar amount
    that moves with the exchange rate, which can look like a raise or a cut;
    their rows carry "fx".
  - A European listing whose company reports in another currency (Shell and
    AstraZeneca in London: dividends declared in dollars, paid in pence;
    Novartis: reports in dollars, declares in francs) is measured both in the
    listing's currency and, at each payment's exchange rate, in the reporting
    currency. The one with fewer cuts is kept, with as many the smoother one
    (roughness): in the currency it is declared in, a dividend moves in steps,
    in the other one with the exchange rate too. Converted amounts wobble a
    percent or two (rate on the ex-date, not the fixing date), so there a
    raise must reach RAISE_TOL_FX.
  - A year in which the payment rhythm changed (semi-annual to quarterly) is
    skipped when the year after it is compared.

Score: each figure is mapped to 0–1 and averaged within its part; a part with
no figure is left out and the weights re-normalised.
  Safety    35 %  payout from free cash flow (REITs: from operating cash flow),
                  payout from earnings, net debt / EBITDA, interest cover,
                  cuts in the last CUT_YEARS years (back to 2007; one within
                  10 years costs more than an older one)
  Growth    25 %  streak, 5-year dividend growth
  Yield     25 %  forward yield (a very high yield scores lower: trap risk),
                  yield against the stock's own 5-year average
  Stability 15 %  revenue and net income trend (Yahoo has the last 4 fiscal
                  years), beta, 5-year price trend
Sector rules (CASH_KIND, BANDS): REITs (payout from operating cash flow, no
earnings payout, more debt allowed); midstream pipelines (payout from operating
cash flow, somewhat more debt allowed); utilities (no FCF payout, their capex is
debt-funded; a higher earnings payout and more debt allowed); financials (no
FCF payout, debt or interest cover: debt is their business).
"""
import json
import math
import os
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import data_provider as dp

CACHE_FILE       = "dividend_radar.json"
MIN_MCAP         = 2e9
MIN_YIELD        = 1.5      # % forward; asked from the screener, checked again on the quote
MAX_YIELD        = 20.0     # % above this a quote is bad data (ADR currency mix-ups), not a dividend
HISTORY_START    = "1960-01-01"
WEIGHTS          = {"safety": 0.35, "growth": 0.25, "yield": 0.25, "stability": 0.15}
SPECIAL_RATIO    = 1.5
STUB_RATIO       = 0.4
CUT_RATIO        = 0.90
RAISE_TOL        = 1.001    # rounding in split-adjusted amounts is not a raise
RAISE_TOL_FX     = 1.02     # in a currency-converted history
RATE_WINDOW_DAYS = 456      # 15 months
CUT_YEARS        = 20       # back to 2007: how the company came through 2008–09 and 2020
CUT_RECENT_YEARS = 10       # a cut within this many years weighs more than an older one
CUT_PENALTY      = {"recent": 0.65, "old": 0.4}
TRAP_MIN_YIELD   = 6.0
CHART_YEARS      = 25
MAX_FAILED_SHARE = 0.10     # a scan with more failed Yahoo calls is not saved
SCAN_WEEKDAY     = 5        # Saturday, New York time
SCAN_MIN_AGE_D   = 2        # on Saturday, rescan unless a scan ran this recently (Scan Now on Friday)
SCAN_MAX_AGE_D   = 8        # rescan on any day past this (a missed Saturday)
ET               = ZoneInfo("America/New_York")

FREQ_TXT = {12: "Monthly", 4: "Quarterly", 2: "Semi-annual", 1: "Annual"}

# Where Yahoo puts the company (its head office): a European listing of a
# company from elsewhere (BHP and South32 in London, Lundin Gold in Stockholm)
# is left out, and a US ADR is replaced by its home listing only for these.
EU_COUNTRIES = {
    "United Kingdom", "Ireland", "Germany", "France", "Netherlands", "Belgium", "Luxembourg",
    "Switzerland", "Austria", "Italy", "Spain", "Portugal", "Sweden", "Denmark", "Finland",
    "Norway", "Iceland", "Jersey", "Guernsey", "Isle of Man", "Monaco", "Liechtenstein", "Malta",
    "Cyprus", "Greece", "Poland", "Czech Republic", "Hungary", "Slovenia", "Croatia", "Faroe Islands",
}

# Dividend tax the company's country withholds from a Slovene resident:
# country: (code, % withheld at source, % Slovenia credits under its treaty).
# Slovenia taxes dividends at 25 % and credits foreign tax up to the treaty
# rate; tax withheld above it is reclaimed from that country or lost. Domestic
# non-resident rates from PwC's Worldwide Tax Summaries (WHT quick chart,
# reviewed 2026), treaty rates from its Slovenia page (reviewed 15 Jul 2026);
# Finland from vero.fi (30 % for individuals). The US: 15 % with the W-8BEN
# form every broker asks for (30 % without). Yahoo's country is the head
# office, which for a few companies is not their tax home (Glencore: Jersey,
# head office in Switzerland).
TAX = {
    "United Kingdom": ("GB", 0, 15),    "Ireland": ("IE", 25, 15),      "Germany": ("DE", 26.375, 15),
    "France": ("FR", 12.8, 15),         "Netherlands": ("NL", 15, 15),  "Belgium": ("BE", 30, 15),
    "Luxembourg": ("LU", 15, 15),       "Switzerland": ("CH", 35, 15),  "Austria": ("AT", 27.5, 15),
    "Italy": ("IT", 26, 15),            "Spain": ("ES", 19, 15),        "Portugal": ("PT", 25, 15),
    "Sweden": ("SE", 30, 15),           "Denmark": ("DK", 27, 15),      "Finland": ("FI", 30, 15),
    "Norway": ("NO", 25, 15),           "Jersey": ("JE", 0, None),      "Guernsey": ("GG", 0, None),
    "Isle of Man": ("IM", 0, None),     "Bermuda": ("BM", 0, None),     "United States": ("US", 15, 15),
    "Canada": ("CA", 25, 15),           "Japan": ("JP", 15, 5),         "Mexico": ("MX", 10, None),
    "Brazil": ("BR", 10, None),         "China": ("CN", 10, 5),         "Hong Kong": ("HK", 0, None),
    "South Korea": ("KR", 20, 15),      "Taiwan": ("TW", 21, None),     "India": ("IN", 20, 15),
    "Australia": ("AU", 30, None),      "Chile": ("CL", 35, None),      "Colombia": ("CO", 20, None),
    "Peru": ("PE", 5, None),            "Argentina": ("AR", 7, None),   "Israel": ("IL", 25, 15),
    "South Africa": ("ZA", 20, None),
    # European countries without an exchange of their own in the scan: code only
    "Greece": ("GR", None, None),       "Liechtenstein": ("LI", None, None), "Iceland": ("IS", None, None),
    "Monaco": ("MC", None, None),       "Malta": ("MT", None, None),    "Cyprus": ("CY", None, None),
    "Poland": ("PL", None, None),       "Czech Republic": ("CZ", None, None), "Hungary": ("HU", None, None),
    "Slovenia": ("SI", None, None),     "Croatia": ("HR", None, None),  "Faroe Islands": ("FO", None, None),
}

_state: dict = {"running": False, "done": 0, "total": 0, "error": None, "started_at": None}
_data: dict | None = None
_lock = threading.Lock()
_scan_lock = threading.Lock()   # one scan at a time, even when two requests race


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else x


def _r(v, n=2):
    return None if v is None else round(v, n)


# ═══════════════════════════════════════════════════════════════════════════════
# DIVIDEND HISTORY
# ═══════════════════════════════════════════════════════════════════════════════

def _per_year(dates: pd.DatetimeIndex, i: int) -> int:
    """Payments a year around payment i, from the median gap among its neighbours."""
    lo, hi = max(0, i - 3), min(len(dates) - 1, i + 3)
    gaps = np.diff(dates[lo:hi + 1].values).astype("timedelta64[D]").astype(float)
    gaps = gaps[gaps > 0]
    if not len(gaps):
        return 1
    g = float(np.median(gaps))
    return 12 if g < 50 else 4 if g < 135 else 2 if g < 270 else 1


def split_specials(divs: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    """(regular payments, special payments, payments a year of each regular one)."""
    d = divs[divs > 0].dropna().sort_index()
    d = d.groupby(level=0).sum()
    vals, dates = d.values.astype(float), d.index
    freq = np.array([_per_year(dates, i) for i in range(len(d))], dtype=int)
    special = np.zeros(len(d), dtype=bool)
    stub = np.zeros(len(d), dtype=bool)
    for i in range(len(d)):
        if freq[i] < 4:
            continue
        before, after = vals[max(0, i - 4):i], vals[i + 1:i + 5]
        if not len(before):
            continue
        mb = float(np.median(before))
        ma = float(np.median(after)) if len(after) else None
        if vals[i] > SPECIAL_RATIO * mb:
            if ma is not None:
                special[i] = vals[i] > SPECIAL_RATIO * ma
            else:   # the latest payment: a raise this big is rare, an off-cycle extra isn't
                gap = (dates[i] - dates[i - 1]).days
                special[i] = gap < 0.6 * 365 / freq[i]
        elif ma is not None and vals[i] < STUB_RATIO * mb and vals[i] < STUB_RATIO * ma:
            stub[i] = True      # a stray small payment between normal ones (XOM 2001: $0.01)
    keep = ~(special | stub)
    reg = d[keep]
    return reg, d[special], pd.Series(freq[keep], index=reg.index)


def rate_at(reg: pd.Series, freq: pd.Series, when: pd.Timestamp) -> float:
    """Annual dividend rate on a date: the last N regular payments within 15 months."""
    past = reg[reg.index <= when]
    if past.empty:
        return 0.0
    n = int(freq[past.index[-1]])
    recent = past[past.index > when - pd.Timedelta(days=RATE_WINDOW_DAYS)]
    return float(recent.tail(n).sum())


def dividend_history(divs: pd.Series, today: date, first_price: pd.Timestamp | None = None,
                     raise_tol: float = RAISE_TOL) -> dict:
    """Streak, cuts, growth and the yearly rates of one stock's dividends."""
    if divs is None or divs.empty:
        return {}
    reg, spec, freq = split_specials(divs)
    if reg.empty:
        return {}
    now = pd.Timestamp(today)
    cur = today.year
    first_year = reg.index[0].year
    base = first_year + 1                       # the first year is usually incomplete
    if base > cur:
        base = cur
    rate = {y: rate_at(reg, freq, pd.Timestamp(y, 12, 31)) for y in range(base, cur)}
    rate[cur] = rate_at(reg, freq, now)
    # A year in which the rhythm changed (BAT: semi-annual to quarterly in Dec
    # 2017, Unilever in 2009–10) has a year-end rate made of both rhythms, too
    # high or too low; the year after it is compared with the year before it.
    rhythms: dict[int, set] = {}
    for d, f in freq.items():
        rhythms.setdefault(d.year, set()).add(int(f))
    prev = {y: y - 2 if len(rhythms.get(y - 1, ())) > 1 and y - 2 >= base else y - 1
            for y in range(base + 1, cur + 1)}

    def up(y):
        return rate[y] > rate[prev[y]] * raise_tol

    streak, y = 0, None
    if cur - 1 >= base:
        if rate[cur] * raise_tol < rate[prev[cur]]:
            y = None                            # lower than last year: the streak is broken
        elif up(cur):
            y = cur
        else:
            y = cur - 1                         # no raise yet this year
    while y is not None and y - 1 >= base and up(y):
        streak += 1
        y -= 1
    # the history (not the company) may end there: Yahoo's prices start ~1962
    capped = bool(streak and y is not None and y - 1 < base and first_price is not None
                  and reg.index[0] - first_price < pd.Timedelta(days=400))

    cut_years = [y for y in range(max(base + 1, cur - CUT_YEARS + 1), cur + 1)
                 if rate[y] < rate[prev[y]] * CUT_RATIO]
    # a cut spread over New Year (MMM 2024–25), or a cut and then a suspension,
    # is one event, dated by its first year
    cut_events = [y for i, y in enumerate(cut_years) if i == 0 or cut_years[i - 1] != y - 1]
    cuts = len(cut_events)
    no_cut, y = 0, cur
    while y - 1 >= base and rate[y] > 0 and rate[y] >= rate[prev[y]] * CUT_RATIO:
        no_cut += 1
        y -= 1

    def growth(n):
        then_date = now - pd.DateOffset(years=n)
        if then_date.year < base:
            return None
        then = rate_at(reg, freq, then_date)
        if then <= 0 or rate[cur] <= 0:
            return None
        return ((rate[cur] / then) ** (1 / n) - 1) * 100

    # 5-year growth that starts from a cut-down base (Ford: suspended in 2020, a
    # few cents in 2021) or runs through a cut is a recovery, not growth
    then5 = now - pd.DateOffset(years=5)
    before = [rate_at(reg, freq, then5 - pd.DateOffset(years=k)) for k in (1, 2, 3)]
    dgr5_after_cut = (any(y > then5.year for y in cut_years)
                      or rate_at(reg, freq, then5) < CUT_RATIO * max(before))

    last_freq = int(freq.iloc[-1])
    return {
        "rate": rate[cur],
        "streak": streak,
        "streak_capped": capped,
        "cut_years": cut_years,
        "cut_events": cut_events,
        "cuts": cuts,
        "no_cut_years": no_cut,
        "dgr5": growth(5),
        "dgr5_after_cut": dgr5_after_cut,
        "dgr10": growth(10),
        "frequency": last_freq,
        "first_year": first_year,
        "rates": [[y, round(rate[y], 4)] for y in range(max(base, cur - CHART_YEARS + 1), cur + 1)],
        "specials": [[d.date().isoformat(), round(float(v), 4)]
                     for d, v in spec.items() if d.year > cur - 10],
    }


def converted(divs: pd.Series, fx: pd.Series) -> pd.Series:
    """Each payment at the exchange rate of its week (fx: weekly units of the
    other currency per unit of the payment's). Payments with no rate within
    three weeks before them (before the FX history starts) are left out."""
    d = divs[divs > 0].dropna().sort_index()
    fx = fx.dropna().sort_index()
    if d.empty or fx.empty:
        return pd.Series(dtype=float)
    pos = fx.index.searchsorted(d.index, side="right") - 1
    ok = pos >= 0
    near = np.zeros(len(d), dtype=bool)
    near[ok] = (d.index[ok] - fx.index[pos[ok]]) <= pd.Timedelta(days=21)
    return pd.Series(d.values[near] * fx.values[pos[near]], index=d.index[near])


def roughness(h: dict, years: int = 10) -> float:
    """How much the yearly rate jumps around in the last `years` years: the
    standard deviation of its yearly log changes. A dividend in the currency
    it is declared in moves in steps; converted, it moves with the rate too."""
    r = [v for _, v in h.get("rates", [])[-(years + 1):] if v > 0]
    if len(r) < 3:
        return float("inf")
    return float(np.std(np.diff(np.log(r))))


def history_in_declared_currency(divs: pd.Series, today: date, first_price, fx: pd.Series | None) -> tuple[dict, bool]:
    """(dividend_history, True when it is in the reporting currency): the
    listing's own currency, or the reporting currency (via fx) when that shows
    fewer cuts, or as many and a smoother rate."""
    local = dividend_history(divs, today, first_price)
    if fx is None or not local:
        return local, False
    conv = converted(divs, fx)
    if conv.empty:
        return local, False
    other = dividend_history(conv, today, fx.index[0], raise_tol=RAISE_TOL_FX)
    if other and (other["cuts"], roughness(other)) < (local["cuts"], roughness(local)):
        return other, True
    return local, False


# ═══════════════════════════════════════════════════════════════════════════════
# STATEMENTS AND PRICES
# ═══════════════════════════════════════════════════════════════════════════════

def _row(df: pd.DataFrame | None, *keys) -> pd.Series | None:
    """A statement row, oldest fiscal year first, without empty years."""
    if df is None or getattr(df, "empty", True):
        return None
    for k in keys:
        if k in df.index:
            s = pd.to_numeric(df.loc[k], errors="coerce").dropna()
            if len(s):
                return s.sort_index()
    return None


def _cagr(s: pd.Series | None) -> float | None:
    if s is None or len(s) < 3:
        return None
    a, b = float(s.iloc[0]), float(s.iloc[-1])
    yrs = (s.index[-1] - s.index[0]).days / 365.25
    if a <= 0 or b <= 0 or yrs < 1.5:
        return None
    return ((b / a) ** (1 / yrs) - 1) * 100


def statement_figures(cf: pd.DataFrame | None, inc: pd.DataFrame | None) -> dict:
    out: dict = {"fy": []}
    div = _row(cf, "CommonStockDividendPaid", "CashDividendsPaid")
    ocf = _row(cf, "OperatingCashFlow")
    fcf = _row(cf, "FreeCashFlow")
    if fcf is None and ocf is not None:
        capex = _row(cf, "CapitalExpenditure")
        fcf = ocf if capex is None else (ocf + capex.reindex(ocf.index).fillna(0))
    if div is not None:
        div = div.abs()
        for name, s in (("fcf", fcf), ("ocf", ocf)):
            if s is None:
                continue
            yrs = sorted(set(div.index) & set(s.index))[-4:]
            if len(yrs) < 2:
                continue
            total = float(s[yrs].sum())
            out[f"{name}_payout"] = float(div[yrs].sum()) / total * 100 if total > 0 else None
            out[f"{name}_negative"] = total <= 0
        for d in sorted(div.index)[-4:]:
            row = {"year": d.year, "div": float(div[d])}
            for name, s in (("fcf", fcf), ("ocf", ocf)):
                if s is not None and d in s.index:
                    row[name] = float(s[d])
            if row.get("fcf"):
                row["fcf_payout"] = row["div"] / row["fcf"] * 100 if row["fcf"] > 0 else None
            out["fy"].append(row)

    revenue = _row(inc, "TotalRevenue", "OperatingRevenue")
    ni = _row(inc, "NetIncomeCommonStockholders", "NetIncome")
    ebit = _row(inc, "EBIT", "OperatingIncome")
    interest = _row(inc, "InterestExpense", "InterestExpenseNonOperating")
    out["revenue_cagr"] = _cagr(revenue)
    out["ni_cagr"] = _cagr(ni)
    out["ocf_cagr"] = _cagr(ocf)
    if ni is not None and len(ni):
        out["ni_last"] = float(ni.iloc[-1])
        out["ni_first"] = float(ni.iloc[0]) if len(ni) >= 3 else None
        out["ni_down_years"] = int((ni.diff().dropna() < 0).sum())
        if div is not None and ni.index[-1] in div.index and ni.iloc[-1] > 0:
            out["eps_payout_fy"] = float(div[ni.index[-1]]) / float(ni.iloc[-1]) * 100
    if ebit is not None and interest is not None:
        both = sorted(set(ebit.index) & set(interest.index))
        if both and abs(float(interest[both[-1]])) > 0:
            out["coverage"] = float(ebit[both[-1]]) / abs(float(interest[both[-1]]))
    out["revenue"] = [[d.year, float(v)] for d, v in revenue.items()] if revenue is not None else []
    out["net_income"] = [[d.year, float(v)] for d, v in ni.items()] if ni is not None else []
    return out


def price_figures(hist: pd.DataFrame) -> dict:
    close = hist["Close"].dropna()
    adj = hist["Adj Close"].dropna() if "Adj Close" in hist else close
    if close.empty:
        return {}
    last = close.index[-1]

    def back(s, years):
        t = last - pd.DateOffset(years=years)
        s2 = s[s.index <= t]
        return float(s2.iloc[-1]) if len(s2) and s2.index[-1] > t - pd.Timedelta(days=21) else None

    p5, a5, p1 = back(close, 5), back(adj, 5), back(close, 1)
    return {
        "price": float(close.iloc[-1]),
        "price_cagr_5y": ((float(close.iloc[-1]) / p5) ** 0.2 - 1) * 100 if p5 else None,
        "total_return_5y": ((float(adj.iloc[-1]) / a5) ** 0.2 - 1) * 100 if a5 else None,
        "price_1y": (float(close.iloc[-1]) / p1 - 1) * 100 if p1 else None,
        "first_price": close.index[0],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SCORE
# ═══════════════════════════════════════════════════════════════════════════════

def _band(x: float, xs, ys) -> float:
    return float(np.interp(x, xs, ys))


def category(info: dict) -> str:
    sector, industry = info.get("sector") or "", info.get("industry") or ""
    if sector == "Real Estate" and industry.startswith("REIT"):
        return "reit"
    if sector == "Utilities":
        return "utility"
    if sector == "Financial Services":
        return "financial"
    if industry == "Oil & Gas Midstream":
        return "midstream"
    return "normal"


# Which cash flow the dividend is measured against: free cash flow, or for REITs
# and midstream (pipelines) operating cash flow, since their capex is mostly
# growth funded with debt and new shares (an AFFO / DCF stand-in). Utilities
# and financials: none (utilities' capex is debt-funded; banks' cash flow
# swings with deposits and loans).
CASH_KIND = {"normal": "fcf", "reit": "ocf", "midstream": "ocf"}

# (x, score) bands per figure; a category missing from a band's table uses "default"
BANDS = {
    "fcf_payout": {"default": ([60, 80, 100, 120, 150], [1, .8, .5, .25, 0])},
    "ocf_payout": {"default": ([70, 85, 100, 120], [1, .7, .3, 0])},
    "eps_payout": {"default":   ([60, 75, 90, 100, 120], [1, .7, .4, .2, 0]),
                   "utility":   ([70, 80, 90, 100, 120], [1, .8, .5, .2, 0]),
                   "midstream": ([70, 80, 90, 100, 120], [1, .8, .5, .2, 0]),
                   "financial": ([50, 70, 90, 110], [1, .7, .35, 0])},
    "nd_ebitda":  {"default":   ([1, 2, 3, 4, 5], [1, .85, .6, .3, 0]),
                   "midstream": ([3, 4, 5, 6], [1, .7, .35, 0]),
                   "reit":      ([4, 5, 6, 7, 8], [1, .75, .45, .2, 0]),
                   "utility":   ([4, 5, 6, 7, 8], [1, .75, .45, .2, 0])},
    "coverage":   {"default":   ([1, 2, 4, 6, 10], [0, .2, .55, .8, 1]),
                   "reit":      ([1, 2, 3, 5], [0, .4, .7, 1]),
                   "utility":   ([1, 2, 3, 5], [0, .4, .7, 1])},
}
DEBT_LIMIT = {"default": 5, "midstream": 6, "reit": 8, "utility": 8}   # trap: net debt / EBITDA over this


def _band_for(name: str, x: float, cat: str) -> float:
    xs, ys = BANDS[name].get(cat, BANDS[name]["default"])
    return _band(x, xs, ys)


def metric_scores(m: dict, cat: str) -> dict:
    """{part: {metric: (score 0–1, weight)}} for the figures this stock has."""
    s: dict = {"safety": {}, "growth": {}, "yield": {}, "stability": {}}

    kind = CASH_KIND.get(cat)
    if kind:
        if m.get(f"{kind}_payout") is not None:
            s["safety"]["cash_payout"] = (_band_for(f"{kind}_payout", m[f"{kind}_payout"], cat), 1)
        elif m.get(f"{kind}_negative"):
            s["safety"]["cash_payout"] = (0.0, 1)
    if cat != "reit":                 # REIT earnings carry the depreciation of their buildings
        if m.get("eps_negative"):
            s["safety"]["eps_payout"] = (0.0, 1)
        elif m.get("payout_eps") is not None:
            s["safety"]["eps_payout"] = (_band_for("eps_payout", m["payout_eps"], cat), 1)
    if cat != "financial":
        if m.get("ebitda_negative"):
            s["safety"]["debt"] = (0.0, 1)
        elif m.get("nd_ebitda") is not None:
            s["safety"]["debt"] = (_band_for("nd_ebitda", m["nd_ebitda"], cat), 1)
        if m.get("coverage") is not None:
            s["safety"]["coverage"] = (_band_for("coverage", m["coverage"], cat), 1)
    if m.get("cut_events") is not None:
        recent_from = (m.get("year") or date.today().year) - CUT_RECENT_YEARS
        penalty = sum(CUT_PENALTY["recent" if y > recent_from else "old"] for y in m["cut_events"])
        s["safety"]["cuts"] = (max(0.0, 1 - penalty), 1)

    if m.get("streak") is not None:
        s["growth"]["streak"] = (_band(m["streak"], [0, 5, 10, 15, 25, 50], [0, .35, .6, .75, .95, 1]), 1)
    if m.get("dgr5") is not None:
        # growth back from a cut (Ford: suspended in 2020, a few cents in 2021) is not growth
        g = 0.0 if m.get("dgr5_after_cut") else _band(m["dgr5"], [0, 3, 6, 10], [0, .4, .75, 1])
        s["growth"]["dgr5"] = (g, 1)

    if m.get("yield") is not None:
        s["yield"]["yield"] = (_band(m["yield"], [1.5, 2, 3, 4, 5, 7, 8, 10, 12],
                                     [.1, .35, .65, .85, 1, 1, .8, .5, .2]), 0.7)
    if m.get("yield_vs_avg") is not None:
        s["yield"]["vs_avg"] = (_band(m["yield_vs_avg"], [0.7, 0.8, 1.0, 1.2], [0, .2, .6, 1]), 0.3)

    if m.get("revenue_cagr") is not None:
        s["stability"]["revenue"] = (_band(m["revenue_cagr"], [-5, 0, 5], [0, .5, 1]), 1)
    earn = m.get("ocf_cagr") if cat == "reit" else m.get("ni_cagr")
    if cat != "reit" and m.get("ni_last") is not None and m["ni_last"] <= 0:
        s["stability"]["earnings"] = (0.0, 1)
    elif earn is not None:
        s["stability"]["earnings"] = (_band(earn, [-10, 0, 5, 10], [0, .5, .85, 1]), 1)
    elif cat != "reit" and (m.get("ni_first") or 0) < 0 < (m.get("ni_last") or 0):
        s["stability"]["earnings"] = (0.6, 1)
    if m.get("beta") is not None:
        s["stability"]["beta"] = (_band(m["beta"], [0.6, 1.0, 1.5, 2.0], [1, .6, .2, 0]), 1)
    if m.get("price_cagr_5y") is not None:
        s["stability"]["price"] = (_band(m["price_cagr_5y"], [-10, 0, 5], [0, .5, 1]), 1)
    return s


def total_score(scores: dict) -> tuple[float | None, dict]:
    parts = {}
    for part, ms in scores.items():
        w = sum(wt for _, wt in ms.values())
        if w:
            parts[part] = sum(sc * wt for sc, wt in ms.values()) / w
    if not parts:
        return None, {}
    total = sum(WEIGHTS[p] * v for p, v in parts.items()) / sum(WEIGHTS[p] for p in parts)
    return round(total * 100, 1), {p: round(v * 100) for p, v in parts.items()}


def trap_reasons(m: dict, cat: str) -> list[str]:
    """Why a high yield may not last (only checked from TRAP_MIN_YIELD up)."""
    if (m.get("yield") or 0) < TRAP_MIN_YIELD:
        return []
    out = []
    cash, kind = m.get("payout_cash"), CASH_KIND.get(cat)
    if kind and (cash is not None and cash > 100 or m.get("cash_negative")):
        out.append("Dividenda je večja od denarnega toka" + (" iz poslovanja." if kind == "ocf" else " (FCF)."))
    if not kind and (m.get("payout_eps") or 0) > 100:
        out.append("Dividenda je večja od dobička.")
    if cat != "reit" and m.get("eps_negative"):
        out.append("Podjetje je v zadnjem letu poslovalo z izgubo.")
    if m.get("price_1y") is not None and m["price_1y"] <= -25:
        out.append(f"Cena je v enem letu padla za {abs(m['price_1y']):.0f} %, zato je donos tako visok.")
    if any(y >= (m.get("year") or date.today().year) - 1 for y in m.get("cut_years") or []):
        out.append("Dividenda je bila nedavno zmanjšana.")
    nd = m.get("nd_ebitda")
    if cat != "financial" and nd is not None and nd > DEBT_LIMIT.get(cat, DEBT_LIMIT["default"]):
        out.append(f"Visok dolg: neto dolg je {nd:.1f}× EBITDA.")
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# ONE STOCK
# ═══════════════════════════════════════════════════════════════════════════════

def _ts_date(v) -> str | None:
    try:
        return datetime.fromtimestamp(int(v), tz=timezone.utc).date().isoformat() if v else None
    except (TypeError, ValueError, OSError):
        return None


def evaluate(ticker: str, info: dict, hist: pd.DataFrame, statements: dict, today: date,
             region: str = "US", fx: pd.Series | None = None, usd_rate: float = 1.0) -> tuple[dict, dict]:
    """(table row, details) for one stock from the data Yahoo returned. For a
    European listing, fx converts its currency into the company's reporting
    currency (None when they are the same or Yahoo has no rate) and usd_rate
    its market cap into dollars."""
    cat = category(info)
    px = price_figures(hist) if hist is not None and not hist.empty else {}
    divs = hist["Dividends"] if hist is not None and "Dividends" in hist else pd.Series(dtype=float)
    listing_ccy = info.get("currency") or "USD"
    reporting_ccy = info.get("financialCurrency") or dp.major_currency(listing_ccy)
    if region == "EU":
        dh, in_reporting = history_in_declared_currency(divs, today, px.get("first_price"), fx)
        local_rate = dividend_history(divs, today).get("rate") if in_reporting else dh.get("rate")
    else:
        dh, in_reporting = dividend_history(divs, today, px.get("first_price")), False
        local_rate = dh.get("rate")
    st = statement_figures(statements.get("cashflow"), statements.get("income"))

    price = _f(info.get("currentPrice")) or _f(info.get("regularMarketPrice")) or px.get("price")
    yld = _f(info.get("dividendYield"))
    if yld is None and local_rate and price:
        yld = local_rate / price * 100
    avg5 = _f(info.get("fiveYearAvgDividendYield"))
    payout_eps = _f(info.get("payoutRatio"))
    payout_eps = payout_eps * 100 if payout_eps else st.get("eps_payout_fy")
    eps_negative = st.get("ni_last") is not None and st["ni_last"] <= 0
    debt, cash, ebitda = _f(info.get("totalDebt")), _f(info.get("totalCash")), _f(info.get("ebitda"))
    nd_ebitda = (debt - (cash or 0)) / ebitda if debt is not None and ebitda and ebitda > 0 else None
    if nd_ebitda is not None and nd_ebitda < 0:
        nd_ebitda = 0.0                                   # net cash
    kind = CASH_KIND.get(cat)
    cuts = dh.get("cuts")
    ex = _ts_date(info.get("exDividendDate"))
    dgr5_after_cut = bool(dh.get("dgr5_after_cut"))

    m = {
        "yield": yld, "yield_vs_avg": yld / avg5 if yld and avg5 else None,
        "streak": dh.get("streak"), "dgr5": dh.get("dgr5"), "dgr5_after_cut": dgr5_after_cut,
        "cut_events": dh.get("cut_events"), "cut_years": dh.get("cut_years"), "year": today.year,
        "payout_eps": None if eps_negative else payout_eps, "eps_negative": eps_negative,
        "fcf_payout": st.get("fcf_payout"), "fcf_negative": st.get("fcf_negative"),
        "ocf_payout": st.get("ocf_payout"), "ocf_negative": st.get("ocf_negative"),
        "payout_cash": st.get(f"{kind}_payout") if kind else None,
        "cash_negative": st.get(f"{kind}_negative") if kind else None,
        "nd_ebitda": nd_ebitda, "ebitda_negative": ebitda is not None and ebitda <= 0 and (debt or 0) > 0,
        "coverage": st.get("coverage"),
        "revenue_cagr": st.get("revenue_cagr"), "ni_cagr": st.get("ni_cagr"), "ocf_cagr": st.get("ocf_cagr"),
        "ni_last": st.get("ni_last"), "ni_first": st.get("ni_first"),
        "beta": _f(info.get("beta")), "price_cagr_5y": px.get("price_cagr_5y"), "price_1y": px.get("price_1y"),
    }
    scores = metric_scores(m, cat)
    score, parts = total_score(scores)
    traps = trap_reasons(m, cat)
    country = info.get("country") or ""
    code, tax, treaty = TAX.get(country, (None, None, None))
    mcap = _f(info.get("marketCap"))

    row = {
        "ticker": ticker,
        # London's short names read "UNILEVER PLC ORD 3.5P"
        "name": ((info.get("longName") or info.get("shortName")) if region == "EU"
                 else (info.get("shortName") or info.get("longName"))) or ticker,
        "sector": info.get("sector") or "—",
        "industry": info.get("industry") or "",
        "category": cat,
        "region": region,
        "country": code or (country[:14] or None),
        "currency": listing_ccy,
        "tax": tax,
        "tax_treaty": treaty,
        # the dividend history may move with an exchange rate: an ADR of a company
        # reporting in another currency, or a European listing whose rate into the
        # reporting currency Yahoo lacks
        "fx": (reporting_ccy != "USD" if region == "US"
               else fx is None and reporting_ccy != dp.major_currency(listing_ccy)),
        "mcap": mcap * usd_rate if mcap is not None else None,
        "price": _r(price),
        "yield": _r(yld),
        "yield_5y_avg": _r(avg5),
        "yield_vs_avg": _r(m["yield_vs_avg"]),
        "streak": dh.get("streak"),
        "streak_capped": dh.get("streak_capped", False),
        "dgr5": _r(dh.get("dgr5"), 1),
        "dgr5_after_cut": dgr5_after_cut,
        "chowder": (_r(yld + dh["dgr5"], 1)
                    if yld is not None and dh.get("dgr5") is not None and not dgr5_after_cut else None),
        "payout_eps": _r(m["payout_eps"], 0),
        "eps_negative": eps_negative,
        "payout_cash": _r(m["payout_cash"], 0),
        "payout_cash_kind": kind,
        "cash_negative": bool(m["cash_negative"]),
        "nd_ebitda": _r(nd_ebitda, 1),
        "coverage": _r(m["coverage"], 1),
        "cuts": cuts,
        "frequency": FREQ_TXT.get(dh.get("frequency")),
        "ex_date": ex if ex and ex >= today.isoformat() else None,
        "score": score,
        "parts": parts,
        "trap": bool(traps),
    }
    detail = {
        "ticker": ticker,
        "country_name": country,
        "div_ccy": reporting_ccy if in_reporting else listing_ccy,
        "fin_ccy": reporting_ccy,
        "rates": dh.get("rates", []),
        "specials": dh.get("specials", []),
        "first_year": dh.get("first_year"),
        "no_cut_years": dh.get("no_cut_years"),
        "cut_years": dh.get("cut_years", []),
        "cut_events": dh.get("cut_events", []),
        "dgr10": _r(dh.get("dgr10"), 1),
        "fy": st["fy"],
        "fcf_payout": _r(st.get("fcf_payout"), 0),
        "ocf_payout": _r(st.get("ocf_payout"), 0),
        "revenue": st.get("revenue", []),
        "net_income": st.get("net_income", []),
        "revenue_cagr": _r(st.get("revenue_cagr"), 1),
        "ni_cagr": _r(st.get("ni_cagr"), 1),
        "ocf_cagr": _r(st.get("ocf_cagr"), 1),
        "beta": _r(m["beta"]),
        "price_cagr_5y": _r(px.get("price_cagr_5y"), 1),
        "total_return_5y": _r(px.get("total_return_5y"), 1),
        "price_1y": _r(px.get("price_1y"), 1),
        "trap_reasons": traps,
        "scores": {p: {k: round(v[0] * 100) for k, v in ms.items()} for p, ms in scores.items()},
    }
    return row, detail


_FUND_NAME = re.compile(r"\bFund\b|\bInvestment Trust\b", re.I)
_CEF_TEXT  = re.compile(r"closed[- ]?end(ed)?\b[^.]*\bfund", re.I)
_BDC_TEXT  = re.compile(r"business development company", re.I)


def is_fund(info: dict) -> bool:
    """Closed-end funds trade like stocks and Yahoo lists them as EQUITY (JPC,
    GDV "… Dividend & Income Trust": "a closed ended equity mutual fund"), but
    they are funds, not companies. Business development companies stay, even
    when called a fund (BXSL)."""
    summary = info.get("longBusinessSummary") or ""
    if _BDC_TEXT.search(summary):
        return False
    return bool(_CEF_TEXT.search(summary)
                or any(_FUND_NAME.search(info.get(k) or "") for k in ("longName", "shortName")))


def region_of(ticker: str) -> str:
    """Yahoo writes European listings with an exchange suffix (ULVR.L, NOVO-B.CO),
    US share classes with a dash (BRK-B)."""
    return "EU" if "." in ticker else "US"


def fetch_and_evaluate(ticker: str, today: date, usd: dict | None = None,
                       fx_for=None) -> tuple[dict | None, dict | None, str | None]:
    """(row, detail, None), or (None, None, why it was left out). For European
    listings: usd = {currency: US dollars per unit} (dp.fx_to_usd), fx_for(src,
    dst) = weekly exchange rates (dp.fx_history, cached by the scan)."""
    region = region_of(ticker)
    info = dp._yf_call(lambda: dp.yf.Ticker(ticker).info, timeout=20, default=None)
    if not info:
        return None, None, "no quote"
    if info.get("quoteType") != "EQUITY":
        return None, None, "not a stock"
    if is_fund(info):
        return None, None, "fund"
    usd_rate = 1.0
    if region == "EU":
        if info.get("country") not in EU_COUNTRIES:
            return None, None, "not European"
        usd_rate = (usd or {}).get(dp.major_currency(info.get("currency") or ""))
        if usd_rate is None:
            return None, None, "no exchange rate"
    mc = _f(info.get("marketCap"))
    if mc is None or mc * usd_rate < MIN_MCAP:
        return None, None, "market cap"
    yld = _f(info.get("dividendYield"))
    if yld is None or yld < MIN_YIELD:
        return None, None, "yield below floor"
    if yld > MAX_YIELD:
        return None, None, "yield implausible"
    hist = dp.get_history_weekly(ticker, start=HISTORY_START, raw=True)
    if hist is None or hist.empty or "Dividends" not in hist:
        return None, None, "no price history"
    statements = dp.get_annual_statements(ticker)
    fx = None
    listing_ccy, reporting_ccy = info.get("currency") or "", info.get("financialCurrency") or ""
    if region == "EU" and fx_for and reporting_ccy and dp.major_currency(listing_ccy) != reporting_ccy:
        fx = fx_for(listing_ccy, reporting_ccy)
    row, detail = evaluate(ticker, info, hist, statements, today, region=region, fx=fx, usd_rate=usd_rate)
    if row["score"] is None:
        return None, None, "no figures"
    row["_key"] = dp.company_key(info.get("longName") or info.get("shortName"))
    return row, detail, None


def replace_adrs(rows: list[dict], details: dict) -> int:
    """Drop the US ADR of each European company whose home listing was scored
    (matched by country and name), noting its ticker on the home listing's
    row. Returns how many were dropped; rows lose their "_key"."""
    home = {r["_key"]: r for r in rows if r["region"] == "EU" and r.get("_key")}
    keep, dropped = [], 0
    for r in rows:
        eu = home.get(r.get("_key")) if r["region"] == "US" else None
        if eu is not None and (details.get(r["ticker"]) or {}).get("country_name") in EU_COUNTRIES:
            eu["adr"] = r["ticker"]
            details.pop(r["ticker"], None)
            dropped += 1
            continue
        keep.append(r)
    for r in keep:
        r.pop("_key", None)
    rows[:] = keep
    return dropped


# ═══════════════════════════════════════════════════════════════════════════════
# SCAN AND RESULTS
# ═══════════════════════════════════════════════════════════════════════════════

def _load() -> dict:
    global _data
    with _lock:
        if _data is None:
            try:
                with open(CACHE_FILE, encoding="utf-8") as f:
                    _data = json.load(f)
            except (OSError, ValueError):
                _data = {}
        return _data


def _save(data: dict) -> None:
    global _data
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, CACHE_FILE)
    with _lock:
        _data = data


def running() -> bool:
    return _state["running"] or _scan_lock.locked()


def scan(tickers: list[str] | None = None) -> None:
    """The whole scan on the calling thread. Keeps the old results when Yahoo
    blocks the scan, when nothing was scored, or when too many calls failed."""
    if not _scan_lock.acquire(blocking=False):
        return
    try:
        _scan(tickers)
    finally:
        _scan_lock.release()


def _scan(tickers: list[str] | None) -> None:
    t0 = time.monotonic()
    _state.update(running=True, done=0, total=0, error=None,
                  started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    rows, details, skipped = [], {}, Counter()
    fx_cache: dict = {}

    def fx_for(src: str, dst: str):
        if (src, dst) not in fx_cache:
            fx_cache[(src, dst)] = dp.fx_history(src, dst)
        return fx_cache[(src, dst)]

    try:
        with dp.patient_yahoo() as stats:
            if tickers is None:
                tickers = (list(dp.get_universe_quotes(MIN_MCAP, min_dividend_yield=MIN_YIELD))
                           + list(dp.get_europe_quotes(MIN_MCAP, MIN_YIELD)))
            _state["total"] = len(tickers)
            usd = dp.fx_to_usd(dp.EU_CURRENCIES) if any(region_of(t) == "EU" for t in tickers) else {}
            today = datetime.now(ET).date()
            for i, t in enumerate(tickers, 1):
                _state["done"] = i
                try:
                    row, detail, why = fetch_and_evaluate(t, today, usd, fx_for)
                except Exception as e:                    # one bad stock is not the scan
                    print(f"[DIV] {t} skipped: {type(e).__name__}: {e}")
                    skipped["error"] += 1
                    continue
                if row is None:
                    skipped[why] += 1
                    continue
                rows.append(row)
                details[t] = detail
                if i % 50 == 0:
                    print(f"[DIV] {i}/{len(tickers)} scored {len(rows)}")
        calls, failed = stats["calls"], stats["failed"]
        minutes = round((time.monotonic() - t0) / 60, 1)
        print(f"[DIV] Yahoo: {calls} calls, {failed} failed, {stats['rate_limit_waits']} rate-limit waits; "
              f"{len(rows)} of {len(tickers)} scored in {minutes} min; left out: {dict(skipped)}")
        if not rows:
            _state["error"] = "Scan found no stocks; the previous results stay."
            return
        if calls and failed / calls > MAX_FAILED_SHARE:
            _state["error"] = (f"{failed} of {calls} Yahoo calls failed; "
                               "the previous results stay.")
            return
        adrs = replace_adrs(rows, details)
        rows.sort(key=lambda r: -(r["score"] or 0))
        regions = Counter(r["region"] for r in rows)
        print(f"[DIV] {adrs} European ADRs replaced by their home listings; "
              f"{regions['US']} US and {regions['EU']} European stocks")
        _save({
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "stats": {"universe": len(tickers), "scored": len(rows), "skipped": dict(skipped),
                      "calls": calls, "failed": failed, "minutes": minutes,
                      "regions": dict(regions), "adrs_replaced": adrs},
            "rules": {"min_mcap": MIN_MCAP, "min_yield": MIN_YIELD, "weights": WEIGHTS,
                      "trap_min_yield": TRAP_MIN_YIELD, "cut_years": CUT_YEARS},
            "stocks": rows,
            "details": details,
        })
    except dp.YahooBlocked as e:
        print(f"[DIV] Stopped: {e}")
        _state["error"] = f"Scan stopped: {e}. The previous results stay."
    except Exception as e:
        print(f"[DIV] FATAL: {type(e).__name__}: {e}")
        _state["error"] = f"Scan failed: {e}"
    finally:
        _state["running"] = False


def age_days() -> float | None:
    built = _load().get("built_at")
    if not built:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(built)).total_seconds() / 86400


def due(age: float | None, weekday: int) -> bool:
    """Saturday (New York time) unless a scan ran in the last SCAN_MIN_AGE_D days;
    any day once the results are SCAN_MAX_AGE_D old (a missed Saturday) or
    missing. A scan on another day (the first one, Scan Now) doesn't move the
    rhythm off Saturday."""
    return age is None or (weekday == SCAN_WEEKDAY and age >= SCAN_MIN_AGE_D) or age >= SCAN_MAX_AGE_D


def scan_if_due() -> None:
    """Called after the daily job."""
    if due(age_days(), datetime.now(ET).weekday()):
        scan()


def results() -> dict:
    d = _load()
    return {
        "built_at": d.get("built_at"),
        "stats": d.get("stats"),
        "rules": d.get("rules"),
        "stocks": d.get("stocks", []),
        "running": _state["running"],
        "done": _state["done"],
        "total": _state["total"],
        "error": _state["error"],
    }


def detail(ticker: str) -> dict | None:
    return (_load().get("details") or {}).get(ticker.upper())
