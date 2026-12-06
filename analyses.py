"""
analyses.py — AI analize: gumb na platformi, analiza v Claude Code na uporabnikovem računalniku

The user's design (2026-12-04): the admin presses ANALYZE TOP 10 or ANALYZE
OPTIONS on the "AI Report" page (named "AI Analysis" at first); Claude Code on their PC (their Claude
subscription, started by analysis_worker.py) does the analysis with news from the
web, and the report shows on the page for every approved user. The model never
runs on the server and only the admin can start one: the subscription works for
its owner, not as a service for others.

    1. create_job: the job is "preparing" while a thread gathers the platform's
       data (top10: the Growth Radar's 10 highest OGM scores with their figures;
       options: bullish trades priced now and ranked by code, see below), then
       "ready".
    2. analysis_worker.py on the PC asks every minute (claim): it gets the data,
       the prompt and the JSON schema of the answer, runs `claude -p` and sends
       the answer back (complete) or the error (fail).
    3. complete checks the answer against the data and stores the report; the
       options picks also open entries in the Option Log (source "ai").

Options: every number comes from options_ideas (the stock page's call and bull
call spread, the user's size rules); Claude only chooses among the candidates and
explains. Bullish only (the user's choice). The score (the user agreed to the four
criteria): signal strength (OGM score), how cheap the options are (IV rank, IV/HV
until the rank has 60 days), the payoff if the stock reaches the analysts' target,
and the bid/ask cost. At most 2 trades per ticker.
"""
import json
import math
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone

DB_FILE = "analyses.db"
KINDS = ("top10", "options")
KIND_TXT = {"top10": "Stock analysis (OGM > 75)", "options": "Options analysis"}
# The stock analysis ("top10" inside, the first version took the 10 best): every
# stock on the Growth Radar with an OGM score above TOP_MIN_OGM (the user,
# 2026-12-04), at most TOP_MAX. Claude gets them in parts of BATCH (one answer
# for 30 stocks would outgrow Claude Code's output), then one last call writes
# the comparison, ranking and summary over all of them.
TOP_MIN_OGM = 75
TOP_MAX = 40
BATCH = 8
OPTION_POOL = 25          # stocks with the highest OGM score whose options are priced (~11 Yahoo calls each)
SEND_TO_AI = 20           # best candidates Claude reviews
PICKS = 10
PER_TICKER = 2
WEIGHTS = {"signal": 0.30, "payoff": 0.30, "iv": 0.20, "cost": 0.20}
FULL_PAYOFF = 2.0         # +200 % at the analysts' target scores full marks
FULL_COST = 0.20          # bid/ask round trip at this share of the premium scores zero
OGM_FLOOR, OGM_TOP = 65, 100
RUNNING_TIMEOUT_MIN = 120  # a job the worker took and never answered (40 stocks: 5 parts and the last call)
READY_MAX_AGE_H = {"options": 3, "top10": 24}   # prices this old are not worth analysing
WORKER_ONLINE_S = 180
MAX_TEXT = 3000
MAX_NEWS = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL,
    status       TEXT NOT NULL,      -- preparing | ready | running | done | failed | cancelled | expired
    requested_at TEXT NOT NULL,
    requested_by TEXT,
    prepared_at  TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    error        TEXT,
    input        TEXT,               -- JSON: what the worker gets
    report_id    INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    job_id     INTEGER,
    title      TEXT NOT NULL,
    summary    TEXT,
    data_as_of TEXT,
    content    TEXT NOT NULL,        -- JSON
    meta       TEXT                  -- JSON: duration, turns, model
);
CREATE TABLE IF NOT EXISTS worker (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    last_seen TEXT,
    host      TEXT
);
"""
ACTIVE = ("preparing", "ready", "running")
_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime | None = None) -> str:
    return (t or _now()).isoformat(timespec="seconds")


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_FILE, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _r(x, n=2):
    return None if x is None else round(float(x), n)


# ═══════════════════════════════════════════════════════════════════════════════
# THE DATA EACH ANALYSIS GETS
# ═══════════════════════════════════════════════════════════════════════════════

GROWTH_FIELDS = ("ticker", "ime", "sektor", "ogm", "status", "cena", "fair_price", "target_price", "pe", "pe_index",
                 "pe_index_val", "pe_vs_index", "eps_rev_90d", "eps_up_30d", "eps_down_30d", "rev_growth", "dist_ma",
                 "ma_type", "donos_1m", "donos_ytd", "mcap", "rank_change")
VOL_FIELDS = ("date", "close", "iv30", "iv90", "hv20_cc", "hv60", "earnings_date", "earnings_move")


def top_growth(stocks: list[dict], n: int | None = None) -> list[dict]:
    """The Growth Radar's stocks by OGM score, highest first (n of them, or all)."""
    rows = [s for s in stocks if isinstance(s, dict) and s.get("ogm") is not None]
    rows = sorted(rows, key=lambda s: -s["ogm"])
    return rows if n is None else rows[:n]


