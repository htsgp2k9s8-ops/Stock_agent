"""
data_provider.py — Abstraktni podatkovni sloj

Vsi klici za tržne podatke gredo skozi ta modul.
Trenutno: yfinance + yahooquery
Po FMP migraciji: nastavi USE_FMP=true v .env → vsi klici gredo na fmp.py

backend.py ne kliče yfinance/yahooquery neposredno.
"""
import os, re, json, time, threading
import concurrent.futures
from contextlib import contextmanager
from datetime import datetime, timezone
import pandas as pd
import yfinance as yf

try:
    from yfinance.exceptions import YFRateLimitError as _YFRateLimitError
except ImportError:          # moved in some future yfinance: the message check below still works
    _YFRateLimitError = ()

USE_FMP = os.getenv("USE_FMP", "false").lower() == "true"

if USE_FMP:
    import fmp as _fmp

# yfinance's .info sends a third Yahoo request per ticker (fundamentals-timeseries)
# only to add "trailingPegRatio". Nothing in the app reads it: PEG comes from
# "pegRatio", which the first request already returns. On a 4000-ticker scan that
# was ~4000 wasted requests, so skip it for every yf.Ticker(...).info in this
# process (backend.py included). The method is private: if a yfinance update
# renames or moves it, the guard skips the patch and .info goes back to 3 requests.
try:
    from yfinance.scrapers.quote import Quote as _YfQuote
    if hasattr(_YfQuote, "_fetch_complementary"):
        _YfQuote._fetch_complementary = lambda self: None
except ImportError:
    pass

# yfinance has no built-in request timeout — a single stalled socket can hang a
# scan indefinitely. Every yfinance call in this module goes through a worker pool
# with a hard per-call timeout so one bad ticker degrades gracefully instead of
# freezing the whole process.
_yf_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="yf")

# ── Scans: pace, rate limits, counting ─────────────────────────────────────────
# On 2026-11-27 the Hetzner server ran Phase 1 at ~11 Yahoo calls/s (12 minutes)
# and Yahoo blocked it ("Too Many Requests"); every later call failed silently
# and the scan saved 0 stocks. The PC, a few times slower, was blocked now and
# then, which dropped stocks without a trace.
SCAN_MIN_INTERVAL = 0.8              # s between Yahoo calls in a scan: a full scan ≈ 1 h
RATE_LIMIT_WAITS  = (60, 120, 240)   # s to wait before each retry of a rate-limited call

_scan_state = threading.local()


class YahooBlocked(BaseException):
    """Yahoo kept answering "Too Many Requests" after every wait in RATE_LIMIT_WAITS.
    A BaseException on purpose (like asyncio.CancelledError): the scan loops catch
    Exception per ticker, and this has to stop the whole scan, not be swallowed as
    one more skipped ticker."""


@contextmanager
def patient_yahoo():
    """For the long background scans. Inside this block (same thread), _yf_call
    keeps SCAN_MIN_INTERVAL between calls, waits out a rate limit and retries the
    same call, raises YahooBlocked if it doesn't lift, and counts calls into the
    yielded dict: {"calls", "failed", "rate_limit_waits"}. Web requests run outside
    the block and still fail fast with their default."""
    stats = {"calls": 0, "failed": 0, "rate_limit_waits": 0, "_last": 0.0}
    _scan_state.stats = stats
    try:
        yield stats
    finally:
        _scan_state.stats = None


def _is_rate_limit(e: Exception) -> bool:
    return isinstance(e, _YFRateLimitError) or "Too Many Requests" in str(e)


def _yf_call(fn, timeout=10, default=None):
    """Run a yfinance call with a hard timeout; on any failure return `default`.
    Inside patient_yahoo() also pace, retry on rate limit and count (see there)."""
    stats = getattr(_scan_state, "stats", None)
    if stats is None:
        try:
            return _yf_pool.submit(fn).result(timeout=timeout)
        except Exception:
            return default

    stats["calls"] += 1
    waits = list(RATE_LIMIT_WAITS)
    while True:
        gap = SCAN_MIN_INTERVAL - (time.monotonic() - stats["_last"])
        if gap > 0:
            time.sleep(gap)
        stats["_last"] = time.monotonic()
        try:
            return _yf_pool.submit(fn).result(timeout=timeout)
        except Exception as e:
            if not _is_rate_limit(e):
                stats["failed"] += 1
                return default
            if not waits:
                raise YahooBlocked(
                    f"Yahoo still rate-limiting after {sum(RATE_LIMIT_WAITS) // 60} min of waiting"
                ) from e
            wait = waits.pop(0)
            stats["rate_limit_waits"] += 1
            print(f"[DP] Yahoo rate limit: waiting {wait} s, then retrying")
            time.sleep(wait)


# ═══════════════════════════════════════════════════════════════════════════════
# FUNDAMENTALI
# ═══════════════════════════════════════════════════════════════════════════════

def get_info(ticker: str) -> dict:
    """
    Vrne dict fundamentalov za delnico (kompatibilen z yfinance .info).
    Polja: marketCap, grossMargins, earningsQuarterlyGrowth, earningsGrowth,
           pegRatio, revenueGrowth, shortName, sector, industry, website,
           longBusinessSummary, freeCashflow, totalRevenue ...
    """
    if USE_FMP:
        return _fmp.get_fundamentals(ticker)
    try:
        return yf.Ticker(ticker.upper()).info or {}
    except Exception:
        return {}


