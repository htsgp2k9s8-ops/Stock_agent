"""
OGM Stock Scanner — FastAPI Backend
────────────────────────────────────
Install:  pip install fastapi uvicorn[standard]
Run:      uvicorn backend:app --reload --port 8000
Docs:     http://localhost:8000/docs

Endpoints:
  GET  /                      health + cache status
  GET  /api/results           all scored stocks (sorted by OGM)
  GET  /api/stock/{ticker}    full chart + detail data for one stock
  GET  /api/sectors           sector ETF comparison
  GET  /api/scan/status       is a scan running? when last ran?
  POST /api/scan              trigger a new background scan
                              optional query param: ?date=2024-01-15
"""

from __future__ import annotations

import sys
# Windows picks a locale codepage (e.g. cp1250) for stdout when it isn't a real
# console (piped to a file, run as a service) — any print() with a Unicode
# character like an arrow then raises UnicodeEncodeError. That exception, if it
# happens inside a background task, kills the task thread silently and leaves
# _cache["scanning"] stuck at True forever (see _run_scan). Force UTF-8 so this
# class of crash can't happen regardless of console encoding.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import json
import os
import threading
import time
import json
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import yfinance as yf
import data_provider as dp
import volatility as vol
import indices
import auth
import options_ideas as ideas
import analyses
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

# ─── App setup ────────────────────────────────────────────────────────────────
app = FastAPI(title="OGM Scanner API", version="1.0.0")

# Everything needs an approved login (auth.py). The page and the API share one
# origin, so there is no CORS: the session cookie must not work from other sites.
auth.install(app)

# ─── Constants (must match A18) ───────────────────────────────────────────────
MIN_MARKET_CAP    = 20_000_000_000   # also the floor of the ticker list asked from Yahoo's screener
MEGA_CAP          = 200_000_000_000
MIN_REV_GROWTH    = 0.05
SUPER_GROWTH      = 0.50
# A Growth Radar scan in which more than this share of Yahoo calls failed
# (timeouts, errors) is incomplete, since those stocks drop out silently, so it is
# not saved. Comparing the stock count with the previous scan instead would keep
# rejecting a real drop day after day.
SCAN_MAX_FAILED_SHARE = 0.05

# Gross-margin scoring is sector-aware: default curve is calibrated for tech-like
# margins (25–65%), which structurally locks out low-margin sectors. Sectors listed
# here use their own (lo%, hi%) linear range instead — lo% → 0 pts, hi% → 10 pts (max),
# flat below lo and above hi.
GM_SECTOR_RANGES = {
    "Energy":    (10.0, 30.0),
    "Utilities": (10.0, 30.0),
}
GM_DEFAULT_BREAKS = [25, 35, 45, 55, 65]
GM_DEFAULT_POINTS = [0.0, 2.0, 5.0, 8.0, 10.0]

# Fair Price: sectors whose reported YoY revenue/EPS growth is largely commodity-price
# or capex-cycle driven, not durable demand — growth premium is dampened, not trusted
# at face value.
FAIR_PRICE_CYCLICAL_SECTORS = {"Energy", "Basic Materials", "Industrials"}

# Financial Services spans radically different margin profiles under one GICS
# label — banks (~0% "gross margin" in yfinance terms, XLF-anchored ~15x P/E) vs
# payment networks/rating agencies/index providers (~70-100% margin, real market
# P/E 25-35x). XLF's bank-heavy average anchors everyone too low; amplify the
# quality weight here so margin (which already cleanly separates the two groups)
# does more of the work instead of pricing Mastercard like a bank.
FAIR_PRICE_QUALITY_AMPLIFIED_SECTORS = {"Financial Services": 1.8}

_sector_pe_cache: dict = {}   # sector ETF trailingPE, cached per process (refreshed by restart)

CACHE_FILE        = "ogm_cache.json"
SELL_CACHE_FILE   = "sell_cache.json"
BOTTOM_CACHE_FILE = "bottom_cache.json"
DIV_CACHE_FILE    = "dividend_cache.json"

# Dividend Capture — universe filter. Yield range matches the strategy's own
# risk band (below 2% isn't worth the trade; above 10% is usually a yield trap
# or bad data, not a real capture candidate). Mcap floor is only a liquidity/
# data-quality screen (unfiltered screener results include garbage — OTC ADRs
# reporting 80,000%+ "yield" — not a growth-scanner-style quality bar).
MIN_DIV_YIELD = 2.0
MAX_DIV_YIELD = 10.0
MIN_DIV_MCAP  = 500_000_000

DIP_CACHE_FILE    = "dip_cache.json"
# Dip Capture (short-term buy-the-dip, margin-trade sizing) — a meaningfully
# higher mcap floor than Dividend Capture, since margin trading demands liquid
# names, not just "any dividend payer".
MIN_DIP_MCAP      = 5_000_000_000
# Two drop tiers, evaluated separately (a candidate matches whichever tier its
# CURRENT pullback actually falls in — historical reliability is then compared
# against that same tier, so it's apples-to-apples):
#   shallow — a quick wobble, the common case
#   deep    — a sharper multi-week pullback (e.g. ADSK: +39% off its 52w low,
#             then a 17% pullback over ~3 weeks) — still worth evaluating, just
#             scored more cautiously via its own historical base rate.
DIP_DROP_LO       = 5.0
DIP_DROP_HI       = 10.0
DIP_DEEP_LO       = 10.0
DIP_DEEP_HI       = 20.0
DIP_LOOKBACK_DAYS = 20   # widened from 10 so the deep tier's multi-week local high is actually visible
DIP_MOMENTUM_MIN  = 0.25 # alt trend path: a recent peak >=25% off the 52w low counts as "real recent strength"
DIP_MOMENTUM_WINDOW_DAYS = 60  # how far back to look for that peak (~3 months) — separate from DIP_LOOKBACK_DAYS

MCAP_CACHE_FILE   = "mcap_cache.json"
MCAP_CACHE_MAX_AGE = 7 * 24 * 3600   # 7 days
CALENDAR_MIN_MCAP  = 50_000_000_000  # $50B

RADAR_HISTORY_FILE = "growth_radar_history.json"
MAX_HISTORY_WEEKS  = 52

# ─── SEC XBRL ─────────────────────────────────────────────────────────────────
SEC_USER_AGENT  = "The Boring Million tilen.ovnicek98@gmail.com"
SEC_CIK_URL     = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL   = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
CIK_CACHE_FILE  = "sec_cik_cache.json"
CIK_CACHE_MAX_AGE = 30 * 24 * 3600  # 30 days

_cik_map: dict        = {}   # ticker (upper) → zero-padded 10-digit CIK string
_cik_map_loaded: bool = False

SECTOR_ETF_MAP = {
    "Technology":             "XLK",
    "Financial Services":     "XLF",
    "Communication Services": "XLC",
    "Consumer Cyclical":      "XLY",
    "Consumer Defensive":     "XLP",
    "Healthcare":             "XLV",
    "Energy":                 "XLE",
    "Utilities":              "XLU",
    "Real Estate":            "XLRE",
    "Basic Materials":        "XLB",
    "Industrials":            "XLI",
}

# Growth Radar "P/E vs index" column: which index a stock's trailing P/E is compared
# against. Yahoo carries no P/E for the indices themselves (^NDX/^GSPC/^DJI return
# None), so their tracking ETFs stand in — an ETF's trailingPE is its holdings'
# aggregate P/E, i.e. the index P/E.
PE_INDEX_ETF_BY_SECTOR = {"Technology": "QQQ", "Communication Services": "QQQ",
                          "Industrials": "DIA", "Energy": "DIA"}
PE_INDEX_DEFAULT_ETF   = "SPY"
PE_INDEX_LABEL         = {"QQQ": "NDX", "SPY": "SPX", "DIA": "DJIA"}

SECTOR_STOCKS: dict[str, list[str]] = {
    "Technology":             ["AAPL","MSFT","NVDA","AVGO","AMD","ORCL","ADBE","CRM","QCOM","INTC"],
    "Financial Services":     ["BRK-B","JPM","V","MA","BAC","WFC","GS","MS","AXP","BLK"],
    "Communication Services": ["GOOG","META","NFLX","DIS","CMCSA","T","VZ","TMUS","CHTR","EA"],
    "Consumer Cyclical":      ["AMZN","TSLA","HD","MCD","NKE","LOW","SBUX","TJX","BKNG","ABNB"],
    "Consumer Defensive":     ["WMT","PG","KO","PEP","COST","PM","MO","CL","GIS","KMB"],
    "Healthcare":             ["LLY","UNH","JNJ","ABT","TMO","DHR","MRK","AMGN","ISRG","SYK"],
    "Energy":                 ["XOM","CVX","COP","EOG","SLB","MPC","VLO","PSX","OXY","HES"],
    "Utilities":              ["NEE","SO","DUK","AEP","XEL","SRE","WEC","ED","EXC","PCG"],
    "Real Estate":            ["PLD","AMT","EQIX","SPG","WELL","DLR","O","CCI","PSA","SBAC"],
    "Basic Materials":        ["LIN","APD","SHW","FCX","ECL","NEM","VMC","MLM","CF","DOW"],
    "Industrials":            ["GE","CAT","UNP","RTX","LMT","HON","BA","DE","UPS","ETN"],
}

_sector_stocks_cache: dict = {}

# ─── Calendar ─────────────────────────────────────────────────────────────────

_CALENDAR_TICKERS: list[str] = [
    "AAPL","MSFT","NVDA","AMZN","META","GOOGL","TSLA","AVGO","BRK-B",
    "AMD","ORCL","ADBE","CRM","QCOM","INTC","MU","PANW","CRWD","DDOG","NET","PLTR",
    "JPM","V","MA","BAC","WFC","GS","MS","AXP","BLK","SCHW","C",
    "LLY","UNH","JNJ","ABT","TMO","MRK","AMGN","ISRG","SYK",
    "HD","MCD","NKE","SBUX","BKNG","COST","WMT","TJX","ABNB",
    "NFLX","DIS","CMCSA","SPOT","ROKU",
    "XOM","CVX","COP","SLB","MPC",
    "GE","CAT","UNP","RTX","LMT","HON","BA","DE","UPS","FDX",
    "MELI","SHOP","PYPL","COIN","HOOD","IBKR","SPGI","CME",
    "KO","PEP","PG","PM","MO","GIS",
    "PLD","AMT","EQIX","NEE","SO",
    "LIN","SHW","FCX","DOW",
    "SNPS","CDNS","TXN","AMAT","LRCX","KLAC","ADI","MRVL",
]

_TICKER_NAMES: dict[str, str] = {
    "AAPL":"Apple Inc.","MSFT":"Microsoft Corp.","NVDA":"NVIDIA Corp.",
    "AMZN":"Amazon.com Inc.","META":"Meta Platforms","GOOGL":"Alphabet Inc.",
    "TSLA":"Tesla Inc.","AVGO":"Broadcom Inc.","BRK-B":"Berkshire Hathaway",
    "AMD":"Advanced Micro Devices","ORCL":"Oracle Corp.","ADBE":"Adobe Inc.",
    "CRM":"Salesforce Inc.","QCOM":"Qualcomm Inc.","INTC":"Intel Corp.",
    "MU":"Micron Technology","PANW":"Palo Alto Networks","CRWD":"CrowdStrike",
    "DDOG":"Datadog Inc.","NET":"Cloudflare Inc.","PLTR":"Palantir Technologies",
    "JPM":"JPMorgan Chase","V":"Visa Inc.","MA":"Mastercard Inc.",
    "BAC":"Bank of America","WFC":"Wells Fargo","GS":"Goldman Sachs",
    "MS":"Morgan Stanley","AXP":"American Express","BLK":"BlackRock Inc.",
    "SCHW":"Charles Schwab","C":"Citigroup Inc.",
    "LLY":"Eli Lilly and Co.","UNH":"UnitedHealth Group","JNJ":"Johnson & Johnson",
    "ABT":"Abbott Laboratories","TMO":"Thermo Fisher Scientific","MRK":"Merck & Co.",
    "AMGN":"Amgen Inc.","ISRG":"Intuitive Surgical","SYK":"Stryker Corp.",
    "HD":"Home Depot","MCD":"McDonald's Corp.","NKE":"Nike Inc.",
    "SBUX":"Starbucks Corp.","BKNG":"Booking Holdings","COST":"Costco Wholesale",
    "WMT":"Walmart Inc.","TJX":"TJX Companies","ABNB":"Airbnb Inc.",
    "NFLX":"Netflix Inc.","DIS":"Walt Disney Co.","CMCSA":"Comcast Corp.",
    "SPOT":"Spotify Technology","ROKU":"Roku Inc.",
    "XOM":"Exxon Mobil","CVX":"Chevron Corp.","COP":"ConocoPhillips",
    "SLB":"SLB (Schlumberger)","MPC":"Marathon Petroleum",
    "GE":"GE Aerospace","CAT":"Caterpillar Inc.","UNP":"Union Pacific",
    "RTX":"RTX Corp.","LMT":"Lockheed Martin","HON":"Honeywell Intl.",
    "BA":"Boeing Co.","DE":"Deere & Co.","UPS":"United Parcel Service","FDX":"FedEx Corp.",
    "MELI":"MercadoLibre","SHOP":"Shopify Inc.","PYPL":"PayPal Holdings",
    "COIN":"Coinbase Global","HOOD":"Robinhood Markets","IBKR":"Interactive Brokers",
    "SPGI":"S&P Global Inc.","CME":"CME Group Inc.",
    "KO":"Coca-Cola Co.","PEP":"PepsiCo Inc.","PG":"Procter & Gamble",
    "PM":"Philip Morris Intl.","MO":"Altria Group","GIS":"General Mills",
    "PLD":"Prologis Inc.","AMT":"American Tower","EQIX":"Equinix Inc.",
    "NEE":"NextEra Energy","SO":"Southern Co.",
    "LIN":"Linde plc","SHW":"Sherwin-Williams","FCX":"Freeport-McMoRan","DOW":"Dow Inc.",
    "SNPS":"Synopsys Inc.","CDNS":"Cadence Design Systems","TXN":"Texas Instruments",
    "AMAT":"Applied Materials","LRCX":"Lam Research","KLAC":"KLA Corp.",
    "ADI":"Analog Devices","MRVL":"Marvell Technology",
    # Communication
    "GOOG":"Alphabet Inc.","T":"AT&T Inc.","VZ":"Verizon Comm.","TMUS":"T-Mobile US",
    "CHTR":"Charter Comm.","EA":"Electronic Arts",
    # Consumer Cyclical
    "LOW":"Lowe's Companies",
    # Consumer Defensive
    "CL":"Colgate-Palmolive","KMB":"Kimberly-Clark",
    # Healthcare
    "DHR":"Danaher Corp.",
    # Energy
    "EOG":"EOG Resources","VLO":"Valero Energy","PSX":"Phillips 66",
    "OXY":"Occidental Petroleum","HES":"Hess Corp.",
    # Utilities
    "DUK":"Duke Energy","AEP":"American Electric Power","XEL":"Xcel Energy",
    "SRE":"Sempra Energy","WEC":"WEC Energy Group","ED":"Consolidated Edison",
    "EXC":"Exelon Corp.","PCG":"PG&E Corp.",
    # Real Estate
    "SPG":"Simon Property Group","WELL":"Welltower Inc.","DLR":"Digital Realty",
    "O":"Realty Income Corp.","PSA":"Public Storage","SBAC":"SBA Comm.",
    # Basic Materials
    "APD":"Air Products & Chem.","ECL":"Ecolab Inc.","NEM":"Newmont Corp.",
    "VMC":"Vulcan Materials","MLM":"Martin Marietta","CF":"CF Industries",
    # Industrials
    "ETN":"Eaton Corp.",
}

_ECONOMIC_EVENTS: list[dict] = [
    # FOMC Rate Decisions 2026
    {"date":"2026-01-28","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-03-18","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-05-06","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-06-17","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-07-29","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-09-16","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-11-04","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    {"date":"2026-12-16","time":"20:00","name":"FOMC Rate Decision","importance":"high","category":"central_bank"},
    # CPI (US Bureau of Labor Statistics)
    {"date":"2026-01-14","time":"14:30","name":"CPI YoY — Dec 2025","importance":"high","category":"inflation"},
    {"date":"2026-02-11","time":"14:30","name":"CPI YoY — Jan 2026","importance":"high","category":"inflation"},
    {"date":"2026-03-11","time":"14:30","name":"CPI YoY — Feb 2026","importance":"high","category":"inflation"},
    {"date":"2026-04-10","time":"14:30","name":"CPI YoY — Mar 2026","importance":"high","category":"inflation"},
    {"date":"2026-05-12","time":"14:30","name":"CPI YoY — Apr 2026","importance":"high","category":"inflation"},
    {"date":"2026-06-10","time":"14:30","name":"CPI YoY — May 2026","importance":"high","category":"inflation"},
    {"date":"2026-07-15","time":"14:30","name":"CPI YoY — Jun 2026","importance":"high","category":"inflation"},
    {"date":"2026-08-12","time":"14:30","name":"CPI YoY — Jul 2026","importance":"high","category":"inflation"},
    {"date":"2026-09-10","time":"14:30","name":"CPI YoY — Aug 2026","importance":"high","category":"inflation"},
    {"date":"2026-10-14","time":"14:30","name":"CPI YoY — Sep 2026","importance":"high","category":"inflation"},
    {"date":"2026-11-12","time":"14:30","name":"CPI YoY — Oct 2026","importance":"high","category":"inflation"},
    {"date":"2026-12-10","time":"14:30","name":"CPI YoY — Nov 2026","importance":"high","category":"inflation"},
    # Non-Farm Payrolls
    {"date":"2026-01-09","time":"14:30","name":"Non-Farm Payrolls — Dec 2025","importance":"high","category":"employment"},
    {"date":"2026-02-06","time":"14:30","name":"Non-Farm Payrolls — Jan 2026","importance":"high","category":"employment"},
    {"date":"2026-03-06","time":"14:30","name":"Non-Farm Payrolls — Feb 2026","importance":"high","category":"employment"},
    {"date":"2026-04-03","time":"14:30","name":"Non-Farm Payrolls — Mar 2026","importance":"high","category":"employment"},
    {"date":"2026-05-08","time":"14:30","name":"Non-Farm Payrolls — Apr 2026","importance":"high","category":"employment"},
    {"date":"2026-06-05","time":"14:30","name":"Non-Farm Payrolls — May 2026","importance":"high","category":"employment"},
    {"date":"2026-07-09","time":"14:30","name":"Non-Farm Payrolls — Jun 2026","importance":"high","category":"employment"},
    {"date":"2026-08-07","time":"14:30","name":"Non-Farm Payrolls — Jul 2026","importance":"high","category":"employment"},
    {"date":"2026-09-04","time":"14:30","name":"Non-Farm Payrolls — Aug 2026","importance":"high","category":"employment"},
    {"date":"2026-10-02","time":"14:30","name":"Non-Farm Payrolls — Sep 2026","importance":"high","category":"employment"},
    {"date":"2026-11-06","time":"14:30","name":"Non-Farm Payrolls — Oct 2026","importance":"high","category":"employment"},
    {"date":"2026-12-04","time":"14:30","name":"Non-Farm Payrolls — Nov 2026","importance":"high","category":"employment"},
    # Core PCE (Fed preferred inflation gauge)
    {"date":"2026-01-30","time":"14:30","name":"Core PCE Price Index — Dec 2025","importance":"high","category":"inflation"},
    {"date":"2026-02-27","time":"14:30","name":"Core PCE Price Index — Jan 2026","importance":"high","category":"inflation"},
    {"date":"2026-03-27","time":"14:30","name":"Core PCE Price Index — Feb 2026","importance":"high","category":"inflation"},
    {"date":"2026-04-30","time":"14:30","name":"Core PCE Price Index — Mar 2026","importance":"high","category":"inflation"},
    {"date":"2026-05-29","time":"14:30","name":"Core PCE Price Index — Apr 2026","importance":"high","category":"inflation"},
    {"date":"2026-06-26","time":"14:30","name":"Core PCE Price Index — May 2026","importance":"high","category":"inflation"},
    {"date":"2026-07-31","time":"14:30","name":"Core PCE Price Index — Jun 2026","importance":"high","category":"inflation"},
    {"date":"2026-08-28","time":"14:30","name":"Core PCE Price Index — Jul 2026","importance":"high","category":"inflation"},
    {"date":"2026-09-25","time":"14:30","name":"Core PCE Price Index — Aug 2026","importance":"high","category":"inflation"},
    {"date":"2026-10-30","time":"14:30","name":"Core PCE Price Index — Sep 2026","importance":"high","category":"inflation"},
    {"date":"2026-11-25","time":"14:30","name":"Core PCE Price Index — Oct 2026","importance":"high","category":"inflation"},
    {"date":"2026-12-18","time":"14:30","name":"Core PCE Price Index — Nov 2026","importance":"high","category":"inflation"},
    # GDP (BEA)
    {"date":"2026-01-29","time":"14:30","name":"GDP QoQ Q4 2025 (Advance)","importance":"high","category":"gdp"},
    {"date":"2026-02-26","time":"14:30","name":"GDP QoQ Q4 2025 (Second Est.)","importance":"medium","category":"gdp"},
    {"date":"2026-03-26","time":"14:30","name":"GDP QoQ Q4 2025 (Final)","importance":"medium","category":"gdp"},
    {"date":"2026-04-29","time":"14:30","name":"GDP QoQ Q1 2026 (Advance)","importance":"high","category":"gdp"},
    {"date":"2026-05-28","time":"14:30","name":"GDP QoQ Q1 2026 (Second Est.)","importance":"medium","category":"gdp"},
    {"date":"2026-06-25","time":"14:30","name":"GDP QoQ Q1 2026 (Final)","importance":"medium","category":"gdp"},
    {"date":"2026-07-30","time":"14:30","name":"GDP QoQ Q2 2026 (Advance)","importance":"high","category":"gdp"},
    {"date":"2026-08-27","time":"14:30","name":"GDP QoQ Q2 2026 (Second Est.)","importance":"medium","category":"gdp"},
    {"date":"2026-09-24","time":"14:30","name":"GDP QoQ Q2 2026 (Final)","importance":"medium","category":"gdp"},
    {"date":"2026-10-29","time":"14:30","name":"GDP QoQ Q3 2026 (Advance)","importance":"high","category":"gdp"},
    {"date":"2026-11-24","time":"14:30","name":"GDP QoQ Q3 2026 (Second Est.)","importance":"medium","category":"gdp"},
    {"date":"2026-12-17","time":"14:30","name":"GDP QoQ Q3 2026 (Final)","importance":"medium","category":"gdp"},
]

_cal_cache: dict    = {"earnings": [], "dividends": [], "fetched_at": None}
_cal_fetching: bool = False

_mcap_cache_data: dict = {}   # ticker → raw mcap (int)
_mcap_building:  bool  = False

# ─── In-memory cache ──────────────────────────────────────────────────────────
_cache: dict = {
    "stocks":     [],   # list of scored stock summaries
    "chart_data": {},   # full per-ticker data (dates, prices, ogm history…)
    "sectors":    {},   # sector ETF metrics
    "updated_at": None,
    "scan_date":  None,
    "scanning":   False,
    "scan_error": None,
}

# ─── Daily auto-scan scheduler ────────────────────────────────────────────────
# Scheduled in New York time so the scan always runs after the NYSE close
# (16:00 ET), regardless of US/EU daylight-saving shifts. A fixed UTC time drifts
# into trading hours when US DST ends, and an intraday scan can pick up the
# previous day's close for some tickers (Yahoo's live row missing).
SCAN_TZ     = ZoneInfo("America/New_York")
SCAN_HOUR   = 16   # 16:30 ET = 22:30 in Slovenia most of the year (21:30 for ~3 weeks when US/EU DST dates differ)
SCAN_MINUTE = 30

_scheduler: dict = {
    "enabled":     True,
    "last_auto":   None,   # ISO string of last auto-run
    "next_run":    None,   # ISO string of next scheduled run
}

def _today_scan_done() -> bool:
    last = _scheduler.get("last_auto")
    if not last:
        return False
    try:
        return last[:10] == datetime.now(SCAN_TZ).strftime("%Y-%m-%d")
    except Exception:
        return False

def _next_run_time() -> datetime:
    """Next scheduled run as a tz-aware ET datetime (isoformat carries the offset,
    so the dashboard's new Date() converts it to the viewer's local time)."""
    now = datetime.now(SCAN_TZ)
    t = now.replace(hour=SCAN_HOUR, minute=SCAN_MINUTE, second=0, microsecond=0)
    if now >= t:
        t += timedelta(days=1)   # wall-clock arithmetic: stays 16:30 ET across a DST switch
    return t

def _auto_scan_and_record():
    """The daily job, one step after the other on the same thread so they never
    hit Yahoo at the same time: the growth scan, the volatility recording
    (volatility.py), the options trade ideas and their journal (options_ideas.py),
    and about weekly the indices' median P/E (indices.py). The later steps are
    skipped when Yahoo stopped an earlier one: more calls would only dig the
    block deeper."""
    _run_scan(None)
    if (_cache.get("scan_error") or "").startswith("Scan stopped"):
        print("[VOL] Skipped: Yahoo stopped the growth scan")
        return
    vol.record_day(MIN_MARKET_CAP)
    recorded = vol._state.get("last") or {}
    if (recorded.get("note") or "").startswith("stopped"):
        print("[IDEAS] Skipped: Yahoo stopped the volatility recording")
        return
    growth, sell = _signal_maps()
    ideas.run_daily(recorded.get("date"), MIN_MARKET_CAP, growth, sell)
    if ((ideas._state.get("last") or {}).get("note") or "").startswith("stopped"):
        print("[INDEX] Skipped: Yahoo stopped the trade ideas")
        return
    indices.build_pe_if_stale()


def _signal_maps() -> tuple[dict | None, dict | None]:
    """The Growth Radar ({ticker: {"status", "ogm"}}: the trade ideas go by the OGM
    score) and the Sell Radar ({ticker: status}) for the trade ideas, each only
    while its scan is recent enough to act on: the daily growth scan within 4 days
    (a weekend and a holiday), the Sell Radar, run by hand, within 7."""
    def age_days(ts):
        try:
            t = datetime.fromisoformat(str(ts).replace("Z", ""))
        except (TypeError, ValueError):
            return None
        return (datetime.utcnow() - t).total_seconds() / 86400

    g_age, s_age = age_days(_cache.get("updated_at")), age_days(_sell_cache.get("updated_at"))
    growth = ({s["ticker"]: {"status": s.get("status"), "ogm": s.get("ogm")}
               for s in _cache.get("stocks", []) if isinstance(s, dict)}
              if g_age is not None and g_age <= 4 else None)
    sell = ({s["ticker"]: s.get("status") for s in (_sell_cache.get("results") or []) if isinstance(s, dict)}
            if s_age is not None and s_age <= 7 else None)
    return growth, sell


def _scheduler_loop():
    """Background thread: checks every 60 s whether it is time to run the daily scan."""
    print(f"[SCHEDULER] Started — target {SCAN_HOUR:02d}:{SCAN_MINUTE:02d} ET (America/New_York) daily")
    _scheduler["next_run"] = _next_run_time().isoformat(timespec="seconds")

    while True:
        try:
            now = datetime.now(SCAN_TZ)
            _scheduler["next_run"] = _next_run_time().isoformat(timespec="seconds")

            is_scan_time = (now.hour == SCAN_HOUR and now.minute == SCAN_MINUTE)
            if is_scan_time and not _today_scan_done() and _scheduler["enabled"] and not _cache.get("scanning"):
                ts = now.strftime("%Y-%m-%d %H:%M ET")
                print(f"[SCHEDULER] Auto-scan firing at {ts}")
                _scheduler["last_auto"] = now.isoformat(timespec="seconds")
                threading.Thread(target=_auto_scan_and_record, daemon=True, name="auto-scan").start()

        except Exception as e:
            print(f"[SCHEDULER] Exception (continuing): {e}")

        time.sleep(60)


@app.on_event("startup")
def _load_cache():
    """Load previous scan results from disk and start the daily scheduler."""
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            _cache.update(saved)
            _cache["scanning"] = False
            before = len(_cache["stocks"])
            _cache["stocks"] = [
                s for s in _cache["stocks"]
                if s.get("rev_growth") is None or s.get("rev_growth") > 0
            ]
            removed = before - len(_cache["stocks"])
            print(f"[API] Cache loaded — {len(_cache['stocks'])} stocks (removed {removed} low-revgrowth)")
        except Exception as e:
            print(f"[API] Cache load failed: {e}")

    # Auto-scan at startup if cache is empty or older than 20 hours
    _cache_age_h = 999
    if _cache.get("updated_at"):
        try:
            _t = datetime.fromisoformat(_cache["updated_at"].replace("Z", ""))
            _cache_age_h = (datetime.utcnow() - _t).total_seconds() / 3600
        except Exception:
            pass
    if not _cache.get("stocks") or _cache_age_h > 20:
        print(f"[STARTUP] Cache empty or {_cache_age_h:.1f}h old — triggering background scan")
        threading.Thread(target=_run_scan, args=(None,), daemon=True, name="startup-scan").start()
    else:
        print(f"[STARTUP] Cache fresh ({_cache_age_h:.1f}h old) — skipping startup scan")

    # Load sell/bottom/dividend/dip cache from previous session
    _load_sell_cache()
    _load_bottom_cache()
    _load_div_cache()
    _load_dip_cache()

    # Load SEC CIK map (ticker → CIK, needed for /api/stock/{t}/financials)
    threading.Thread(target=_load_cik_map, daemon=True, name="sec-cik").start()

    # Load or build market cap cache (used to filter calendar tickers > $50B)
    if not _load_mcap_cache():
        threading.Thread(target=_build_mcap_cache_bg, daemon=True, name="mcap-build").start()

    # Start daily scheduler thread
    threading.Thread(target=_scheduler_loop, daemon=True, name="scheduler").start()


# ═══════════════════════════════════════════════════════════════════════════════
# ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/")
def serve_root():
    return FileResponse("dashboard.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate",
                                 "Pragma": "no-cache", "Expires": "0"})