def analysed_stocks(stocks: list[dict]) -> list[dict]:
    """The stock analysis's stocks: OGM score above TOP_MIN_OGM, at most TOP_MAX."""
    return [s for s in top_growth(stocks) if s["ogm"] > TOP_MIN_OGM][:TOP_MAX]


def top10_input(stocks: list[dict], chart_of, vol_of, idea_of, scan_at: str | None) -> dict:
    """The platform's figures for the analysed stocks: chart_of(t) → chart_data
    entry (for the OGM components), vol_of(t) → latest recorded volatility row,
    idea_of(t) → the latest daily option idea."""
    out = []
    for s in analysed_stocks(stocks):
        t = s["ticker"]
        item = {k: s.get(k) for k in GROWTH_FIELDS}
        comps = (chart_of(t) or {}).get("components")
        if comps:
            item["ogm_components"] = comps
        v = vol_of(t)
        if v:
            item["volatility"] = {k: v.get(k) for k in VOL_FIELDS}
        idea = idea_of(t)
        if idea:
            item["daily_option_idea"] = {k: idea.get(k) for k in ("date", "verdict", "structure", "reason", "why_not")}
        out.append(item)
    return {"kind": "top10", "as_of": scan_at, "prepared_at": _iso(), "stocks": out, "fields": FIELD_GUIDE,
            "min_ogm": TOP_MIN_OGM}


FIELD_GUIDE = {
    "ogm": "OGM score 0–100 (65+ BUY, 80+ STRONG BUY): the platform's growth model",
    "status": "the Growth Radar's label (phase of the trend)", "cena": "price (USD)",
    "fair_price": "the platform's fair price", "target_price": "analysts' mean 12-month target",
    "pe / pe_index_val / pe_vs_index": "forward P/E, its index's median P/E, difference in %",
    "eps_rev_90d": "change of the EPS estimate in 90 days, %", "eps_up_30d / eps_down_30d": "analysts raising / cutting EPS in 30 days",
    "rev_growth": "revenue growth, %", "dist_ma": "distance from the long moving average (ma_type), %",
    "donos_1m / donos_ytd": "return 1 month / year to date, %", "rank_change": "change of rank on the radar since the previous scan",
    "volatility.iv30 / hv20_cc / hv60": "implied volatility 30 days / realized 20 and 60 days (decimals)",
    "volatility.earnings_date": "next earnings (estimate when Yahoo has none)",
}


def payoff_at_target(c: dict, target: float | None) -> float | None:
    """(value at expiry if the stock ends at the analysts' target − cost) / cost."""
    if not target or not c.get("premium"):
        return None
    k1 = c["legs"][0]["strike"]
    if c["structure"] == "bull_call":
        value = min(max(0.0, target - k1), c["width"])
    else:
        value = max(0.0, target - k1)
    return value / c["premium"] - 1


def round_trip(c: dict) -> float | None:
    """What buying and selling at bid/ask instead of the mid costs, as a share of the premium."""
    if c.get("indicative") or not c.get("premium"):
        return None
    gaps = [(l["ask"] - l["bid"]) for l in c["legs"] if l.get("ask") is not None and l.get("bid") is not None]
    if len(gaps) != len(c["legs"]):
        return None
    return sum(gaps) / c["premium"]


def iv_score(signal: dict | None, rank: dict | None, iv_rank_min_days: int) -> float:
    """1 = options cheap, 0 = dear: the IV rank once it has enough days, else IV/HV20."""
    if rank and rank.get("rank") is not None and rank.get("days", 0) >= iv_rank_min_days:
        return _clamp(1 - rank["rank"] / 100)
    iv_hv = (signal or {}).get("iv_hv")
    if iv_hv:
        return round(_clamp((1.4 - iv_hv) / 0.6), 4)   # IV/HV 0.8 or less → 1, 1.4 or more → 0
    return {"cheap": 0.8, "fair": 0.5, "rich": 0.15}.get((signal or {}).get("signal"), 0.3)


def score(c: dict) -> dict:
    parts = {
        "signal": _clamp(((c.get("ogm") or 0) - OGM_FLOOR) / (OGM_TOP - OGM_FLOOR)),
        "payoff": 0.0 if c.get("payoff_at_target") is None else _clamp(c["payoff_at_target"] / FULL_PAYOFF),
        "iv": c.get("iv_score", 0.3),
        "cost": 0.3 if c.get("round_trip") is None else _clamp(1 - c["round_trip"] / FULL_COST),
    }
    return {"total": round(100 * sum(WEIGHTS[k] * v for k, v in parts.items()), 1),
            "parts": {k: round(100 * v) for k, v in parts.items()}}


def _leg(l: dict) -> dict:
    return {k: l.get(k) for k in ("right", "strike", "expiry", "dte", "bid", "ask", "mid", "iv", "delta", "oi",
                                  "spread", "symbol", "side", "indicative", "traded")}