def get_scanner_fundamentals(
    tickers: list[str],
    min_mcap: float = 0,
    min_rev_growth: float = 0,
    progress_cb=None,
) -> list[dict]:
    """
    Phase 1 skeniranja: fundamentali za seznam tickerjev.
    Vrne seznam kandidatov s standardiziranimi polji.
    progress_cb(done, total) — opcijski callback za progress bar.

    Standardizirana polja v vsakem rezultatu:
      ticker, mcap, rev_growth, gross_margin, eps_growth,
      peg, short_name, sector, target_price
    """
    if USE_FMP:
        return _fmp_scanner_fundamentals(min_mcap, min_rev_growth, progress_cb)
    return _yf_scanner_fundamentals(tickers, min_mcap, min_rev_growth, progress_cb)


def _yf_scanner_fundamentals(tickers, min_mcap, min_rev_growth, progress_cb):
    """yfinance per-ticker implementacija Phase 1. Počasnejša ampak zanesljiva."""
    def _sf(v):
        try:
            return float(v) if v is not None else None
        except Exception:
            return None

    candidates = []
    total = len(tickers)
    for i, tk in enumerate(tickers):
        if progress_cb and i % 10 == 0:
            progress_cb(i, total)
        try:
            info = _yf_call(lambda tk=tk: yf.Ticker(tk.upper()).info, default=None)
            if info is None:
                continue
            mc = info.get("marketCap")
            if mc is None:
                mc = _yf_call(lambda tk=tk: yf.Ticker(tk.upper()).fast_info.market_cap, timeout=8, default=None)
            # unknown or below threshold → skip
            if mc is None or mc < min_mcap:
                continue
            rg = _sf(info.get("revenueGrowth"))
            if rg is not None and rg < max(min_rev_growth, 0):
                continue
            candidates.append({
                "ticker":       tk,
                "mcap":         mc,
                "rev_growth":   rg,
                "gross_margin": _sf(info.get("grossMargins")) or 0.0,
                "eps_growth":   _sf(info.get("earningsQuarterlyGrowth")) or _sf(info.get("earningsGrowth")) or 0.0,
                "peg":          _sf(info.get("pegRatio")) or 0.0,
                "short_name":   info.get("shortName") or info.get("longName") or tk,
                "sector":       info.get("sector") or "N/A",
                "target_price": _sf(info.get("targetMeanPrice")) or 0.0,
            })
        except Exception as e:
            print(f"[DP] yf {tk}: {e}")
        time.sleep(0.15)
    if progress_cb:
        progress_cb(total, total)
    return candidates


def get_dip_trend_fundamentals(tickers, min_mcap, progress_cb=None):
    """Phase 1 za Dip Capture (short-term buy-the-dip scanner): cheap mcap-only
    liquidity filter. Trend/momentum classification (above 200d MA, or a
    recent rally well off the 52-week low) is NOT done here anymore — it needs
    the actual daily price series to be correct (a stock like ADSK rallied
    +39% off its 52w low, then partly reversed; checking "is TODAY'S price
    still >=25% above the low" — the only thing a .info snapshot supports —
    fails exactly the case it's meant to catch, since the pullback itself eats
    the cushion). That logic now lives in Phase 2 (_current_dip_check in
    backend.py), which already fetches full daily bars for every candidate.
    """
    candidates = []
    total = len(tickers)
    for i, tk in enumerate(tickers):
        if progress_cb and i % 10 == 0:
            progress_cb(i, total)
        try:
            info = _yf_call(lambda tk=tk: yf.Ticker(tk.upper()).info, default=None)
            if info is None:
                continue
            mc = info.get("marketCap")
            if mc is None or mc < min_mcap:
                continue
            candidates.append({
                "ticker":     tk,
                "mcap":       mc,
                "short_name": info.get("shortName") or info.get("longName") or tk,
                "sector":     info.get("sector") or "N/A",
            })
        except Exception as e:
            print(f"[DP] dip {tk}: {e}")
        time.sleep(0.15)
    if progress_cb:
        progress_cb(total, total)
    return candidates


def _yq_scanner_fundamentals(tickers, min_mcap, min_rev_growth, progress_cb):
    """Yahooquery batch implementacija Phase 1."""
    from yahooquery import Ticker as YQTicker

    def _yqv(d, *keys):
        if not isinstance(d, dict):
            return None
        for k in keys:
            v = d.get(k)
            if v is None:
                continue
            try:
                if not pd.isna(v):
                    return v
            except Exception:
                return v
        return None

    def _s(v):
        try:
            return float(v) if v is not None and not pd.isna(v) else 0.0
        except Exception:
            return 0.0

    YQ_BATCH  = 50
    candidates = []
    total      = len(tickers)

    for pi in range(0, total, YQ_BATCH):
        batch = tickers[pi:pi + YQ_BATCH]
        if progress_cb:
            progress_cb(pi + len(batch), total)
        try:
            yq   = YQTicker(batch, validate=False)
            _fin = yq.financial_data
            _sum = yq.summary_detail
            _kst = yq.key_stats
            _qt  = yq.quote_type
            _ap  = yq.asset_profile
            for tk in batch:
                fd = _fin.get(tk) if isinstance(_fin, dict) else {}
                sd = _sum.get(tk) if isinstance(_sum, dict) else {}
                ks = _kst.get(tk) if isinstance(_kst, dict) else {}
                q  = _qt.get(tk)  if isinstance(_qt,  dict) else {}
                a  = _ap.get(tk)  if isinstance(_ap,  dict) else {}
                for d in (fd, sd, ks, q, a):
                    if not isinstance(d, dict):
                        d = {}
                mc = _yqv(sd, "marketCap") or _yqv(ks, "marketCap")
                if mc is not None and mc < min_mcap:
                    continue
                rg_raw = _yqv(fd, "revenueGrowth")
                rg = _s(rg_raw)
                # missing data (None) passes through; confirmed below-threshold growth is filtered
                if rg_raw is not None and rg < max(min_rev_growth, 0):
                    continue
                candidates.append({
                    "ticker":       tk,
                    "mcap":         mc,
                    "rev_growth":   rg if rg_raw is not None else None,
                    "gross_margin": _s(_yqv(fd, "grossMargins")),
                    "eps_growth":   _s(_yqv(ks, "earningsQuarterlyGrowth") or _yqv(fd, "earningsGrowth")),
                    "peg":          _s(_yqv(ks, "pegRatio")),
                    "short_name":   _yqv(q, "shortName", "longName") or tk,
                    "sector":       _yqv(a, "sector") or "N/A",
                    "target_price": _s(_yqv(fd, "targetMeanPrice")),
                })
        except Exception as e:
            print(f"[DP] YQ batch {pi // YQ_BATCH}: {e}")
        time.sleep(0.3)

    return candidates