@app.get("/dashboard")
def serve_dashboard():
    """Serve the dashboard HTML — works locally and via ngrok/cloud."""
    return FileResponse("dashboard.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate",
                                 "Pragma": "no-cache", "Expires": "0"})


@app.get("/logo.png")
def serve_logo():
    return FileResponse("ogm-logo-removebg-preview.png", media_type="image/png")


@app.get("/health")
def health():
    return {
        "status":         "ok",
        "stocks_cached":  len(_cache["stocks"]),
        "updated_at":     _cache["updated_at"],
        "scanning":       _cache["scanning"],
        "scan_date":      _cache["scan_date"],
    }


@app.get("/api/results")
def get_results():
    """Returns all stocks from the latest scan, sorted by OGM score."""
    return {
        "stocks":     _cache["stocks"],
        "count":      len(_cache["stocks"]),
        "updated_at": _cache["updated_at"],
        "scan_date":  _cache["scan_date"],
    }


@app.get("/api/stock/{ticker}")
def get_stock(ticker: str):
    """Full chart + OGM detail for a single ticker (from scan cache)."""
    ticker = ticker.upper()
    data = _cache["chart_data"].get(ticker)
    if not data:
        raise HTTPException(
            status_code=404,
            detail=f"{ticker} not in cache. Run /api/scan first.",
        )
    return data