def candidates_from_idea(idea: dict, g: dict, iv_s: float) -> list[dict]:
    """The call and the bull call spread of one stock's idea, when the calculation
    says buy (fits the size rules, liquid, options not dear for the single call)."""
    t = idea["ticker"]
    base = {"ticker": t, "name": g.get("ime"), "sector": g.get("sektor"), "ogm": g.get("ogm"),
            "status": g.get("status"), "target_price": g.get("target_price"), "spot": idea.get("spot"),
            "as_of": idea.get("as_of"), "iv_signal": (idea.get("signal") or {}).get("signal"),
            "iv_basis": (idea.get("signal") or {}).get("basis"), "iv_hv": (idea.get("signal") or {}).get("iv_hv"),
            "iv_score": iv_s, "earnings_at": idea.get("earnings_at"), "horizon": idea.get("horizon")}
    out = []
    if idea.get("view") != "up":
        return out
    if idea.get("verdict") == "buy" and idea.get("legs"):
        legs = [dict(_leg(l), side="buy") for l in idea["legs"]]
        ex = idea.get("exit") or {}
        out.append({**base, "id": f"{t}-call", "structure": "call", "legs": legs, "expiry": legs[0]["expiry"],
                    "dte": legs[0]["dte"], "premium": idea["premium"], "width": None,
                    "per_contract_eur": idea.get("per_contract_eur"), "contracts": idea.get("contracts"),
                    "total_eur": idea.get("total_eur"), "breakeven": (idea.get("breakeven") or [None])[0],
                    "breakeven_move": (idea.get("breakeven_move") or [None])[0], "pop": idea.get("pop"),
                    "max_profit_eur": None, "indicative": bool(idea.get("indicative")), "eurusd": idea.get("eurusd"),
                    "exit": {"take_profit": ex.get("take_profit"), "stop": ex.get("stop"),
                             "days_left": ex.get("days_left"), "close_by": ex.get("close_by"),
                             "tp_price": ex.get("tp_price"), "sl_price": ex.get("sl_price")},
                    "warnings": idea.get("warnings") or []})
    sp = idea.get("spread") or {}
    if sp.get("verdict") == "buy" and sp.get("legs"):
        legs = [_leg(l) for l in sp["legs"]]
        ex = sp.get("exit") or {}
        debit = sp["debit"]
        out.append({**base, "id": f"{t}-spread", "structure": "bull_call", "legs": legs, "expiry": sp["expiry"],
                    "dte": sp.get("dte"), "premium": debit, "width": sp.get("width"),
                    "per_contract_eur": sp.get("per_spread_eur"), "contracts": sp.get("contracts"),
                    "total_eur": sp.get("total_eur"), "breakeven": sp.get("breakeven"),
                    "breakeven_move": sp.get("breakeven_move"), "pop": sp.get("pop"),
                    "max_profit_eur": sp.get("max_profit_eur"), "indicative": bool(sp.get("indicative")),
                    "eurusd": sp.get("eurusd"),
                    "exit": {"take_profit": round(ex["tp_value"] / debit - 1, 4) if ex.get("tp_value") else None,
                             "stop": round(1 - ex["sl_value"] / debit, 4) if ex.get("sl_value") else None,
                             "days_left": 21, "close_by": ex.get("close_by"),
                             "tp_price": ex.get("tp_value"), "sl_price": ex.get("sl_value")},
                    "warnings": sp.get("warnings") or []})
    for c in out:
        c["payoff_at_target"] = _r(payoff_at_target(c, c["target_price"]), 3)
        c["round_trip"] = _r(round_trip(c), 4)
        c["score"] = score(c)
    return out


def option_candidates(stocks: list[dict], idea_of, rank_of, growth_up, iv_rank_min_days: int,
                      pool: int | None = None, log=print) -> dict:
    """Price the bullish trades of the pool (the highest OGM scores that count as
    BUY) and rank them. idea_of(ticker, growth_entry) → options_ideas.idea_for's
    answer; rank_of(ticker) → the IV rank or None."""
    pool = OPTION_POOL if pool is None else pool
    eligible = [s for s in top_growth(stocks, n=len(stocks)) if growth_up({"status": s.get("status"), "ogm": s.get("ogm")})]
    cands, skipped = [], []
    for g in eligible[:pool]:
        t = g["ticker"]
        try:
            idea = idea_of(t, g)
        except Exception as e:                         # one odd chain must not end the job
            log(f"[ANALYSES] {t}: {type(e).__name__}: {e}")
            skipped.append({"ticker": t, "why": f"napaka pri izračunu ({type(e).__name__})"})
            continue
        got = candidates_from_idea(idea, g, iv_score(idea.get("signal"), rank_of(t), iv_rank_min_days))
        if not got:
            why = (idea.get("reasons") or [idea.get("reason")] or ["ni predloga"])[0]
            skipped.append({"ticker": t, "why": why})
        cands += got
    cands.sort(key=lambda c: -c["score"]["total"])
    return {"candidates": cands, "skipped": skipped, "pool": [g["ticker"] for g in eligible[:pool]],
            "eligible": len(eligible)}