def _fmp_scanner_fundamentals(min_mcap, min_rev_growth, progress_cb):
    """FMP screener + per-ticker implementacija Phase 1."""
    tickers = _fmp.get_screener(min_mcap=max(min_mcap, 500_000_000))
    total   = len(tickers)
    candidates = []

    for i, tk in enumerate(tickers, 1):
        if progress_cb:
            progress_cb(i, total)
        try:
            info = _fmp.get_fundamentals(tk)
            mc   = info.get("marketCap") or 0
            rg   = info.get("revenueGrowth") or 0.0
            if mc < min_mcap or rg < min_rev_growth:
                continue
            candidates.append({
                "ticker":       tk,
                "mcap":         mc,
                "rev_growth":   rg,
                "gross_margin": info.get("grossMargins") or 0.0,
                "eps_growth":   info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth") or 0.0,
                "peg":          info.get("pegRatio") or 0.0,
                "short_name":   info.get("shortName") or tk,
                "sector":       info.get("sector") or "N/A",
                "target_price": 0.0,   # FMP: dodati TargetPrice endpoint
            })
        except Exception as e:
            print(f"[DP] FMP fundamentals {tk}: {e}")

    return candidates


def get_cashflow_ttm(ticker: str) -> dict:
    """Free cash flow and net income over the last 12 months, from Yahoo's cash-flow
    statement: {"fcf": 127.0e9, "net_income": 192.9e9}. Falls back to the last
    fiscal year when Yahoo has no trailing figures; {} if unavailable. Both come
    from the same statement and period, so FCF / net income compares like with like.

    Not info["freeCashflow"]: Yahoo fills that with "levered free cash flow", a
    different formula (NVDA, Nov 2026: 41.8 B vs 127 B operating cash flow − capex).
    Stays on Yahoo even with USE_FMP=true: fmp.py has no cash-flow statement yet.
    """
    t = yf.Ticker(ticker.upper())

    def _fetch(freq):
        # "trailing" = Yahoo's own TTM; unlike summing quarters it also works for
        # half-year reporters (BHP has no quarterly statement at all)
        df = t.get_cashflow(freq=freq)
        if df is None or df.empty:
            return None
        col = df[max(df.columns)]
        fcf, ni = col.get("FreeCashFlow"), col.get("NetIncomeFromContinuingOperations")
        return None if pd.isna(fcf) or pd.isna(ni) else {"fcf": float(fcf), "net_income": float(ni)}

    for freq in ("trailing", "yearly"):
        out = _yf_call(lambda f=freq: _fetch(f), timeout=10, default=None)
        if out:
            return out
    return {}