@app.get("/api/analyze/{ticker}")
def analyze_stock(ticker: str):
    """On-demand full OGM diagnostic for any ticker (like A5 script). No scan needed."""
    ticker = ticker.upper()
    try:
        info = dp.get_info(ticker)

        mcap         = info.get("marketCap")
        rev_growth   = _safe(info.get("revenueGrowth"))
        gross_margin = _safe(info.get("grossMargins"))
        _eps_raw     = info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth")
        _peg_raw     = info.get("pegRatio")
        eps_growth   = _safe(_eps_raw)
        peg          = _safe(_peg_raw)

        data = dp.get_history_weekly(ticker, start="2010-01-01")
        if data is None or data.empty or len(data) < 52:
            raise HTTPException(404, f"Not enough price history for {ticker}")

        close = data["Close"].dropna()

        is_mega        = bool(mcap and mcap >= MEGA_CAP)
        is_high_margin = (gross_margin * 100) >= 50.0 and not is_mega
        if is_mega:
            # Mega-Cap: primary MA je 50w, ampak score split 50/50 med 50w in 200w MA
            ma      = close.rolling(50).mean()
            ma200_  = close.rolling(200).mean()
            ma_lbl  = "50w+200w MA (Mega-Cap)"
        else:
            ma     = close.rolling(200).mean()
            ma_lbl = "200w MA (Moat)" if is_high_margin else "200w MA"

        dist_arr = ((close - ma) / ma * 100).values
        rsi_s    = _rsi_series(close)
        rsi_arr  = rsi_s.values

        W_MA, W_RSI = 40.0, 15.0
        tocke_ma = np.zeros_like(dist_arr)
        pos, neg = dist_arr >= 0, dist_arr < 0

        if is_mega:
            # 50w MA komponenta (polovica uteži)
            W_half = W_MA / 2.0
            t50 = np.zeros_like(dist_arr)
            t50[pos] = np.interp(dist_arr[pos], [0,2,8,15],    [W_half*(32/35), W_half, W_half*(15/35), 0])
            t50[neg] = np.interp(dist_arr[neg], [-40,-15,-2,0], [W_half, W_half, W_half*(34/35), W_half*(32/35)])
            # 200w MA komponenta (druga polovica uteži)
            dist200_ = ((close - ma200_) / ma200_ * 100).fillna(0).values
            p2, n2 = dist200_ >= 0, dist200_ < 0
            t200 = np.zeros_like(dist200_)
            t200[p2] = np.interp(dist200_[p2], [0,5,20,40],    [W_half*(32/35), W_half, W_half*(15/35), 0])
            t200[n2] = np.interp(dist200_[n2], [-50,-20,-5,0],  [W_half, W_half, W_half*(34/35), W_half*(32/35)])
            tocke_ma = t50 + t200
        elif is_high_margin:
            tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],    [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
            tocke_ma[neg] = np.interp(dist_arr[neg], [-35,-20,-15,-5,0], [0, 35, 40, 38, W_MA*(33/35)])
        else:
            tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],  [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
            tocke_ma[neg] = np.interp(dist_arr[neg], [-20,-10,-5,0],   [0, W_MA*(12/35), W_MA*(25/35), W_MA*(33/35)])

        tocke_rsi    = np.interp(rsi_arr, [10,25,45,55,70,80], [0, W_RSI*0.4, W_RSI, W_RSI, W_RSI*0.2, 0])
        eps_pct      = eps_growth * 100
        peg_val      = peg if peg > 0 else 2.0
        gm_pct       = gross_margin * 100
        t_eps        = float(np.interp(eps_pct,  [0.0, 8.0, 16.5, 22.0, 30.0], [0.0, 5.0, 14.0, 20.0, 20.0]))
        t_peg        = float(np.interp(peg_val,  [0.4, 0.8,  1.2,  1.6,  2.0], [15.0, 13.0, 10.0,  5.0,  0.0]))
        t_mar        = _score_gross_margin(gm_pct, info.get("sector"))
        base         = min(45.0, t_eps + t_peg + t_mar)
        ogm_arr      = np.clip(tocke_ma + tocke_rsi + base, 0, 100)
        ogm_now      = float(ogm_arr[-1])
        price_now    = float(close.iloc[-1])
        dist_now     = float(dist_arr[-1])
        dist200_now  = float(((close - ma200_) / ma200_ * 100).iloc[-1]) if is_mega else None

        # Signal history (OGM >= 80, min 26w apart)
        signals, last_sig = [], -999
        dates_str = [d.strftime("%Y-%m-%d") for d in close.index]
        for i in range(len(ogm_arr)):
            if ogm_arr[i] >= 80.0 and (i - last_sig) > 26 and i + 52 < len(close):
                p0       = float(close.iloc[i])
                max_12m  = float(close.iloc[i:i+52].max())
                min_12m  = float(close.iloc[i:i+52].min())
                signals.append({
                    "date":         dates_str[i],
                    "price":        round(p0, 2),
                    "ogm":          round(float(ogm_arr[i]), 1),
                    "max_price_12m":round(max_12m, 2),
                    "min_price_12m":round(min_12m, 2),
                    "max_return":   round((max_12m - p0) / p0 * 100, 1),
                    "max_loss":     round((min_12m - p0) / p0 * 100, 1),
                })
                last_sig = i

        filter_issues = []
        if not mcap or mcap < MIN_MARKET_CAP:
            filter_issues.append(f"Market cap too small ({_fmt_mcap(mcap)} < $20B)")
        if rev_growth < MIN_REV_GROWTH:
            filter_issues.append(f"Revenue growth too low ({rev_growth*100:.1f}% < 5%)")
        if ogm_now < 65.0:
            filter_issues.append(f"OGM score too low ({ogm_now:.1f} < 65)")

        # ── Extended chart data (full history) ───────────────────────────
        N = len(close)   # full history for all tabs
        ma50  = close.rolling(50).mean()
        ma50_vals  = [round(v, 2) if not np.isnan(v) else None for v in ma50.values]
        ma_vals    = [round(v, 2) if not np.isnan(v) else None for v in ma.values]
        ma200_vals = ([round(v, 2) if not np.isnan(v) else None for v in ma200_.values]
                      if is_mega else None)

        # Volume (green = up day, red = down day)
        raw_vol  = data["Volume"].reindex(close.index).fillna(0) if "Volume" in data.columns else pd.Series(0, index=close.index)
        close_shift = close.shift(1)
        vol_buy  = [int(v) if float(close.iloc[i]) >= float(close_shift.iloc[i]) else 0 for i, v in enumerate(raw_vol)]
        vol_sell = [int(v) if float(close.iloc[i]) <  float(close_shift.iloc[i]) else 0 for i, v in enumerate(raw_vol)]

        # 1M / YTD / 3Y returns
        donos_1m  = (price_now / float(close.iloc[-5])  - 1) * 100 if len(close) >= 5  else 0.0
        donos_ytd_val = 0.0
        ytd_idx = close.index[close.index.year == datetime.now().year]
        if len(ytd_idx) > 0:
            donos_ytd_val = (price_now / float(close.loc[ytd_idx[0]]) - 1) * 100
        donos_3y_val = (price_now / float(close.iloc[-157]) - 1) * 100 if len(close) >= 157 else None

        # Annual returns
        annual_returns = {}
        for yr in sorted(set(close.index.year)):
            yr_d = close[close.index.year == yr]
            if len(yr_d) >= 4:
                annual_returns[str(yr)] = round((float(yr_d.iloc[-1]) / float(yr_d.iloc[0]) - 1) * 100, 1)

        # Monthly seasonality — average per month AND full year×month matrix
        monthly_avg:    dict = {}
        monthly_matrix: dict = {}
        _month_rets: dict[int, list] = {m: [] for m in range(1, 13)}

        for yr in sorted(set(close.index.year)):
            monthly_matrix[str(yr)] = {}
            for mon in range(1, 13):
                m_data = close[(close.index.year == yr) & (close.index.month == mon)]
                pm     = (mon - 1) if mon > 1 else 12
                py     = yr if mon > 1 else yr - 1
                p_data = close[(close.index.year == py) & (close.index.month == pm)]
                if len(m_data) >= 1 and len(p_data) >= 1:
                    ret = (float(m_data.iloc[-1]) / float(p_data.iloc[-1]) - 1) * 100
                    monthly_matrix[str(yr)][str(mon)] = round(ret, 1)
                    _month_rets[mon].append(ret)

        for mon in range(1, 13):
            if _month_rets[mon]:
                monthly_avg[str(mon)] = round(sum(_month_rets[mon]) / len(_month_rets[mon]), 1)

        # Fundamentals
        def _pct(v): return round(_safe(v) * 100, 1)
        cf = dp.get_cashflow_ttm(ticker)   # not info["freeCashflow"]: that is levered FCF
        fundamentals = {
            "pe_trailing":  round(_safe(info.get("trailingPE")), 2),
            "pe_forward":   round(_safe(info.get("forwardPE")), 2),
            "pb":           round(_safe(info.get("priceToBook")), 2),
            "ps":           round(_safe(info.get("priceToSalesTrailing12Months")), 2),
            "ev_ebitda":    round(_safe(info.get("enterpriseToEbitda")), 2),
            "debt_equity":  round(_safe(info.get("debtToEquity")), 2),
            "roe":          _pct(info.get("returnOnEquity")),
            "roa":          _pct(info.get("returnOnAssets")),
            "op_margin":    _pct(info.get("operatingMargins")),
            "net_margin":   _pct(info.get("profitMargins")),
            "gross_margin": _pct(info.get("grossMargins")),
            "div_yield":    round(_safe(info.get("dividendYield")) * 100, 2),
            "div_rate":     round(_safe(info.get("dividendRate")), 2),
            "beta":         round(_safe(info.get("beta")), 2),
            "eps":          round(_safe(info.get("trailingEps")), 2),
            "eps_fwd":      round(_safe(info.get("forwardEps")), 2),
            "revenue":      info.get("totalRevenue"),
            "net_income":   info.get("netIncomeToCommon"),
            "fcf":          cf.get("fcf"),
            "employees":    info.get("fullTimeEmployees"),
            "description":  (info.get("longBusinessSummary") or "")[:600],
            "website":      info.get("website", ""),
            "industry":     info.get("industry", ""),
            "country":      info.get("country", ""),
        }

        # Quality & discount (table under the OGM breakdown): analyst EPS revisions,
        # cash/debt quality, distance from the 52-week high. Raw values only — the
        # dashboard applies the thresholds; none of this feeds the OGM score.
        trend  = dp.get_eps_trend(ticker)
        fcf    = cf.get("fcf")
        ni     = cf.get("net_income")
        debt   = _safe(info.get("totalDebt"), None)
        cash   = _safe(info.get("totalCash"), None)
        ebitda = _safe(info.get("ebitda"), None)
        roe    = _safe(info.get("returnOnEquity"), None)
        op_m   = _safe(info.get("operatingMargins"), None)
        hi_wk  = (data["High"] if "High" in data.columns else data["Close"]).dropna().iloc[-52:]
        # Yahoo's own 52-week high is unadjusted, the weekly history is dividend-adjusted
        # (auto_adjust), so prefer Yahoo's: it matches what brokers and Yahoo show
        high_52w = _safe(info.get("fiftyTwoWeekHigh"), None) or float(hi_wk.max())
        quality = {
            "eps_fy1":         _eps_revision_stats(trend, "+1y"),
            "eps_fy0":         _eps_revision_stats(trend, "0y"),
            "fcf_to_ni":       round(fcf / ni * 100) if fcf is not None and ni and ni > 0 else None,
            "net_debt_ebitda": (round((debt - cash) / ebitda, 2)
                                if debt is not None and cash is not None and ebitda and ebitda > 0 else None),
            "roe":             round(roe * 100, 1) if roe is not None else None,
            "op_margin":       round(op_m * 100, 1) if op_m is not None else None,
            "high_52w":        round(high_52w, 2),
            "high_weeks_ago":  int(len(hi_wk) - 1 - hi_wk.values.argmax()),
            "from_high":       round(min(0.0, (price_now / high_52w - 1) * 100), 1),
        }

        # Fair-value lines on the price chart: an extra, so it must never break the view
        try:
            fair = _fair_value_lines(ticker, dates_str, info, trend)
        except Exception as e:
            print(f"[FAIR] {ticker}: {e}")
            fair = None

        return {
            "ticker":         ticker,
            "ime":            info.get("shortName") or ticker,
            "sektor":         info.get("sector", "N/A"),
            "mcap":           _fmt_mcap(mcap),
            "cena":           round(price_now, 2),
            "target_price":   round(_safe(info.get("targetMeanPrice")), 2),
            "ogm":            round(ogm_now, 1),
            "dist_ma":        round(dist_now, 1),
            "dist_ma200":     round(dist200_now, 1) if dist200_now is not None else None,
            "ma_type":        ma_lbl,
            "rev_growth":     round(rev_growth * 100, 1),
            "donos_1m":       round(donos_1m, 1),
            "donos_ytd":      round(donos_ytd_val, 1),
            "donos_3y":       round(donos_3y_val, 1) if donos_3y_val is not None else None,
            "rsi":            round(float(rsi_arr[-1]), 1),
            "passes_filters": len(filter_issues) == 0,
            "filter_issues":  filter_issues,
            "components": {
                "eps_pct":    round(_eps_raw * 100, 1) if _eps_raw is not None else None,
                "eps_score":  round(t_eps, 1),
                "peg_val":    round(_peg_raw, 2) if _peg_raw is not None and _peg_raw > 0 else None,
                "peg_score":  round(t_peg, 1),
                "margin_pct": round(gm_pct, 1),    "margin_score": round(t_mar, 1),
                "rsi":        round(float(rsi_arr[-1]), 1), "rsi_score": round(float(tocke_rsi[-1]), 1),
                "ma_dist":    round(dist_now, 1),  "ma_score":     round(float(tocke_ma[-1]), 1),
                "ma_dist200": round(dist200_now, 1) if dist200_now is not None else None,
                "fund_total": round(base, 1),       "total":        round(ogm_now, 1),
                "ma_type":    ma_lbl,
            },
            "fundamentals":   fundamentals,
            "quality":        quality,
            "fair":           fair,
            "signals":        signals,
            "annual_returns":  annual_returns,
            "monthly_avg":     monthly_avg,
            "monthly_matrix":  monthly_matrix,
            "chart": {
                "dates":    dates_str,
                "prices":   [round(float(v), 2) if not np.isnan(v) else None for v in close.values],
                "ogm":      [round(float(v), 1) if not np.isnan(v) else None for v in ogm_arr],
                "ma":       ma_vals,
                "ma50":     ma50_vals,
                "ma200":    ma200_vals,
                "vol_buy":  vol_buy,
                "vol_sell": vol_sell,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/stock/{ticker}/financials")
def get_stock_financials(ticker: str):
    """Quarterly financial results from SEC XBRL. Estimates placeholder (FMP later)."""
    import urllib.request as _ur
    ticker = ticker.upper()
    if not _cik_map_loaded:
        raise HTTPException(503, "SEC CIK map not loaded yet — retry in a moment")
    cik = _cik_map.get(ticker)
    if not cik:
        raise HTTPException(404, f"CIK not found for {ticker} — may not be SEC-listed")
    url = SEC_FACTS_URL.format(cik=cik)
    try:
        req = _ur.Request(url, headers={"User-Agent": SEC_USER_AGENT})
        with _ur.urlopen(req, timeout=30) as r:
            facts = json.loads(r.read())
    except Exception as e:
        raise HTTPException(503, f"SEC fetch error: {e}")

    # ── Income Statement ──────────────────────────────────────
    revs  = _sec_quarters(facts, _REV_TAGS)
    epss  = _sec_quarters(facts, _EPS_TAGS)
    nis   = _sec_quarters(facts, _NI_TAGS)
    ops   = _sec_quarters(facts, _OI_TAGS)
    gps   = _sec_quarters(facts, _GP_TAGS)
    rds   = _sec_quarters(facts, _RD_TAGS)
    sgas  = _sec_quarters(facts, _SGA_TAGS)
    # ── Cash Flow ─────────────────────────────────────────────
    ocfs  = _sec_quarters(facts, _OCF_TAGS)
    cxs   = _sec_quarters(facts, _CAPEX_TAGS)
    das   = _sec_quarters(facts, _DA_TAGS)
    # ── Balance Sheet ─────────────────────────────────────────
    cashs = _sec_quarters(facts, _CASH_TAGS)
    dlts  = _sec_quarters(facts, _DEBT_LT_TAGS)
    dsts  = _sec_quarters(facts, _DEBT_ST_TAGS)
    eqs   = _sec_quarters(facts, _EQUITY_TAGS)
    asss  = _sec_quarters(facts, _ASSETS_TAGS)
    shrs  = _sec_quarters(facts, _SHARES_TAGS)

    def _m(lst): return {v["end"]: v for v in lst}
    rev_map  = _m(revs);  eps_map = _m(epss); ni_map  = _m(nis)
    op_map   = _m(ops);   gp_map  = _m(gps);  rd_map  = _m(rds)
    sga_map  = _m(sgas);  ocf_map = _m(ocfs); cx_map  = _m(cxs)
    da_map   = _m(das);   cash_map= _m(cashs);dlt_map = _m(dlts)
    dst_map  = _m(dsts);  eq_map  = _m(eqs);  ass_map = _m(asss)
    shr_map  = _m(shrs)

    all_dates = sorted(set(rev_map) | set(eps_map) | set(ni_map), reverse=True)[:12]

    quarters = []
    for d in all_dates:
        rv  = _nearest_val(rev_map, d)     or {}
        ev  = _nearest_val(eps_map, d)    or {}
        nv  = _nearest_val(ni_map, d)     or {}
        ov  = _nearest_val(op_map, d)     or {}
        gv  = _nearest_val(gp_map, d)     or {}
        rdv = _nearest_val(rd_map, d)     or {}
        sv  = _nearest_val(sga_map, d)    or {}
        ocv = _nearest_val(ocf_map, d)    or {}
        cxv = _nearest_val(cx_map, d)     or {}
        dav = _nearest_val(da_map, d)     or {}
        # Balance sheet: instant dates often ±1 day from period end
        chv = _nearest_val(cash_map, d)   or {}
        dlv = _nearest_val(dlt_map, d)    or {}
        dsv = _nearest_val(dst_map, d)    or {}
        eqv = _nearest_val(eq_map, d)     or {}
        asv = _nearest_val(ass_map, d)    or {}
        shv = _nearest_val(shr_map, d)    or {}

        fp   = rv.get("fp") or ev.get("fp") or nv.get("fp") or ""
        form = rv.get("form") or ev.get("form") or nv.get("form") or ""

        ocf   = ocv.get("val")
        capex_raw = cxv.get("val")
        capex = abs(capex_raw) if capex_raw is not None else None
        fcf   = (ocf - capex) if (ocf is not None and capex is not None) else None

        debt_lt = dlv.get("val")
        debt_st = dsv.get("val")
        total_debt = ((debt_lt or 0) + (debt_st or 0)) if (debt_lt is not None or debt_st is not None) else None
        cash   = chv.get("val")
        net_debt = (total_debt - cash) if (total_debt is not None and cash is not None) else None

        quarters.append({
            "end_date":      d,
            "fiscal_period": fp,
            "form":          form,
            # Income Statement
            "revenue":       rv.get("val"),
            "gross_profit":  gv.get("val"),
            "op_income":     ov.get("val"),
            "net_income":    nv.get("val"),
            "eps":           ev.get("val"),
            "rd_expense":    rdv.get("val"),
            "sga_expense":   sv.get("val"),
            # Cash Flow
            "op_cash_flow":  ocf,
            "capex":         capex,
            "fcf":           fcf,
            "da":            dav.get("val"),
            # Balance Sheet
            "cash":          cash,
            "debt_lt":       debt_lt,
            "debt_st":       debt_st,
            "total_debt":    total_debt,
            "net_debt":      net_debt,
            "equity":        eqv.get("val"),
            "total_assets":  asv.get("val"),
            "shares":        shv.get("val"),
            # FMP placeholders
            "revenue_est":   None,
            "eps_est":       None,
            "surprise_pct":  None,
        })

    return {"ticker": ticker, "cik": cik, "quarters": quarters}


@app.get("/api/portfolio/chart")
def portfolio_chart(request: Request = None):
    """Portfolio performance curve vs S&P 500 & NASDAQ 100 plus allocation breakdown
    (read-only users: as an index and in %, no money)."""
    if not os.path.exists(PORTFOLIO_FILE):
        raise HTTPException(404, "No portfolio found")
    with open(PORTFOLIO_FILE, encoding="utf-8") as f:
        p = json.load(f)

    positions     = p.get("positions", {})
    closed        = p.get("closed_positions", [])
    starting_cash = float(p.get("starting_cash", 50000))

    # Build sorted transaction log
    txns: list[dict] = []
    for tkr, lots in positions.items():
        for lot in lots:
            txns.append({"date": lot["open_date"], "type": "buy",  "ticker": tkr,
                         "shares": lot["shares"],  "cash_delta": -lot["invested"]})
    for c in closed:
        txns.append({"date": c["buy_date"],  "type": "buy",  "ticker": c["ticker"],
                     "shares": c["shares"],  "cash_delta": -c["invested"]})
        txns.append({"date": c["sell_date"], "type": "sell", "ticker": c["ticker"],
                     "shares": c["shares"],  "cash_delta":  c["proceeds"]})
    txns.sort(key=lambda x: x["date"])

    if not txns:
        raise HTTPException(404, "No transactions found")

    start_date = txns[0]["date"]
    tkr_set    = list(set([t["ticker"] for t in txns] + ["SPY", "QQQ"]))

    hist: dict = dp.get_history_weekly_batch(tkr_set, start_date)

    if "SPY" not in hist:
        raise HTTPException(500, "Cannot download SPY benchmark data")

    idx       = hist["SPY"].index
    dates_str = [d.strftime("%Y-%m-%d") for d in idx]

    # Replay transactions to build weekly portfolio value
    open_sh: dict[str, float] = {}
    cash    = starting_cash
    txn_i   = 0
    port_vals: list[float] = []

    for dt, ds in zip(idx, dates_str):
        while txn_i < len(txns) and txns[txn_i]["date"] <= ds:
            t = txns[txn_i]
            open_sh[t["ticker"]] = open_sh.get(t["ticker"], 0.0) + (
                t["shares"] if t["type"] == "buy" else -t["shares"])
            cash += t["cash_delta"]
            txn_i += 1
        val = cash
        for tkr, sh in open_sh.items():
            if sh <= 0 or tkr not in hist: continue
            s    = hist[tkr]
            mask = s.index <= dt
            if mask.any():
                val += sh * float(s[mask].iloc[-1])
        port_vals.append(round(val, 2))

    # Correct simulation cash discrepancy — unrecorded transactions cause
    # simulated cash to diverge from actual JSON cash, inflating historical values.
    # Apply the difference to all data points from the last known transaction onwards.
    _actual_cash = float(p.get("cash", 0))
    _cash_corr   = _actual_cash - cash          # negative when simulation overstates cash
    _last_txn_dt = txns[-1]["date"] if txns else None
    if _last_txn_dt and abs(_cash_corr) > 50:
        for _i, _ds in enumerate(dates_str):
            if _ds >= _last_txn_dt:
                port_vals[_i] = round(port_vals[_i] + _cash_corr, 2)

    # Benchmarks normalised to starting_cash
    spy_s    = float(hist["SPY"].iloc[0])
    spy_vals = [round(starting_cash * float(v) / spy_s, 2)
                for v in hist["SPY"].reindex(idx, method="ffill").values]
    qqq_vals: list[float] = []
    if "QQQ" in hist:
        qqq_r = hist["QQQ"].reindex(idx, method="ffill")
        qqq_s = float(qqq_r.iloc[0])
        qqq_vals = [round(starting_cash * float(v) / qqq_s, 2) for v in qqq_r.values]

    # Allocation (current market value per position)
    alloc: dict[str, float] = {}
    for tkr, lots in positions.items():
        sh = sum(l["shares"] for l in lots)
        if sh > 0 and tkr in hist:
            alloc[tkr] = round(sh * float(hist[tkr].iloc[-1]), 2)
    if float(p.get("cash", 0)) > 0:
        alloc["Gotovina"] = round(float(p["cash"]), 2)

    # Compute live portfolio value for today (live prices > weekly bar close)
    today_str = date.today().isoformat()
    all_pos_tkrs = list(positions.keys())
    try:
        live_px = dp.get_live_prices_batch(all_pos_tkrs) if all_pos_tkrs else {}
    except Exception:
        live_px = {}

    _live_val = float(p.get("cash", 0))
    for tkr, lots in positions.items():
        sh = sum(l["shares"] for l in lots)
        if sh <= 0:
            continue
        px = live_px.get(tkr) or (float(hist[tkr].iloc[-1]) if tkr in hist else None)
        if px:
            _live_val += sh * float(px)
    _live_val = round(_live_val, 2)

    # Ensure today is the last data point so period calculations are relative to NOW
    if dates_str and dates_str[-1] < today_str:
        dates_str.append(today_str)
        port_vals.append(_live_val)
        spy_vals.append(spy_vals[-1])   # carry forward (no intraday benchmark)
        qqq_vals.append(qqq_vals[-1])
    elif port_vals:
        port_vals[-1] = _live_val       # update last point with live prices

    if not _is_admin(request):
        # read-only: the curves as an index (start = 100), the allocation in % of the total
        def ix(vals):
            return [round(v / starting_cash * 100, 2) for v in vals] if starting_cash else vals
        total = sum(alloc.values())
        return {"dates": dates_str, "portfolio": ix(port_vals), "spy": ix(spy_vals), "qqq": ix(qqq_vals),
                "starting_cash": None, "index": True,
                "allocation": {k: round(v / total * 100, 1) for k, v in alloc.items()} if total else {}}
    return {
        "dates":         dates_str,
        "portfolio":     port_vals,
        "spy":           spy_vals,
        "qqq":           qqq_vals,
        "starting_cash": starting_cash,
        "allocation":    alloc,
    }


@app.get("/api/sectors")
def get_sectors():
    """Sector ETF performance comparison."""
    if not _cache["sectors"]:
        _cache["sectors"] = _fetch_sectors()
    return {"sectors": _cache["sectors"], "updated_at": _cache.get("updated_at")}


@app.get("/api/sectors/{sector_name}/stocks")
def get_sector_stocks(sector_name: str):
    """Top stocks for a given sector with performance data."""
    if sector_name not in _sector_stocks_cache:
        _sector_stocks_cache[sector_name] = _fetch_sector_stocks(sector_name)
    return {"sector": sector_name, "stocks": _sector_stocks_cache[sector_name]}


# ─── Calendar helpers & fetch ─────────────────────────────────────────────────

def _safe_float_cal(v) -> float | None:
    try:
        return round(float(v), 2) if v is not None else None
    except Exception:
        return None


def _fmt_ts(d) -> str | None:
    if d is None:
        return None
    try:
        s = d.strftime("%Y-%m-%d")
    except Exception:
        s = str(d)
        if len(s) < 10:
            return None
        s = s[:10]
    # yfinance sometimes returns weekend dates due to timezone shifts — snap to nearest weekday
    try:
        dt = date.fromisoformat(s)
        wd = dt.weekday()  # 5=Sat, 6=Sun
        if wd == 5:        # Saturday → Friday
            dt -= timedelta(days=1)
        elif wd == 6:      # Sunday → Monday
            dt += timedelta(days=1)
        return dt.isoformat()
    except Exception:
        return s


def _load_cik_map():
    global _cik_map, _cik_map_loaded
    import urllib.request as _ur
    p = Path(CIK_CACHE_FILE)
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if time.time() - d.get("built_at", 0) < CIK_CACHE_MAX_AGE:
                _cik_map = d.get("ciks", {})
                _cik_map_loaded = True
                print(f"[SEC] CIK map loaded: {len(_cik_map)} tickers")
                return
        except Exception:
            pass
    try:
        req = _ur.Request(SEC_CIK_URL, headers={"User-Agent": SEC_USER_AGENT})
        with _ur.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        _cik_map = {
            v["ticker"].upper(): str(v["cik_str"]).zfill(10)
            for v in data.values()
            if v.get("ticker") and v.get("cik_str")
        }
        _cik_map_loaded = True
        p.write_text(json.dumps({"built_at": time.time(), "ciks": _cik_map}, ensure_ascii=False), encoding="utf-8")
        print(f"[SEC] CIK map fetched & saved: {len(_cik_map)} tickers")
    except Exception as e:
        print(f"[SEC] CIK map error: {e}")


_REV_TAGS = [
    "Revenues",
    "Revenue",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "SalesRevenueServicesNet",
    "TotalRevenues",
    "NetRevenues",
]
_EPS_TAGS    = ["EarningsPerShareDiluted", "EarningsPerShareBasic"]
_NI_TAGS     = ["NetIncomeLoss", "ProfitLoss"]
_OI_TAGS     = ["OperatingIncomeLoss"]
_GP_TAGS     = ["GrossProfit"]
_RD_TAGS     = [
    "ResearchAndDevelopmentExpense",
    "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
]
_SGA_TAGS    = [
    "SellingGeneralAndAdministrativeExpense",
    "GeneralAndAdministrativeExpense",
]
_OCF_TAGS    = [
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByOperatingActivities",
]
_CAPEX_TAGS  = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsForCapitalExpenditures",
    "CapitalExpenditures",
    "PurchasesOfPropertyAndEquipment",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "PaymentsForProceedsFromProductiveAssets",
]
_DA_TAGS     = [
    "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortization",
    "Depreciation",
]
_CASH_TAGS   = [
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsAndShortTermInvestments",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
]
_DEBT_LT_TAGS = [
    "LongTermDebt",
    "LongTermDebtAndCapitalLeaseObligation",
    "LongTermNotesPayable",
]
_DEBT_ST_TAGS = [
    "DebtCurrent",
    "ShortTermBorrowings",
    "LongTermDebtCurrent",
]
_EQUITY_TAGS = [
    "StockholdersEquity",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
]
_ASSETS_TAGS  = ["Assets"]
_SHARES_TAGS  = [
    "CommonStockSharesOutstanding",
    "CommonStockSharesIssued",
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "WeightedAverageNumberOfSharesOutstandingDiluted",
    "WeightedAverageNumberOfDilutedSharesOutstanding",
]


def _nearest_val(m: dict, d: str, window: int = 10):
    """Return map value for date d, or nearest entry within ±window days."""
    if d in m:
        return m[d]
    from datetime import date as _dt
    try:
        target = _dt.fromisoformat(d)
        best, best_delta = None, window + 1
        for k, v in m.items():
            try:
                delta = abs((_dt.fromisoformat(k) - target).days)
                if delta < best_delta:
                    best_delta, best = delta, v
            except Exception:
                pass
        return best
    except Exception:
        return None


def _sec_quarters(facts: dict, tags: list, n: int = 12) -> list:
    """Extract last n quarterly actuals for the first matching tag."""
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    for tag in tags:
        if tag not in us_gaap:
            continue
        units = us_gaap[tag].get("units", {})
        vals = units.get("USD") or units.get("USD/shares") or units.get("pure") or units.get("shares") or []
        # Keep only quarterly/annual filings
        quarterly = [v for v in vals if v.get("form") in ("10-Q", "10-K") and v.get("end")]
        # Deduplicate by end date:
        # - higher accn wins (most recent amendment)
        # - within same accn + end: prefer LARGEST start (shortest period = quarterly not YTD)
        # - within same accn + end + start: prefer LARGEST val (total > segment, e.g. MSFT)
        seen: dict = {}
        for v in sorted(quarterly, key=lambda x: (x.get("accn", ""), x.get("start", ""), x.get("val") or 0)):
            seen[v["end"]] = v
        result = sorted(seen.values(), key=lambda x: x["end"], reverse=True)[:n]
        if result:
            return result
    return []


# ─── Fair-value lines (stock chart, FAST Graphs style) ────────────────────────
# The 200-week MA compares the price only with past prices, so it lags badly when
# the business grows faster than the price (MU, Nov 2026: 195 % above its MA while
# its P/E fell from ~31 to ~10). These lines compare the price with the business.
FAIR_YEARS        = 10          # "normal" P/E and P/S = median over this many years
FAIR_MIN_QUARTERS = 12          # ≥ 3 years of TTM data, else no line
FAIR_SEC_TTL      = 12 * 3600   # SEC facts change only with new filings
_DIL_SHARES_TAGS  = ["WeightedAverageNumberOfDilutedSharesOutstanding",
                     "WeightedAverageNumberOfSharesOutstandingBasic"]
_fair_sec_cache: dict = {}      # ticker → (fetched_at, facts or None)


def _sec_periods(gaap: dict, tags: list, unit: str) -> dict:
    """{(start, end): (val, filed)} of one duration concept from 10-Q/10-K facts.
    Tags merge in priority order (companies switch tags, e.g. SalesRevenueNet →
    RevenueFromContract… with ASC 606). Per period the latest filing wins
    (restated, split-adjusted comparatives), then the larger value (a total over
    a segment, as in _sec_quarters)."""
    out: dict = {}
    for tag in tags:
        best: dict = {}
        for v in gaap.get(tag, {}).get("units", {}).get(unit, []):
            if not v.get("start") or not str(v.get("form", "")).startswith(("10-Q", "10-K")):
                continue
            k = (v["start"], v["end"])
            if k not in best or (v["filed"], v["val"]) > (best[k][1], best[k][0]):
                best[k] = (v["val"], v["filed"])
        for k, val in best.items():
            out.setdefault(k, val)
    return out


def _fair_sec_facts(ticker: str) -> dict | None:
    """Revenue, diluted EPS and diluted share facts from SEC XBRL, cached for
    FAIR_SEC_TTL. None for companies without us-gaap filings (foreign issuers
    file IFRS 20-Fs)."""
    if not _cik_map_loaded:
        return None                 # still starting up: don't cache a false "no data"
    hit = _fair_sec_cache.get(ticker)
    if hit and time.time() - hit[0] < FAIR_SEC_TTL:
        return hit[1]
    facts = None
    cik = _cik_map.get(ticker)
    if cik:
        import urllib.request as _ur
        try:
            req = _ur.Request(SEC_FACTS_URL.format(cik=cik), headers={"User-Agent": SEC_USER_AGENT})
            with _ur.urlopen(req, timeout=30) as r:
                gaap = json.loads(r.read()).get("facts", {}).get("us-gaap", {})
        except Exception as e:
            if getattr(e, "code", None) != 404:   # 404 = no XBRL facts (ETFs, trusts)
                print(f"[FAIR] SEC {ticker}: {e}")
                return None         # network error: try again next time
            gaap = {}
        facts = {"rev":    _sec_periods(gaap, _REV_TAGS, "USD"),
                 "eps":    _sec_periods(gaap, _EPS_TAGS, "USD/shares"),
                 "shares": _sec_periods(gaap, _DIL_SHARES_TAGS, "shares")}
        if not all(facts.values()):
            facts = None
    _fair_sec_cache[ticker] = (time.time(), facts)
    return facts


def _sec_quarterly(facts: dict, scale, additive: bool = True) -> pd.Series:
    """3-month values by period end. 10-Ks rarely file Q4 on its own, so Q4 =
    fiscal year − 9-month YTD (or − Q1..Q3); share counts aren't additive, so
    there the annual average stands in. scale(filed) undoes later splits."""
    q, fy, nine = {}, [], {}
    for (s, e), (val, filed) in facts.items():
        v = val * scale(filed)
        days = (pd.Timestamp(e) - pd.Timestamp(s)).days
        if 80 <= days <= 120:           # 13/14 weeks; some retailers have a 16-week Q1
            q[e] = v
        elif 350 <= days <= 380:
            fy.append((s, e, v))
        elif 260 <= days <= 285:
            nine[s] = v                 # keyed by fiscal-year start
    for s, e, v in fy:
        if e in q:
            continue
        if not additive:
            q[e] = v
        elif s in nine:
            q[e] = v - nine[s]
        else:
            inner = [x for qe, x in q.items() if s < qe < e]
            if len(inner) == 3:
                q[e] = v - sum(inner)
    out = pd.Series(q, dtype=float)
    out.index = pd.to_datetime(out.index)
    return out.sort_index()


def _ttm(q: pd.Series) -> pd.Series:
    """Trailing-12-month sums by the last quarter's end, over 4 consecutive quarters."""
    return pd.Series({q.index[i]: float(q.iloc[i - 3:i + 1].sum())
                      for i in range(3, len(q)) if 250 <= (q.index[i] - q.index[i - 3]).days <= 300},
                     dtype=float)


def _fair_weekly(points: pd.Series, weeks: pd.DatetimeIndex) -> np.ndarray:
    """Points (quarter ends, then estimates) as a line over the chart's weeks:
    linear between neighbours, NaN where either neighbour is NaN (a loss leaves a
    gap) and outside the points."""
    if len(points) < 2:
        return np.full(len(weeks), np.nan)
    x  = points.index.values.astype("datetime64[D]").astype(float)
    xw = weeks.values.astype("datetime64[D]").astype(float)
    y  = points.values.astype(float)
    i  = np.clip(np.searchsorted(x, xw, side="right") - 1, 0, len(x) - 2)
    out = y[i] + (xw - x[i]) / (x[i + 1] - x[i]) * (y[i + 1] - y[i])
    out[(xw < x[0]) | (xw > x[-1])] = np.nan
    return out


def _fair_value_lines(ticker: str, dates: list, info: dict, trend: dict) -> dict | None:
    """Fair-value lines for the stock chart, FAST Graphs style: TTM EPS × the
    stock's normal P/E and TTM revenue per share × its normal P/S ("normal" =
    median over the last FAIR_YEARS years), from SEC quarterly filings, dashed into
    the future with analyst estimates for the current and next fiscal year.
    Lines run over `dates` (the chart's weeks) + future_dates and are scaled like
    the dividend-adjusted price line. None when SEC has too little data."""
    facts = _fair_sec_facts(ticker)
    if not facts:
        return None
    raw = dp.get_history_weekly(ticker, start="2010-01-01", raw=True)
    if raw is None or raw.empty or "Close" not in raw:
        return None
    sp = raw["Stock Splits"] if "Stock Splits" in raw else pd.Series(dtype=float)
    sp = sp[sp > 0]

    def _later_splits(filed):           # SEC keeps old per-share figures as filed
        f = sp[sp.index > pd.Timestamp(filed)]
        return float(f.prod()) if len(f) else 1.0

    eps_t = _ttm(_sec_quarterly(facts["eps"], lambda f: 1 / _later_splits(f)))
    rev_t = _ttm(_sec_quarterly(facts["rev"], lambda f: 1.0))
    sh_q  = _sec_quarterly(facts["shares"], _later_splits, additive=False)
    rps_t = (rev_t / sh_q.reindex(rev_t.index)).dropna() if len(rev_t) else rev_t

    close = raw["Close"].dropna()       # split-adjusted only: the prices people paid
    weeks = close.index[close.index > close.index[-1] - pd.DateOffset(years=FAIR_YEARS)]

    def _normal(ttm):                   # median multiple over the weeks with a positive base
        if len(ttm) < FAIR_MIN_QUARTERS:
            return None
        base = ttm.reindex(weeks, method="ffill", tolerance=pd.Timedelta(days=200))
        mult = (close.reindex(weeks) / base)[base > 0].dropna()
        return float(mult.median()) if len(mult) >= 104 else None

    pe, ps = _normal(eps_t), _normal(rps_t)
    if pe is None and ps is None:
        return None

    # Estimates for the current (0y) and next (+1y) fiscal year sit at their year
    # ends — only once SEC has the last reported year: right after a year closes,
    # Yahoo already forecasts the next one while the 10-K isn't filed yet.
    today   = pd.Timestamp(dates[-1])
    fy_last = pd.to_datetime(info.get("lastFiscalYearEnd"), unit="s", errors="coerce")
    fy0     = pd.to_datetime(info.get("nextFiscalYearEnd"), unit="s", errors="coerce")
    ends = []
    if not (pd.isna(fy_last) or pd.isna(fy0)):
        while fy0 <= today:             # stale Yahoo dates
            fy0 += pd.DateOffset(years=1)
        ends = [fy0, fy0 + pd.DateOffset(years=1)]

    def _at_fy_last(ttm):               # TTM at the last fiscal-year end = that year
        if not ends or not len(ttm):
            return None
        near = ttm[abs(ttm.index - fy_last) <= pd.Timedelta(days=15)]
        return float(near.iloc[-1]) if len(near) else None

    t0, t1 = (trend or {}).get("0y") or {}, (trend or {}).get("+1y") or {}
    eps_fc, rev_fc = [], []
    base = _at_fy_last(eps_t)
    if pe and base is not None and t0.get("current") and t1.get("current"):
        # Analysts mostly forecast adjusted EPS while SEC is GAAP: scale the estimates
        # by GAAP / adjusted of the last reported year so the line keeps its basis
        ago = t0.get("eps_year_ago")
        k = base / ago if base > 0 and ago and ago > 0 else 1.0
        eps_fc = [t0["current"] * k, t1["current"] * k]
    if ps and _at_fy_last(rev_t) is not None and t0.get("revenue") and t1.get("revenue"):
        sh = float(sh_q.iloc[-1])
        rev_fc = [t0["revenue"] / sh, t1["revenue"] / sh]

    hist   = pd.DatetimeIndex(pd.to_datetime(dates))
    future = pd.DatetimeIndex([])
    if eps_fc or rev_fc:                # weekly up to the next fiscal-year end, ending on it
        future = pd.date_range(today + pd.Timedelta(days=7), ends[1], freq="7D")
        if not len(future) or future[-1] < ends[1]:
            future = future.append(pd.DatetimeIndex([ends[1]]))
    # The chart's price line is dividend-adjusted (lower back in time): scale alike
    adj = ((raw["Adj Close"] / raw["Close"]).reindex(hist).fillna(1.0).values
           if "Adj Close" in raw else np.ones(len(hist)))
    scale = np.concatenate([adj, np.ones(len(future))])

    def _line(ttm, mult, fc):
        if mult is None:
            return None
        pts = (ttm * mult).where(ttm > 0)             # a loss leaves a gap
        if today > pts.index[-1]:
            pts[today] = pts.iloc[-1]                 # the last report holds until today
        for when, v in zip(ends, fc):
            pts[when] = v * mult if v > 0 else np.nan
        vals = _fair_weekly(pts.sort_index(), hist.append(future)) * scale
        return [round(float(v), 2) if np.isfinite(v) else None for v in vals]

    eps_now = float(eps_t.iloc[-1]) if pe else None
    rps_now = float(rps_t.iloc[-1]) if ps else None
    first   = min(s.index[0] for s in (eps_t, rps_t) if len(s))
    return {
        "future_dates": [d.strftime("%Y-%m-%d") for d in future],
        "eps":     _line(eps_t, pe, eps_fc),           # values over dates + future_dates
        "rev":     _line(rps_t, ps, rev_fc),
        "pe":      round(pe, 1) if pe else None,
        "ps":      round(ps, 2) if ps else None,
        "eps_ttm": round(eps_now, 2) if eps_now is not None else None,
        "rps_ttm": round(rps_now, 2) if rps_now is not None else None,
        "now_eps": round(eps_now * pe, 2) if pe and eps_now > 0 else None,
        "now_rev": round(rps_now * ps, 2) if ps else None,
        "fc": [{"fy":  e.year,
                "eps": round(eps_fc[i] * pe) if eps_fc and eps_fc[i] > 0 else None,
                "rev": round(rev_fc[i] * ps) if rev_fc else None}
               for i, e in enumerate(ends) if eps_fc or rev_fc],
        "years":   min(FAIR_YEARS, round((close.index[-1] - first).days / 365.25)),
    }


def _load_mcap_cache() -> bool:
    global _mcap_cache_data
    p = Path(MCAP_CACHE_FILE)
    if not p.exists():
        return False
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("source") != "screener":
            print("[MCAP] Cache built from the old CSV list — will rebuild")
            return False
        age = time.time() - d.get("built_at", 0)
        if age > MCAP_CACHE_MAX_AGE:
            print(f"[MCAP] Cache stale ({age/3600:.0f}h) — will rebuild")
            return False
        _mcap_cache_data = d.get("mcaps", {})
        big = sum(1 for v in _mcap_cache_data.values() if v >= CALENDAR_MIN_MCAP)
        print(f"[MCAP] Loaded {len(_mcap_cache_data)} tickers, {big} with mcap>50B")
        return True
    except Exception as e:
        print(f"[MCAP] Cache load error: {e}")
        return False


def _build_mcap_cache_bg():
    global _mcap_building, _mcap_cache_data
    if _mcap_building:
        return
    _mcap_building = True
    print("[MCAP] Building market cap cache from Yahoo's screener…")
    try:
        mcaps = dp.get_ticker_universe(CALENDAR_MIN_MCAP)
        if not mcaps:
            print("[MCAP] No tickers: the screener failed and no list is saved yet")
            return
        _mcap_cache_data = mcaps
        Path(MCAP_CACHE_FILE).write_text(
            json.dumps({"built_at": time.time(), "source": "screener", "mcaps": mcaps},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"[MCAP] Done: {len(mcaps)} tickers with mcap ≥ ${CALENDAR_MIN_MCAP/1e9:.0f}B")
    except Exception as e:
        print(f"[MCAP] Build error: {e}")
    finally:
        _mcap_building = False


def _get_calendar_tickers() -> list[str]:
    """US stocks with mcap ≥ $50B (Yahoo's screener, via the mcap cache); falls
    back to the hardcoded list if the cache is empty."""
    if not _mcap_cache_data:
        return _CALENDAR_TICKERS
    result = [tk for tk, mc in _mcap_cache_data.items() if mc >= CALENDAR_MIN_MCAP]
    print(f"[CALENDAR] Using {len(result)} tickers from mcap cache (>{CALENDAR_MIN_MCAP/1e9:.0f}B)")
    return result if result else _CALENDAR_TICKERS


def _fetch_calendar_bg():
    global _cal_fetching
    if _cal_fetching:
        return
    _cal_fetching = True
    print("[CALENDAR] Fetching earnings & dividends calendar…")
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        stock_lookup = {s["ticker"]: s for s in (_cache.get("stocks") or [])}

        def fetch_one(tkr):
            try:
                t    = yf.Ticker(tkr)
                cal  = t.calendar or {}
                fi   = t.fast_info
                mcap = (getattr(fi, "market_cap", None) or
                        stock_lookup.get(tkr, {}).get("market_cap", 0) or 0)
                return tkr, cal, _TICKER_NAMES.get(tkr, tkr), int(mcap)
            except Exception:
                return tkr, {}, _TICKER_NAMES.get(tkr, tkr), 0

        earnings_list: list[dict] = []
        divs_list:     list[dict] = []

        cal_tickers = _get_calendar_tickers()
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetch_one, t): t for t in cal_tickers}
            for f in as_completed(futures):
                tkr, cal, name, mcap = f.result()
                if not cal:
                    continue

                # Earnings
                dates = cal.get("Earnings Date") or []
                if isinstance(dates, (list, tuple)) and dates:
                    d0 = dates[0]
                    date_str = _fmt_ts(d0)
                    if date_str:
                        earnings_list.append({
                            "ticker":     tkr,
                            "name":       name,
                            "market_cap": mcap,
                            "date":       date_str,
                            "eps_est":    _safe_float_cal(cal.get("Earnings Average")),
                            "eps_low":    _safe_float_cal(cal.get("Earnings Low")),
                            "eps_high":   _safe_float_cal(cal.get("Earnings High")),
                            "rev_est":    _safe_float_cal(cal.get("Revenue Average")),
                        })

                # Ex-dividend
                ex_div = _fmt_ts(cal.get("Ex-Dividend Date"))
                if ex_div:
                    divs_list.append({
                        "ticker":     tkr,
                        "name":       name,
                        "market_cap": mcap,
                        "ex_date":    ex_div,
                        "pay_date":   _fmt_ts(cal.get("Dividend Date")),
                    })

        _cal_cache["earnings"]   = sorted(earnings_list, key=lambda x: x["date"])
        _cal_cache["dividends"]  = sorted(divs_list,     key=lambda x: x["ex_date"])
        _cal_cache["fetched_at"] = datetime.now().isoformat()
        print(f"[CALENDAR] Done: {len(earnings_list)} earnings, {len(divs_list)} dividends")
    except Exception as e:
        print(f"[CALENDAR] Error: {e}")
    finally:
        _cal_fetching = False


@app.get("/api/calendar")
async def get_calendar(background_tasks: BackgroundTasks, week_start: str | None = None):
    """Earnings, dividends and economic calendar for a given Mon–Sun week."""
    from datetime import date as dt_date
    today = dt_date.today()
    if week_start:
        try:
            ws = datetime.strptime(week_start, "%Y-%m-%d").date()
        except ValueError:
            ws = today - timedelta(days=today.weekday())
    else:
        ws = today - timedelta(days=today.weekday())

    we = ws + timedelta(days=6)

    # Trigger refresh if data is stale (>4 h) or missing
    stale = True
    if _cal_cache.get("fetched_at"):
        try:
            if (datetime.now() - datetime.fromisoformat(_cal_cache["fetched_at"])).total_seconds() < 14400:
                stale = False
        except Exception:
            pass

    if stale and not _cal_fetching:
        background_tasks.add_task(_fetch_calendar_bg)

    def in_week(ds: str) -> bool:
        try:
            d = datetime.strptime(ds, "%Y-%m-%d").date()
            return ws <= d <= we
        except Exception:
            return False

    earnings  = [e for e in (_cal_cache.get("earnings")  or []) if in_week(e["date"])]
    dividends = [d for d in (_cal_cache.get("dividends") or []) if in_week(d["ex_date"])]
    economic  = sorted(
        [e for e in _ECONOMIC_EVENTS if in_week(e["date"])],
        key=lambda x: (x["date"], x["time"]),
    )

    return {
        "week_start": str(ws),
        "week_end":   str(we),
        "earnings":   sorted(earnings,  key=lambda x: x["date"]),
        "dividends":  sorted(dividends, key=lambda x: x["ex_date"]),
        "economic":   economic,
        "loading":    _cal_fetching,
        "fetched_at": _cal_cache.get("fetched_at"),
    }


@app.post("/api/calendar/refresh")
async def refresh_calendar(background_tasks: BackgroundTasks):
    """Force re-fetch of earnings/dividends calendar data."""
    if _cal_fetching:
        raise HTTPException(409, "Fetch že teče")
    _cal_cache["fetched_at"] = None
    background_tasks.add_task(_fetch_calendar_bg)
    cal_tickers = _get_calendar_tickers()
    return {"status": "started", "tickers": len(cal_tickers)}


@app.post("/api/calendar/rebuild-mcap")
async def rebuild_mcap_cache(background_tasks: BackgroundTasks):
    """Force rebuild of mcap cache (asks Yahoo's screener for stocks ≥ $50B again)."""
    if _mcap_building:
        raise HTTPException(409, "Mcap build že teče")
    background_tasks.add_task(_build_mcap_cache_bg)
    return {"status": "started"}


@app.get("/api/calendar/mcap-status")
def mcap_cache_status():
    big = sum(1 for v in _mcap_cache_data.values() if v >= CALENDAR_MIN_MCAP)
    return {
        "total_in_cache": len(_mcap_cache_data),
        "above_50b": big,
        "building": _mcap_building,
        "min_mcap_threshold": CALENDAR_MIN_MCAP,
    }


@app.get("/api/scan/status")
def scan_status():
    return {
        "scanning":    _cache["scanning"],
        "updated_at":  _cache["updated_at"],
        "scan_date":   _cache["scan_date"],
        "stocks":      len(_cache["stocks"]),
        "error":       _cache["scan_error"],
        "scan_done":   _cache.get("scan_done", 0),
        "scan_total":  _cache.get("scan_total", 0),
        "scan_phase":  _cache.get("scan_phase", 2),
    }


@app.get("/api/vol/status")
def vol_status():
    """Daily volatility recording: days and rows recorded so far, and the latest run."""
    return vol.status()


@app.get("/api/vol/{ticker}")
def vol_stock(ticker: str):
    """Stock page, Volatilnost tab: recorded history, IV Rank, today's figures
    live from Yahoo (~6–8 calls, cached 30 min), the signal and past earnings moves."""
    return vol.stock_volatility(ticker, MIN_MARKET_CAP)


@app.get("/api/vol/{ticker}/idea")
def vol_idea(ticker: str, request: Request, view: str = "auto"):
    """Stock page, Volatilnost tab: a trade idea with single options for the
    signals' view (view=auto) or the user's own (up, down, move), sized with the
    user's options money and loss limit (options_ideas.py)."""
    t = ticker.upper().strip()
    growth, sell = _signal_maps()
    user = getattr(request.state, "user", None) or {}
    return ideas.idea_for(t, view, user.get("settings"), (growth or {}).get(t), (sell or {}).get(t),
                          MIN_MARKET_CAP)


@app.get("/api/vol/{ticker}/spread")
def vol_spread(ticker: str, request: Request, view: str = "up", expiry: Optional[str] = None,
               buy: Optional[float] = None, sell: Optional[float] = None):
    """Stock page, Trade Idea: a debit spread (bull call for view=up, bear put for
    down) with the user's strikes, sized with the user's settings."""
    user = getattr(request.state, "user", None) or {}
    return ideas.spread_for(ticker, view, user.get("settings"), expiry, buy, sell, MIN_MARKET_CAP)


@app.get("/api/ideas/journal")
def ideas_journal():
    """Dnevnik predlogov: every trade idea the daily run opened, valued daily
    until an exit rule closed it, with the totals and the latest day's ideas."""
    return ideas.journal()


# ─── AI Analysis (analyses.py): the admin's buttons, Claude Code on their PC ────
def _analysis_prepare(kind: str, user: dict):
    """The callable that gathers a job's data, run on the job's own thread: top10
    reads only the scan cache and the recorded volatility; options prices the
    bullish trades now (Yahoo, paced like the daily run)."""
    settings = {**auth.DEFAULT_SETTINGS, **(user.get("settings") or {})}
    stocks = list(_cache.get("stocks") or [])
    scan_at = _cache.get("updated_at")
    if kind == "top10":
        def run():
            daily = ideas.latest_ideas()
            return analyses.top10_input(stocks, lambda t: (_cache.get("chart_data") or {}).get(t),
                                        ideas.recorded_row, daily.get, scan_at)
        return run

    def run():
        _, sell = _signal_maps()
        with dp.patient_yahoo():
            found = analyses.option_candidates(
                stocks,
                lambda t, g: ideas.idea_for(t, "auto", settings, {"status": g.get("status"), "ogm": g.get("ogm")},
                                            (sell or {}).get(t), MIN_MARKET_CAP),
                ideas._rank, ideas.growth_up, vol.IV_RANK_MIN_DAYS)
        return analyses.options_input(found, settings, scan_at)
    return run


def _analysis_busy() -> str | None:
    if _cache.get("scanning") or vol._state.get("running") or ideas._state.get("running"):
        return ("Dnevni sken ali beleženje volatilnosti trenutno teče. Analizo opcij zaženi, ko se konča, "
                "da Yahoo ne dobi dvojnih klicev.")
    return None


analyses.install(app, prepare_for=_analysis_prepare, busy=_analysis_busy, journal=ideas.open_ai_entry)


_radar_cache: dict = {"key": None, "data": None}


def _db_stamp() -> tuple:
    """Changes whenever the volatility database does: writes land in the -wal file
    first and reach the main file only at a checkpoint."""
    out = []
    for f in (vol.DB_FILE, vol.DB_FILE + "-wal"):
        try:
            out.append(os.path.getmtime(f))
        except OSError:
            out.append(None)
    return tuple(out)


@app.get("/api/options/radar")
def options_radar():
    """Options Radar: the latest recorded volatility figures and option signal of
    every stock, with the Growth Radar's OGM, the Sell Radar's score and the
    latest daily trade idea where a stock has one. Rebuilt when the database or
    either scan changes."""
    key = (_db_stamp(), _cache.get("updated_at"), _sell_cache.get("updated_at"))
    if _radar_cache["key"] == key and _radar_cache["data"] is not None:
        return _radar_cache["data"]
    data = vol.radar(MIN_MARKET_CAP)
    growth = {s["ticker"]: s for s in _cache.get("stocks", []) if isinstance(s, dict)}
    sell = {s["ticker"]: s for s in (_sell_cache.get("results") or []) if isinstance(s, dict)}
    latest = ideas.latest_ideas()
    for r in data["rows"]:
        g, s = growth.get(r["ticker"]), sell.get(r["ticker"])
        r["ogm"] = g.get("ogm") if g else None
        r["growth_status"] = g.get("status") if g else None
        r["name"] = r["name"] or (g.get("ime") if g else None) or (s.get("ime") if s else None)
        r["sell_score"] = s.get("score") if s else None
        r["sell_status"] = s.get("status") if s else None
        r["idea"] = latest.get(r["ticker"])
    _radar_cache.update(key=key, data=data)
    return data


@app.get("/api/overview")
def market_overview():
    """Overview page: the four indices with 50/200-week averages, trend and the
    members' median P/E through time (indices.py)."""
    return indices.overview()


@app.get("/api/scan/schedule")
def get_schedule():
    """Return auto-scan schedule info."""
    return {
        "enabled":   _scheduler["enabled"],
        "time":      f"{SCAN_HOUR:02d}:{SCAN_MINUTE:02d} ET",
        "next_run":  _scheduler["next_run"],
        "last_auto": _scheduler["last_auto"],
    }


@app.post("/api/scan/schedule/toggle")
def toggle_schedule():
    """Enable or disable the daily auto-scan."""
    _scheduler["enabled"] = not _scheduler["enabled"]
    state = "enabled" if _scheduler["enabled"] else "disabled"
    print(f"[SCHEDULER] Auto-scan {state}")
    return {"enabled": _scheduler["enabled"], "message": f"Auto-scan {state}"}


@app.post("/api/scan")
def trigger_scan(
    background_tasks: BackgroundTasks,
    date: Optional[str] = None,
):
    """
    Start a background scan. Optional ?date=YYYY-MM-DD for historical mode.
    Returns immediately; poll /api/scan/status to track progress.
    """
    if _cache["scanning"]:
        return {"message": "Scan already running", "scanning": True}
    background_tasks.add_task(_run_scan, date)
    return {"message": "Scan started", "scan_date": date or "today"}


# ═══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def _safe(v, default=0.0):
    try:
        return float(v) if v is not None and not pd.isna(v) else default
    except Exception:
        return default


def _score_gross_margin(gm_pct: float, sector: str | None) -> float:
    """Gross-margin points (0–10), sector-aware.
    Energy/Utilities run structurally lower margins than tech, so they get their
    own linear range (see GM_SECTOR_RANGES) instead of being locked out of max
    points by the default tech-calibrated curve.
    """
    rng = GM_SECTOR_RANGES.get(sector or "")
    if rng:
        lo, hi = rng
        return float(np.interp(gm_pct, [lo, hi], [0.0, 10.0]))
    return float(np.interp(gm_pct, GM_DEFAULT_BREAKS, GM_DEFAULT_POINTS))


def _sector_base_pe(sector: str | None) -> float:
    """Sector ETF trailing P/E — a live, self-updating anchor instead of a fixed
    constant (fixes the core flaw of Graham-style formulas, whose constants were
    fit to 1960s market conditions and never move with rate/valuation regimes)."""
    etf = SECTOR_ETF_MAP.get(sector or "")
    if not etf:
        return 20.0
    if etf not in _sector_pe_cache:
        try:
            info = dp._yf_call(lambda: yf.Ticker(etf).info, default={}) or {}
            pe = info.get("trailingPE")
            _sector_pe_cache[etf] = float(pe) if pe else 20.0
        except Exception:
            _sector_pe_cache[etf] = 20.0
    return _sector_pe_cache[etf]


def _valid_pe(v) -> float | None:
    """Trailing P/E as a positive finite float, else None (Yahoo omits it for
    loss-makers and occasionally sends the string 'Infinity')."""
    try:
        pe = float(v)
    except (TypeError, ValueError):
        return None
    return pe if np.isfinite(pe) and pe > 0 else None


def _fetch_index_pe() -> dict:
    """Trailing P/E of each benchmark ETF (PE_INDEX_LABEL), fetched fresh once per
    scan. Unlike _sector_pe_cache, a failed fetch isn't kept for the process
    lifetime — it only leaves that index's comparisons at "—" for this scan."""
    out = {}
    for etf in PE_INDEX_LABEL:
        info = dp._yf_call(lambda e=etf: yf.Ticker(e).info, default={}) or {}
        out[etf] = _valid_pe(info.get("trailingPE"))
    print("[SCAN] Index P/E: " + ", ".join(
        f"{PE_INDEX_LABEL[e]} {v:.1f}" if v else f"{PE_INDEX_LABEL[e]} n/a" for e, v in out.items()))
    return out


def _eps_revision_stats(trend: dict, period: str) -> dict:
    """How the analyst EPS consensus for one fiscal period ("0y" / "+1y", see
    dp.get_eps_trend) moved: % change vs 30 and 90 days ago, plus analysts who
    raised/cut it in the last 30 days. A price drop with a steady consensus is a
    real discount; a drop with falling estimates is the market pricing in worse
    results. The % change needs a positive old estimate (loss → profit has none)."""
    row = trend.get(period) or {}
    cur = row.get("current")

    def _chg(old):
        return round((cur / old - 1) * 100, 1) if cur is not None and old and old > 0 else None

    return {
        "current":  round(cur, 2) if cur is not None else None,
        "currency": row.get("currency"),
        "chg_30d":  _chg(row.get("30d")),
        "chg_90d":  _chg(row.get("90d")),
        "up_30d":   row.get("up_30d"),
        "down_30d": row.get("down_30d"),
    }


def _fair_price(info: dict, sector, rev_growth, eps_growth, gross_margin, peg, trailing_pe):
    """Custom growth-adjusted fair value estimate — independent of the OGM score.

    Fair_PE = (sector base P/E x 0.70) + growth premium (capped, cyclical-dampened)
              + quality premium (sector-aware gross margin) + richness self-correction (PEG)
    Fair_Price = normalized EPS x Fair_PE

    The 0.70 haircut avoids double-counting: a sector ETF's trailing P/E is cap-weighted
    (skewed to its biggest/priciest names) and already embeds sector-average growth/quality,
    so premiums below aren't stacked on top of premiums the base already contains.
    """
    # REITs are priced on P/FFO in practice, not P/E — GAAP net income is
    # structurally distorted by real-estate depreciation that rarely reflects
    # actual value loss. A P/E-based fair value for a REIT measures the wrong
    # thing, so it's better to show nothing than a confidently wrong number.
    if sector == "Real Estate":
        return None

    eps_t = _safe(info.get("trailingEps"))
    eps_f = _safe(info.get("forwardEps"))
    # A negative trailing EPS (pre-GAAP-profitability growth companies) makes
    # P/E math inherently unstable regardless of a positive forward estimate —
    # same reasoning as REITs above: don't produce a number the method can't support.
    if eps_t <= 0:
        return None
    eps_norm = 0.6 * eps_t + 0.4 * eps_f if eps_f > 0 else eps_t
    if eps_norm <= 0:
        return None

    # Each growth input capped individually BEFORE blending — a single distorted
    # quarter (base effects, one-off comps, restatements) must not dominate the blend.
    rev_g = float(np.clip(rev_growth if rev_growth is not None else 0.0, -0.20, 0.40))
    eps_g = float(np.clip(eps_growth if eps_growth is not None else 0.0, -0.20, 0.40))
    g_blend = 0.75 * rev_g + 0.25 * eps_g

    base_pe   = _sector_base_pe(sector) * 0.70
    growth_pe = float(np.interp(g_blend * 100, [0, 10, 20, 35, 50], [0, 3, 6, 9, 12]))
    if sector in FAIR_PRICE_CYCLICAL_SECTORS:
        growth_pe *= 0.5
    qmult      = FAIR_PRICE_QUALITY_AMPLIFIED_SECTORS.get(sector, 0.6)
    quality_pe = _score_gross_margin((gross_margin or 0.0) * 100, sector) * qmult

    # A PEG that yfinance itself reports can still be a data artifact — earnings
    # growth near zero (or negative) makes P/E-over-growth blow up to absurd values
    # (e.g. a company with -67% earnings growth showing "PEG 143"). Anything past
    # 10 is treated as unreliable rather than trusted as "extremely overpriced".
    # Same guard on the derived fallback: g_blend must be meaningfully positive
    # (>3%) before it's trusted as a divisor, for the same reason.
    if peg and 0 < peg < 10:
        peg_actual = peg
    elif g_blend > 0.03 and trailing_pe and trailing_pe > 0:
        peg_actual = trailing_pe / (g_blend * 100)
    else:
        peg_actual = 3.0
    richness_pe = float(np.interp(peg_actual, [0.5, 1.0, 1.5, 2.5, 4.0], [6, 0, -6, -14, -22]))

    # Richness is a DISCOUNT on an already-built-up valuation, not an independent
    # force — it must never be able to wipe fair_pe out on its own. Without this,
    # a stock with genuinely low reported gross margin (e.g. Costco: ~13%, a real
    # feature of its membership-fee business model, not a data error) gets zero
    # quality premium, and a merely-elevated PEG then floors fair_pe to the 5.0
    # clamp — producing nonsense like "fair price is 1/9th of the real price".
    # Capping the discount at 60% of the pre-richness build-up keeps richness
    # a moderating force instead of a dominating one.
    pre_richness = base_pe + growth_pe + quality_pe
    richness_pe  = max(richness_pe, -pre_richness * 0.6)

    fair_pe = float(np.clip(pre_richness + richness_pe, 5, 80))
    return round(eps_norm * fair_pe, 2)


def _fmt_mcap(mcap):
    if not mcap or pd.isna(mcap):
        return "N/A"
    if mcap >= 1e12:
        return f"${mcap/1e12:.2f}T"
    if mcap >= 1e9:
        return f"${mcap/1e9:.2f}B"
    return f"${mcap/1e6:.2f}M"


def _slice_to_date(df, scan_date):
    """Slice a DataFrame/Series index to <= scan_date, handling timezone."""
    cutoff = pd.Timestamp(scan_date)
    if df.index.tz is not None:
        cutoff = cutoff.tz_localize(df.index.tz)
    return df[df.index <= cutoff]


def _rsi_series(prices: pd.Series, periods: int = 14) -> pd.Series:
    """Wilder's RSI (standard — matches TradingView / Yahoo Finance)."""
    delta    = prices.diff()
    gain     = delta.where(delta > 0, 0.0)
    loss     = (-delta.where(delta < 0, 0.0))
    avg_gain = gain.ewm(alpha=1 / periods, min_periods=periods, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / periods, min_periods=periods, adjust=False).mean()
    rs       = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _fetch_sectors(scan_date=None) -> dict:
    etfs = list(SECTOR_ETF_MAP.values())
    try:
        if scan_date:
            end_dt = (scan_date + timedelta(days=8)).strftime("%Y-%m-%d")
            raw = yf.download(etfs, start="2020-01-01", end=end_dt, interval="1wk", progress=False)
        else:
            raw = yf.download(etfs, period="13mo", interval="1wk", progress=False)
        data = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw
        if scan_date:
            data = _slice_to_date(data, scan_date)
    except Exception as e:
        print(f"[WARN] Sector fetch failed: {e}")
        return {}

    leto   = scan_date.year if scan_date else datetime.now().year
    result = {}
    for sector, etf in SECTOR_ETF_MAP.items():
        try:
            p = data[etf].dropna()
            if len(p) < 10:
                continue
            ytd = p[p.index.year == leto]
            rsi_val = _rsi_series(p)
            result[sector] = {
                "etf":       etf,
                "cena":      round(float(p.iloc[-1]), 2),
                "donos_1m":  round(float((p.iloc[-1]/p.iloc[-5]-1)*100),  1) if len(p) >= 5  else 0.0,
                "donos_3m":  round(float((p.iloc[-1]/p.iloc[-14]-1)*100), 1) if len(p) >= 14 else 0.0,
                "donos_ytd": round(float((p.iloc[-1]/ytd.iloc[0]-1)*100), 1) if len(ytd) > 0 else 0.0,
                "donos_1y":  round(float((p.iloc[-1]/p.iloc[-53]-1)*100), 1) if len(p) >= 53 else 0.0,
                "rsi":       round(float(rsi_val.iloc[-1]) if not pd.isna(rsi_val.iloc[-1]) else 50.0, 1),
            }
        except Exception:
            continue
    return result


def _fetch_sector_stocks(sector: str) -> list[dict]:
    tickers = SECTOR_STOCKS.get(sector, [])
    if not tickers:
        return []
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Fetch price history and market caps in parallel
        raw  = yf.download(tickers, period="13mo", interval="1wk", progress=False)
        data = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw
        if isinstance(data, pd.Series):
            data = data.to_frame(name=tickers[0])

        def get_mcap(tkr):
            try:
                fi = yf.Ticker(tkr).fast_info
                return tkr, int(getattr(fi, "market_cap", 0) or 0)
            except Exception:
                return tkr, 0

        mcap_map: dict[str, int] = {}
        with ThreadPoolExecutor(max_workers=10) as ex:
            for tkr, mc in ex.map(lambda t: get_mcap(t), tickers):
                mcap_map[tkr] = mc

        leto = datetime.now().year
        result = []
        for tkr in tickers:
            try:
                p = data[tkr].dropna() if tkr in data.columns else pd.Series([], dtype=float)
                if len(p) < 5:
                    continue
                ytd = p[p.index.year == leto]
                result.append({
                    "ticker":     tkr,
                    "name":       _TICKER_NAMES.get(tkr, tkr),
                    "cena":       round(float(p.iloc[-1]), 2),
                    "market_cap": mcap_map.get(tkr, 0),
                    "donos_1m":   round(float((p.iloc[-1]/p.iloc[-5] -1)*100), 1) if len(p) >= 5  else 0.0,
                    "donos_3m":   round(float((p.iloc[-1]/p.iloc[-14]-1)*100), 1) if len(p) >= 14 else 0.0,
                    "donos_ytd":  round(float((p.iloc[-1]/ytd.iloc[0]-1)*100), 1) if len(ytd) > 0 else 0.0,
                    "donos_1y":   round(float((p.iloc[-1]/p.iloc[-53]-1)*100), 1) if len(p) >= 53 else 0.0,
                })
            except Exception:
                continue
        return sorted(result, key=lambda x: x["market_cap"], reverse=True)
    except Exception as e:
        print(f"[WARN] Sector stocks fetch failed for {sector}: {e}")
        return []


# ═══════════════════════════════════════════════════════════════════════════════
# CORE SCAN
# ═══════════════════════════════════════════════════════════════════════════════

def _run_scan(scan_date_str: str | None = None):
    """Thin wrapper: guarantees _cache["scanning"] always clears, even if
    _run_scan_inner raises something unexpected (e.g. the Windows console-encoding
    crash this class of bug produced before stdout was forced to UTF-8 above) —
    without this, an uncaught exception in a background task leaves scanning=True
    forever with no way for the frontend to recover short of a server restart."""
    _cache["scanning"]   = True
    _cache["scan_error"] = None
    try:
        with dp.patient_yahoo() as yahoo:
            _run_scan_inner(scan_date_str, yahoo)
    except dp.YahooBlocked as e:
        # Raised before anything is written, so the previous results stay as they were.
        print(f"[SCAN] STOPPED: {e}. Previous results kept.")
        _cache["scan_error"] = f"Scan stopped: {e}. Previous results kept."
    except Exception as e:
        print(f"[SCAN] FATAL: {e}")
        _cache["scan_error"] = f"Scan failed: {e}"
    finally:
        _cache["scanning"] = False


def _run_scan_inner(scan_date_str: str | None, yahoo: dict):
    """yahoo: the call counters from dp.patient_yahoo(), read at the end to decide
    whether the result is complete enough to save."""
    scan_date = None
    if scan_date_str:
        try:
            scan_date = datetime.strptime(scan_date_str, "%Y-%m-%d").date()
        except ValueError:
            _cache["scanning"]   = False
            _cache["scan_error"] = f"Invalid date: {scan_date_str}. Use YYYY-MM-DD."
            return

    print(f"\n[SCAN] Starting {'historical ' + str(scan_date) if scan_date else 'live'} scan...")

    tickers = list(dp.get_ticker_universe(MIN_MARKET_CAP))
    if not tickers:
        _cache["scanning"]   = False
        _cache["scan_error"] = "No ticker list: Yahoo's screener failed and no list is saved yet"
        return

    leto       = scan_date.year if scan_date else datetime.now().year
    stocks     = []
    chart_data = {}
    _cache["scan_total"] = len(tickers)
    _cache["scan_done"]  = 0

    # ── Phase 1: batch fundamentals (data_provider handles yq/FMP) ─────────────
    print(f"[SCAN] Phase 1 — fundamentals for {len(tickers)} tickers…")
    min_rev = MIN_REV_GROWTH if not scan_date else 0

    def _ph1_progress(done, total):
        _cache["scan_done"] = done

    candidates = dp.get_scanner_fundamentals(
        tickers,
        min_mcap=MIN_MARKET_CAP,
        min_rev_growth=min_rev,
        progress_cb=_ph1_progress,
    )

    print(f"[SCAN] Phase 1 → {len(candidates)} candidates; starting Phase 2…")
    _cache["scan_total"] = len(candidates)
    _cache["scan_done"]  = 0
    index_pe = _fetch_index_pe()

    # ── Phase 2: yfinance price history + OGM scoring ────────────────────────
    for i, cand in enumerate(candidates, 1):
        ticker       = cand["ticker"]
        mcap_raw     = cand["mcap"]
        if mcap_raw is None:
            mcap_raw = dp._yf_call(lambda t=ticker: yf.Ticker(t.upper()).fast_info.market_cap, timeout=8, default=None)
        mcap         = mcap_raw or 0
        # Skip if still unknown or confirmed below threshold
        if mcap_raw is None or mcap < MIN_MARKET_CAP:
            continue
        rev_growth   = cand["rev_growth"]
        gross_margin = cand["gross_margin"]
        eps_growth   = cand["eps_growth"]
        peg          = cand["peg"]
        _cache["scan_done"] = i
        if i % 20 == 0:
            print(f"  [{i}/{len(candidates)}] found={len(stocks)}")
        try:
            dl_end = (scan_date + timedelta(days=8)).strftime("%Y-%m-%d") if scan_date else None
            data   = dp.get_history_weekly(ticker, start="2010-01-01", end=dl_end)
            if data is None or data.empty or len(data) < 52:
                continue
            if scan_date:
                data = _slice_to_date(data, scan_date)
            if len(data) < 52:
                continue

            close = data["Close"].dropna()
            if len(close) < 205:
                continue

            # ── Moving averages ───────────────────────────────────────────────
            is_mega        = mcap >= MEGA_CAP
            is_high_margin = (gross_margin * 100) >= 50.0 and not is_mega
            if is_mega:
                ma      = close.rolling(50).mean()
                ma200_  = close.rolling(200).mean()
                ma_lbl  = "50w+200w MA (Mega-Cap)"
            else:
                ma     = close.rolling(200).mean()
                ma_lbl = "200w MA (Moat)" if is_high_margin else "200w MA"

            dist_arr = ((close - ma) / ma * 100).values
            rsi_s    = _rsi_series(close)
            rsi_arr  = rsi_s.values

            # ── OGM scoring ───────────────────────────────────────────────────
            W_MA, W_RSI = 40.0, 15.0
            tocke_ma = np.zeros_like(dist_arr)
            pos, neg = dist_arr >= 0, dist_arr < 0

            if is_mega:
                W_half = W_MA / 2.0
                t50 = np.zeros_like(dist_arr)
                t50[pos] = np.interp(dist_arr[pos], [0,2,8,15],    [W_half*(32/35), W_half, W_half*(15/35), 0])
                t50[neg] = np.interp(dist_arr[neg], [-40,-15,-2,0], [W_half, W_half, W_half*(34/35), W_half*(32/35)])
                dist200_ = ((close - ma200_) / ma200_ * 100).fillna(0).values
                p2, n2 = dist200_ >= 0, dist200_ < 0
                t200 = np.zeros_like(dist200_)
                t200[p2] = np.interp(dist200_[p2], [0,5,20,40],   [W_half*(32/35), W_half, W_half*(15/35), 0])
                t200[n2] = np.interp(dist200_[n2], [-50,-20,-5,0], [W_half, W_half, W_half*(34/35), W_half*(32/35)])
                tocke_ma = t50 + t200
            elif is_high_margin:
                tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],    [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
                tocke_ma[neg] = np.interp(dist_arr[neg], [-35,-20,-15,-5,0], [0, 35, 40, 38, W_MA*(33/35)])
            else:
                tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],  [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
                tocke_ma[neg] = np.interp(dist_arr[neg], [-20,-10,-5,0],   [0, W_MA*(12/35), W_MA*(25/35), W_MA*(33/35)])

            tocke_rsi    = np.interp(rsi_arr, [10,25,45,55,70,80], [0, W_RSI*0.4, W_RSI, W_RSI, W_RSI*0.2, 0])

            eps_pct      = eps_growth * 100
            peg_val      = peg if peg > 0 else 2.0
            gm_pct       = gross_margin * 100
            tocke_eps    = float(np.interp(eps_pct,  [0.0, 8.0, 16.5, 22.0, 30.0], [0.0, 5.0, 14.0, 20.0, 20.0]))
            tocke_peg    = float(np.interp(peg_val,  [0.4, 0.8,  1.2,  1.6,  2.0], [15.0, 13.0, 10.0,  5.0,  0.0]))
            tocke_margin = _score_gross_margin(gm_pct, cand["sector"])
            base         = min(45.0, tocke_eps + tocke_peg + tocke_margin)

            ogm_arr = np.clip(tocke_ma + tocke_rsi + base, 0, 100)
            ogm_now = float(ogm_arr[-1])
            if ogm_now < 65.0:
                continue
            # filter only confirmed negative revenue growth; missing data passes through
            if not scan_date and rev_growth is not None and rev_growth <= 0:
                continue

            # ── Current metrics ───────────────────────────────────────────────
            price_now    = float(close.iloc[-1])
            dist_now     = float(dist_arr[-1])
            dist200_now  = float(dist200_[-1]) if is_mega else None
            price_1m     = float(close.iloc[-5]) if len(close) >= 5 else price_now
            donos_1m     = (price_now - price_1m) / price_1m * 100

            _close_dates = close.index.normalize() if hasattr(close.index, "normalize") else close.index
            ytd_idx    = [d for d in _close_dates if d.year == leto]
            ytd_start  = float(close.iloc[list(_close_dates).index(ytd_idx[0])]) if ytd_idx else float(close.iloc[-22])
            donos_ytd  = (price_now - ytd_start) / ytd_start * 100

            ma_short = close.rolling(4).mean()
            falling  = float(ma_short.iloc[-1]) < float(ma.iloc[-1])
            if ogm_now >= 80:                     status = "STRONG BUY"
            elif falling:                         status = "WARNING (FALLING PHASE)"
            elif dist_now < 0:                    status = "WARNING (POD MA)"
            elif rev_growth is not None and rev_growth >= SUPER_GROWTH: status = "SUPER-GROWTH TARGET"
            else:                                 status = "BUY"

            # ── Fair price (custom, independent of OGM score) ──────────────────
            info_fp = {}
            try:
                info_fp = dp._yf_call(lambda t=ticker: yf.Ticker(t.upper()).info, default={}) or {}
                fair_price = _fair_price(
                    info_fp, cand["sector"], rev_growth, eps_growth,
                    gross_margin, peg, info_fp.get("trailingPE"),
                )
            except Exception:
                fair_price = None

            # ── P/E vs index (Technology/Comm. Services → Nasdaq-100, Industrials/Energy → Dow 30,
            #    everything else → S&P 500); % premium (+) or discount (−) ─────
            pe_now    = _valid_pe(info_fp.get("trailingPE"))
            idx_etf   = PE_INDEX_ETF_BY_SECTOR.get(cand["sector"], PE_INDEX_DEFAULT_ETF)
            idx_pe    = index_pe.get(idx_etf)
            pe_vs_idx = round((pe_now / idx_pe - 1) * 100, 1) if pe_now and idx_pe else None

            # ── Analyst EPS revisions, next fiscal year. Today's consensus only, so
            #    skipped for historical scans (same reason as the rev-growth filter) ─
            eps_rev = _eps_revision_stats(dp.get_eps_trend(ticker) if not scan_date else {}, "+1y")

            # ── Assemble output ───────────────────────────────────────────────
            summary = {
                "ticker":       ticker,
                "ime":          cand["short_name"],
                "sektor":       cand["sector"],
                "ogm":          round(ogm_now, 1),
                "status":       status,
                "cena":         round(price_now, 2),
                "fair_price":   fair_price,
                "pe":           round(pe_now, 1) if pe_now else None,
                "pe_index":     PE_INDEX_LABEL[idx_etf],
                "pe_index_val": round(idx_pe, 1) if idx_pe else None,
                "pe_vs_index":  pe_vs_idx,
                "eps_rev_90d":  eps_rev["chg_90d"],
                "eps_up_30d":   eps_rev["up_30d"],
                "eps_down_30d": eps_rev["down_30d"],
                "target_price": round(cand["target_price"], 2),
                "mcap":         _fmt_mcap(mcap_raw or mcap),
                "rev_growth":   round(rev_growth * 100, 1) if rev_growth is not None else None,
                "dist_ma":      round(dist_now, 1),
                "dist_ma200":   round(dist200_now, 1) if dist200_now is not None else None,
                "ma_type":      ma_lbl,
                "donos_1m":     round(donos_1m, 2),
                "donos_ytd":    round(donos_ytd, 2),
            }
            stocks.append(summary)

            datumi  = [d.strftime("%Y-%m-%d") for d in close.index]
            ma50_l  = [0 if pd.isna(v) else round(float(v),2) for v in close.rolling(50).mean()]
            ma200_l = [0 if pd.isna(v) else round(float(v),2) for v in close.rolling(200).mean()]

            chart_data[ticker] = {
                **summary,
                "dates":       datumi,
                "prices":      [round(float(v), 2) if not np.isnan(v) else None for v in close.values],
                "ogm_history": [round(float(v), 1) if not np.isnan(v) else None for v in ogm_arr],
                "ma50":        ma50_l,
                "ma200":       ma200_l,
                "components": {
                    "eps_score":    round(tocke_eps, 1),
                    "peg_score":    round(tocke_peg, 1),
                    "margin_score": round(tocke_margin, 1),
                    "rsi_score":    round(float(tocke_rsi[-1]), 1),
                    "ma_score":     round(float(tocke_ma[-1]), 1),
                    "total":        round(ogm_now, 1),
                    "ma_type":      ma_lbl,
                },
            }

            time.sleep(0.05)

        except Exception as e:
            # Was a silent `continue` — a transient failure (network blip, timeout)
            # on any single ticker dropped it with zero trace of what happened or
            # why. Logging here doesn't change behavior, just makes future drops
            # (e.g. a mega-cap like ORCL vanishing for no visible reason) diagnosable.
            print(f"[SCAN] {ticker} skipped: {type(e).__name__}: {e}")
            continue

    # ── Completeness check: an empty or holed result must not replace good data ──
    failed_share = yahoo["failed"] / max(yahoo["calls"], 1)
    print(f"[SCAN] Yahoo: {yahoo['calls']} calls, {yahoo['failed']} failed "
          f"({failed_share:.1%}, timeouts/errors), {yahoo['rate_limit_waits']} rate-limit waits")
    if not stocks or failed_share > SCAN_MAX_FAILED_SHARE:
        why = ("no stocks found" if not stocks
               else f"{failed_share:.0%} of Yahoo calls failed (limit {SCAN_MAX_FAILED_SHARE:.0%})")
        print(f"[SCAN] NOT SAVED: {why}. Previous results kept.")
        _cache["scan_error"] = f"Scan not saved: {why}. Previous results kept."
        return

    stocks.sort(key=lambda x: x["ogm"], reverse=True)
    if scan_date is None:
        _compute_rank_changes(stocks)
    sectors = _fetch_sectors(scan_date)

    _cache.update({
        "stocks":     stocks,
        "chart_data": chart_data,
        "sectors":    sectors,
        "updated_at": datetime.utcnow().isoformat() + "Z",
        "scan_date":  str(scan_date) if scan_date else None,
        "scanning":   False,
    })

    # Persist to disk
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in _cache.items() if k not in ("scanning",)}, f)
        print(f"[SCAN] Done — {len(stocks)} stocks cached.")
    except Exception as e:
        print(f"[WARN] Cache save failed: {e}")

    # Save weekly backlog snapshot (only for live scans, not historical)
    if scan_date is None:
        _save_weekly_snapshot(stocks)