def options_input(found: dict, settings: dict, scan_at: str | None) -> dict:
    per: dict[str, int] = {}
    send = []
    for c in found["candidates"]:
        if per.get(c["ticker"], 0) >= PER_TICKER:
            continue
        per[c["ticker"]] = per.get(c["ticker"], 0) + 1
        send.append(c)
        if len(send) >= SEND_TO_AI:
            break
    return {"kind": "options", "as_of": scan_at, "prepared_at": _iso(),
            "rules": {"budget_eur": settings.get("budget_eur"), "max_loss_eur": settings.get("max_loss_eur"),
                      "max_trade_eur": settings.get("max_trade_eur"), "picks": PICKS, "per_ticker": PER_TICKER,
                      "weights": WEIGHTS, "bullish_only": True},
            "candidates": send, "skipped": found["skipped"], "pool": found["pool"],
            "candidates_total": len(found["candidates"])}


# ═══════════════════════════════════════════════════════════════════════════════
# PROMPTS AND ANSWER SCHEMAS (sent to the worker with the job)
# ═══════════════════════════════════════════════════════════════════════════════

_NEWS = {"type": "array", "maxItems": MAX_NEWS, "items": {
    "type": "object", "additionalProperties": False, "required": ["title", "url", "tone"],
    "properties": {"title": {"type": "string"}, "source": {"type": "string"}, "url": {"type": "string"},
                   "date": {"type": "string"}, "tone": {"type": "string", "enum": ["positive", "negative", "neutral"]}}}}
_STR_LIST = {"type": "array", "items": {"type": "string"}, "maxItems": 6}

SCHEMAS = {
    "top10": {"type": "object", "additionalProperties": False, "required": ["stocks"],
              "properties": {
                  "stocks": {"type": "array", "maxItems": BATCH, "items": {
                      "type": "object", "additionalProperties": False,
                      "required": ["ticker", "stance", "headline", "platform", "news", "risks", "conclusion"],
                      "properties": {"ticker": {"type": "string"},
                                     "stance": {"type": "string", "enum": ["buy", "hold", "wait", "avoid"]},
                                     "headline": {"type": "string"}, "platform": {"type": "string"},
                                     "news": _NEWS, "risks": _STR_LIST, "conclusion": {"type": "string"}}}}}},
    "top10_final": {"type": "object", "additionalProperties": False, "required": ["summary", "comparison", "ranking"],
                    "properties": {"summary": {"type": "string"}, "market": {"type": "string"},
                                   "comparison": {"type": "string"},
                                   "ranking": {"type": "array", "items": {"type": "string"}}}},
    "options": {"type": "object", "additionalProperties": False, "required": ["summary", "picks"],
                "properties": {
                    "summary": {"type": "string"},
                    "picks": {"type": "array", "maxItems": PICKS, "items": {
                        "type": "object", "additionalProperties": False, "required": ["id", "rationale", "news", "risks"],
                        "properties": {"id": {"type": "string"}, "rationale": {"type": "string"}, "news": _NEWS,
                                       "risks": _STR_LIST, "caution": {"type": "string"}}}},
                    "dropped": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False, "required": ["id", "reason"],
                        "properties": {"id": {"type": "string"}, "reason": {"type": "string"}}}}}},
}

_COMMON = """Write every text field in Slovene: plain sentences, no markdown, no headings, no emoji.
Use only figures that are in input.json or in a source you cite; never make up a number, a date or a quote.
Every news item needs the real URL of the article you read. Prefer news from the last 30 days; older
only when it still matters (say so). Today is {today}. The platform's data was prepared at {prepared}."""

