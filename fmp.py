"""
fmp.py — Financial Modeling Prep API wrapper
Nadomesti yfinance + yahooquery v backend.py
"""
import os, time
import requests
import numpy as np
import pandas as pd
from datetime import date, timedelta, datetime

FMP_KEY = os.getenv("FMP_API_KEY", "")
BASE    = "https://financialmodelingprep.com/api"
_S      = requests.Session()

# ── Rate limiting (Premium: ~300 req/min) ─────────────────────────────────────
_LAST        = 0.0
_MIN_INTERVAL = 0.22   # ~272 req/min — varnostna meja pod 300

def _get(path: str, params: dict | None = None, ver: int = 3):
    global _LAST
    wait = _MIN_INTERVAL - (time.monotonic() - _LAST)
    if wait > 0:
        time.sleep(wait)
    _LAST = time.monotonic()
    try:
        r = _S.get(
            f"{BASE}/v{ver}/{path}",
            params={"apikey": FMP_KEY, **(params or {})},
            timeout=20,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"[FMP] {path}: {e}")
        return None


# ── Fundamentals cache (7-dnevni TTL) ────────────────────────────────────────
_fcache: dict = {}
_CACHE_TTL = 7 * 24 * 3600

def _cache_fresh(ticker: str) -> bool:
    e = _fcache.get(ticker)
    return e is not None and (time.time() - e["ts"]) < _CACHE_TTL

def _cache_set(ticker: str, data: dict):
    _fcache[ticker] = {"data": data, "ts": time.time()}

def _cache_get(ticker: str) -> dict | None:
    e = _fcache.get(ticker)
    return e["data"] if e else None

def clear_cache():
    """Počisti fundamentals cache (npr. po večjem tržnem premiku)."""
    _fcache.clear()


# ── Screener ──────────────────────────────────────────────────────────────────
def get_screener(
    min_mcap: int = 500_000_000,
    exchanges: str = "NYSE,NASDAQ",
    limit: int = 600,
) -> list[str]:
    """
    Vrne predfiltriran seznam US tickerjev (po tržni kapitalizaciji).
    Nadomesti branje CSV datoteke z vsemi tickerji.
    """
    data = _get("stock-screener", {
        "marketCapMoreThan":  min_mcap,
        "isActivelyTrading":  "true",
        "isEtf":              "false",
        "exchange":           exchanges,
        "country":            "US",
        "limit":              limit,
    })
    if not isinstance(data, list):
        return []
    return [s["symbol"] for s in data if isinstance(s, dict) and s.get("symbol")]


# ── Live cene (batch) ─────────────────────────────────────────────────────────
def get_quotes(tickers: list[str]) -> dict[str, float]:
    """
    Batch live cene za več tickerjev hkrati.
    Vrne {TICKER: price}. FMP podpira do ~500 simbolov na klic.
    """
    result: dict[str, float] = {}
    BATCH = 100
    for i in range(0, len(tickers), BATCH):
        batch = tickers[i:i + BATCH]
        raw = _get(f"quote/{','.join(batch)}")
        if not isinstance(raw, list):
            continue
        for q in raw:
            sym   = str(q.get("symbol", "")).upper()
            price = q.get("price")
            if sym and price is not None:
                result[sym] = float(price)
    return result

def get_quote_full(ticker: str) -> dict:
    """
    Polni quote za en ticker (price, marketCap, previousClose, changePercent).
    Nadomesti yahooquery .price za portfolio live cene.
    """
    raw = _get(f"quote/{ticker.upper()}")
    if isinstance(raw, list) and raw:
        q = raw[0]
        return {
            "price":          q.get("price"),
            "marketCap":      q.get("marketCap"),
            "previousClose":  q.get("previousClose"),
            "changePercent":  q.get("changesPercentage"),
            "regularMarketPrice": q.get("price"),   # kompatibilnost z yfinance
        }
    return {}