def _compute_rank_changes(stocks: list) -> None:
    """Sets stock["rank_change"] = leaderboard positions gained (+) or lost (-)
    vs the most recent PRIOR weekly snapshot in growth_radar_history.json — not
    vs an earlier scan from today, always vs last week's saved position. None
    when the stock wasn't in that snapshot (new entrant) or no prior week exists.
    Mutates `stocks` in place; assumes it's already sorted by OGM descending.
    """
    this_week = datetime.utcnow().strftime("%G-W%V")
    old_ranks: dict = {}
    if os.path.exists(RADAR_HISTORY_FILE):
        try:
            with open(RADAR_HISTORY_FILE, encoding="utf-8") as f:
                history = json.load(f)
            prev = next((w for w in history if w.get("week") != this_week), None)
            if prev:
                old_ranks = {s["ticker"]: i + 1 for i, s in enumerate(prev.get("stocks", []))}
        except Exception:
            pass

    for i, s in enumerate(stocks):
        old_rank = old_ranks.get(s["ticker"])
        s["rank_change"] = (old_rank - (i + 1)) if old_rank is not None else None


def _save_weekly_snapshot(stocks: list):
    """Append or update this week's Growth Radar snapshot in the history file."""
    now = datetime.utcnow()
    iso_week = now.strftime("%G-W%V")   # e.g. "2026-W33"
    scan_day  = now.strftime("%Y-%m-%d")

    history: list = []
    if os.path.exists(RADAR_HISTORY_FILE):
        try:
            with open(RADAR_HISTORY_FILE, encoding="utf-8") as f:
                history = json.load(f)
        except Exception:
            history = []

    # Remove existing entry for this ISO week (overwrite)
    history = [w for w in history if w.get("week") != iso_week]

    # Prepend new entry (newest first)
    history.insert(0, {
        "week":     iso_week,
        "date":     scan_day,
        "saved_at": now.isoformat(timespec="seconds") + "Z",
        "count":    len(stocks),
        "stocks":   stocks,
    })

    # Keep at most MAX_HISTORY_WEEKS
    history = history[:MAX_HISTORY_WEEKS]

    try:
        with open(RADAR_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False)
        print(f"[HISTORY] Saved {iso_week} ({scan_day}) — {len(stocks)} stocks")
    except Exception as e:
        print(f"[WARN] History save failed: {e}")