PROMPTS = {
    "top10": """You are writing a report for the OGM stock platform. Read input.json: the platform's figures for {n} of
the {total} stocks with an OGM score above {min_ogm} on its Growth Radar (part {part} of {parts}; "fields"
explains them). Answer only for the stocks in this file, every one of them.

For each stock:
1. platform: two to four sentences on what the platform's data says (OGM score and its components, valuation
   against its index, analysts' EPS revisions and target, trend, return, the options' volatility and earnings date).
2. news: search the web (at least two searches per stock) for what happened recently: earnings and guidance,
   analysts' changes, products, deals, regulation, management, lawsuits. Up to six items with their URLs.
3. risks: up to six short points.
4. stance (buy, hold, wait or avoid), a one-line headline and a conclusion of two to four sentences that weighs
   the platform's view against the news.

""" + _COMMON,
    "top10_final": """You are finishing a report for the OGM stock platform. Read input.json: the analyses of all {total}
stocks with an OGM score above {min_ogm} (each with the platform's view, news, risks, stance and conclusion),
written in earlier steps.

Write: market, two or three sentences on the market backdrop that matters for these stocks (search the web for
it); comparison, one or two paragraphs comparing them (which stand out, which share a risk, where the platform
and the news disagree); ranking, every ticker from the most to the least attractive; summary, three to five
sentences for the top of the report. Do not repeat each stock's analysis.

""" + _COMMON,
    "options": """You are choosing option trades for the OGM stock platform. Read input.json: bullish trades (long calls and
bull call spreads) the platform priced and ranked; "rules" are the user's limits, "score" the platform's ranking
(signal strength, how cheap the options are, payoff if the stock reaches the analysts' target, bid/ask cost).
The prices, sizes and figures are the platform's: never change them and never propose other contracts.

1. For each ticker among the candidates search the web for recent news (at least one search per ticker, more
   when something stands out): earnings and guidance, analysts' changes, deals (a takeover offer caps the upside),
   investigations, anything that weakens or strengthens a rise over the option's life.
2. Choose the {picks} best trades, best first, at most {per_ticker} per ticker. Use the platform's score as the
   starting point and move or drop a trade when the news gives a reason. Note an earnings report before expiry
   or a near one (earnings_at) in caution. If fewer than {picks} trades are acceptable, return fewer.
3. For each pick: id (exactly as in input.json), rationale (two to four sentences: why this trade, why this
   structure), news (up to six with URLs), risks (up to six short points), caution (optional, one sentence).
4. dropped: every candidate you left out with a one-sentence reason (the news, or "slabša ocena" when only the
   score decided). summary: three to five sentences for the top of the report.

""" + _COMMON,
}


def prompt_for(kind: str, inp: dict, part: int = 1, parts: int = 1, total: int | None = None) -> str:
    n = len(inp.get("stocks") or [])
    return PROMPTS[kind].format(today=date.today().isoformat(), prepared=inp.get("prepared_at"),
                                picks=PICKS, per_ticker=PER_TICKER, n=n, part=part, parts=parts,
                                total=n if total is None else total, min_ogm=inp.get("min_ogm", TOP_MIN_OGM))


def work_for(kind: str, inp: dict) -> dict:
    """What the worker runs: {"parts": [{input, prompt, schema}], "final": {prompt,
    schema} or None}. Each part is one Claude Code call; the parts' answers are
    put together (lists joined), then the final call reads them (input.json =
    {"stocks": the joined analyses}) and adds its fields."""
    if kind != "top10":
        return {"parts": [{"input": inp, "prompt": prompt_for(kind, inp), "schema": SCHEMAS[kind]}], "final": None}
    stocks = inp.get("stocks") or []
    chunks = [stocks[i:i + BATCH] for i in range(0, len(stocks), BATCH)] or [[]]
    parts = [{"input": {**inp, "stocks": c},
              "prompt": prompt_for("top10", {**inp, "stocks": c}, k + 1, len(chunks), len(stocks)),
              "schema": SCHEMAS["top10"]} for k, c in enumerate(chunks)]
    return {"parts": parts,
            "final": {"prompt": prompt_for("top10_final", inp), "schema": SCHEMAS["top10_final"]}}


# ═══════════════════════════════════════════════════════════════════════════════
# JOBS
# ═══════════════════════════════════════════════════════════════════════════════

def _job_out(r: sqlite3.Row) -> dict:
    return {k: r[k] for k in ("id", "kind", "status", "requested_at", "requested_by", "prepared_at", "started_at",
                              "finished_at", "error", "report_id")}


def create_job(kind: str, by: str, prepare) -> tuple[dict | None, str | None]:
    """(job, None) or (None, why not). prepare() → the job's input, run on a thread."""
    if kind not in KINDS:
        return None, "Neznana vrsta analize."
    with _lock:
        db = _db()
        try:
            busy = db.execute(f"SELECT id FROM jobs WHERE kind = ? AND status IN {ACTIVE}", (kind,)).fetchone()
            if busy:
                return None, "Ta analiza že čaka ali teče."
            with db:
                jid = db.execute("INSERT INTO jobs (kind, status, requested_at, requested_by) VALUES (?, 'preparing', ?, ?)",
                                 (kind, _iso(), by)).lastrowid
            job = _job_out(db.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())
        finally:
            db.close()
    threading.Thread(target=_prepare, args=(jid, prepare), daemon=True, name=f"analysis-{jid}").start()
    return job, None


def _prepare(jid: int, prepare) -> None:
    try:
        inp = prepare()
        err = None
    except BaseException as e:                      # YahooBlocked is a BaseException
        inp, err = None, f"Priprava podatkov ni uspela: {type(e).__name__}: {e}"
        print(f"[ANALYSES] job {jid}: {err}")
    db = _db()
    try:
        with db:
            if err:
                db.execute("UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ? AND status = 'preparing'",
                           (err, _iso(), jid))
            elif inp.get("kind") == "top10" and not inp.get("stocks"):
                db.execute("UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ? AND status = 'preparing'",
                           (f"Na Growth Radarju ni delnice z OGM nad {TOP_MIN_OGM}.", _iso(), jid))
            elif inp.get("kind") == "options" and not inp.get("candidates"):
                db.execute("UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, input = ? WHERE id = ? "
                           "AND status = 'preparing'",
                           ("Nobena delnica z BUY v Growth Radarju trenutno nima posla z opcijami, ki bi ustrezal "
                            "pravilom (likvidnost, cena opcij, velikost posla).", _iso(), json.dumps(inp), jid))
            else:
                db.execute("UPDATE jobs SET status = 'ready', prepared_at = ?, input = ? WHERE id = ? AND status = 'preparing'",
                           (_iso(), json.dumps(inp), jid))
    finally:
        db.close()