# ── Fundamentali (per-ticker) ─────────────────────────────────────────────────
def get_fundamentals(ticker: str, use_cache: bool = True) -> dict:
    """
    Vrne dict z imeni polj ki so kompatibilna z yfinance .info —
    minimizira spremembe v backend.py.

    3 API klici:
      1. profile/{ticker}                         → ime, sektor, opis, mcap
      2. ratios-ttm/{ticker}                      → grossMargins + pegRatio
      3. income-statement-growth/{ticker}?quarter → EPS growth + rev growth
      (+4. income-statement-growth/?annual        → fallback za EPS, samo če quarterly = None)
    """
    ticker = ticker.upper()
    if use_cache and _cache_fresh(ticker):
        return _cache_get(ticker)

    result: dict = {
        # Identiteta
        "shortName":            None,
        "longName":             None,
        "sector":               None,
        "industry":             None,
        "website":              None,
        "longBusinessSummary":  None,
        # Valuacija
        "marketCap":            None,
        "pegRatio":             None,
        # Rast
        "earningsQuarterlyGrowth": None,
        "earningsGrowth":          None,
        "revenueGrowth":           None,
        # Marže
        "grossMargins":         None,
        # FCF (bonus — na voljo za kasnejšo razširitev OGM)
        "freeCashflow":         None,
        "totalRevenue":         None,
    }

    # 1. Profile ───────────────────────────────────────────────────────────────
    p = _get(f"profile/{ticker}")
    if isinstance(p, list) and p:
        d = p[0]
        result.update({
            "shortName":           d.get("companyName"),
            "longName":            d.get("companyName"),
            "sector":              d.get("sector"),
            "industry":            d.get("industry"),
            "website":             d.get("website"),
            "longBusinessSummary": d.get("description"),
            "marketCap":           d.get("mktCap"),
        })

    # 2. Ratios TTM (gross margin + PEG) ───────────────────────────────────────
    rt = _get(f"ratios-ttm/{ticker}")
    if isinstance(rt, list) and rt:
        r = rt[0]
        gm = r.get("grossProfitMarginTTM")
        pg = r.get("priceEarningsToGrowthRatioTTM") or r.get("pegRatioTTM")
        if gm is not None:
            result["grossMargins"] = float(gm)
        if pg is not None:
            result["pegRatio"] = float(pg)

    # 3. Income Statement Growth – quarterly ───────────────────────────────────
    grq = _get(f"income-statement-growth/{ticker}", {"period": "quarter", "limit": 2})
    if isinstance(grq, list) and grq:
        g = grq[0]
        eps_q = g.get("growthEPS")
        rev   = g.get("growthRevenue")
        if eps_q is not None:
            result["earningsQuarterlyGrowth"] = float(eps_q)
        if rev is not None:
            result["revenueGrowth"] = float(rev)

    # 4. Income Statement Growth – annual (fallback za EPS) ───────────────────
    if result["earningsQuarterlyGrowth"] is None:
        gra = _get(f"income-statement-growth/{ticker}", {"period": "annual", "limit": 2})
        if isinstance(gra, list) and gra:
            eps_a = gra[0].get("growthEPS")
            if eps_a is not None:
                result["earningsGrowth"] = float(eps_a)
    else:
        # Pridobi annual EPS v vsakem primeru (za fallback v OGM)
        gra = _get(f"income-statement-growth/{ticker}", {"period": "annual", "limit": 2})
        if isinstance(gra, list) and gra:
            eps_a = gra[0].get("growthEPS")
            if eps_a is not None:
                result["earningsGrowth"] = float(eps_a)

    _cache_set(ticker, result)
    return result


# ── Price history ─────────────────────────────────────────────────────────────
def _fetch_daily_raw(ticker: str, start: str, end: str | None = None) -> pd.DataFrame:
    """Interno: FMP daily OHLCV (adjClose kot Close)."""
    params: dict = {"from": start}
    if end:
        params["to"] = end
    raw = _get(f"historical-price-full/{ticker.upper()}", params)
    if not raw or "historical" not in raw:
        return pd.DataFrame()
    hist = raw["historical"]
    if not hist:
        return pd.DataFrame()
    df = pd.DataFrame(hist)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").set_index("date")
    # adjClose = split + dividend adjusted (kot yfinance auto_adjust=True)
    close_col = "adjClose" if "adjClose" in df.columns else "close"
    df["Close"]  = pd.to_numeric(df[close_col],       errors="coerce")
    df["Open"]   = pd.to_numeric(df.get("open",   df["Close"]), errors="coerce")
    df["High"]   = pd.to_numeric(df.get("high",   df["Close"]), errors="coerce")
    df["Low"]    = pd.to_numeric(df.get("low",    df["Close"]), errors="coerce")
    df["Volume"] = pd.to_numeric(df.get("volume", 0),           errors="coerce")
    return df[["Open", "High", "Low", "Close", "Volume"]]


def get_history_weekly(ticker: str, start: str = "2010-01-01") -> pd.DataFrame:
    """
    Tedenski OHLCV (ponedeljek-sidran, ujema yfinance interval='1wk').
    FMP daily → resample na teden.
    """
    daily = _fetch_daily_raw(ticker, start)
    if daily.empty:
        return pd.DataFrame()
    weekly = (
        daily
        .resample("W-MON", closed="left", label="left")
        .agg({"Open": "first", "High": "max", "Low": "min",
              "Close": "last", "Volume": "sum"})
        .dropna(subset=["Close"])
    )
    weekly.index = weekly.index.tz_localize(None)
    return weekly


def get_history_daily(
    ticker: str,
    start: str | None = None,
    end:   str | None = None,
    period: str | None = None,
) -> pd.DataFrame:
    """
    Daily OHLCV. Podpira start/end datume ali period='5d'.
    Nadomesti yf.Ticker(t).history(period='5d', interval='1d').
    """
    if period == "5d":
        end   = end   or date.today().isoformat()
        start = start or (date.today() - timedelta(days=10)).isoformat()
    start = start or "2020-01-01"
    daily = _fetch_daily_raw(ticker, start, end)
    if not daily.empty:
        daily.index = daily.index.tz_localize(None)
    return daily