@app.get("/api/scan/history")
def scan_history():
    """Return weekly Growth Radar snapshots, newest first."""
    if not os.path.exists(RADAR_HISTORY_FILE):
        return {"weeks": []}
    try:
        with open(RADAR_HISTORY_FILE, encoding="utf-8") as f:
            history = json.load(f)
        return {"weeks": history}
    except Exception as e:
        return {"weeks": [], "error": str(e)}


# ═══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO  (/api/portfolio/*)
# ═══════════════════════════════════════════════════════════════════════════════

PORTFOLIO_FILE = "ogm_virtual_portfolio.json"


class BuyRequest(BaseModel):
    ticker: str
    amount: float
    date: Optional[str] = None          # YYYY-MM-DD, None = today
    target_price: Optional[float] = None


class SellRequest(BaseModel):
    ticker: str
    shares: Optional[float] = None   # None = sell all


@app.get("/api/portfolio")
def get_portfolio(request: Request = None):
    """Live portfolio summary with P&L per position (without the money for
    read-only users, see _mask_portfolio)."""
    if not os.path.exists(PORTFOLIO_FILE):
        return {"cash": 50000.0, "positions": {}, "total_value": 50000.0, "total_pnl": 0.0}

    with open(PORTFOLIO_FILE, encoding="utf-8") as f:
        p = json.load(f)

    # Build OGM lookup from cache for retroactive enrichment
    _ogm_from_cache = {
        str(r.get("ticker", "")).upper(): r.get("ogm")
        for r in _cache.get("stocks", [])
        if r.get("ogm") is not None
    }

    positions = {}
    total_invested = 0.0
    total_value    = float(p.get("cash", 0))

    # ── Batch price fetch ─────────────────────────────────────────────────────
    _port_tickers = list(p.get("positions", {}).keys())
    _batch_prices: dict[str, float] = {}
    if _port_tickers:
        _batch_prices = dp.get_live_prices_batch(_port_tickers)
        _missing = [t for t in _port_tickers if t not in _batch_prices]
        if _missing:
            print(f"[PORTFOLIO] No price for: {_missing}")

    for ticker, lots in p.get("positions", {}).items():
        # Enrich lots that have no stored OGM score
        for lot in lots:
            if lot.get("ogm_score") is None and ticker.upper() in _ogm_from_cache:
                lot["ogm_score"] = _ogm_from_cache[ticker.upper()]
        try:
            price = _batch_prices.get(ticker)
            if not price:
                price, _ = _live_price(ticker)   # per-ticker fallback
            if not price:
                continue
            shares    = sum(l["shares"]   for l in lots)
            cost      = sum(l["invested"] for l in lots)
            cur_val   = shares * price
            pnl       = cur_val - cost
            _tps = [l["target_price"] for l in lots if l.get("target_price")]
            positions[ticker] = {
                "ticker":        ticker,
                "name":          lots[0].get("company", ticker),
                "sector":        lots[0].get("sector", "N/A"),
                "total_shares":  round(shares, 6),
                "avg_cost":      round(cost / shares, 4) if shares else 0,
                "current_price": round(price, 2),
                "target_price":  round(sum(_tps) / len(_tps), 2) if _tps else None,
                "total_invested":round(cost, 2),
                "current_value": round(cur_val, 2),
                "pnl":           round(pnl, 2),
                "pnl_pct":       round(pnl / cost * 100, 2) if cost else 0,
                "lots":          lots,
            }
            total_invested += cost
            total_value    += cur_val
        except Exception:
            continue

    # Enrich closed positions and open lots with no stored OGM — compute retroactively
    closed = p.get("closed_positions", [])
    _needs_save = False
    for cp in closed:
        _t = str(cp.get("ticker", "")).upper()
        if cp.get("ogm_score") is None:
            if _t in _ogm_from_cache:
                cp["ogm_score"] = _ogm_from_cache[_t]; _needs_save = True
            else:
                _v = _ogm_at_date(_t, cp.get("buy_date", datetime.now().date().isoformat()))
                if _v is not None:
                    cp["ogm_score"] = _v; _needs_save = True
    for _tk, _lots in p.get("positions", {}).items():
        for _lot in _lots:
            if _lot.get("ogm_score") is None:
                _TK = _tk.upper()
                if _TK in _ogm_from_cache:
                    _lot["ogm_score"] = _ogm_from_cache[_TK]; _needs_save = True
                else:
                    _v = _ogm_at_date(_TK, _lot.get("open_date", datetime.now().date().isoformat()))
                    if _v is not None:
                        _lot["ogm_score"] = _v; _needs_save = True
    if _needs_save:
        try:
            with open(PORTFOLIO_FILE, "w", encoding="utf-8") as _f:
                json.dump(p, _f, indent=2)
        except Exception:
            pass

    starting = float(p.get("starting_cash", 50000))
    total_pnl = total_value - starting
    out = {
        "cash":           round(p.get("cash", 0), 2),
        "starting_cash":  starting,
        "total_invested": round(total_invested, 2),
        "total_value":    round(total_value, 2),
        "total_pnl":      round(total_pnl, 2),
        "total_pnl_pct":  round(total_pnl / starting * 100, 2) if starting else 0,
        "positions":      positions,
        "closed_positions": closed,
        "created":        p.get("created"),
    }
    return out if _is_admin(request) else _mask_portfolio(out)


# Read-only users see the Boring Million Portfolio without its money (the user,
# 2026-12-04): no amounts and no share counts, which would give the amounts
# away with the prices. Percentages, per-share prices and dates stay. The page
# blurs a placeholder where the amount was.
_LOT_KEEP    = ("open_date", "ogm_score", "target_price", "company", "sector")
_CLOSED_KEEP = ("ticker", "buy_date", "sell_date", "buy_price", "sell_price", "ogm_score", "company", "sector")


def _is_admin(request: Request | None) -> bool:
    u = getattr(getattr(request, "state", None), "user", None) if request is not None else None
    return bool(u and u.get("is_admin"))


def _mask_portfolio(d: dict) -> dict:
    out = {k: d.get(k) for k in ("total_pnl_pct", "created")}
    out.update(cash=None, starting_cash=None, total_invested=None, total_value=None, total_pnl=None, masked=True)
    positions = {}
    for t, pos in (d.get("positions") or {}).items():
        lots = []
        for l in pos.get("lots") or []:
            lot = {k: l.get(k) for k in _LOT_KEEP if k in l}
            sh = l.get("shares") or 0
            lot["cost_basis"] = l.get("cost_basis") or (round(l["invested"] / sh, 4) if sh and l.get("invested") else None)
            lots.append(lot)
        positions[t] = {**{k: pos.get(k) for k in ("ticker", "name", "sector", "avg_cost", "current_price",
                                                     "target_price", "pnl_pct")},
                        "total_shares": None, "total_invested": None, "current_value": None, "pnl": None,
                        "lots": lots}
    out["positions"] = positions
    closed = []
    for c in d.get("closed_positions") or []:
        row = {k: c.get(k) for k in _CLOSED_KEEP if k in c}
        inv, proc = c.get("invested"), c.get("proceeds")
        row.update(shares=None, invested=None, proceeds=None,
                   pnl_pct=round((proc / inv - 1) * 100, 2) if inv and proc is not None else None)
        closed.append(row)
    out["closed_positions"] = closed
    return out


def _ogm_at_date(ticker: str, buy_date: str, info: dict | None = None) -> float | None:
    """Compute OGM for ticker using weekly price history up to buy_date."""
    try:
        if info is None:
            info = dp.get_info(ticker) or {}
        mcap         = _safe(info.get("marketCap", 0))
        gross_margin = _safe(info.get("grossMargins"))
        eps_growth   = _safe(info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth"))
        peg          = _safe(info.get("pegRatio"))

        from datetime import date as _date, timedelta as _td
        _end = (_date.fromisoformat(buy_date) + _td(days=8)).isoformat()
        data = dp.get_history_weekly(ticker, start="2010-01-01", end=_end)
        if data is None or data.empty:
            return None
        data = _slice_to_date(data, _date.fromisoformat(buy_date))
        close = data["Close"].dropna()
        if len(close) < 205:
            return None

        is_mega        = mcap >= MEGA_CAP
        is_high_margin = (gross_margin * 100) >= 50.0 and not is_mega
        if is_mega:
            ma     = close.rolling(50).mean()
            ma200_ = close.rolling(200).mean()
        else:
            ma = close.rolling(200).mean()

        dist_arr = ((close - ma) / ma * 100).values
        rsi_arr  = _rsi_series(close).values
        W_MA, W_RSI = 40.0, 15.0
        tocke_ma = np.zeros_like(dist_arr)
        pos, neg = dist_arr >= 0, dist_arr < 0

        if is_mega:
            W_half = W_MA / 2.0
            t50 = np.zeros_like(dist_arr)
            t50[pos] = np.interp(dist_arr[pos], [0,2,8,15],    [W_half*(32/35), W_half, W_half*(15/35), 0])
            t50[neg] = np.interp(dist_arr[neg], [-40,-15,-2,0], [W_half, W_half, W_half*(34/35), W_half*(32/35)])
            d2 = ((close - ma200_) / ma200_ * 100).fillna(0).values
            p2, n2 = d2 >= 0, d2 < 0
            t200 = np.zeros_like(d2)
            t200[p2] = np.interp(d2[p2], [0,5,20,40],    [W_half*(32/35), W_half, W_half*(15/35), 0])
            t200[n2] = np.interp(d2[n2], [-50,-20,-5,0],  [W_half, W_half, W_half*(34/35), W_half*(32/35)])
            tocke_ma = t50 + t200
        elif is_high_margin:
            tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],    [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
            tocke_ma[neg] = np.interp(dist_arr[neg], [-35,-20,-15,-5,0], [0, 35, 40, 38, W_MA*(33/35)])
        else:
            tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],  [W_MA*(33/35), W_MA, W_MA*(22/35), W_MA*(8/35), 0])
            tocke_ma[neg] = np.interp(dist_arr[neg], [-20,-10,-5,0],   [0, W_MA*(12/35), W_MA*(25/35), W_MA*(33/35)])

        tocke_rsi = np.interp(rsi_arr, [10,25,45,55,70,80], [0, W_RSI*0.4, W_RSI, W_RSI, W_RSI*0.2, 0])
        eps_pct   = eps_growth * 100
        peg_val   = peg if peg > 0 else 2.0
        gm_pct    = gross_margin * 100
        base = min(45.0,
            float(np.interp(eps_pct,  [0,8,16.5,22,30],      [0,5,14,20,20])) +
            float(np.interp(peg_val,  [0.4,0.8,1.2,1.6,2.0], [15,13,10,5,0])) +
            _score_gross_margin(gm_pct, info.get("sector"))
        )
        return round(float(np.clip(tocke_ma + tocke_rsi + base, 0, 100)[-1]), 1)
    except Exception:
        return None