def _expire(db: sqlite3.Connection) -> None:
    now = _now()
    with db:
        for r in db.execute("SELECT id, kind, status, started_at, prepared_at FROM jobs WHERE status IN ('ready', 'running')"):
            if r["status"] == "running" and r["started_at"] and \
                    now - datetime.fromisoformat(r["started_at"]) > timedelta(minutes=RUNNING_TIMEOUT_MIN):
                db.execute("UPDATE jobs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
                           (_iso(), f"Posrednik se v {RUNNING_TIMEOUT_MIN} minutah ni oglasil z rezultatom.", r["id"]))
            elif r["status"] == "ready" and r["prepared_at"] and \
                    now - datetime.fromisoformat(r["prepared_at"]) > timedelta(hours=READY_MAX_AGE_H[r["kind"]]):
                db.execute("UPDATE jobs SET status = 'expired', finished_at = ?, error = ? WHERE id = ?",
                           (_iso(), f"Podatki so starejši od {READY_MAX_AGE_H[r['kind']]} ur, posrednik pa ni bil "
                                    "zagnan. Analizo zaženi znova.", r["id"]))


def claim(host: str) -> dict | None:
    """The worker's check: notes it is alive and hands over the oldest ready job."""
    with _lock:
        db = _db()
        try:
            with db:
                db.execute("INSERT INTO worker (id, last_seen, host) VALUES (1, ?, ?) "
                           "ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen, host = excluded.host",
                           (_iso(), (host or "")[:80]))
            _expire(db)
            r = db.execute("SELECT * FROM jobs WHERE status = 'ready' ORDER BY id LIMIT 1").fetchone()
            if not r:
                return None
            with db:
                db.execute("UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?", (_iso(), r["id"]))
            work = work_for(r["kind"], json.loads(r["input"]))
            first = work["parts"][0]
            return {"id": r["id"], "kind": r["kind"], **work,
                    "input": first["input"], "prompt": first["prompt"], "schema": first["schema"]}
        finally:
            db.close()


def fail(jid: int, error: str) -> bool:
    db = _db()
    try:
        with db:
            n = db.execute("UPDATE jobs SET status = 'failed', finished_at = ?, error = ? WHERE id = ? AND status = 'running'",
                           (_iso(), (error or "napaka")[:1000], jid)).rowcount
        return n > 0
    finally:
        db.close()


def cancel(jid: int) -> bool:
    db = _db()
    try:
        with db:
            n = db.execute(f"UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ? AND status IN {ACTIVE}",
                           (_iso(), jid)).rowcount
        return n > 0
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════════
# THE ANSWER → THE REPORT
# ═══════════════════════════════════════════════════════════════════════════════

def _text(s, n: int = MAX_TEXT) -> str:
    return str(s or "").strip()[:n]


def _news(items) -> list[dict]:
    out = []
    for it in (items or [])[:MAX_NEWS]:
        url = _text(it.get("url"), 600)
        if not url.lower().startswith(("https://", "http://")):
            continue                                  # the page links only to web addresses
        out.append({"title": _text(it.get("title"), 300), "source": _text(it.get("source"), 80), "url": url,
                    "date": _text(it.get("date"), 30),
                    "tone": it.get("tone") if it.get("tone") in ("positive", "negative", "neutral") else "neutral"})
    return out


def _risks(items) -> list[str]:
    return [_text(x, 400) for x in (items or [])[:6] if _text(x)]


