"""
indices.py — the Overview page: Nasdaq 100, S&P 500, Dow Jones 30 and DAX 40,
their trend against the 50- and 200-week moving averages, and the median P/E of
their members through time.

Members come from the funds and lists that track each index, refreshed every
MEMBERS_MAX_AGE_DAYS (the last good list is kept in MEMBERS_FILE):
  Nasdaq 100 — Invesco QQQ holdings (JSON API)
  Dow Jones  — State Street DIA holdings (xlsx, read with the standard library)
  S&P 500, DAX — Wikipedia's member tables

Median P/E for a week = median over today's members of
    weekly close (split-adjusted, not dividend-adjusted) / trailing-12-month EPS
with EPS as Yahoo reports it per quarter (dp.get_reported_eps: split-adjusted,
mostly the adjusted, non-GAAP figure). A member with no EPS history yet, no
report for ~6.5 months, or zero/negative earnings is left out of that week.
Today's members stand in for every past week, so companies that left an index
are missing from its past (survivorship bias); the median is robust to the odd
outlier, an average would not be. Rebuilt about weekly (PE_MAX_AGE_DAYS) on the
scheduler's thread, ~2 Yahoo calls per member (~560 distinct stocks).
"""
import io
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser

import numpy as np
import pandas as pd

import data_provider as dp

MEMBERS_FILE = "index_members.json"
PE_FILE      = "index_pe.json"
MEMBERS_MAX_AGE_DAYS = 28
PE_MAX_AGE_DAYS      = 6
PE_START     = "2010-01-01"     # EPS history reaches 2010 for DAX members, ~2002 for US ones
CHART_START  = "2010-01-01"
PRICE_START  = "2005-01-01"     # so the 200-week average already exists in 2010
MAX_FAILED_SHARE = 0.10         # a build with more failed Yahoo calls than this is not saved

INDICES = [
    {"key": "ndx",  "symbol": "^NDX",   "name": "Nasdaq 100",   "country": "us"},
    {"key": "spx",  "symbol": "^GSPC",  "name": "S&P 500",      "country": "us"},
    {"key": "dji",  "symbol": "^DJI",   "name": "Dow Jones 30", "country": "us"},
    {"key": "dax",  "symbol": "^GDAXI", "name": "DAX 40",       "country": "de"},
    # Added 2026-12-01 (the user: a Chinese and a Japanese index). Hang Seng for
    # China: Yahoo has no history for the CSI 300, and the Shanghai Composite's
    # ~2,000 members have no usable EPS there. Member EPS for both reach 2014.
    {"key": "n225", "symbol": "^N225",  "name": "Nikkei 225",   "country": "jp"},
    {"key": "hsi",  "symbol": "^HSI",   "name": "Hang Seng",    "country": "hk"},
]
# A fetched member list outside these sizes is a broken source, not the index
_EXPECTED_SIZE = {"ndx": (98, 104), "spx": (495, 510), "dji": (29, 31), "dax": (39, 41),
                  "n225": (224, 226), "hsi": (70, 110)}
_US_LISTS = {"ndx", "spx", "dji"}           # their symbols need Yahoo's share-class form (BRK.B → BRK-B)
CURRENCY_FILE = "index_currency.json"       # each member's trading and reporting currency
CURRENCY_MAX_AGE_DAYS = 90

_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124 Safari/537.36")
_WIKI_UA = "OGM-dashboard/1.0 (index member lists)"

_state: dict = {"building": False, "last": None}
_overview_cache: dict = {"at": 0.0, "data": None}
OVERVIEW_TTL = 3600


# ═══════════════════════════════════════════════════════════════════════════════
# MEMBERS
# ═══════════════════════════════════════════════════════════════════════════════

def _get(url: str, ua: str, accept: str = "*/*") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def _yahoo_symbol(sym: str) -> str:
    """BRK.B → BRK-B (Yahoo's form for US share classes)."""
    return sym.strip().upper().replace(".", "-")