@app.post("/api/portfolio/buy")
def portfolio_buy(req: BuyRequest):
    """Add a buy position (today or historical date)."""
    if not os.path.exists(PORTFOLIO_FILE):
        p = {"cash": 50000.0, "starting_cash": 50000.0,
             "created": datetime.now().date().isoformat(),
             "positions": {}, "closed_positions": []}
    else:
        with open(PORTFOLIO_FILE, encoding="utf-8") as f:
            p = json.load(f)

    ticker   = req.ticker.upper()
    today    = datetime.now().date().isoformat()
    buy_date = req.date or today

    if req.amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    if req.amount > p["cash"]:
        raise HTTPException(400, f"Insufficient cash — available ${p['cash']:,.2f}")

    if buy_date < today:
        price, actual = _hist_price(ticker, buy_date)
        buy_date = actual or buy_date
    else:
        price, _ = _live_price(ticker)

    if not price or price <= 0:
        raise HTTPException(404, f"Could not get price for {ticker}")

    _buy_info = {}
    try:
        _buy_info = dp.get_info(ticker)
        company   = _buy_info.get("shortName") or ticker
        sector    = _buy_info.get("sector", "N/A")
    except Exception:
        company, sector = ticker, "N/A"

    # Look up OGM score from last scan cache
    ogm_score = None
    cd = _cache.get("chart_data", {}).get(ticker)
    if cd:
        ogm_score = cd.get("ogm")
    if ogm_score is None:
        for r in _cache.get("stocks", []):
            if str(r.get("ticker", "")).upper() == ticker:
                ogm_score = r.get("ogm")
                break
    if ogm_score is None:
        try:
            ogm_score = _ogm_at_date(ticker, buy_date, _buy_info or None)
        except Exception:
            pass

    lot = {"shares": round(req.amount / price, 6), "cost_basis": round(price, 4),
           "invested": round(req.amount, 2), "open_date": buy_date,
           "company": company, "sector": sector,
           "ogm_score": ogm_score,
           "target_price": round(req.target_price, 2) if req.target_price and req.target_price > 0 else None}
    p["positions"].setdefault(ticker, []).append(lot)
    p["cash"] = round(p["cash"] - req.amount, 2)

    with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
        json.dump(p, f, indent=2)

    return {"message": f"Bought {lot['shares']:.4f} shares of {ticker} @ ${price:.2f}",
            "lot": lot, "remaining_cash": p["cash"]}


@app.post("/api/portfolio/sell")
def portfolio_sell(req: SellRequest):
    """Sell shares from an open position."""
    if not os.path.exists(PORTFOLIO_FILE):
        raise HTTPException(404, "No portfolio found")
    with open(PORTFOLIO_FILE, encoding="utf-8") as f:
        p = json.load(f)

    ticker = req.ticker.upper()
    if ticker not in p.get("positions", {}):
        raise HTTPException(404, f"{ticker} not in portfolio")

    price, _ = _live_price(ticker)
    if not price:
        raise HTTPException(404, f"Could not get live price for {ticker}")

    lots            = p["positions"][ticker]
    total_shares    = sum(l["shares"] for l in lots)
    shares_to_sell  = req.shares if req.shares else total_shares
    if shares_to_sell > total_shares + 1e-8:
        raise HTTPException(400, f"Only {total_shares:.4f} shares available")

    today      = datetime.now().date().isoformat()
    remaining  = shares_to_sell
    new_lots   = []
    closed_log = []
    cost_sold  = 0.0

    for lot in lots:
        if remaining <= 0:
            new_lots.append(lot)
            continue
        if lot["shares"] <= remaining + 1e-8:
            cost_sold += lot["invested"]
            closed_log.append({"ticker": ticker, "buy_date": lot["open_date"],
                                "sell_date": today, "shares": round(lot["shares"], 6),
                                "buy_price": lot["cost_basis"], "sell_price": round(price, 4),
                                "invested": lot["invested"],
                                "proceeds": round(lot["shares"] * price, 2),
                                "ogm_score": lot.get("ogm_score")})
            remaining -= lot["shares"]
        else:
            frac = remaining / lot["shares"]
            cost_sold += lot["invested"] * frac
            closed_log.append({"ticker": ticker, "buy_date": lot["open_date"],
                                "sell_date": today, "shares": round(remaining, 6),
                                "buy_price": lot["cost_basis"], "sell_price": round(price, 4),
                                "invested": round(lot["invested"] * frac, 2),
                                "proceeds": round(remaining * price, 2),
                                "ogm_score": lot.get("ogm_score")})
            nl = dict(lot)
            nl["shares"]   = round(lot["shares"]   - remaining, 6)
            nl["invested"] = round(lot["invested"] * (1 - frac), 2)
            new_lots.append(nl)
            remaining = 0

    if new_lots:
        p["positions"][ticker] = new_lots
    else:
        del p["positions"][ticker]
    p["closed_positions"] = p.get("closed_positions", []) + closed_log
    proceeds  = round(shares_to_sell * price, 2)
    p["cash"] = round(p["cash"] + proceeds, 2)

    with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
        json.dump(p, f, indent=2)

    pnl = round(proceeds - cost_sold, 2)
    return {"message": f"Sold {shares_to_sell:.4f} shares of {ticker} @ ${price:.2f}",
            "proceeds": proceeds, "pnl": pnl, "remaining_cash": p["cash"]}


def _live_price(ticker: str) -> tuple[float | None, dict]:
    p = dp.get_live_price(ticker)
    return p, {}


def _hist_price(ticker: str, date_str: str):
    try:
        end = (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
        h   = dp.get_history_daily(ticker, start=date_str, end=end)
        if not h.empty:
            return float(h["Close"].iloc[0]), h.index[0].strftime("%Y-%m-%d")
    except Exception:
        pass
    return None, None


# ═══════════════════════════════════════════════════════════════════════════════
# WATCHLIST  (/api/watchlist/*)
# ═══════════════════════════════════════════════════════════════════════════════

_wl_cache: dict = {"results": [], "updated_at": None, "scanning": False}


class WatchlistRequest(BaseModel):
    tickers: list[str]
    date: Optional[str] = None


@app.get("/api/watchlist/results")
def get_watchlist():
    return _wl_cache


@app.post("/api/watchlist/scan")
def scan_watchlist(req: WatchlistRequest, background_tasks: BackgroundTasks):
    """OGM analysis for a custom list of tickers."""
    if _wl_cache["scanning"]:
        return {"message": "Watchlist scan already running"}
    tickers = [t.strip().upper() for t in req.tickers if t.strip()]
    if not tickers:
        raise HTTPException(400, "No tickers provided")
    background_tasks.add_task(_run_watchlist, tickers, req.date)
    return {"message": f"Watchlist scan started for {len(tickers)} tickers", "tickers": tickers}


def _run_watchlist(tickers: list[str], scan_date_str: str | None = None):
    _wl_cache["scanning"] = True
    scan_date = None
    if scan_date_str:
        try:
            scan_date = datetime.strptime(scan_date_str, "%Y-%m-%d").date()
        except ValueError:
            _wl_cache["scanning"] = False
            return

    results = []
    for ticker in tickers:
        try:
            info = dp.get_info(ticker)
            mcap         = info.get("marketCap")
            rev_growth   = _safe(info.get("revenueGrowth"))
            gross_margin = _safe(info.get("grossMargins"))
            eps_growth   = _safe(info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth"))
            peg          = _safe(info.get("pegRatio"))

            dl_end = (scan_date + timedelta(days=8)).strftime("%Y-%m-%d") if scan_date else None
            data   = dp.get_history_weekly(ticker, start="2010-01-01", end=dl_end)
            if data is None or data.empty or len(data) < 52:
                results.append({"ticker": ticker, "error": "Insufficient history"}); continue
            if scan_date:
                data = _slice_to_date(data, scan_date)
            if len(data) < 52:
                results.append({"ticker": ticker, "error": "Insufficient history for this date"}); continue

            close = data["Close"].dropna()
            is_mega        = bool(mcap and mcap >= MEGA_CAP)
            is_high_margin = (gross_margin * 100) >= 50.0 and not is_mega
            if is_mega:
                ma     = close.rolling(50).mean()
                ma_lbl = "50w MA (Mega-Cap)"
            else:
                ma     = close.rolling(200).mean()
                ma_lbl = "200w MA (Moat)" if is_high_margin else "200w MA"

            dist_arr  = ((close - ma) / ma * 100).values
            rsi_arr   = _rsi_series(close).values
            W_MA, W_RSI = 40.0, 15.0
            tocke_ma  = np.zeros_like(dist_arr)
            pos, neg  = dist_arr >= 0, dist_arr < 0

            if is_mega:
                tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,8,15],     [W_MA*(32/35),W_MA,W_MA*(15/35),0])
                tocke_ma[neg] = np.interp(dist_arr[neg], [-40,-15,-2,0],  [W_MA,W_MA,W_MA*(34/35),W_MA*(32/35)])
            elif is_high_margin:
                tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],    [W_MA*(33/35),W_MA,W_MA*(22/35),W_MA*(8/35),0])
                tocke_ma[neg] = np.interp(dist_arr[neg], [-35,-20,-15,-5,0], [0,35,40,38,W_MA*(33/35)])
            else:
                tocke_ma[pos] = np.interp(dist_arr[pos], [0,2,10,25,50],  [W_MA*(33/35),W_MA,W_MA*(22/35),W_MA*(8/35),0])
                tocke_ma[neg] = np.interp(dist_arr[neg], [-20,-10,-5,0],   [0,W_MA*(12/35),W_MA*(25/35),W_MA*(33/35)])

            tocke_rsi    = np.interp(rsi_arr, [10,25,45,55,70,80], [0, W_RSI*0.4, W_RSI, W_RSI, W_RSI*0.2, 0])

            eps_pct      = eps_growth * 100
            peg_val      = peg if peg > 0 else 2.0
            gm_pct       = gross_margin * 100
            tocke_eps    = float(np.interp(eps_pct,  [0.0, 8.0, 16.5, 22.0, 30.0], [0.0, 5.0, 14.0, 20.0, 20.0]))
            tocke_peg    = float(np.interp(peg_val,  [0.4, 0.8,  1.2,  1.6,  2.0], [15.0, 13.0, 10.0, 5.0, 0.0]))
            tocke_margin = _score_gross_margin(gm_pct, info.get("sector"))
            base         = min(45.0, tocke_eps + tocke_peg + tocke_margin)
            ogm_arr      = np.clip(tocke_ma + tocke_rsi + base, 0, 100)
            ogm_now      = float(ogm_arr[-1])
            dist_now     = float(dist_arr[-1])
            price_now    = float(close.iloc[-1])

            falling = float(close.rolling(4).mean().iloc[-1]) < float(ma.iloc[-1])
            if ogm_now >= 80:                 status = "STRONG BUY"
            elif falling:                     status = "WARNING (FALLING PHASE)"
            elif dist_now < 0:                status = "WARNING (POD MA)"
            elif rev_growth >= SUPER_GROWTH:  status = "SUPER-GROWTH TARGET"
            else:                             status = "BUY"

            results.append({
                "ticker":        ticker,
                "ime":           info.get("shortName") or ticker,
                "sektor":        info.get("sector", "N/A"),
                "ogm":           round(ogm_now, 1),
                "status":        status,
                "cena":          round(price_now, 2),
                "target_price":  round(_safe(info.get("targetMeanPrice")), 2),
                "mcap":          _fmt_mcap(mcap),
                "rev_growth":    round(rev_growth * 100, 1),
                "dist_ma":       round(dist_now, 1),
                "ma_type":       ma_lbl,
                "passes_filter": bool(mcap and mcap >= MIN_MARKET_CAP),
                "components": {
                    "eps_score":    round(tocke_eps, 1),
                    "peg_score":    round(tocke_peg, 1),
                    "margin_score": round(tocke_margin, 1),
                    "rsi_score":    round(float(tocke_rsi[-1]), 1),
                    "ma_score":     round(float(tocke_ma[-1]), 1),
                    "total":        round(ogm_now, 1),
                },
            })
        except Exception as e:
            results.append({"ticker": ticker, "error": str(e)})

    results.sort(key=lambda x: x.get("ogm", 0), reverse=True)
    _wl_cache.update({"results": results, "updated_at": datetime.now().isoformat(), "scanning": False})


# ═══════════════════════════════════════════════════════════════════════════════
# SELL RADAR  (/api/sell/*)
# ═══════════════════════════════════════════════════════════════════════════════

# Risk weights — 5 factors sum to exactly 100; eps_ma is a separate reduction (up to -35)
# Proportions kept from A2 genetic algorithm, scaled: 15.7+29.8+23.3+20.1+22.4=111.3 → ÷1.113
_SELL_W = {"rsi": 14.1, "d10": 26.8, "d50": 20.9, "strmina": 18.1, "pe": 20.1, "eps_ma": 35.0}
_SELL_T = {"armed": 84.6, "parabola": 30.4}
# EPS/MA50 ratio breakpoints:
#   ratio = MA50_growth_% / EPS_growth_%  (same units — both % change over 1 year)
#   ratio ≤ 1 → price growth ≤ earnings growth → fully justified → max reduction
#   ratio ≥ 6 → price grew 6× faster than earnings → no reduction
_EPS_MA_BREAKS = [1,    2,    4,    6   ]
_EPS_MA_REDS   = [35.0, 25.0, 10.0,  0.0]


def _eps_ma_reduction(ma50_growth_pct: float, eps_growth_raw: float) -> tuple[float, float]:
    """Return (ratio, risk_reduction_pts). Reduction is subtracted from sell score.
    ma50_growth_pct: % change of MA50 over past 52 weeks (weekly bars).
    eps_growth_raw:  YoY EPS growth as decimal fraction (e.g. 0.33 for 33%)."""
    if eps_growth_raw <= 0 or ma50_growth_pct <= 0:
        return (None, 0.0)
    eps_pct = eps_growth_raw * 100          # decimal → %
    ratio   = ma50_growth_pct / eps_pct     # both % → dimensionless
    red     = float(np.interp(ratio, _EPS_MA_BREAKS, _EPS_MA_REDS))
    return (round(ratio, 2), round(max(0.0, red), 1))
_sell_cache: dict = {"results": [], "updated_at": None, "scanning": False}

def _load_sell_cache():
    if os.path.exists(SELL_CACHE_FILE):
        try:
            with open(SELL_CACHE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            _sell_cache.update(saved)
            _sell_cache["scanning"] = False
            print(f"[SELL] Cache loaded — {len(_sell_cache.get('results', []))} results")
        except Exception as e:
            print(f"[SELL] Cache load failed: {e}")

def _save_sell_cache():
    try:
        with open(SELL_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in _sell_cache.items() if k != "scanning"}, f)
    except Exception as e:
        print(f"[SELL] Cache save failed: {e}")


class SellScanRequest(BaseModel):
    tickers: Optional[list[str]] = None  # None → use portfolio open positions


@app.get("/api/sell/results")
def get_sell_results():
    return _sell_cache


@app.post("/api/sell/scan")
def scan_sell(req: SellScanRequest, background_tasks: BackgroundTasks):
    """Sell-risk analysis for custom tickers or portfolio positions."""
    if _sell_cache["scanning"]:
        return {"message": "Sell scan already running"}

    tickers = req.tickers
    if not tickers:
        if os.path.exists(PORTFOLIO_FILE):
            with open(PORTFOLIO_FILE, encoding="utf-8") as f:
                tickers = list(json.load(f).get("positions", {}).keys())
    if not tickers:
        raise HTTPException(400, "No tickers — provide a list or add positions to portfolio first")

    _sell_cache["scan_mode"] = "custom"
    background_tasks.add_task(_run_sell, [t.upper() for t in tickers], min_score=0)
    return {"message": f"Sell scan started for {len(tickers)} tickers"}


@app.post("/api/sell/scan/market")
def scan_sell_market(background_tasks: BackgroundTasks):
    """Scan the Growth Radar's universe (US stocks ≥ $20B) for sell risk —
    returns those with score >= 70."""
    if _sell_cache["scanning"]:
        return {"message": "Sell scan already running"}
    tickers = list(dp.get_ticker_universe(MIN_MARKET_CAP))
    if not tickers:
        raise HTTPException(503, "No ticker list: Yahoo's screener failed and no list is saved yet")
    _sell_cache["scan_mode"] = "market"
    background_tasks.add_task(_run_sell, tickers, min_score=70)
    return {"message": f"Market sell scan started for {len(tickers)} tickers"}