def merge_top10(inp: dict, ans: dict) -> tuple[dict, list[str]]:
    by = {s["ticker"]: s for s in inp["stocks"]}
    notes, seen, stocks = [], set(), []
    for s in ans.get("stocks") or []:
        t = _text(s.get("ticker"), 12).upper()
        if t not in by or t in seen:
            notes.append(f"Odgovor za {t or '?'} ni med analiziranimi delnicami: izpuščen.")
            continue
        seen.add(t)
        d = by[t]
        stocks.append({"ticker": t, "name": d.get("ime"), "sector": d.get("sektor"), "ogm": d.get("ogm"),
                       "status": d.get("status"), "price": d.get("cena"), "target_price": d.get("target_price"),
                       "fair_price": d.get("fair_price"), "pe": d.get("pe"), "pe_vs_index": d.get("pe_vs_index"),
                       "rev_growth": d.get("rev_growth"), "eps_rev_90d": d.get("eps_rev_90d"),
                       "earnings_date": (d.get("volatility") or {}).get("earnings_date"),
                       "stance": s.get("stance") if s.get("stance") in ("buy", "hold", "wait", "avoid") else "hold",
                       "headline": _text(s.get("headline"), 300), "platform": _text(s.get("platform")),
                       "news": _news(s.get("news")), "risks": _risks(s.get("risks")),
                       "conclusion": _text(s.get("conclusion"))})
    missing = [t for t in by if t not in seen]
    if missing:
        notes.append("Brez analize: " + ", ".join(missing) + ".")
    if not stocks:
        raise ValueError("Odgovor ne vsebuje analize nobene od delnic.")
    ranking = [t for t in (_text(x, 12).upper() for x in ans.get("ranking") or []) if t in seen]
    ranking = list(dict.fromkeys(ranking))
    return {"summary": _text(ans.get("summary")), "market": _text(ans.get("market")),
            "comparison": _text(ans.get("comparison"), 5000), "ranking": ranking, "stocks": stocks,
            "as_of": inp.get("as_of"), "notes": notes}, notes


def merge_options(inp: dict, ans: dict) -> tuple[dict, list[str]]:
    """Claude's picks, checked: only candidates that were sent, each once, at most
    PER_TICKER per ticker and PICKS in all, figures always the platform's."""
    by = {c["id"]: c for c in inp["candidates"]}
    notes, picks, per = [], [], {}
    for p in ans.get("picks") or []:
        cid = _text(p.get("id"), 40)
        c = by.get(cid)
        if c is None:
            notes.append(f"Predlog {cid or '?'} ni med kandidati platforme: izpuščen.")
            continue
        if any(x["id"] == cid for x in picks):
            continue
        if per.get(c["ticker"], 0) >= PER_TICKER:
            notes.append(f"{cid}: že {PER_TICKER} posla za {c['ticker']}, izpuščen.")
            continue
        if len(picks) >= PICKS:
            notes.append(f"{cid}: več kot {PICKS} predlogov, izpuščen.")
            continue
        per[c["ticker"]] = per.get(c["ticker"], 0) + 1
        picks.append({**c, "rank": len(picks) + 1, "rationale": _text(p.get("rationale")), "news": _news(p.get("news")),
                      "risks": _risks(p.get("risks")), "caution": _text(p.get("caution"), 500)})
    if not picks:
        raise ValueError("Odgovor ne vsebuje nobenega veljavnega predloga.")
    chosen = {p["id"] for p in picks}
    dropped = []
    for d in ans.get("dropped") or []:
        cid = _text(d.get("id"), 40)
        if cid in by and cid not in chosen and all(x["id"] != cid for x in dropped):
            c = by[cid]
            dropped.append({"id": cid, "ticker": c["ticker"], "structure": c["structure"],
                            "score": c["score"]["total"], "reason": _text(d.get("reason"), 500)})
    for cid, c in by.items():
        if cid not in chosen and all(x["id"] != cid for x in dropped):
            dropped.append({"id": cid, "ticker": c["ticker"], "structure": c["structure"],
                            "score": c["score"]["total"], "reason": "Ni izbran (brez razloga v odgovoru)."})
    return {"summary": _text(ans.get("summary")), "picks": picks, "dropped": dropped, "rules": inp.get("rules"),
            "skipped": inp.get("skipped") or [], "pool": inp.get("pool") or [],
            "candidates_total": inp.get("candidates_total"), "as_of": (picks[0].get("as_of") if picks else None),
            "notes": notes}, notes


def complete(jid: int, answer: dict, meta: dict | None, journal=None) -> tuple[int | None, str | None]:
    """(report id, None) or (None, why it was refused; the job is then failed).
    journal(pick, session) → Option Log entry id or None, for each options pick."""
    db = _db()
    try:
        r = db.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
        if not r or r["status"] != "running":
            return None, "Ta naloga ne čaka na rezultat."
        inp = json.loads(r["input"])
        try:
            if not isinstance(answer, dict):
                raise ValueError("Odgovor ni objekt JSON.")
            content, _ = (merge_top10 if r["kind"] == "top10" else merge_options)(inp, answer)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            with db:
                db.execute("UPDATE jobs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
                           (_iso(), f"Odgovor ni veljaven: {e}", jid))
            return None, f"Odgovor ni veljaven: {e}"
        if r["kind"] == "options" and journal is not None:
            for p in content["picks"]:
                if p.get("indicative"):
                    p["journal"] = "okvirna cena (borza zaprta): ni v Option Logu"
                    continue
                try:
                    p["journal_id"] = journal(p, p.get("as_of") or date.today().isoformat())
                    if p["journal_id"] is None:
                        p["journal"] = "že odprt v Option Logu"
                except Exception as e:
                    p["journal"] = f"zapis v Option Log ni uspel ({type(e).__name__})"
        stamp = datetime.now().strftime("%d. %m. %Y %H:%M").lstrip("0").replace(". 0", ". ")
        title = f"{KIND_TXT[r['kind']]} · {stamp}"
        meta = {k: (meta or {}).get(k) for k in ("duration_s", "turns", "model", "cost_usd", "host")}
        with db:
            rid = db.execute("INSERT INTO reports (kind, created_at, job_id, title, summary, data_as_of, content, meta) "
                             "VALUES (?,?,?,?,?,?,?,?)",
                             (r["kind"], _iso(), jid, title, content.get("summary"), content.get("as_of"),
                              json.dumps(content), json.dumps(meta))).lastrowid
            db.execute("UPDATE jobs SET status = 'done', finished_at = ?, report_id = ? WHERE id = ?", (_iso(), rid, jid))
        return rid, None
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════════
# THE PAGE
# ═══════════════════════════════════════════════════════════════════════════════