def get_annual_statements(ticker: str) -> dict:
    """{"cashflow": DataFrame | None, "income": DataFrame | None}: Yahoo's yearly
    statements (the last 4–5 fiscal years, one column per fiscal year end), rows
    under yfinance's raw names ("FreeCashFlow", "CashDividendsPaid", "EBIT",
    "InterestExpense"…). Two calls. Stays on Yahoo with USE_FMP=true: fmp.py has
    no statements yet."""
    t = yf.Ticker(ticker.upper())
    return {
        "cashflow": _yf_call(lambda: t.get_cashflow(freq="yearly"), timeout=15, default=None),
        "income":   _yf_call(lambda: t.get_income_stmt(freq="yearly"), timeout=15, default=None),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# NAPOVEDI ANALITIKOV
# ═══════════════════════════════════════════════════════════════════════════════

# Yahoo column → our key, per table. Matched lowercased: Yahoo itself mixes
# "downLast7Days" with "upLast7days".
_EPS_TREND_KEYS = {
    "current": "current", "7daysago": "7d", "30daysago": "30d", "60daysago": "60d",
    "90daysago": "90d", "uplast7days": "up_7d", "uplast30days": "up_30d",
    "downlast7days": "down_7d", "downlast30days": "down_30d", "currency": "currency",
}
_EPS_ESTIMATE_KEYS = {"yearagoeps": "eps_year_ago"}   # earnings_estimate
_REV_ESTIMATE_KEYS = {"avg": "revenue"}               # revenue_estimate


def get_eps_trend(ticker: str) -> dict:
    """Analyst EPS consensus per fiscal period ("0q", "+1q", "0y", "+1y"):
        {"+1y": {"current": 19.47, "7d": …, "30d": …, "60d": …, "90d": …,
                 "up_7d": 0, "up_30d": 2, "down_7d": 0, "down_30d": 0,
                 "eps_year_ago": 15.12, "revenue": 4.2e10}, …}
    "30d"/"90d" are the consensus for the same period 30/90 days ago; "up_30d"/
    "down_30d" count analysts who raised/cut their estimate; "currency" is the
    estimate's currency (not always USD for ADRs). "eps_year_ago" is the actual
    EPS a year earlier on the analysts' (usually adjusted) basis, "revenue" the
    revenue consensus. {} if unavailable.

    Stays on Yahoo even with USE_FMP=true: FMP serves today's consensus only, not
    what it was 30/90 days ago, which is the whole point here.
    """
    def _fetch():
        t = yf.Ticker(ticker.upper())
        trend = (t.eps_trend, t.eps_revisions)   # one earningsTrend request serves all four
        try:
            est = (t.earnings_estimate, t.revenue_estimate)
        except Exception:
            est = ()                             # the extras must not cost us the trend
        return ([(df, _EPS_TREND_KEYS) for df in trend]
                + list(zip(est, (_EPS_ESTIMATE_KEYS, _REV_ESTIMATE_KEYS))))

    res = _yf_call(_fetch, timeout=10, default=None)
    out: dict = {}
    for df, keys in res or ():
        if df is None or df.empty:
            continue
        for period, row in df.iterrows():
            d = out.setdefault(str(period), {})
            for col, v in row.items():
                key = keys.get(str(col).lower())
                if not key or v is None or pd.isna(v):
                    continue
                if key == "currency":
                    d[key] = str(v)
                else:
                    d[key] = int(v) if key.startswith(("up_", "down_")) else float(v)
    return out


def get_reported_eps(ticker: str, limit: int = 100) -> pd.Series:
    """EPS per earnings report from Yahoo's earnings calendar, oldest first,
    indexed by the report time in the exchange's time zone (tz-naive). Yahoo
    keeps it split-adjusted (AAPL's Jan-2013 quarter shows 0.49, i.e. 13.81 / 28)
    and mostly on the company's adjusted (non-GAAP) basis. Reports less than 30
    days apart are one report listed twice: the later stays. Goes back to ~2002
    for US stocks and ~2010 for DAX members. Empty Series if unavailable.

    Stays on Yahoo even with USE_FMP=true: fmp.py has no EPS history."""
    df = _yf_call(lambda: yf.Ticker(ticker.upper()).get_earnings_dates(limit=limit),
                  timeout=25, default=None)
    if df is None or df.empty or "Reported EPS" not in df:
        return pd.Series(dtype=float)
    s = pd.to_numeric(df["Reported EPS"], errors="coerce").dropna()
    if s.empty:
        return s
    if getattr(s.index, "tz", None) is not None:
        s.index = s.index.tz_localize(None)
    s = s.sort_index()
    keep = [True] * len(s)
    for i in range(len(s) - 1):
        if (s.index[i + 1] - s.index[i]).days < 30:
            keep[i] = False
    return s[keep]


# ═══════════════════════════════════════════════════════════════════════════════
# CENOVNI HISTORY
# ═══════════════════════════════════════════════════════════════════════════════

def get_history_weekly(
    ticker: str,
    start: str = "2010-01-01",
    end: str | None = None,
    raw: bool = False,
) -> pd.DataFrame:
    """
    Tedenski OHLCV za dani ticker.
    Vrne DataFrame z DatetimeIndex (brez timezone) in stolpci Open/High/Low/Close/Volume.
    raw=True: Close samo split-adjusted (dejanske cene, za primerjavo z dobički iz
    poročil) ter dodatno "Adj Close", "Dividends" in "Stock Splits".
    """
    if USE_FMP:
        return _fmp.get_history_weekly(ticker, start)
    try:
        kwargs = dict(start=start, interval="1wk", actions=raw, auto_adjust=not raw)
        if end:
            kwargs["end"] = end
        data = _yf_call(lambda: yf.Ticker(ticker.upper()).history(**kwargs), timeout=15, default=None)
        if data is None or data.empty:
            return pd.DataFrame()
        if isinstance(data.columns, pd.MultiIndex):
            data.columns = data.columns.get_level_values(0)
        if hasattr(data.index, "tz") and data.index.tz is not None:
            data.index = data.index.tz_localize(None)
        return data
    except Exception as e:
        print(f"[DP] history_weekly {ticker}: {e}")
        return pd.DataFrame()


def get_history_daily(
    ticker: str,
    start: str | None = None,
    end:   str | None = None,
    period: str | None = None,
) -> pd.DataFrame:
    """
    Dnevni OHLCV. Podpira start/end ali period ('5d', '1mo', ...).
    """
    if USE_FMP:
        return _fmp.get_history_daily(ticker, start, end, period)
    try:
        kwargs: dict = dict(interval="1d", actions=False, auto_adjust=True)
        if period:
            kwargs["period"] = period
        else:
            kwargs["start"] = start or "2020-01-01"
            if end:
                kwargs["end"] = end
        data = _yf_call(lambda: yf.Ticker(ticker.upper()).history(**kwargs), timeout=15, default=None)
        if data is None or data.empty:
            return pd.DataFrame()
        if isinstance(data.columns, pd.MultiIndex):
            data.columns = data.columns.get_level_values(0)
        if hasattr(data.index, "tz") and data.index.tz is not None:
            data.index = data.index.tz_localize(None)
        return data
    except Exception as e:
        print(f"[DP] history_daily {ticker}: {e}")
        return pd.DataFrame()


def get_history_weekly_batch(
    tickers: list[str],
    start: str,
) -> dict[str, pd.Series]:
    """
    Batch tedenski history za več tickerjev hkrati (portfolio chart).
    Vrne {ticker: Series(Close)}.
    """
    if USE_FMP:
        out: dict[str, pd.Series] = {}
        for tk in tickers:
            df = _fmp.get_history_weekly(tk, start)
            if not df.empty:
                out[tk] = df["Close"].dropna()
        return out

    result: dict[str, pd.Series] = {}
    for tk in tickers:
        try:
            h = yf.Ticker(tk).history(start=start, interval="1wk",
                                       auto_adjust=True, actions=False)
            if h.empty:
                continue
            if isinstance(h.columns, pd.MultiIndex):
                h.columns = h.columns.get_level_values(0)
            s = h["Close"].dropna()
            s.index = pd.to_datetime(s.index).tz_localize(None)
            result[tk] = s
        except Exception as e:
            print(f"[DP] weekly_batch {tk}: {e}")
    return result


# ═══════════════════════════════════════════════════════════════════════════════
# OPCIJE
# ═══════════════════════════════════════════════════════════════════════════════

def get_option_chains(ticker: str, choose) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """{expiry "YYYY-MM-DD": (calls, puts)} for the expiries choose(all_expiries)
    returns. One request for the expiry list, then one per chosen expiry: the
    same yf.Ticker is reused, which keeps yfinance from fetching the list again
    for every chain. Columns: strike, bid, ask, lastPrice, volume, openInterest,
    impliedVolatility (Yahoo's), lastTradeDate… An expiry whose request fails is
    left out; {} when the stock has no listed options.

    Stays on Yahoo even with USE_FMP=true: fmp.py has no options."""
    tk = yf.Ticker(ticker.upper())
    expiries = _yf_call(lambda: tk.options, timeout=15, default=None)
    if not expiries:
        return {}
    out = {}
    for e in choose(list(expiries)):
        ch = _yf_call(lambda e=e: tk.option_chain(e), timeout=20, default=None)
        if ch is not None and ch.calls is not None and ch.puts is not None:
            out[e] = (ch.calls, ch.puts)
    return out


def option_chain_source(ticker: str):
    """(expiries, fetch) for fetching chains one at a time, when which ones are
    needed depends on the first: one request for the list now, then fetch(expiry)
    → (calls, puts) or None, one request each. Same yf.Ticker throughout."""
    tk = yf.Ticker(ticker.upper())
    expiries = _yf_call(lambda: tk.options, timeout=15, default=None) or ()

    def fetch(expiry: str):
        ch = _yf_call(lambda: tk.option_chain(expiry), timeout=20, default=None)
        if ch is None or ch.calls is None or ch.puts is None:
            return None
        return ch.calls, ch.puts

    return list(expiries), fetch


# ═══════════════════════════════════════════════════════════════════════════════
# LIVE CENE
# ═══════════════════════════════════════════════════════════════════════════════

def get_live_price(ticker: str) -> float | None:
    """
    Trenutna cena za en ticker.
    Primarno: yahooquery (hitro, manj rate-limited).
    Fallback: yf.download (zanesljivo na Railway).
    """
    if USE_FMP:
        q = _fmp.get_quote_full(ticker)
        return q.get("price")

    # yahooquery primary
    try:
        from yahooquery import Ticker as YQTicker
        yqp = YQTicker(ticker.upper(), validate=False).price.get(ticker.upper())
        if isinstance(yqp, dict):
            p = yqp.get("regularMarketPrice") or yqp.get("regularMarketPreviousClose")
            if p:
                return float(p)
    except Exception:
        pass

    # yfinance fallback
    try:
        h = yf.download(ticker, period="5d", interval="1d",
                        auto_adjust=True, progress=False, multi_level_index=False)
        if not h.empty:
            return float(h["Close"].dropna().iloc[-1])
    except Exception:
        pass

    return None


def get_live_prices_batch(tickers: list[str]) -> dict[str, float]:
    """
    Batch live cene za portfolio pozicije.
    Vrne {TICKER: price}. Manjkajoči tickerji niso v dict-u.
    """
    if USE_FMP:
        return _fmp.get_quotes(tickers)

    result: dict[str, float] = {}

    # yahooquery batch (1 request za vse)
    try:
        from yahooquery import Ticker as YQTicker
        yqb  = YQTicker(tickers, validate=False)
        pmap = yqb.price
        if isinstance(pmap, dict):
            for tk in tickers:
                pd_ = pmap.get(tk)
                if isinstance(pd_, dict):
                    p = pd_.get("regularMarketPrice") or pd_.get("regularMarketPreviousClose")
                    if p:
                        result[tk] = float(p)
    except Exception as e:
        print(f"[DP] YQ batch price: {e}")

    # yfinance fallback za manjkajoče
    for tk in [t for t in tickers if t not in result]:
        try:
            h = yf.Ticker(tk).history(period="5d", interval="1d", auto_adjust=True)
            if not h.empty:
                if isinstance(h.columns, pd.MultiIndex):
                    h.columns = h.columns.get_level_values(0)
                result[tk] = float(h["Close"].dropna().iloc[-1])
        except Exception:
            pass

    return result


# ═══════════════════════════════════════════════════════════════════════════════
# EARNINGS CALENDAR
# ═══════════════════════════════════════════════════════════════════════════════

def get_earnings_calendar(from_date: str, to_date: str) -> list[dict]:
    """
    Earnings calendar za dano obdobje.
    Vrne seznam diktov: ticker, company, date, eps_est, rev_est, market_cap.
    """
    if USE_FMP:
        return _fmp.get_earnings_calendar(from_date, to_date)

    # yfinance nima direktnega range calendar — vrnemo prazen seznam
    # (yfinance calendar dela samo za posamezno delnico, ne za range)
    return []


def get_ticker_calendar(ticker: str) -> dict:
    """
    Earnings calendar za en ticker (naslednji earnings datum, EPS estimate).
    """
    if USE_FMP:
        # Za FMP: poiščemo v earnings_calendar za naslednjih 60 dni
        from datetime import date, timedelta
        today = date.today().isoformat()
        end   = (date.today() + timedelta(days=60)).isoformat()
        events = _fmp.get_earnings_calendar(today, end)
        for e in events:
            if str(e.get("ticker", "")).upper() == ticker.upper():
                return e
        return {}
    try:
        cal = yf.Ticker(ticker.upper()).calendar or {}
        return cal
    except Exception:
        return {}


# ═══════════════════════════════════════════════════════════════════════════════
# TICKER UNIVERSE (za scannerje)
# ═══════════════════════════════════════════════════════════════════════════════
# The scanners used to read moje_globalne_delnice.csv. On 2026-11-27 it had no
# tickers starting with F and a tenth of the G's, 145 of its tickers were no
# longer listed, and it missed 65 of the ~600 US stocks above $20B (new IPOs
# among them). Yahoo's screener returns today's list, market caps included, in
# one request per 250 stocks, so every scan asks it afresh.
UNIVERSE_FILE       = "ticker_universe.json"   # last good list per floor: the fallback
_SCREENER_EXCHANGES = ("NMS", "NGM", "NCM", "NYQ", "ASE")   # Nasdaq GS/GM/CM, NYSE, NYSE American
_SCREENER_PAGE      = 250                                    # Yahoo's maximum page size
_SCREENER_MAX_PAGES = 40                                     # 10,000 stocks: a runaway-loop guard
_PREFERRED_SYMBOL   = re.compile(r"-P[A-Z]*$")               # WFC-PC, KEY-PK; not BRK-B or MKC-V
# The screener filters on its own market cap, which for some companies with
# several share classes counts one class only: asked for ≥ $20B it left out TKO
# ($37B), CHTR, JBS, SYM, VNOM and BEP, and for ≥ $50B IBKR ($133B). So ask it
# for a floor this many times lower and keep the stocks whose quoted market cap
# (the same figure .info gives) reaches the real floor. On 2026-11-27, 4× was
# enough for $20B and 10× for $5B.
_SCREENER_FLOOR_DIVISOR = 10
# US-listed stocks the screener does not return at all, at any floor: foreign
# companies with their home listing abroad. Checked 2026-11-27 against the 166
# stocks ever on the radar and 89 well-known ADRs; only these two were missing.
_SCREENER_GAPS = ("WDS", "ICL")                              # Woodside, ICL Group
# Quote fields kept per stock. The screener's answer (and .info, for the gaps)
# carries the next earnings date and the name at no extra cost; volatility.py
# needs the date, the Options Radar shows the name.
_UNIVERSE_FIELDS = ("marketCap", "earningsTimestamp", "isEarningsDateEstimate", "shortName")
_universe_lock = threading.Lock()


def get_ticker_universe(min_mcap: float) -> dict[str, int]:
    """{ticker: market cap} of get_universe_quotes(min_mcap), sorted by ticker."""
    return {t: q["marketCap"] for t, q in get_universe_quotes(min_mcap).items()}


def saved_universe_quotes(min_mcap: float) -> dict[str, dict]:
    """The last list get_universe_quotes(min_mcap) saved, without asking Yahoo."""
    saved = _load_saved_universes().get(str(int(min_mcap)), {}).get("tickers", {})
    return {t: q if isinstance(q, dict) else {"marketCap": q} for t, q in saved.items()}


def get_universe_quotes(min_mcap: float, min_dividend_yield: float | None = None) -> dict[str, dict]:
    """US-listed stocks (ADRs included) with a market cap of at least min_mcap,
    as {ticker: {"marketCap", "earningsTimestamp", "isEarningsDateEstimate"}}
    sorted by ticker, from Yahoo's screener plus the few stocks it doesn't know
    (_SCREENER_GAPS, looked up with .info). earningsTimestamp is Unix seconds or
    None. Preferred shares are left out: the screener matches them on their
    company's market cap; most carry no market cap of their own, and the few that
    do (WFC-PC, ALL-PH, KEY-PK in Nov 2026) are dropped by their "-P…" symbol.
    min_dividend_yield (in %, the Dividend Radar) also asks for a forward
    dividend yield of at least that; such a list is saved under its own key.

    When the screener fails, or returns less than half of the last good list for
    this floor, the saved list is returned instead (and logged). Its market caps
    may be out of date, which is harmless: every scanner checks the market cap
    again in its Phase 1. {} only when neither source has anything."""
    from yfinance import EquityQuery as Q
    filters = [Q("is-in", ["exchange", *_SCREENER_EXCHANGES]),
               Q("gte", ["intradaymarketcap", min_mcap / _SCREENER_FLOOR_DIVISOR])]
    key   = str(int(min_mcap))
    label = f"${min_mcap / 1e9:g}B"
    if min_dividend_yield is not None:
        filters.append(Q("gte", ["forward_dividend_yield", min_dividend_yield]))
        key   += f"_dy{min_dividend_yield:g}"
        label += f", yield >= {min_dividend_yield:g} %"
    query = Q("and", filters)
    saved = _load_saved_universes().get(key, {})
    saved_quotes = {t: q if isinstance(q, dict) else {"marketCap": q}   # lists saved before
                    for t, q in saved.get("tickers", {}).items()}       # earnings dates were kept

    def _keep(q: dict) -> dict:
        out = {f: q.get(f) for f in _UNIVERSE_FIELDS}
        out["marketCap"] = int(out["marketCap"])
        return out

    fresh: dict[str, dict] = {}
    offset, failed = 0, False
    for _ in range(_SCREENER_MAX_PAGES):
        page = _yf_call(lambda o=offset: yf.screen(query, offset=o, size=_SCREENER_PAGE,
                                                    sortField="ticker", sortAsc=True),
                        timeout=20, default=None)
        if page is None:
            failed = True
            break
        quotes = page.get("quotes") or []
        for q in quotes:
            sym, mc = q.get("symbol"), q.get("marketCap")
            if sym and mc and mc >= min_mcap and not _PREFERRED_SYMBOL.search(sym):
                fresh[sym] = _keep(q)
        offset += len(quotes)
        if not quotes or offset >= (page.get("total") or 0):
            break

    if not failed and fresh and len(fresh) >= len(saved_quotes) / 2:
        for tk in _SCREENER_GAPS:
            if tk not in fresh:
                info = _yf_call(lambda tk=tk: yf.Ticker(tk).info, default=None) or {}
                mc = info.get("marketCap")
                if mc and mc >= min_mcap and (min_dividend_yield is None
                                              or (info.get("dividendYield") or 0) >= min_dividend_yield):
                    fresh[tk] = _keep(info)
        fresh = dict(sorted(fresh.items()))
        print(f"[DP] Ticker universe >= {label}: {len(fresh)} stocks from Yahoo's screener")
        _save_universe(key, fresh)
        return fresh

    why = (f"the request at offset {offset} failed" if failed
           else f"it returned {len(fresh)} stocks, under half of the saved {len(saved_quotes)}")
    if saved_quotes:
        print(f"[DP] Yahoo's screener unusable ({why}); using the list saved "
              f"{saved.get('built_at', '?')} ({len(saved_quotes)} stocks >= {label})")
    else:
        print(f"[DP] Yahoo's screener unusable ({why}) and no saved list >= {label}")
    return saved_quotes


def _load_saved_universes() -> dict:
    try:
        with open(UNIVERSE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_universe(key: str, tickers: dict[str, dict]) -> None:
    """Store one floor's list in UNIVERSE_FILE, keeping the other floors' lists.
    Scanners can run at the same time, hence the lock; the temp file + replace
    means a crash mid-write can't leave a half-written fallback behind."""
    with _universe_lock:
        data = _load_saved_universes()
        data[key] = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "tickers": tickers}
        tmp = UNIVERSE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, UNIVERSE_FILE)
        except OSError as e:
            print(f"[DP] Could not save {UNIVERSE_FILE}: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# EUROPE (Dividend Radar)
# ═══════════════════════════════════════════════════════════════════════════════
# Home listings on the main exchanges of Western Europe and the Nordics, quoted
# in the exchange's own currency. Yahoo's screener also returns the foreign
# stocks these exchanges trade (JPMorgan on Xetra and in Vienna, Toyota in
# London in yen). They are told apart by turnover: a foreign secondary listing
# trades a tiny share of its company a day (JPM on Xetra: 0.00005 % of its
# value on 2026-12-22), a home listing at least _EU_MIN_TURNOVER. A company
# listed on several of these exchanges (Shell in London and Amsterdam) keeps
# its most traded listing.
EU_EXCHANGES = {    # Yahoo's exchange code: the currencies its home listings trade in
    "LSE": ("GBp", "GBP"), "GER": ("EUR",), "PAR": ("EUR",), "AMS": ("EUR",), "BRU": ("EUR",),
    "LIS": ("EUR",), "ISE": ("EUR",), "MIL": ("EUR",), "MCE": ("EUR",), "VIE": ("EUR",),
    "HEL": ("EUR",), "EBS": ("CHF",), "STO": ("SEK",), "CPH": ("DKK",), "OSL": ("NOK",),
}
EU_CURRENCIES = sorted({c for cs in EU_EXCHANGES.values() for c in cs})
# Currencies European companies report in; a listing reporting in yen or
# Canadian dollars is a foreign company's
_EU_REPORTING    = {"EUR", "GBP", "CHF", "SEK", "DKK", "NOK", "USD"}
# Average daily turnover / market cap. 3e-5 keeps closely held home listings
# (Christian Dior, Hapag-Lloyd: under 1e-4 in Dec 2026)
_EU_MIN_TURNOVER = 3e-5
_EU_FIELDS       = ("marketCap", "currency", "financialCurrency", "exchange", "shortName", "longName",
                    "earningsTimestamp", "isEarningsDateEstimate")
_COMPANY_WORDS   = re.compile(
    r"\b(plc|ag|sa|nv|se|asa|ab|as|oyj|abp|spa|sgps|kgaa|aktiengesellschaft|holding|holdings|group|"
    r"groep|the|ltd|limited|inc|corp|corporation|co|company|publ|ser|series|class|reg|registered|"
    r"bearer|vz|pref|ord|adr|ads|sponsored)\b")


def company_key(name: str | None) -> str:
    """A company's name without legal forms, share classes or punctuation, to
    match its listings: "Shell plc" on both exchanges, "Atlas Copco AB ser. A"
    and "… ser. B", "Unilever PLC" for the ADR and the London listing."""
    import unicodedata
    n = unicodedata.normalize("NFKD", (name or "").lower()).encode("ascii", "ignore").decode()
    n = re.sub(r"[^a-z0-9 ]", " ", n.replace("&", " and "))
    n = re.sub(r"\b(p l c|s a|n v|s p a|a s)\b", " ", n)
    n = _COMPANY_WORDS.sub(" ", n)
    n = re.sub(r"\b[a-z]\b", " ", n)
    return " ".join(n.split())


def major_currency(currency: str) -> str:
    """London quotes prices in pence (GBp) but market caps and statements in pounds."""
    return "GBP" if currency == "GBp" else currency


def fx_to_usd(currencies) -> dict[str, float]:
    """US dollars per unit of each currency today; "GBp" (pence) is a hundredth
    of "GBP". A currency Yahoo has no rate for is left out."""
    out = {"USD": 1.0}
    for c in sorted({major_currency(c) for c in currencies if c} - {"USD"}):
        h = _yf_call(lambda c=c: yf.Ticker(f"{c}USD=X").history(period="10d"), timeout=15, default=None)
        if h is not None and not h.empty and len(h["Close"].dropna()):
            out[c] = float(h["Close"].dropna().iloc[-1])
    if "GBP" in out:
        out["GBp"] = out["GBP"] / 100
    return out


def fx_history(src: str, dst: str) -> pd.Series | None:
    """Weekly units of dst per unit of src ("GBp": per penny), from Yahoo's FX
    quotes (most pairs start in 2003). Single weeks more than 20 % off their
    neighbours (Yahoo has a few) are dropped. None when Yahoo has no such pair."""
    scale = 0.01 if src == "GBp" else 1.0
    src = major_currency(src)
    if src == dst:
        return None
    h = get_history_weekly(f"{src}{dst}=X", start="1990-01-01")
    if h is None or h.empty or "Close" not in h:
        return None
    s = h["Close"].dropna()
    s = s[s > 0]
    if len(s) < 10:
        return None
    med = s.rolling(9, center=True, min_periods=3).median()
    s = s[(s / med - 1).abs() < 0.2]
    return s * scale


def get_europe_quotes(min_mcap: float, min_dividend_yield: float) -> dict[str, dict]:
    """Home listings on EU_EXCHANGES with a market cap of at least min_mcap US
    dollars and a forward dividend yield of at least min_dividend_yield %, as
    {ticker: _EU_FIELDS} sorted by ticker; marketCap is in US dollars, the other
    fields as Yahoo gives them. Falls back to the saved list like
    get_universe_quotes."""
    from yfinance import EquityQuery as Q
    query = Q("and", [Q("is-in", ["exchange", *EU_EXCHANGES]),
                      Q("gte", ["intradaymarketcap", min_mcap / _SCREENER_FLOOR_DIVISOR]),
                      Q("gte", ["forward_dividend_yield", min_dividend_yield])])
    key   = f"eu_{int(min_mcap)}_dy{min_dividend_yield:g}"
    label = f"Europe, ${min_mcap / 1e9:g}B, yield >= {min_dividend_yield:g} %"
    saved = _load_saved_universes().get(key, {})
    saved_quotes = saved.get("tickers", {})

    quotes: list[dict] = []
    offset, failed = 0, False
    for _ in range(_SCREENER_MAX_PAGES):
        page = _yf_call(lambda o=offset: yf.screen(query, offset=o, size=_SCREENER_PAGE,
                                                    sortField="ticker", sortAsc=True),
                        timeout=20, default=None)
        if page is None:
            failed = True
            break
        got = page.get("quotes") or []
        quotes += got
        offset += len(got)
        if not got or offset >= (page.get("total") or 0):
            break

    fresh: dict[str, dict] = {}
    if not failed and quotes:
        fx = fx_to_usd({q.get("currency") for q in quotes})
        best: dict[str, tuple] = {}
        for q in quotes:
            sym, cur = q.get("symbol") or "", q.get("currency")
            # London's and Milan's order books for foreign shares: 0R2V.L, 1AAPL.MI
            if not sym or sym[0].isdigit() or cur not in EU_EXCHANGES.get(q.get("exchange"), ()):
                continue
            if q.get("financialCurrency") not in _EU_REPORTING or major_currency(cur) not in fx:
                continue
            mc = (q.get("marketCap") or 0) * fx[major_currency(cur)]
            if mc < min_mcap:
                continue
            turnover = (q.get("averageDailyVolume3Month") or 0) * (q.get("regularMarketPrice") or 0) * fx[cur]
            if turnover < _EU_MIN_TURNOVER * mc:
                continue
            k = company_key(q.get("longName") or q.get("shortName")) or sym
            if k in best and best[k][0] >= turnover:
                continue
            out = {f: q.get(f) for f in _EU_FIELDS}
            out["marketCap"] = int(mc)
            best[k] = (turnover, sym, out)
        fresh = dict(sorted((sym, out) for _, sym, out in best.values()))

    if fresh and len(fresh) >= len(saved_quotes) / 2:
        print(f"[DP] Ticker universe {label}: {len(fresh)} home listings from Yahoo's screener "
              f"({len(quotes)} quotes)")
        _save_universe(key, fresh)
        return fresh
    why = (f"the request at offset {offset} failed" if failed
           else f"it left {len(fresh)} stocks, under half of the saved {len(saved_quotes)}")
    if saved_quotes:
        print(f"[DP] Yahoo's screener unusable ({why}); using the list saved "
              f"{saved.get('built_at', '?')} ({len(saved_quotes)} stocks, {label})")
    else:
        print(f"[DP] Yahoo's screener unusable ({why}) and no saved list ({label})")
    return saved_quotes