class _WikiTable(HTMLParser):
    """Rows (lists of cell texts) of the first <table id="constituents">."""
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.target = 0
        self.rows: list[list[str]] = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            if not self.target and dict(attrs).get("id") == "constituents":
                self.target = self.depth
        elif self.target > 0 and self.depth == self.target:
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = []

    def handle_endtag(self, tag):
        if tag == "table":
            if self.depth == self.target:
                self.target = -1
            self.depth -= 1
        elif self.target > 0 and self.depth == self.target:
            if tag in ("td", "th") and self.cell is not None:
                self.row.append(" ".join("".join(self.cell).split()))
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None

    def handle_data(self, data):
        if self.cell is not None and self.target > 0 and self.depth == self.target:
            self.cell.append(data)


def wiki_symbols(html: str) -> list[str]:
    """The symbol/ticker column of a Wikipedia member table."""
    p = _WikiTable()
    p.feed(html)
    if not p.rows:
        return []
    col = next((i for i, h in enumerate(p.rows[0]) if re.search(r"symbol|ticker", h, re.I)), None)
    if col is None:
        return []
    return [r[col] for r in p.rows[1:] if len(r) > col and r[col]]


def xlsx_rows(data: bytes) -> list[list[str]]:
    """Cell texts of the first sheet of an .xlsx file, row by row (standard library only)."""
    m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(f"{m}si"):
            shared.append("".join(t.text or "" for t in si.iter(f"{m}t")))
    sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[0]

    def col_index(ref: str) -> int:
        n = 0
        for ch in re.match(r"[A-Z]+", ref).group(0):
            n = n * 26 + ord(ch) - 64
        return n - 1

    rows = []
    for row in ET.fromstring(z.read(sheet)).iter(f"{m}row"):
        cells: dict[int, str] = {}
        for c in row.iter(f"{m}c"):
            v = c.find(f"{m}v")
            if c.get("t") == "s" and v is not None:
                val = shared[int(v.text)]
            elif c.get("t") == "inlineStr":
                val = "".join(t.text or "" for t in c.iter(f"{m}t"))
            else:
                val = v.text if v is not None and v.text else ""
            cells[col_index(c.get("r"))] = val
        rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return rows


def holdings_tickers(rows: list[list[str]]) -> list[str]:
    """Tickers under the "Ticker" header of a fund holdings sheet."""
    for i, row in enumerate(rows):
        if "Ticker" in row:
            col = row.index("Ticker")
            out = []
            for r in rows[i + 1:]:
                t = r[col].strip() if len(r) > col else ""
                if not t:
                    break
                if re.fullmatch(r"[A-Z][A-Z.\-]{0,6}", t):
                    out.append(t)
            return out
    return []


def _fetch_ndx() -> tuple[list[str], str]:
    d = json.loads(_get("https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/QQQ/"
                        "holdings/fund?idType=ticker&interval=monthly&productType=ETF",
                        _BROWSER_UA, "application/json"))
    stocks = [h["ticker"] for h in d.get("holdings", [])
              if h.get("ticker") and h.get("securityTypeCode") in ("COM", "ADR", "DRNY")]
    return stocks, f"Invesco QQQ holdings {d.get('effectiveDate', '')}".strip()