def overview(limit: int = 200) -> dict:
    db = _db()
    try:
        _expire(db)
        reports = []
        for r in db.execute("SELECT id, kind, created_at, title, summary, data_as_of, content FROM reports "
                            "ORDER BY id DESC LIMIT ?", (limit,)):
            c = json.loads(r["content"])
            n = len(c.get("picks") or c.get("stocks") or [])
            tickers = [x["ticker"] for x in (c.get("picks") or c.get("stocks") or [])]
            reports.append({"id": r["id"], "kind": r["kind"], "created_at": r["created_at"], "title": r["title"],
                            "summary": r["summary"], "data_as_of": r["data_as_of"], "count": n, "tickers": tickers})
        jobs = [_job_out(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 8")]
        w = db.execute("SELECT last_seen, host FROM worker WHERE id = 1").fetchone()
    finally:
        db.close()
    seen = w["last_seen"] if w else None
    online = bool(seen and (_now() - datetime.fromisoformat(seen)).total_seconds() <= WORKER_ONLINE_S)
    return {"reports": reports, "jobs": jobs, "worker": {"last_seen": seen, "online": online},
            "kinds": KIND_TXT, "rules": {"picks": PICKS, "per_ticker": PER_TICKER, "pool": OPTION_POOL,
                                         "weights": WEIGHTS}}


def report(rid: int) -> dict | None:
    db = _db()
    try:
        r = db.execute("SELECT * FROM reports WHERE id = ?", (rid,)).fetchone()
    finally:
        db.close()
    if not r:
        return None
    return {"id": r["id"], "kind": r["kind"], "created_at": r["created_at"], "title": r["title"],
            "data_as_of": r["data_as_of"], "content": json.loads(r["content"]), "meta": json.loads(r["meta"] or "{}")}


# ═══════════════════════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

def install(app, *, prepare_for, busy, journal) -> None:
    """prepare_for(kind, user) → a callable that gathers the job's input; busy() →
    a reason the server can't price options now (the daily scan runs) or None;
    journal(pick, session) → Option Log entry id."""
    from fastapi import HTTPException, Request
    from pydantic import BaseModel
    from starlette.concurrency import run_in_threadpool

    class NewJob(BaseModel):
        kind: str

    class Claim(BaseModel):
        host: str = ""

    class Result(BaseModel):
        output: dict
        meta: dict | None = None

    class Failure(BaseModel):
        error: str = ""

    def admin(request: Request) -> dict:
        u = getattr(request.state, "user", None)
        if not u or not u.get("is_admin"):
            raise HTTPException(403, "Samo za skrbnika.")
        return u

    @app.get("/api/analyses")
    def analyses_list():
        return overview()

    @app.get("/api/analyses/{rid}")
    def analyses_report(rid: int):
        r = report(rid)
        if r is None:
            raise HTTPException(404, "Poročila ni.")
        return r

    @app.post("/api/analyses/jobs")
    def analyses_new(body: NewJob, request: Request):
        u = admin(request)
        if body.kind == "options":
            why = busy()
            if why:
                raise HTTPException(409, why)
        job, err = create_job(body.kind, u["username"], prepare_for(body.kind, u))
        if err:
            raise HTTPException(409, err)
        return job

    @app.post("/api/analyses/jobs/{jid}/cancel")
    def analyses_cancel(jid: int, request: Request):
        admin(request)
        if not cancel(jid):
            raise HTTPException(409, "Ta naloga ni več aktivna.")
        return {"ok": True}

    @app.post("/api/analyses/worker/claim")
    async def analyses_claim(body: Claim, request: Request):
        admin(request)
        return {"job": await run_in_threadpool(claim, body.host)}

    @app.post("/api/analyses/worker/{jid}/result")
    async def analyses_result(jid: int, body: Result, request: Request):
        admin(request)
        rid, err = await run_in_threadpool(complete, jid, body.output, body.meta, journal)
        if err:
            raise HTTPException(400, err)
        return {"report_id": rid}

    @app.post("/api/analyses/worker/{jid}/fail")
    def analyses_fail(jid: int, body: Failure, request: Request):
        admin(request)
        return {"ok": fail(jid, body.error)}