# ── Earnings calendar ─────────────────────────────────────────────────────────
def get_earnings_calendar(from_date: str, to_date: str) -> list[dict]:
    """
    Earnings calendar za dano obdobje.
    Nadomesti yfinance earnings calendar.
    """
    raw = _get("earning_calendar", {"from": from_date, "to": to_date})
    if not isinstance(raw, list):
        return []
    return [
        {
            "ticker":      e.get("symbol"),
            "company":     e.get("name"),
            "date":        e.get("date"),
            "eps_est":     e.get("epsEstimated"),
            "rev_est":     e.get("revenueEstimated"),
            "market_cap":  None,   # FMP earning_calendar ne vrne mcap
        }
        for e in raw if e.get("symbol")
    ]


# ── FCF Growth (penalizacija) ─────────────────────────────────────────────────
def get_fcf_growth(ticker: str) -> float | None:
    """
    Vrne YoY rast Free Cash Flow (kot decimal, npr. -0.25 = -25%).
    Podatek: cash-flow-statement-growth, annual, zadnji dve leti.
    Vrne None če podatek ni na voljo.
    """
    raw = _get(f"cash-flow-statement-growth/{ticker.upper()}",
               {"period": "annual", "limit": 2})
    if isinstance(raw, list) and raw:
        val = raw[0].get("growthFreeCashFlow")
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    return None


def score_fcf_growth(fcf_growth: float | None) -> float:
    """
    OGM penalizacija za negativno FCF rast.
    Aktivira se SAMO kadar je fcf_growth < 0.
    - fcf_growth >= 0   →  0 točk  (neutral, ne šteje)
    - fcf_growth = -10% → -2.5 točk
    - fcf_growth <= -20% → -5 točk  (max kazen)
    """
    if fcf_growth is None or fcf_growth >= 0:
        return 0.0
    pct = fcf_growth * 100  # decimal → %
    return float(np.interp(pct, [-20, 0], [-5, 0]))


# ── Insider Trading ───────────────────────────────────────────────────────────
def get_insider_transactions(ticker: str, days: int = 90) -> list[dict]:
    """
    Vrne insider transakcije zadnjih `days` dni.
    Upošteva samo čiste nakupe (P-Purchase) in prodaje (S-Sale).
    FMP endpoint: /v4/insider-trading?symbol=TICKER&limit=30
    """
    raw = _get("insider-trading", {"symbol": ticker.upper(), "limit": 30}, ver=4)
    if not isinstance(raw, list):
        return []

    cutoff = datetime.now().date() - timedelta(days=days)
    relevant_types = {
        "P-Purchase": "buy",
        "S-Sale":     "sell",
    }
    result = []
    for t in raw:
        tx_type_raw = t.get("transactionType", "")
        tx_type = relevant_types.get(tx_type_raw)
        if not tx_type:
            continue
        try:
            tx_date = datetime.strptime(t["transactionDate"], "%Y-%m-%d").date()
        except Exception:
            continue
        if tx_date < cutoff:
            continue
        price = t.get("price")
        shares = t.get("securitiesTransacted")
        if not price or not shares:
            continue
        result.append({
            "date":    tx_date.isoformat(),
            "type":    tx_type,           # 'buy' or 'sell'
            "price":   float(price),
            "shares":  float(shares),
            "insider": t.get("reportingName", ""),
        })
    return result


def score_insider(transactions: list[dict], current_price: float) -> tuple[float, str | None]:
    """
    OGM insider signal — aktivira se SAMO kadar obstaja relevantna transakcija.
    Vrne (score, signal_type) kjer signal_type = 'buy' | 'sell' | None.

    BUY scoring:
      |buy_price - current| = 0%   → +10 točk
      |buy_price - current| = 15%  →   0 točk  (linearno)
      > 15% razlike                →   ne šteje

    SELL scoring:
      sell_price <= current (0% ali manj)  → -10 točk
      sell_price = current + 15%           →   0 točk  (linearno)
      > 15% nad current                    →   ne šteje
    """
    if not transactions or current_price <= 0:
        return 0.0, None

    best_buy  = 0.0
    best_sell = 0.0

    for t in transactions:
        tx_price = t["price"]
        if tx_price <= 0:
            continue

        if t["type"] == "buy":
            diff_pct = abs(tx_price - current_price) / current_price * 100
            s = float(np.interp(diff_pct, [0, 15], [10, 0]))
            if s > best_buy:
                best_buy = s

        elif t["type"] == "sell":
            # pozitivno = insider prodal višje kot current (bullish po padcu)
            diff_pct = (tx_price - current_price) / current_price * 100
            if diff_pct > 15:
                continue  # prodal previsoko stran → ne šteje
            s = float(np.interp(min(diff_pct, 0), [-999, 0], [-10, -10]))
            if diff_pct > 0:
                # prodal med 0% in +15% → delna kazen
                s = float(np.interp(diff_pct, [0, 15], [-10, 0]))
            if s < best_sell:
                best_sell = s

    # Prevlada močnejši signal
    if abs(best_buy) >= abs(best_sell):
        return best_buy, ("buy" if best_buy > 0 else None)
    else:
        return best_sell, ("sell" if best_sell < 0 else None)