def _fetch_dji() -> tuple[list[str], str]:
    data = _get("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                "etfs/us/holdings-daily-us-en-dia.xlsx", _BROWSER_UA)
    rows = xlsx_rows(data)
    as_of = next((c for r in rows[:8] for c in r if c.startswith("As of")), "")
    return holdings_tickers(rows), f"State Street DIA holdings {as_of}".strip()


def _fetch_wiki(page: str) -> tuple[list[str], str]:
    html = _get(f"https://en.wikipedia.org/wiki/{page}", _WIKI_UA).decode("utf-8")
    return wiki_symbols(html), f"Wikipedia ({page.replace('_', ' ')})"


def nikkei_codes(html: str) -> list[str]:
    """Stock codes in Nikkei's component table: four characters, the newest with a
    letter (285A = Kioxia)."""
    return re.findall(r"<td[^>]*>\s*([0-9]{3}[0-9A-Z])\s*</td>", html)


def _fetch_n225() -> tuple[list[str], str]:
    html = _get("https://indexes.nikkei.co.jp/en/nkave/index/component?idx=nk225", _BROWSER_UA).decode("utf-8", "replace")
    return [f"{c}.T" for c in nikkei_codes(html)], "Nikkei (indexes.nikkei.co.jp)"


def hk_symbol(entry: str) -> str | None:
    """"SEHK: 5" → "0005.HK" (Yahoo pads Hong Kong codes to four digits)."""
    m = re.search(r"(\d{1,5})", entry)
    return f"{int(m.group(1)):04d}.HK" if m else None


def _fetch_hsi() -> tuple[list[str], str]:
    html = _get("https://en.wikipedia.org/wiki/Hang_Seng_Index", _WIKI_UA).decode("utf-8")
    return [s for s in (hk_symbol(e) for e in wiki_symbols(html)) if s], "Wikipedia (Hang Seng Index)"


_FETCHERS = {
    "ndx": _fetch_ndx,
    "spx": lambda: _fetch_wiki("List_of_S%26P_500_companies"),
    "dji": _fetch_dji,
    "dax": lambda: _fetch_wiki("DAX"),
    "n225": _fetch_n225,
    "hsi": _fetch_hsi,
}


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def refresh_members(force: bool = False) -> dict:
    """{index key: {"tickers", "source", "fetched_at"}}: lists older than
    MEMBERS_MAX_AGE_DAYS are fetched again; a failed or implausible fetch keeps
    the previous list for that index."""
    saved = _load_json(MEMBERS_FILE)
    now = datetime.now(timezone.utc)
    changed = False
    for key, fetch in _FETCHERS.items():
        old = saved.get(key)
        if old and not force:
            age = (now - datetime.fromisoformat(old["fetched_at"])).days
            if age < MEMBERS_MAX_AGE_DAYS:
                continue
        try:
            raw, source = fetch()
            tickers = sorted({_yahoo_symbol(t) if key in _US_LISTS else t for t in raw})
            lo, hi = _EXPECTED_SIZE[key]
            if not lo <= len(tickers) <= hi:
                raise ValueError(f"{len(tickers)} members, expected {lo}-{hi}")
            saved[key] = {"tickers": tickers, "source": source,
                          "fetched_at": now.isoformat(timespec="seconds")}
            changed = True
            print(f"[INDEX] {key}: {len(tickers)} members from {source}")
        except Exception as e:
            print(f"[INDEX] {key}: member list not refreshed ({e})"
                  + ("; keeping the saved one" if old else "; none saved"))
    if changed:
        _save_json(MEMBERS_FILE, saved)
    return saved


# ═══════════════════════════════════════════════════════════════════════════════
# MEDIAN P/E
# ═══════════════════════════════════════════════════════════════════════════════

def _monday(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Each date moved to the Monday of its week, so weekly bars of different
    exchanges (and holiday-shortened weeks) line up."""
    idx = pd.DatetimeIndex(index).normalize()
    return idx - pd.to_timedelta(idx.weekday, unit="D")


def ttm_eps_by_report(eps: pd.Series) -> pd.Series:
    """Trailing-12-month EPS as of each report: the sum of the last four
    quarterly reports when they span 240–320 days (three ~91-day gaps), or of
    the last two for a half-yearly reporter (the last two gaps both 150–220
    days). Reports that fit neither give no value: four reports spanning a year
    mean one quarter is missing, and their sum would mix in the wrong quarter."""
    out = {}
    d = eps.index
    for i in range(len(eps)):
        if i >= 3 and 240 <= (d[i] - d[i - 3]).days <= 320:
            out[d[i]] = float(eps.iloc[i - 3:i + 1].sum())
        elif i >= 2 and all(150 <= (d[j] - d[j - 1]).days <= 220 for j in (i, i - 1)):
            out[d[i]] = float(eps.iloc[i - 1:i + 1].sum())
    return pd.Series(out, dtype=float)


def weekly_pe(close: pd.Series, eps: pd.Series, stale_days: int = 200) -> pd.Series:
    """Weekly P/E: each week's close over the TTM EPS known by then (the last
    report on or before that week). NaN when the last report is older than
    stale_days or the TTM EPS isn't positive."""
    ttm = ttm_eps_by_report(eps)
    if ttm.empty or close.empty:
        return pd.Series(dtype=float)
    weeks = close.index
    pos = ttm.index.searchsorted(weeks, side="right") - 1       # last report on or before each week
    valid = pos >= 0
    values = np.full(len(weeks), np.nan)
    report_dates = np.full(len(weeks), np.datetime64("NaT"), dtype="datetime64[ns]")
    values[valid] = ttm.values[pos[valid]]
    report_dates[valid] = ttm.index.values[pos[valid]]
    age = (weeks.values - report_dates) / np.timedelta64(1, "D")
    values[~valid | (age > stale_days) | ~(values > 0)] = np.nan
    return pd.Series(close.values / values, index=weeks)


def currencies(tickers: list[str]) -> dict[str, dict]:
    """{ticker: {"trade", "report", "at"}}: the currency a stock trades in and the
    one it reports in (Yahoo's info), kept in CURRENCY_FILE for
    CURRENCY_MAX_AGE_DAYS, so only new or old entries cost a call."""
    saved = _load_json(CURRENCY_FILE)
    now = datetime.now(timezone.utc)
    changed = False
    for t in tickers:
        old = saved.get(t)
        if old and (now - datetime.fromisoformat(old["at"])).days < CURRENCY_MAX_AGE_DAYS:
            continue
        info = dp._yf_call(lambda t=t: dp.yf.Ticker(t).info, timeout=20, default=None) or {}
        trade, report = info.get("currency"), info.get("financialCurrency")
        if trade:
            saved[t] = {"trade": trade, "report": report or trade, "at": now.isoformat(timespec="seconds")}
            changed = True
    if changed:
        _save_json(CURRENCY_FILE, saved)
    return saved


def fx_series(cache: dict, report: str, trade: str) -> pd.Series | None:
    """Daily rate report→trade currency (Yahoo "CNYHKD=X"), once per build."""
    pair = f"{report}{trade}"
    if pair not in cache:
        df = dp.get_history_daily(f"{pair}=X", start="2008-01-01")
        s = df["Close"].dropna() if df is not None and not df.empty else None
        if s is not None:
            s.index = pd.DatetimeIndex(s.index).normalize()
            s = s[~s.index.duplicated(keep="last")].sort_index()
        cache[pair] = s if s is not None and len(s) else None
    return cache[pair]


def in_trade_currency(eps: pd.Series, fx: pd.Series) -> pd.Series:
    """EPS reported in another currency, at the rate of each report's day (the last
    rate on or before it). Tencent reports in yuan and trades in Hong Kong dollars;
    ASML reports in euros and trades in dollars."""
    rate = fx.asof(pd.DatetimeIndex(eps.index))
    return (eps * rate.values).dropna()


def _member_pe(ticker: str, fx: pd.Series | None = None) -> pd.Series | None:
    eps = dp.get_reported_eps(ticker)
    if eps.empty:
        return None
    if fx is not None:
        eps.index = pd.DatetimeIndex(eps.index).normalize()
        eps = in_trade_currency(eps, fx)
        if eps.empty:
            return None
    px = dp.get_history_weekly(ticker, start=PE_START, raw=True)
    if px is None or px.empty or "Close" not in px:
        return None
    close = px["Close"].dropna()
    close.index = _monday(close.index)
    close = close[~close.index.duplicated(keep="last")]
    # a report counts from its own day; weekly bars carry their Monday, so a
    # report later in the week first counts the following week (no look-ahead)
    eps.index = pd.DatetimeIndex(eps.index).normalize()
    pe = weekly_pe(close, eps)
    return pe if pe.notna().any() else None


def median_series(pe: pd.DataFrame, members: list[str]) -> dict:
    """{"dates", "median_pe", "count"} over the members present in pe; weeks with
    fewer than max(10, half the members) valid P/Es are left out."""
    cols = [t for t in members if t in pe.columns]
    sub = pe[cols]
    count = sub.notna().sum(axis=1)
    med = sub.median(axis=1, skipna=True)
    need = max(10, len(members) // 2)
    ok = count >= need
    med, count = med[ok], count[ok]
    return {"dates": [d.strftime("%Y-%m-%d") for d in med.index],
            "median_pe": [round(float(v), 2) for v in med.values],
            "count": [int(c) for c in count.values]}


def build_pe() -> dict | None:
    """Fetch EPS and prices for every member and write PE_FILE. Runs inside
    dp.patient_yahoo() (paced, waits out rate limits). Not saved when Yahoo
    blocks or too many calls fail: the previous file stays."""
    if _state["building"]:
        return None
    _state["building"] = True
    started = time.time()
    try:
        members = refresh_members()
        if not members:
            print("[INDEX] No member lists: median P/E not built")
            return None
        tickers = sorted({t for m in members.values() for t in m["tickers"]})
        print(f"[INDEX] Building median P/E for {len(members)} indices, {len(tickers)} stocks…")
        series: dict[str, pd.Series] = {}
        converted = 0
        with dp.patient_yahoo() as stats:
            cur = currencies(tickers)
            fx_cache: dict = {}
            for i, t in enumerate(tickers, 1):
                c = cur.get(t) or {}
                fx = None
                if c.get("report") and c.get("trade") and c["report"] != c["trade"]:
                    fx = fx_series(fx_cache, c["report"], c["trade"])
                    if fx is None:                       # no rate: unconverted EPS would skew the median
                        print(f"[INDEX] {t}: no {c['report']}{c['trade']} rate, left out")
                        continue
                    converted += 1
                try:
                    s = _member_pe(t, fx)
                except Exception as e:
                    print(f"[INDEX] {t}: {e}")
                    s = None
                if s is not None:
                    series[t] = s
                if i % 100 == 0:
                    print(f"  [INDEX {i}/{len(tickers)}] with P/E history: {len(series)}")
        failed = stats["failed"] / max(stats["calls"], 1)
        if failed > MAX_FAILED_SHARE:
            print(f"[INDEX] NOT SAVED: {failed:.0%} of Yahoo calls failed")
            return None
        pe = pd.DataFrame(series).sort_index()
        out = {
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "stocks_with_pe": len(series), "stocks": len(tickers), "eps_converted": converted,
            "yahoo_calls": stats["calls"], "yahoo_failed": stats["failed"],
            "indices": {k: {**median_series(pe, m["tickers"]), "members": len(m["tickers"]),
                            "with_pe": sum(1 for t in m["tickers"] if t in series),
                            "source": m["source"], "members_fetched_at": m["fetched_at"]}
                        for k, m in members.items()},
        }
        _save_json(PE_FILE, out)
        _overview_cache["at"] = 0.0
        print(f"[INDEX] Median P/E saved: {len(series)}/{len(tickers)} stocks with history, "
              f"{stats['calls']} Yahoo calls, {stats['failed']} failed, {(time.time() - started) / 60:.0f} min")
        return out
    except dp.YahooBlocked as e:
        print(f"[INDEX] STOPPED: {e}. Previous median P/E kept.")
        return None
    finally:
        _state["building"] = False


def build_pe_if_stale() -> None:
    """Rebuild when PE_FILE is missing or older than PE_MAX_AGE_DAYS (called
    daily by the scheduler, so it runs about once a week)."""
    built = _load_json(PE_FILE).get("built_at")
    if built:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(built)).days
        if age < PE_MAX_AGE_DAYS:
            return
    build_pe()


# ═══════════════════════════════════════════════════════════════════════════════
# PRICES AND TREND
# ═══════════════════════════════════════════════════════════════════════════════

def _pct(a, b):
    return None if a is None or b in (None, 0) or pd.isna(a) or pd.isna(b) else round((a / b - 1) * 100, 2)


def trend_label(close: float, ma50: float | None, ma200: float | None, slope50: float | None) -> str:
    """Where the index stands against its 50- and 200-week averages."""
    if ma50 is None or ma200 is None:
        return "Premalo podatkov"
    if ma50 >= ma200:                                   # long-term uptrend
        if close >= ma50:
            return "Rastoč trend" if (slope50 or 0) >= 0 else "Rast se umirja"
        if close >= ma200:
            return "Korekcija v rastočem trendu"
        return "Globoka korekcija (pod 200-tedenskim)"
    if close <= ma50:                                   # long-term downtrend
        return "Padajoč trend" if (slope50 or 0) <= 0 else "Padec se umirja"
    if close >= ma200:
        return "Okrevanje nad 200-tedenskim"
    return "Okrevanje pod 200-tedenskim"


def index_trend(weekly: pd.DataFrame, daily: pd.DataFrame | None = None) -> dict:
    """Chart series from CHART_START and the trend figures of one index. Returns
    come from daily closes when given (a weekly bar spanning New Year would put
    the YTD base a few days into January), else from the weekly ones."""
    close = weekly["Close"].dropna()
    close.index = _monday(close.index)
    close = close[~close.index.duplicated(keep="last")]
    ma50, ma200 = close.rolling(50).mean(), close.rolling(200).mean()

    def at(s, back):
        return float(s.iloc[-1 - back]) if len(s) > back and not pd.isna(s.iloc[-1 - back]) else None

    d = daily["Close"].dropna() if daily is not None and not daily.empty else None
    if d is not None and len(d) > 252:
        last, as_of = float(d.iloc[-1]), d.index[-1]
        prev_year = d[d.index.year < as_of.year]
        rets = {"ret_1m": _pct(last, at(d, 21)), "ret_3m": _pct(last, at(d, 63)),
                "ret_1y": _pct(last, at(d, 252)),
                "ret_ytd": _pct(last, float(prev_year.iloc[-1]) if len(prev_year) else None),
                "chg_1d": _pct(last, at(d, 1))}
    else:
        last, as_of = float(close.iloc[-1]), close.index[-1]
        rets = {"ret_1m": _pct(last, at(close, 4)), "ret_3m": _pct(last, at(close, 13)),
                "ret_1y": _pct(last, at(close, 52)), "ret_ytd": None, "chg_1d": None}

    m50, m200 = at(ma50, 0), at(ma200, 0)
    slope50 = _pct(m50, at(ma50, 4))
    show = close.index >= pd.Timestamp(CHART_START)

    def series(s):
        return [None if pd.isna(v) else round(float(v), 2) for v in s[show].values]

    return {
        "dates": [x.strftime("%Y-%m-%d") for x in close.index[show]],
        "close": series(close), "ma50": series(ma50), "ma200": series(ma200),
        "last": round(last, 2), "as_of": pd.Timestamp(as_of).strftime("%Y-%m-%d"), **rets,
        "ma50_value": None if m50 is None else round(m50, 2),
        "ma200_value": None if m200 is None else round(m200, 2),
        "dist_ma50": _pct(last, m50), "dist_ma200": _pct(last, m200),
        "slope_ma50_4w": slope50, "slope_ma200_13w": _pct(m200, at(ma200, 13)),
        "ma50_above_ma200": None if m50 is None or m200 is None else m50 > m200,
        "trend": trend_label(last, m50, m200, slope50),
    }


def pe_summary(pe: dict) -> dict:
    """Current median P/E against its own history (median and percentile)."""
    vals = [v for v in pe.get("median_pe", []) if v is not None]
    if not vals:
        return {"current": None}
    cur = vals[-1]
    arr = np.array(vals)
    pctl = float((arr[:-1] < cur).mean() * 100) if len(arr) > 1 else None
    return {"current": cur, "hist_median": round(float(np.median(arr)), 2),
            "pctl": None if pctl is None else round(pctl), "since": pe["dates"][0],
            "as_of": pe["dates"][-1], "count": pe["count"][-1], "members": pe.get("members")}


def overview() -> dict:
    """Everything the Overview page shows. Index prices are cached OVERVIEW_TTL
    (8 Yahoo calls an hour at most); the median P/E comes from PE_FILE."""
    if _overview_cache["data"] and time.time() - _overview_cache["at"] < OVERVIEW_TTL:
        return _overview_cache["data"]
    pe_file = _load_json(PE_FILE)
    out = []
    for ix in INDICES:
        item = {k: ix[k] for k in ("key", "symbol", "name", "country")}
        weekly = dp.get_history_weekly(ix["symbol"], start=PRICE_START)
        if weekly is not None and not weekly.empty:
            item.update(index_trend(weekly, dp.get_history_daily(ix["symbol"], period="2y")))
        else:
            item["error"] = "no prices"
        pe = pe_file.get("indices", {}).get(ix["key"], {})
        item["pe"] = {"dates": pe.get("dates", []), "median_pe": pe.get("median_pe", []),
                      "count": pe.get("count", []), "source": pe.get("source"),
                      "members_total": pe.get("members"), "with_pe": pe.get("with_pe"),
                      **pe_summary(pe)}
        out.append(item)
    data = {"indices": out, "pe_built_at": pe_file.get("built_at"),
            "pe_building": _state["building"],
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if all("error" not in i for i in out):
        _overview_cache.update(at=time.time(), data=data)
    return data