@app.get("/api/sell/analyze/{ticker}")
def analyze_sell_stock(ticker: str):
    """Single-stock sell-risk deep dive: score breakdown + chart data."""
    ticker = ticker.upper()
    try:
        info = dp.get_info(ticker)
        data = dp.get_history_weekly(ticker, start="2019-01-01")
        if data is None or data.empty or len(data) < 52:
            raise HTTPException(404, f"Not enough price history for {ticker}")

        close = pd.to_numeric(data["Close"].squeeze(), errors="coerce").dropna()
        ma10  = close.rolling(10).mean()
        ma50  = close.rolling(50).mean()
        ma200 = close.rolling(200).mean()
        ma100 = close.rolling(100).mean()
        rsi_s = _rsi_series(close)

        p0, p1, p2 = float(close.iloc[-1]), float(close.iloc[-2]), float(close.iloc[-3])
        rsi_now    = float(rsi_s.iloc[-1])
        d10_200    = (float(ma10.iloc[-1])  - float(ma200.iloc[-1])) / float(ma200.iloc[-1]) * 100
        d50_200    = (float(ma50.iloc[-1])  - float(ma200.iloc[-1])) / float(ma200.iloc[-1]) * 100
        strmina    = (float(ma10.iloc[-1])  - float(ma10.iloc[-11])) / float(ma10.iloc[-11]) * 100
        pe_stretch = (p0 - float(ma100.iloc[-1])) / float(ma100.iloc[-1]) * 100
        rast_3m    = (p0 - float(close.iloc[-13])) / float(close.iloc[-13]) * 100

        W = _SELL_W
        c_rsi  = float(np.interp(rsi_now,    [65,75,85],  [0, W["rsi"]/2,     W["rsi"]]))
        c_d10  = float(np.interp(d10_200,    [50,70,100], [0, W["d10"]/2,     W["d10"]]))
        c_d50  = float(np.interp(d50_200,    [30,40,60],  [0, W["d50"]/2,     W["d50"]]))
        c_str  = float(np.interp(strmina,    [10,12,20],  [0, W["strmina"]/2, W["strmina"]]))
        c_pe   = float(np.interp(pe_stretch, [30,40,60],  [0, W["pe"]/2,      W["pe"]]))
        raw_score = float(min(c_rsi + c_d10 + c_d50 + c_str + c_pe, 100.0))

        eps_growth_raw = _safe(info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth"))
        ma50_now   = float(ma50.iloc[-1])
        ma50_52w   = float(ma50.dropna().iloc[-53]) if len(ma50.dropna()) >= 53 else float(ma50.dropna().iloc[0])
        ma50_growth = (ma50_now - ma50_52w) / ma50_52w * 100 if ma50_52w > 0 else 0.0
        eps_ma_ratio, eps_ma_red = _eps_ma_reduction(ma50_growth, eps_growth_raw)
        score = max(0.0, raw_score - eps_ma_red)

        armed      = score >= _SELL_T["armed"]
        parabola   = rast_3m >= _SELL_T["parabola"]
        two_down   = p0 < p1 < p2
        ma10_break = p0 < float(ma10.iloc[-1]) and p1 >= float(ma10.iloc[-2])

        if score >= 99.0 and parabola:
            status, action = "BLOW-OFF TOP",         "TAKOJ PRODAJ"
        elif armed and parabola and two_down:
            status, action = "SELL — KLIMAKS PADEC", "PRODAJ 50%+"
        elif armed and parabola and ma10_break:
            status, action = "SELL — ZLOM 10w MA",   "PRODAJ VSE"
        elif armed and parabola:
            status, action = "PREGRETO",              "Stop-loss tik pod ceno"
        elif armed:
            status, action = "NATEGNJENO",            "Drži, trend stabilen"
        else:
            status, action = "VARNO",                 "Sedi na rokah"

        def _safe_list(s):
            return [round(float(v), 2) if not np.isnan(v) else None for v in s.values]

        dates = [d.strftime("%Y-%m-%d") for d in close.index]
        return {
            "ticker":      ticker,
            "ime":         info.get("shortName") or ticker,
            "sektor":      info.get("sector", "N/A"),
            "mcap":        _fmt_mcap(info.get("marketCap")),
            "cena":        round(p0, 2),
            "score":       round(score, 1),
            "raw_score":   round(raw_score, 1),
            "status":      status,
            "action":      action,
            "components": {
                "rsi":        {"val": round(rsi_now,    1), "score": round(c_rsi, 1), "max": W["rsi"],      "label": "RSI (14w)",           "reduce": False},
                "d10_200":    {"val": round(d10_200,    1), "score": round(c_d10, 1), "max": W["d10"],      "label": "MA10 vs MA200 (%)",   "reduce": False},
                "d50_200":    {"val": round(d50_200,    1), "score": round(c_d50, 1), "max": W["d50"],      "label": "MA50 vs MA200 (%)",   "reduce": False},
                "strmina":    {"val": round(strmina,    1), "score": round(c_str, 1), "max": W["strmina"],  "label": "MA10 Trend 10w (%)",  "reduce": False},
                "pe_stretch": {"val": round(pe_stretch, 1), "score": round(c_pe,  1), "max": W["pe"],       "label": "Price vs MA100 (%)",  "reduce": False},
                "eps_ma":     {
                    "val":          eps_ma_ratio,
                    "score":        round(eps_ma_red, 1),
                    "max":          W["eps_ma"],
                    "label":        "MA50 rast / EPS rast YoY (razmerje)",
                    "reduce":       True,
                    "ma50_growth":  round(ma50_growth, 1),
                    "eps_growth_pct": round(eps_growth_raw * 100, 1) if eps_growth_raw > 0 else None,
                },
            },
            "metrics": {
                "rsi":              round(rsi_now,    1),
                "rast_3m":          round(rast_3m,    1),
                "dist_10_200":      round(d10_200,    1),
                "dist_50_200":      round(d50_200,    1),
                "pe_stretch":       round(pe_stretch, 1),
                "strmina":          round(strmina,    1),
                "eps_ma_ratio":     eps_ma_ratio,
                "eps_ma_red":       round(eps_ma_red, 1),
                "ma50_growth":      round(ma50_growth, 1),
                "eps_growth_pct":   round(eps_growth_raw * 100, 1) if eps_growth_raw > 0 else None,
            },
            "chart": {
                "dates":  dates,
                "prices": _safe_list(close),
                "ma10":   _safe_list(ma10),
                "ma50":   _safe_list(ma50),
                "ma200":  _safe_list(ma200),
                "rsi":    [round(float(v), 1) if not np.isnan(v) else None for v in rsi_s.values],
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


def _run_sell(tickers: list[str], min_score: float = 0):
    _sell_cache["scanning"] = True
    _sell_cache["total"]    = len(tickers)
    _sell_cache["done"]     = 0
    results = []

    for ticker in tickers:
        try:
            info      = dp.get_info(ticker)
            _5y_start = date.today().replace(year=date.today().year - 5).isoformat()
            data      = dp.get_history_weekly(ticker, start=_5y_start)
            if len(data) < 52:
                continue

            close = pd.to_numeric(data["Close"].squeeze(), errors="coerce").dropna()
            ma10  = close.rolling(10).mean()
            ma50  = close.rolling(50).mean()
            ma200 = close.rolling(200).mean()
            ma100 = close.rolling(100).mean()
            rsi   = _rsi_series(close)

            p0, p1, p2  = float(close.iloc[-1]), float(close.iloc[-2]), float(close.iloc[-3])
            rsi_now     = float(rsi.iloc[-1])
            d10_200     = (float(ma10.iloc[-1])  - float(ma200.iloc[-1])) / float(ma200.iloc[-1]) * 100
            d50_200     = (float(ma50.iloc[-1])  - float(ma200.iloc[-1])) / float(ma200.iloc[-1]) * 100
            strmina     = (float(ma10.iloc[-1])  - float(ma10.iloc[-11])) / float(ma10.iloc[-11]) * 100
            pe_stretch  = (p0 - float(ma100.iloc[-1])) / float(ma100.iloc[-1]) * 100
            rast_3m     = (p0 - float(close.iloc[-13])) / float(close.iloc[-13]) * 100

            W = _SELL_W
            raw_score = float(min(
                np.interp(rsi_now,    [65,75,85],  [0, W["rsi"]/2,     W["rsi"]]) +
                np.interp(d10_200,    [50,70,100], [0, W["d10"]/2,     W["d10"]]) +
                np.interp(d50_200,    [30,40,60],  [0, W["d50"]/2,     W["d50"]]) +
                np.interp(strmina,    [10,12,20],  [0, W["strmina"]/2, W["strmina"]]) +
                np.interp(pe_stretch, [30,40,60],  [0, W["pe"]/2,      W["pe"]]),
                100.0))

            eps_growth_raw = _safe(info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth"))
            ma50_now   = float(ma50.iloc[-1])
            ma50_52w   = float(ma50.dropna().iloc[-53]) if len(ma50.dropna()) >= 53 else float(ma50.dropna().iloc[0])
            ma50_growth = (ma50_now - ma50_52w) / ma50_52w * 100 if ma50_52w > 0 else 0.0
            eps_ma_ratio, eps_ma_red = _eps_ma_reduction(ma50_growth, eps_growth_raw)
            score = max(0.0, raw_score - eps_ma_red)

            armed     = score >= _SELL_T["armed"]
            parabola  = rast_3m >= _SELL_T["parabola"]
            two_down  = p0 < p1 < p2
            ma10_break= p0 < float(ma10.iloc[-1]) and p1 >= float(ma10.iloc[-2])

            if score >= 99.0 and parabola:
                status, action = "BLOW-OFF TOP",         "TAKOJ PRODAJ"
            elif armed and parabola and two_down:
                status, action = "SELL — KLIMAKS PADEC", "PRODAJ 50%+"
            elif armed and parabola and ma10_break:
                status, action = "SELL — ZLOM 10w MA",   "PRODAJ VSE"
            elif armed and parabola:
                status, action = "PREGRETO",              "Stop-loss tik pod ceno"
            elif armed:
                status, action = "NATEGNJENO",            "Drži, trend stabilen"
            else:
                status, action = "VARNO",                 "Vzdržuj pozicijo"

            if score >= min_score:
                results.append({
                    "ticker":        ticker,
                    "ime":           info.get("shortName") or ticker,
                    "cena":          round(p0, 2),
                    "score":         round(score, 1),
                    "raw_score":     round(raw_score, 1),
                    "eps_ma_ratio":  eps_ma_ratio,
                    "eps_ma_red":    round(eps_ma_red, 1),
                    "status":        status,
                    "action":        action,
                    "rsi":           round(rsi_now, 1),
                    "rast_3m":       round(rast_3m, 1),
                    "dist_10_200":   round(d10_200, 1),
                    "dist_50_200":   round(d50_200, 1),
                    "pe_stretch":    round(pe_stretch, 1),
                })
        except Exception:
            pass
        finally:
            _sell_cache["done"] = _sell_cache.get("done", 0) + 1

    results.sort(key=lambda x: x["score"], reverse=True)
    _sell_cache.update({"results": results, "updated_at": datetime.now().isoformat(), "scanning": False, "done": len(tickers), "total": len(tickers)})
    _save_sell_cache()


# ═══════════════════════════════════════════════════════════════════════════════
# DIVIDEND CAPTURE  (/api/dividends/*)
# Universe: EQUITY-type tickers on NMS/NYQ with forward dividend yield in
# [MIN_DIV_YIELD, MAX_DIV_YIELD]%, sorted by upcoming ex-dividend date.
# Recovery_Score (first-pass — flagged for iteration) estimates how likely/fast
# the stock closes back at or above its pre-ex-div price, i.e. how safely it
# can be flipped shortly after capturing the dividend rather than eating a loss
# roughly equal to the payout.
# ═══════════════════════════════════════════════════════════════════════════════

_div_cache: dict = {"results": [], "updated_at": None, "scanning": False, "done": 0, "total": 0, "error": None}


def _load_div_cache():
    if os.path.exists(DIV_CACHE_FILE):
        try:
            with open(DIV_CACHE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            _div_cache.update(saved)
            _div_cache["scanning"] = False
            print(f"[DIV] Cache loaded — {len(_div_cache.get('results', []))} results")
        except Exception as e:
            print(f"[DIV] Cache load failed: {e}")


def _save_div_cache():
    try:
        with open(DIV_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in _div_cache.items() if k != "scanning"}, f)
    except Exception as e:
        print(f"[DIV] Cache save failed: {e}")


def _fetch_dividend_universe(progress_cb=None) -> list[dict]:
    """Phase 1: US stocks ≥ MIN_DIV_MCAP from Yahoo's screener (the same source
    as the other scanners, each with its own floor), then the same hardened
    per-ticker .info fetch as the growth scanner. Filters to yield in
    [MIN_DIV_YIELD, MAX_DIV_YIELD]% and mcap >= MIN_DIV_MCAP.
    """
    tickers = list(dp.get_ticker_universe(MIN_DIV_MCAP))
    return dp.get_dividend_fundamentals(
        tickers, min_yield=MIN_DIV_YIELD, max_yield=MAX_DIV_YIELD,
        min_mcap=MIN_DIV_MCAP, progress_cb=progress_cb,
    )


def _recovery_stats(close: pd.Series, divs: pd.Series, n_events: int = 8):
    """Historical ex-dividend recovery: for the last n_events ex-div dates, how
    many trading days did the price take to close back at/above its pre-ex-div
    level? Returns (avg_days, pct_within_5d, last_div_amount) or None if there's
    no usable dividend history.
    """
    if divs is None or divs.empty:
        return None
    if close.index.tz is not None:
        close = close.tz_localize(None)
    if divs.index.tz is not None:
        divs = divs.tz_localize(None)

    ex_dates  = divs.index[-n_events:]
    recovered = []
    for ex_date in ex_dates:
        prior = close[close.index < ex_date]
        after = close[close.index >= ex_date]
        if prior.empty or len(after) < 2:
            continue
        pre_price = prior.iloc[-1]
        for i, p in enumerate(after.values):
            if p >= pre_price:
                recovered.append(i)
                break
    if not recovered:
        return None
    avg_days     = sum(recovered) / len(recovered)
    pct_within_5 = sum(1 for d in recovered if d <= 5) / len(recovered) * 100
    return round(avg_days, 1), round(pct_within_5, 0), float(divs.iloc[-1])


def _dividend_recovery_score(pct_within_5: float, rsi_now: float, dist_ma: float, yld: float) -> float:
    """First-pass Recovery Score (0-100) — placeholder weights, flagged for
    iteration once the pipeline is validated end-to-end on real output. Blend:
      50% historical recovery reliability (% of last events recovered <=5d)
      25% RSI (oversold = more bounce room)
      15% momentum (price vs its 50d MA — an uptrend absorbs the drop faster)
      10% yield magnitude (lower yield in-range = smaller drop to overcome)
    """
    recovery_pts = pct_within_5 * 0.50
    rsi_pts      = float(np.interp(rsi_now, [20, 35, 50, 65, 80], [25, 22, 15, 8, 3]))
    mom_pts      = float(np.interp(dist_ma, [-15, -5, 0, 5, 15], [15, 14, 11, 7, 3]))
    yield_pts    = float(np.interp(yld, [MIN_DIV_YIELD, 5, MAX_DIV_YIELD], [10, 6, 2]))
    return round(float(np.clip(recovery_pts + rsi_pts + mom_pts + yield_pts, 0, 100)), 1)


def _run_dividend_scan():
    _div_cache["scanning"] = True
    _div_cache["error"]    = None
    try:
        _run_dividend_scan_inner()
    except Exception as e:
        print(f"[DIV] FATAL: {e}")
        _div_cache["error"] = f"Scan failed: {e}"
    finally:
        _div_cache["scanning"] = False
        _save_div_cache()


def _run_dividend_scan_inner():
    print("[DIV] Phase 1 — dividend yield fundamentals for stocks from Yahoo's screener…")

    def _ph1_progress(done, total):
        _div_cache["done"]  = done
        _div_cache["total"] = total

    candidates = _fetch_dividend_universe(progress_cb=_ph1_progress)
    print(f"[DIV] Phase 1 → {len(candidates)} candidates, yield {MIN_DIV_YIELD}-{MAX_DIV_YIELD}%, mcap>{MIN_DIV_MCAP/1e6:.0f}M; starting Phase 2…")

    _div_cache["total"] = len(candidates)
    _div_cache["done"]  = 0
    today_str = datetime.utcnow().date().isoformat()
    results: list[dict] = []

    for i, cand in enumerate(candidates, 1):
        ticker = cand["ticker"]
        _div_cache["done"] = i
        if i % 20 == 0:
            print(f"  [{i}/{len(candidates)}] found={len(results)}")
        try:
            tk  = yf.Ticker(ticker)
            cal = dp._yf_call(lambda t=tk: t.calendar, timeout=10, default=None) or {}
            ex_date_str  = _fmt_ts(cal.get("Ex-Dividend Date"))
            pay_date_str = _fmt_ts(cal.get("Dividend Date"))
            if not ex_date_str or ex_date_str <= today_str:
                continue  # stale (calendar not yet updated with the next date) or missing

            data = dp._yf_call(lambda t=tk: t.history(period="3y", interval="1d", auto_adjust=False),
                                timeout=20, default=None)
            if data is None or data.empty or len(data) < 60:
                continue
            close = data["Close"].dropna()

            divs = dp._yf_call(lambda t=tk: t.dividends, timeout=10, default=None)
            rec  = _recovery_stats(close, divs)
            if rec is None:
                continue
            avg_days, pct_within_5, last_amount = rec

            rsi_now = float(_rsi_series(close).iloc[-1])
            ma50    = close.rolling(50).mean()
            dist_ma = float((close.iloc[-1] - ma50.iloc[-1]) / ma50.iloc[-1] * 100) if not pd.isna(ma50.iloc[-1]) else 0.0

            eps_growth = cand["eps_growth"]
            score = _dividend_recovery_score(pct_within_5, rsi_now, dist_ma, cand["div_yield"])

            results.append({
                "ticker":            ticker,
                "ime":               cand["short_name"],
                "sektor":            cand["sector"],
                "cena":              round(float(close.iloc[-1]), 2),
                "div_yield":         round(cand["div_yield"], 2),
                "div_amount":        round(last_amount, 3),
                "ex_date":           ex_date_str,
                "pay_date":          pay_date_str,
                "eps_growth":        round(eps_growth * 100, 1) if eps_growth is not None else None,
                "avg_recovery_days": avg_days,
                "pct_recovered_5d":  pct_within_5,
                "rsi":               round(rsi_now, 1),
                "dist_ma50":         round(dist_ma, 1),
                "recovery_score":    score,
                "mcap":              _fmt_mcap(cand["mcap"]),
            })
        except Exception as e:
            print(f"[DIV] {ticker} skipped: {type(e).__name__}: {e}")
            continue

    results.sort(key=lambda x: x["ex_date"])
    _div_cache.update({
        "results":    results,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    })
    print(f"[DIV] Done — {len(results)} candidates.")


@app.get("/api/dividends/results")
def get_dividend_results():
    return _div_cache


@app.post("/api/dividends/scan")
def scan_dividends(background_tasks: BackgroundTasks):
    if _div_cache["scanning"]:
        return {"message": "Dividend scan already running"}
    background_tasks.add_task(_run_dividend_scan)
    return {"message": "Dividend capture scan started"}


# ═══════════════════════════════════════════════════════════════════════════════
# DIP CAPTURE  (/api/dips/*)
# Short-term buy-the-dip scanner for margin trades: a stock still in a longer
# uptrend (price > 200d MA) that has just dropped 5-10% from its own recent
# local high. NOT the same thing as Bottom Finder (that detects rare, deep
# 20%+ corrections at the 200-WEEK MA, 2-4x/decade) — this is fast, frequent,
# daily-timeframe mean-reversion, sized for a tight take-profit (+5% default).
#
# Three-phase funnel (progressively more expensive, same principle as the
# other scanners): Phase 1 = cheap .info uptrend gate; Phase 2 = fetch real
# daily bars, confirm a fresh dip is actually happening right now; Phase 3 =
# only for confirmed dips, compute the stock's own historical reliability at
# this exact setup (mirrors the ex-dividend recovery approach validated for
# Dividend Capture) plus RSI/support/volume/relative-to-sector context.
# ═══════════════════════════════════════════════════════════════════════════════

_dip_cache: dict = {"results": [], "updated_at": None, "scanning": False, "done": 0, "total": 0, "error": None}


def _load_dip_cache():
    if os.path.exists(DIP_CACHE_FILE):
        try:
            with open(DIP_CACHE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            _dip_cache.update(saved)
            _dip_cache["scanning"] = False
            print(f"[DIP] Cache loaded — {len(_dip_cache.get('results', []))} results")
        except Exception as e:
            print(f"[DIP] Cache load failed: {e}")


def _save_dip_cache():
    try:
        with open(DIP_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in _dip_cache.items() if k != "scanning"}, f)
    except Exception as e:
        print(f"[DIP] Cache save failed: {e}")


def _current_dip_check(close: pd.Series):
    """Phase 2: is there a fresh drop from the local high within the last
    DIP_LOOKBACK_DAYS trading days, right now — shallow (DIP_DROP_LO-HI%) or
    deep (DIP_DEEP_LO-HI%)?

    Trend qualification (EITHER path, checked here with real bars rather than
    a .info snapshot — see below for why):
      (a) price > 200d MA, OR
      (b) a local high within the last DIP_MOMENTUM_WINDOW_DAYS was itself
          >=DIP_MOMENTUM_MIN above the 52-week low — real recent strength,
          even if the stock has since pulled back below both MAs.
    Path (b) has to use the actual peak, not today's price: checking "is
    TODAY'S price >=25% above the 52w low" (a cheap .info-only check) fails
    for exactly the case it's meant to catch — a stock like ADSK rallied +39%
    off its 52w low to $260.66, then pulled back to $216.10, which is only
    +15% above that low. The pullback itself eats the cushion a snapshot
    check would rely on, so this needs the real price series (Phase 2), not
    Phase 1's .info fields — Phase 1 now only does a cheap mcap filter.

    Returns (tier, drop_pct, local_high, entry_price) or None.
    """
    if len(close) < 260:
        return None
    entry = float(close.iloc[-1])

    ma200       = close.rolling(200).mean()
    above_ma200 = not pd.isna(ma200.iloc[-1]) and entry > ma200.iloc[-1]

    low_52w     = float(close.iloc[-252:].min())
    recent_high = float(close.iloc[-DIP_MOMENTUM_WINDOW_DAYS:].max())
    strong_rally = low_52w > 0 and recent_high >= low_52w * (1 + DIP_MOMENTUM_MIN)

    if not (above_ma200 or strong_rally):
        return None

    window     = close.iloc[-(DIP_LOOKBACK_DAYS + 1):]
    local_high = float(window.max())
    drop_pct   = (local_high - entry) / local_high * 100
    if DIP_DROP_LO <= drop_pct <= DIP_DROP_HI:
        return "shallow", drop_pct, local_high, entry
    if DIP_DEEP_LO < drop_pct <= DIP_DEEP_HI:
        return "deep", drop_pct, local_high, entry
    return None


def _historical_dip_reliability(close: pd.Series, drop_lo: float, drop_hi: float):
    """Phase 3 core factor: scan the stock's OWN history for past occurrences
    of a drop_lo-drop_hi% pullback from a recent local high (same tier as the
    current setup — apples-to-apples comparison), and measure how often / how
    fast price went on to close >=5% above the entry within the next 40
    trading days. Trend state at the time is NOT filtered here (that's scored
    separately, current-only, via _trend_strength_score) — this is purely
    "given this drop shape, what happened next", the same validated logic
    used to gut-check the concept on NVDA/AVGO/CRM/etc before building this
    pipeline. Returns (n_events, hit_rate_pct, avg_days_to_profit) or None.
    """
    if len(close) < 260:
        return None
    n = len(close)
    profit_days_list: list[int | None] = []
    last_idx = -999
    for i in range(60, n):
        p = float(close.iloc[i])
        window_start = max(0, i - DIP_LOOKBACK_DAYS)
        local_high = float(close.iloc[window_start:i + 1].max())
        drop_pct = (local_high - p) / local_high * 100
        if not (drop_lo <= drop_pct <= drop_hi):
            continue
        if i - last_idx < 15:   # dedup — same pullback, not a new event
            continue
        last_idx = i
        target = p * 1.05
        future = close.iloc[i + 1:i + 41]
        hit = None
        for j, fp in enumerate(future.values, 1):
            if fp >= target:
                hit = j
                break
        profit_days_list.append(hit)
    if not profit_days_list:
        return None
    hits = [d for d in profit_days_list if d is not None]
    hit_rate = len(hits) / len(profit_days_list) * 100
    avg_days = round(sum(hits) / len(hits), 1) if hits else None
    return len(profit_days_list), round(hit_rate, 0), avg_days


def _trend_strength_score(price: float, ma50: float, ma200: float) -> float:
    """Weighted trend-context score (0-18 pts feeding into Dip Score) — MA200
    (slower, more reliable trend confirmation) counts 2x MA50 (faster, catches
    a recent rally the 200d average hasn't caught up to yet). Replaces the old
    hard 'must be above MA200' gate: a stock like ADSK (+39% off its 52w low,
    now below both MAs after a sharp pullback) still gets evaluated, just
    scored lower here instead of being silently excluded.
    """
    pts = 0.0
    if ma200 is not None and not pd.isna(ma200) and price > ma200:
        pts += 12.0
    if ma50 is not None and not pd.isna(ma50) and price > ma50:
        pts += 6.0
    return pts


def _sector_recent_drop(sector: str):
    """% drop of the stock's sector ETF over the same lookback window — the
    yardstick for telling a market-wide/beta dip from an idiosyncratic
    (stock-specific news) one. None if the sector or its ETF data is unavailable.
    """
    etf = SECTOR_ETF_MAP.get(sector or "")
    if not etf:
        return None
    data = dp.get_history_daily(etf, period="1mo")
    if data.empty or len(data) < DIP_LOOKBACK_DAYS + 1:
        return None
    close  = data["Close"].dropna()
    window = close.iloc[-(DIP_LOOKBACK_DAYS + 1):]
    high   = float(window.max())
    now    = float(close.iloc[-1])
    return (high - now) / high * 100


def _dip_score(hit_rate, avg_days, rsi_now, dist_ma50, vol_ratio, idiosyncratic, trend_pts) -> float:
    """Dip Score (0-100) — first-pass weights, flagged for iteration once
    real output is reviewed (same approach as Dividend Capture's Recovery
    Score). Blend:
      35% historical reliability (% of this stock's past similar-tier dips
          that closed >=5% above entry within 40 trading days)
      18% trend strength — see _trend_strength_score (weighted MA200/MA50,
          not a hard gate — a below-both-MAs candidate like ADSK still gets
          evaluated, just loses these points instead of being excluded)
      15% RSI (oversold = more bounce room)
      10% distance from 50d MA (near support = safer entry than free-falling
          through it)
      10% volume signature on the drop (elevated volume = capitulation,
          historically favors a bounce over a low-volume drift lower)
      12% idiosyncratic-move penalty (dropped notably more than its own
          sector = possible stock-specific bad news, not just beta — flagged
          rather than silently scored the same as a market-wide dip)
    """
    rel_pts  = (hit_rate or 0) * 0.35
    rsi_pts  = float(np.interp(rsi_now, [20, 35, 50, 65, 80], [15, 13, 9, 4, 1]))
    supp_pts = float(np.interp(abs(dist_ma50), [0, 3, 8, 15], [10, 8, 4, 1]))
    vol_pts  = float(np.interp(vol_ratio, [0.8, 1.2, 1.8, 3.0], [2, 5, 8, 10]))
    idio_pts = 3.0 if idiosyncratic else 12.0
    return round(float(np.clip(rel_pts + trend_pts + rsi_pts + supp_pts + vol_pts + idio_pts, 0, 100)), 1)


def _run_dip_scan():
    _dip_cache["scanning"] = True
    _dip_cache["error"]    = None
    try:
        _run_dip_scan_inner()
    except Exception as e:
        print(f"[DIP] FATAL: {e}")
        _dip_cache["error"] = f"Scan failed: {e}"
    finally:
        _dip_cache["scanning"] = False
        _save_dip_cache()


def _run_dip_scan_inner():
    print("[DIP] Phase 1 — trend gate for stocks from Yahoo's screener…")

    def _ph1_progress(done, total):
        _dip_cache["done"]  = done
        _dip_cache["total"] = total

    tickers    = list(dp.get_ticker_universe(MIN_DIP_MCAP))
    candidates = dp.get_dip_trend_fundamentals(tickers, min_mcap=MIN_DIP_MCAP, progress_cb=_ph1_progress)
    print(f"[DIP] Phase 1 → {len(candidates)} candidates; starting Phase 2 (fresh-dip check)…")

    _dip_cache["total"] = len(candidates)
    _dip_cache["done"]  = 0
    results: list[dict] = []
    sector_drop_cache: dict = {}

    for i, cand in enumerate(candidates, 1):
        ticker = cand["ticker"]
        _dip_cache["done"] = i
        if i % 20 == 0:
            print(f"  [{i}/{len(candidates)}] found={len(results)}")
        try:
            data = dp.get_history_daily(ticker, period="5y")
            if data.empty or len(data) < 210:
                continue
            close = data["Close"].dropna()

            dip = _current_dip_check(close)
            if dip is None:
                continue
            tier, drop_pct, local_high, entry = dip
            drop_lo, drop_hi = (DIP_DROP_LO, DIP_DROP_HI) if tier == "shallow" else (DIP_DEEP_LO, DIP_DEEP_HI)

            rel = _historical_dip_reliability(close, drop_lo, drop_hi)
            if rel is None:
                continue
            n_events, hit_rate, avg_days = rel

            rsi_now   = float(_rsi_series(close).iloc[-1])
            ma50_s    = close.rolling(50).mean()
            ma200_s   = close.rolling(200).mean()
            ma50      = float(ma50_s.iloc[-1]) if not pd.isna(ma50_s.iloc[-1]) else None
            ma200     = float(ma200_s.iloc[-1]) if not pd.isna(ma200_s.iloc[-1]) else None
            dist_ma50 = ((entry - ma50) / ma50 * 100) if ma50 else 0.0
            trend_pts = _trend_strength_score(entry, ma50, ma200)

            vol     = data["Volume"].dropna()
            avg_vol = float(vol.iloc[-21:-1].mean()) if len(vol) >= 21 else float(vol.mean() or 0)
            vol_ratio = float(vol.iloc[-1] / avg_vol) if avg_vol > 0 else 1.0

            sector = cand["sector"]
            if sector not in sector_drop_cache:
                sector_drop_cache[sector] = _sector_recent_drop(sector)
            sector_drop_pct = sector_drop_cache[sector]
            idiosyncratic   = sector_drop_pct is not None and drop_pct > sector_drop_pct + 3.0

            score = _dip_score(hit_rate, avg_days, rsi_now, dist_ma50, vol_ratio, idiosyncratic, trend_pts)

            results.append({
                "ticker":          ticker,
                "ime":             cand["short_name"],
                "sektor":          sector,
                "cena":            round(entry, 2),
                "tier":            tier,
                "drop_pct":        round(drop_pct, 1),
                "local_high":      round(local_high, 2),
                "take_profit":     round(entry * 1.05, 2),
                "hist_events":     n_events,
                "hist_hit_rate":   hit_rate,
                "hist_avg_days":   avg_days,
                "rsi":             round(rsi_now, 1),
                "dist_ma50":       round(dist_ma50, 1),
                "above_ma200":     bool(ma200 and entry > ma200),
                "vol_ratio":       round(vol_ratio, 2),
                "idiosyncratic":   idiosyncratic,
                "sector_drop_pct": round(sector_drop_pct, 1) if sector_drop_pct is not None else None,
                "dip_score":       score,
                "mcap":            _fmt_mcap(cand["mcap"]),
            })
        except Exception as e:
            print(f"[DIP] {ticker} skipped: {type(e).__name__}: {e}")
            continue

    results.sort(key=lambda x: x["dip_score"], reverse=True)
    _dip_cache.update({
        "results":    results,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    })
    print(f"[DIP] Done — {len(results)} candidates.")


@app.get("/api/dips/results")
def get_dip_results():
    return _dip_cache


@app.post("/api/dips/scan")
def scan_dips(background_tasks: BackgroundTasks):
    if _dip_cache["scanning"]:
        return {"message": "Dip scan already running"}
    background_tasks.add_task(_run_dip_scan)
    return {"message": "Dip capture scan started"}


# ═══════════════════════════════════════════════════════════════════════════════
# BOTTOM FINDER  (/api/bottom/*)
# Detects confirmed historical price bottoms and scores current conditions
# against those historical buy-point fingerprints.
# ═══════════════════════════════════════════════════════════════════════════════

NASDAQ100: list[str] = list(dict.fromkeys([
    # Big Tech
    "AAPL","MSFT","NVDA","AMZN","META","GOOGL","GOOG","TSLA",
    # Semiconductors
    "AVGO","AMD","QCOM","TXN","INTC","MU","AMAT","LRCX","KLAC",
    "ADI","MCHP","ON","NXPI","MRVL","MPWR",
    # Software & Cloud
    "INTU","ADSK","SNPS","CDNS","ANSS","WDAY","TEAM","MDB","SNOW",
    # Cybersecurity
    "PANW","CRWD","FTNT","ZS","OKTA","DDOG","NET",
    # E-commerce & Internet
    "COST","BKNG","MELI","ABNB","PDD","JD","BIDU","NTES","TCOM",
    # Streaming & Media
    "NFLX","EA","TTWO","RBLX","TTD",
    # Biotech & Healthcare
    "AMGN","GILD","REGN","VRTX","BIIB","MRNA","IDXX","DXCM","ISRG","ILMN","ALGN",
    # Fintech
    "PYPL","COIN",
    # Industrial & Services
    "ADP","PAYX","CTAS","FAST","ODFL","CPRT","ORLY","PCAR","CSX","VRSK",
    # Consumer
    "ROST","DLTR","SBUX","KDP","MNST","PEP","MDLZ","LULU",
    # Growth / Other
    "PLTR","APP","SHOP","TMUS","ARM","ASML","AZN","CTSH","GEHC",
]))


def _detect_bottoms(
    close: pd.Series,
    rsi_s: pd.Series,
    ma50:  pd.Series,
    ma200: pd.Series,
    vol:   pd.Series,
) -> list[dict]:
    """
    Detects major market bottoms — 2-4× per decade for quality growth stocks.

    Primary signal: price at or below the 200-week SMA (the defining feature
    of real bottoms like MSFT/META/AMZN in 2022, 2020 COVID, 2018 Q4).

    Requirements (ALL must be met):
      1. Price is within 10% of MA200 from below  (dist_200 <= +10%)
      2. Price dropped >= 20% from the 2-year high (real correction, not noise)
      3. RSI < 45 (stock is oversold)
      4. Local minimum within ±8 week window
      5. Price recovers >= 20% within 52 weeks (confirmed — not just a dead-cat)
    """
    prices = close.values
    rsi_v  = rsi_s.values
    ma200v = ma200.values
    n      = len(prices)
    found  = []

    for i in range(104, n - 52):
        p     = float(prices[i])
        r     = float(rsi_v[i])
        m200  = float(ma200v[i]) if not np.isnan(ma200v[i]) else p

        # 1. PRIMARY SIGNAL: price at or near/below MA200 (within +10% from below)
        dist_200 = (p - m200) / m200 * 100
        if dist_200 > 10.0:        # more than 10% above MA200 = not a bottom zone
            continue

        # 2. RSI must be oversold
        if np.isnan(r) or r > 45:
            continue

        # 3. Local minimum: no bar within ±8 weeks is lower
        lo, hi = max(0, i - 8), min(n, i + 9)
        if float(prices[lo:hi].min()) < p:
            continue

        # 4. Significant correction from 2-year peak (filters out sideways noise)
        peak     = float(prices[max(0, i - 104):i].max())
        drop_pct = (p - peak) / peak * 100
        if drop_pct > -20.0:
            continue

        # 5. Confirmed: price recovers >= 20% within next 52 weeks
        future_hi = float(prices[i:min(n, i + 52)].max())
        recovery  = (future_hi - p) / p * 100
        if recovery < 20.0:
            continue

        m50_v = float(ma50.values[i]) if not np.isnan(ma50.values[i]) else p

        avg_vol = float(vol.iloc[max(0, i - 20):i].mean())
        vol_r   = round(float(vol.values[i]) / avg_vol, 2) if avg_vol > 0 else 1.0

        found.append({
            "idx":          i,
            "date":         close.index[i].strftime("%Y-%m-%d"),
            "price":        round(p, 2),
            "rsi":          round(r, 1),
            "drop_pct":     round(drop_pct, 1),
            "recovery_pct": round(recovery, 1),
            "dist_50":      round((p - m50_v) / m50_v  * 100, 1),
            "dist_200":     round(dist_200, 1),
            "vol_ratio":    vol_r,
        })

    # Deduplicate: bottoms within 26 weeks = same bear market, keep the lowest
    deduped: list[dict] = []
    for b in found:
        if deduped and b["idx"] - deduped[-1]["idx"] < 26:
            if b["price"] < deduped[-1]["price"]:
                deduped[-1] = b
        else:
            deduped.append(b)

    return deduped


def _bottom_score(current: dict, hist: list[dict]) -> dict:
    """
    Score current conditions against historical bottom fingerprint.
    If a trained ML model exists: use global mus/weights/scales.
    Otherwise: use per-stock averages + fixed weights (fallback).
    """
    if not hist and _BOTTOM_MODEL is None:
        return {"score": 0.0, "n_bottoms": 0, "hist_avg": None, "components": {}, "model_used": False}

    if _BOTTOM_MODEL is not None:
        ha = _BOTTOM_MODEL["mus"]
        ws = _BOTTOM_MODEL["weights"]
        sc = _BOTTOM_MODEL["scales"]
        n_ref = _BOTTOM_MODEL.get("n_pos", len(hist))
        model_used = True
    else:
        def _avg(key: str) -> float:
            return float(np.mean([b[key] for b in hist]))
        def _std(key: str) -> float:
            return max(float(np.std([b[key] for b in hist])), 3.0)
        ha = {k: round(_avg(k), 1) for k in _BOTTOM_KEYS}
        ws = {"rsi": 20.0, "drop_pct": 25.0, "dist_50": 25.0, "dist_200": 25.0, "vol_ratio": 5.0}
        sc = {"rsi": 10.0, "drop_pct": 8.0,  "dist_50": 8.0,  "dist_200": 8.0,  "vol_ratio": 1.5}
        n_ref = len(hist)
        model_used = False

    def sim(key: str) -> float:
        diff = abs(float(current.get(key) or 0) - float(ha[key]))
        return float(np.exp(-0.5 * (diff / max(float(sc[key]), 0.5)) ** 2) * float(ws[key]))

    c_rsi  = sim("rsi")
    c_drop = sim("drop_pct")
    c_d50  = sim("dist_50")
    c_d200 = sim("dist_200")
    c_vol  = sim("vol_ratio")
    score  = round(min(100.0, c_rsi + c_drop + c_d50 + c_d200 + c_vol), 1)

    return {
        "score":      score,
        "n_bottoms":  n_ref,
        "hist_avg":   ha,
        "model_used": model_used,
        "components": {
            "rsi":     {"current": current.get("rsi"),      "hist": ha["rsi"],      "score": round(c_rsi,1),  "max": round(ws["rsi"],1),      "label": "RSI (14w)"},
            "drop":    {"current": current.get("drop_pct"), "hist": ha["drop_pct"], "score": round(c_drop,1), "max": round(ws["drop_pct"],1),  "label": "Padec od 52w High (%)"},
            "dist_50": {"current": current.get("dist_50"),  "hist": ha["dist_50"],  "score": round(c_d50,1),  "max": round(ws["dist_50"],1),   "label": "Dist. od MA50 (%)"},
            "dist_200":{"current": current.get("dist_200"), "hist": ha["dist_200"], "score": round(c_d200,1), "max": round(ws["dist_200"],1),  "label": "Dist. od MA200 (%)"},
            "vol":     {"current": current.get("vol_ratio"),"hist": ha["vol_ratio"],"score": round(c_vol,1),  "max": round(ws["vol_ratio"],1), "label": "Volume spike (ratio)"},
        },
    }


def _bottom_analyze_ticker(ticker: str) -> dict:
    info       = dp.get_info(ticker)
    _10y_start = date.today().replace(year=date.today().year - 10).isoformat()
    data       = dp.get_history_weekly(ticker, start=_10y_start)
    if len(data) < 156:
        raise ValueError("Premalo podatkov (< 3 leta tedenskih podatkov)")

    close = pd.to_numeric(data["Close"].squeeze(),  errors="coerce").dropna()
    vol   = pd.to_numeric(data["Volume"].squeeze(), errors="coerce").fillna(0)
    vol   = vol.reindex(close.index).fillna(0)

    ma50  = close.rolling(50).mean()
    ma200 = close.rolling(200).mean()
    rsi_s = _rsi_series(close)

    bottoms = _detect_bottoms(close, rsi_s, ma50, ma200, vol)

    # Retroactive OGM Bottom score for each historical bottom:
    # score each bottom against all OTHER bottoms as reference
    for j, b in enumerate(bottoms):
        others = [x for k, x in enumerate(bottoms) if k != j]
        if others:
            b_metrics = {"rsi": b["rsi"], "drop_pct": b["drop_pct"],
                         "dist_50": b["dist_50"], "dist_200": b["dist_200"],
                         "vol_ratio": b["vol_ratio"]}
            b["ogm_bottom"] = _bottom_score(b_metrics, others)["score"]
        else:
            b["ogm_bottom"] = None

    p0        = float(close.iloc[-1])
    high_52w  = float(close.iloc[-52:].max()) if len(close) >= 52 else float(close.max())
    m50_now   = float(ma50.iloc[-1])  if not pd.isna(ma50.iloc[-1])  else p0
    m200_now  = float(ma200.iloc[-1]) if not pd.isna(ma200.iloc[-1]) else p0
    avg_vol_n = float(vol.iloc[-20:].mean()) or 1.0

    current = {
        "rsi":       round(float(rsi_s.iloc[-1]), 1),
        "drop_pct":  round((p0 - high_52w) / high_52w * 100, 1),
        "dist_50":   round((p0 - m50_now)  / m50_now  * 100, 1),
        "dist_200":  round((p0 - m200_now) / m200_now * 100, 1),
        "vol_ratio": round(float(vol.iloc[-1]) / avg_vol_n, 2),
    }

    analysis = _bottom_score(current, bottoms)

    def _sl(s: pd.Series) -> list:
        return [round(float(v), 2) if not np.isnan(v) else None for v in s.values]

    rev_growth = _safe(info.get("revenueGrowth") or 0)
    eps_growth = _safe(info.get("earningsGrowth") or 0)

    return {
        "ticker":      ticker,
        "ime":         info.get("shortName") or ticker,
        "sektor":      info.get("sector", "N/A"),
        "mcap":        _fmt_mcap(info.get("marketCap")),
        "cena":        round(p0, 2),
        "high_52w":    round(high_52w, 2),
        "rev_growth":  round(rev_growth * 100, 1),
        "eps_growth":  round(eps_growth * 100, 1),
        "gross_margin":round(_safe(info.get("grossMargins") or 0) * 100, 1),
        "score":       analysis["score"],
        "n_bottoms":   analysis["n_bottoms"],
        "hist_avg":    analysis["hist_avg"],
        "model_used":  analysis.get("model_used", False),
        "current":     current,
        "components":  analysis["components"],
        "bottoms":     [{"date":b["date"],"price":b["price"],"rsi":b["rsi"],
                         "drop_pct":b["drop_pct"],"recovery_pct":b["recovery_pct"],
                         "dist_50":b["dist_50"],"dist_200":b["dist_200"],
                         "vol_ratio":b["vol_ratio"],
                         "ogm_bottom":b.get("ogm_bottom")} for b in bottoms],
        "chart": {
            "dates":         [d.strftime("%Y-%m-%d") for d in close.index],
            "prices":        _sl(close),
            "ma50":          _sl(ma50),
            "ma200":         _sl(ma200),
            "rsi":           [round(float(v),1) if not np.isnan(v) else None for v in rsi_s.values],
            "bottom_dates":  [b["date"]  for b in bottoms],
            "bottom_prices": [b["price"] for b in bottoms],
        },
    }


# ─── OGM Bottom ML model ──────────────────────────────────────────────────────
_BOTTOM_MODEL_FILE = Path(__file__).parent / "ogm_bottom_model.json"
_BOTTOM_MODEL: dict | None = None

def _load_bottom_model():
    global _BOTTOM_MODEL
    if _BOTTOM_MODEL_FILE.exists():
        try:
            with open(_BOTTOM_MODEL_FILE) as f:
                _BOTTOM_MODEL = json.load(f)
        except Exception:
            _BOTTOM_MODEL = None

_load_bottom_model()

# Stocks used as training corpus — quality growth names with clear historical cycles
_TRAIN_TICKERS = [
    "MSFT","AAPL","META","AMZN","NVDA","GOOGL","TSLA",
    "MELI","COST","NFLX","PANW","CRWD","ADBE","CRM","INTU",
    "V","MA","SHOP","DDOG","NET","PLTR","AVGO","AMD",
    "MU","LRCX","KLAC","AMAT","TXN","SNPS","CDNS",
]

_BOTTOM_KEYS = ["rsi", "drop_pct", "dist_50", "dist_200", "vol_ratio"]
_bottom_train_status: dict = {"running": False, "log": [], "result": None}


def _collect_training_data() -> tuple[np.ndarray, np.ndarray, list]:
    """
    For each training ticker: detect confirmed bottoms (positive) and
    sample non-bottom periods every 6 weeks (negative).
    Returns (pos_matrix, neg_matrix, ticker_stats).
    """
    pos, neg, stats = [], [], []
    for ticker in _TRAIN_TICKERS:
        try:
            _15y_start = date.today().replace(year=date.today().year - 15).isoformat()
            data  = dp.get_history_weekly(ticker, start=_15y_start)
            if len(data) < 200:
                continue
            close = pd.to_numeric(data["Close"].squeeze(),  errors="coerce").dropna()
            vol   = pd.to_numeric(data["Volume"].squeeze(), errors="coerce").fillna(0)
            vol   = vol.reindex(close.index).fillna(0)
            ma50  = close.rolling(50).mean()
            ma200 = close.rolling(200).mean()
            rsi_s = _rsi_series(close)

            bottoms = _detect_bottoms(close, rsi_s, ma50, ma200, vol)
            if not bottoms:
                stats.append({"ticker": ticker, "n_bottoms": 0})
                continue

            bot_idx = {b["idx"] for b in bottoms}
            for b in bottoms:
                pos.append([b[k] for k in _BOTTOM_KEYS])

            prices = close.values
            n = len(prices)
            for i in range(104, n - 52, 6):
                if any(abs(i - bi) < 16 for bi in bot_idx):
                    continue
                p = float(prices[i])
                r = float(rsi_s.values[i])
                if np.isnan(r): continue
                m50v  = float(ma50.values[i])  if not np.isnan(ma50.values[i])  else p
                m200v = float(ma200.values[i]) if not np.isnan(ma200.values[i]) else p
                h2y   = float(prices[max(0, i-104):i].max())
                drop  = (p - h2y) / h2y * 100
                avg_v = float(vol.iloc[max(0, i-20):i].mean()) or 1.0
                neg.append([
                    round(r, 1),
                    round(drop, 1),
                    round((p - m50v)  / m50v  * 100, 1),
                    round((p - m200v) / m200v * 100, 1),
                    round(float(vol.values[i]) / avg_v, 2),
                ])
            stats.append({"ticker": ticker, "n_bottoms": len(bottoms)})
        except Exception:
            pass

    return np.array(pos, dtype=float), np.array(neg, dtype=float), stats


def _run_train_model():
    """
    Optimize weights [w1..w5] and Gaussian scales [s1..s5] to separate
    confirmed bottoms (target=100) from non-bottom periods (target=0).

    Loss = MSE of bottom scores from 100
         + consistency penalty (std of bottom scores should be low)
         + penalty for high non-bottom scores
    """
    from scipy.optimize import minimize

    global _BOTTOM_MODEL
    _bottom_train_status.update({"running": True, "log": [], "result": None})

    def log(msg: str):
        _bottom_train_status["log"].append(msg)

    try:
        log("Zbiranje podatkov za trening…")
        pos, neg, ticker_stats = _collect_training_data()
        n_pos, n_neg = len(pos), len(neg)
        log(f"Pozitivnih vzorcev (dna): {n_pos} | Negativnih: {n_neg}")

        if n_pos < 10:
            _bottom_train_status["result"] = {"error": f"Premalo dna ({n_pos}). Potrebno ≥ 10."}
            return

        # Global fingerprint — mean metrics at confirmed bottoms
        mu = pos.mean(axis=0)
        log(f"Globalno povprečje dna: RSI={mu[0]:.1f}, drop={mu[1]:.1f}%, dist50={mu[2]:.1f}%, dist200={mu[3]:.1f}%, vol={mu[4]:.2f}x")

        def score_batch(X: np.ndarray, w: np.ndarray, s: np.ndarray) -> np.ndarray:
            diffs = np.abs(X - mu[None, :]) / np.maximum(s[None, :], 0.5)
            return (np.exp(-0.5 * diffs**2) * w[None, :]).sum(axis=1)

        def objective(params: np.ndarray) -> float:
            w_raw = np.abs(params[:5]) + 0.1
            s_raw = np.abs(params[5:]) + 0.5
            w = w_raw / w_raw.sum() * 100        # normalize to sum=100

            b = score_batch(pos, w, s_raw)
            n = score_batch(neg, w, s_raw)

            loss = (
                (100.0 - b.mean())**2 * 2.0      # push bottom mean → 100
                + b.std()**2 * 8.0               # minimize spread across bottoms
                + n.mean()**2 * 1.5              # suppress non-bottom scores
            )
            return float(loss)

        # Starting point: current weights + std-based scales
        pos_std = pos.std(axis=0).clip(min=2.0)
        x0 = np.array([14.1, 26.8, 20.9, 25.0, 13.2,   # weights
                        *pos_std.tolist()])               # scales

        log("Optimizacija z L-BFGS-B (do 3000 iteracij)…")
        result = minimize(
            objective, x0,
            method="L-BFGS-B",
            bounds=[(0.5, 70)] * 5 + [(1.0, 60)] * 5,
            options={"maxiter": 3000, "ftol": 1e-12, "gtol": 1e-8},
        )

        w_opt = np.abs(result.x[:5])
        s_opt = np.abs(result.x[5:]) + 0.5
        w_norm = (w_opt / w_opt.sum() * 100).round(1)
        s_opt  = s_opt.round(2)

        b_final = score_batch(pos, w_norm, s_opt)
        n_final = score_batch(neg, w_norm, s_opt)

        log(f"Optimizacija končana. Povprečni score pri dnih: {b_final.mean():.1f} ± {b_final.std():.1f}")
        log(f"Povprečni score izven dna: {n_final.mean():.1f}")
        log(f"Uteži: {dict(zip(_BOTTOM_KEYS, w_norm.tolist()))}")
        log(f"Scale: {dict(zip(_BOTTOM_KEYS, s_opt.tolist()))}")

        model = {
            "weights": dict(zip(_BOTTOM_KEYS, w_norm.tolist())),
            "scales":  dict(zip(_BOTTOM_KEYS, s_opt.tolist())),
            "mus":     dict(zip(_BOTTOM_KEYS, mu.round(2).tolist())),
            "trained_at":           datetime.now().isoformat(),
            "n_pos":                int(n_pos),
            "n_neg":                int(n_neg),
            "mean_bottom_score":    round(float(b_final.mean()), 1),
            "std_bottom_score":     round(float(b_final.std()),  1),
            "mean_non_bottom_score":round(float(n_final.mean()), 1),
            "separation":           round(float(b_final.mean() - n_final.mean()), 1),
            "ticker_stats":         ticker_stats,
        }

        with open(_BOTTOM_MODEL_FILE, "w") as f:
            json.dump(model, f, indent=2)
        _BOTTOM_MODEL = model
        _bottom_train_status["result"] = model
        log("Model shranjen → ogm_bottom_model.json")

    except Exception as e:
        _bottom_train_status["result"] = {"error": str(e)}
        log(f"Napaka: {e}")
    finally:
        _bottom_train_status["running"] = False


@app.post("/api/bottom/train")
async def api_bottom_train(background_tasks: BackgroundTasks):
    if _bottom_train_status["running"]:
        raise HTTPException(409, "Trening že teče")
    background_tasks.add_task(_run_train_model)
    return {"status": "started", "tickers": len(_TRAIN_TICKERS)}


@app.get("/api/bottom/train")
async def api_bottom_train_status():
    return {**_bottom_train_status, "model": _BOTTOM_MODEL}


_bottom_cache: dict = {"results": [], "updated_at": None, "scanning": False, "total": 0, "done": 0}

def _load_bottom_cache():
    if os.path.exists(BOTTOM_CACHE_FILE):
        try:
            with open(BOTTOM_CACHE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            _bottom_cache.update(saved)
            _bottom_cache["scanning"] = False
            print(f"[BOTTOM] Cache loaded — {len(_bottom_cache.get('results', []))} results")
        except Exception as e:
            print(f"[BOTTOM] Cache load failed: {e}")

def _save_bottom_cache():
    try:
        with open(BOTTOM_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in _bottom_cache.items() if k != "scanning"}, f)
    except Exception as e:
        print(f"[BOTTOM] Cache save failed: {e}")


def _run_bottom_scan(tickers: list[str], min_score: float = 0):
    _bottom_cache.update({"scanning": True, "total": len(tickers), "done": 0, "results": []})
    results = []
    for ticker in tickers:
        try:
            d = _bottom_analyze_ticker(ticker)
            rev = d.get("rev_growth")
            if d["score"] >= min_score and (rev is None or rev >= 0.05):
                results.append({
                    "ticker":     d["ticker"],
                    "ime":        d["ime"],
                    "sektor":     d["sektor"],
                    "mcap":       d["mcap"],
                    "cena":       d["cena"],
                    "score":      d["score"],
                    "n_bottoms":  d["n_bottoms"],
                    "rsi":        d["current"]["rsi"],
                    "drop_pct":   d["current"]["drop_pct"],
                    "dist_200":   d["current"]["dist_200"],
                    "rev_growth": d["rev_growth"],
                    "eps_growth": d["eps_growth"],
                })
        except Exception:
            pass
        finally:
            _bottom_cache["done"] += 1
    results.sort(key=lambda x: x["score"], reverse=True)
    _bottom_cache.update({"results": results, "updated_at": datetime.now().isoformat(),
                          "scanning": False, "done": len(tickers), "total": len(tickers)})
    _save_bottom_cache()


@app.get("/api/bottom/analyze/{ticker}")
async def api_bottom_analyze(ticker: str):
    try:
        return _bottom_analyze_ticker(ticker.upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/bottom/scan")
async def api_bottom_scan_start(background_tasks: BackgroundTasks, min_score: float = 0):
    if _bottom_cache["scanning"]:
        raise HTTPException(409, "Scan ze tece")
    background_tasks.add_task(_run_bottom_scan, NASDAQ100, min_score)
    return {"status": "started", "total": len(NASDAQ100)}


@app.get("/api/bottom/scan")
async def api_bottom_scan_status():
    return _bottom_cache


# ─── Market overview ──────────────────────────────────────────────────────────
MARKET_INSTRUMENTS = [
    {"key": "spx",    "symbol": "^GSPC",   "name": "S&P 500"},
    {"key": "ndx",    "symbol": "^NDX",    "name": "Nasdaq 100"},
    {"key": "dji",    "symbol": "^DJI",    "name": "Dow Jones"},
    {"key": "dax",    "symbol": "^GDAXI",  "name": "DAX",     "alt": ["DAX"]},
    {"key": "ftse",   "symbol": "^FTSE",   "name": "FTSE 100"},
    {"key": "cac",    "symbol": "^FCHI",   "name": "CAC 40"},
    {"key": "nikkei", "symbol": "^N225",   "name": "Nikkei 225"},
    {"key": "oil",    "symbol": "CL=F",    "name": "WTI Oil"},
    {"key": "gold",   "symbol": "GC=F",    "name": "Gold"},
    {"key": "silver", "symbol": "SI=F",    "name": "Silver"},
    {"key": "btc",    "symbol": "BTC-USD", "name": "Bitcoin"},
    {"key": "eth",    "symbol": "ETH-USD", "name": "Ethereum"},
]

_markets_cache: dict = {}
_markets_ts: float = 0.0

def _fetch_one_market(inst: dict) -> dict | None:
    symbols = [inst["symbol"]] + inst.get("alt", [])
    hist = None
    for sym in symbols:
        try:
            h = dp.get_history_daily(sym, period="5d")
            if not h.empty and len(h["Close"].dropna()) >= 2:
                hist = h
                break
        except Exception:
            continue
    try:
        if hist is None:
            return None
        closes = hist["Close"].dropna()
        if len(closes) < 2:
            return None
        price   = float(closes.iloc[-1])
        prev    = float(closes.iloc[-2])
        chg     = price - prev
        chg_pct = chg / prev * 100 if prev else 0
        spark   = [round(float(v), 4) for v in closes.tail(30).tolist()]
        return {
            "key":     inst["key"],
            "name":    inst["name"],
            "symbol":  inst["symbol"],
            "price":   round(price, 2),
            "change":  round(chg, 2),
            "chg_pct": round(chg_pct, 2),
            "spark":   spark,
        }
    except Exception:
        return None

@app.get("/api/markets")
def api_markets():
    global _markets_cache, _markets_ts
    if time.time() - _markets_ts < 120 and _markets_cache:
        return _markets_cache

    from concurrent.futures import ThreadPoolExecutor, as_completed
    results_map = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        futures = {ex.submit(_fetch_one_market, inst): inst["key"] for inst in MARKET_INSTRUMENTS}
        for fut in as_completed(futures):
            key = futures[fut]
            data = fut.result()
            if data:
                results_map[key] = data

    # preserve original order
    result = [results_map[inst["key"]] for inst in MARKET_INSTRUMENTS if inst["key"] in results_map]

    _markets_cache = {"instruments": result, "updated": datetime.utcnow().isoformat()}
    _markets_ts = time.time()
    return _markets_cache
