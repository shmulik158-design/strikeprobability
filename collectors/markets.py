"""Prediction-market collector.

No Polymarket market asks "will the US or Israel strike Iran" directly (all such markets resolved
after the war that began on 2026-02-28). The market probability is therefore assembled from two
ceasefire series, each turned into a 7-day strike probability:

  IL  "Israel x Iran ceasefire continues through <D>?"   Yes = no Israel<->Iran strike through D.
      Converted with a constant hazard over the market's remaining window. We stay on one market
      until fewer than MIN_HORIZON_DAYS remain, then roll to the nearest-expiry market in the series.

  US  "US x Iran effective ceasefire continues through <D>?"   Yes = no US air or missile strike hits Iran
      between the market's creation and D. All open maturities together give the survival curve
      S(D) = P(no strike by D), and P_US(7d) = 1 - S(7d), log-interpolated between maturities.
      Markets count from their own creation, so a disputed strike in the past drags down the older markets
      but says nothing about the coming week; clean_us_markets() removes those.
      (Until 15 Dec 2026 a different series, "Effective Ceasefire by <D>?", was used with a fitted model.)

  Combined: P(7d) = 1 - (1 - P_IL)(1 - P_US), i.e. assuming the two are independent. They are
  positively correlated in reality, so this leans high; max(P_IL, P_US) is the floor.

Kalshi is collected for comparison only and never enters the number.
"""
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from db import now_iso, parse_iso, to_iso, write_obs

GAMMA = "https://gamma-api.polymarket.com"
PRICE_HISTORY = "https://data-api.polymarket.com/v2/prices-history"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
TIMEOUT = 30
HORIZON_DAYS = 7
MIN_HORIZON_DAYS = 7
BACKFILL_DAYS = 30

IL = {
    "key": "il",
    "label": "Israel x Iran",
    "title_prefix": "Israel x Iran ceasefire continues through",
    "search_query": "Israel x Iran ceasefire continues through",
    "pattern": r"Israel x Iran ceasefire continues through",
}
US = {
    "key": "us",
    "label": "US x Iran",
    "title_prefix": "US x Iran effective ceasefire continues through",
    "search_query": "US-Iran effective ceasefire continues through",
    "pattern": r"US(-| x )Iran effective ceasefire continues through",   # event and question titles differ
}
SERIES = [IL, US]

# Kalshi tickers with a comparable criterion. None existed on 2026-11-21, so this stays empty.
KALSHI_EVENT_TICKERS: list[str] = []

SOURCE_IL = "polymarket_il"
SOURCE_US = "polymarket_us"
SOURCE_KALSHI = "kalshi"
SOURCE_COMBINED = "combined"
SOURCE_US_RANGE = "us_range"      # rough range, only while no US market is usable

_session = requests.Session()
_session.headers["User-Agent"] = "iran-strike-tracker/0.1"


def _get(url, params=None):
    for attempt in range(3):
        try:
            r = _session.get(url, params=params, timeout=TIMEOUT)
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


# ---- Polymarket series discovery ---------------------------------------------------------------
def series_markets(series: dict, include_closed: bool = False) -> list[dict]:
    """All markets of a series, across every event that carries it."""
    slugs = set()
    for status in (["active", "resolved"] if include_closed else ["active"]):
        res = _get(f"{GAMMA}/public-search",
                   {"q": series["search_query"], "limit_per_type": 50, "events_status": status})
        for e in res.get("events") or []:
            if re.match(series["pattern"], e.get("title", ""), re.I):
                slugs.add(e["slug"])
    markets = []
    for slug in slugs:
        for e in _get(f"{GAMMA}/events", {"slug": slug}):
            for m in e.get("markets") or []:
                if re.match(series["pattern"], m.get("question", ""), re.I) and m.get("endDate"):
                    m["_event_slug"] = e["slug"]
                    m["_event_start"] = e.get("startDate") or m.get("startDate") or m.get("createdAt")
                    markets.append(m)
    return markets


def _start(m) -> datetime:
    return parse_iso(m.get("startDate") or m.get("createdAt"))


def _end(m) -> datetime:
    return parse_iso(m["endDate"])


def _yes(m) -> float:
    return float(json.loads(m["outcomePrices"])[0])


def _is_open(m) -> bool:
    return not m.get("closed") and m.get("acceptingOrders", True)


def market_url(m) -> str:
    return f"https://polymarket.com/event/{m['_event_slug']}"


def _market_info(m, yes) -> dict:
    return {"market_id": m["id"], "question": m["question"], "url": market_url(m), "end": m["endDate"],
            "yes_price": yes, "best_bid": m.get("bestBid"), "best_ask": m.get("bestAsk"),
            "volume_24h": m.get("volume24hr"), "liquidity": m.get("liquidityNum")}


# ---- IL: constant hazard on one rolling market -------------------------------------------------
def pick_il_market(markets, at, live, current_id=None):
    """Keep the current market while its end is >= at + MIN_HORIZON_DAYS; otherwise roll to the
    nearest-expiry qualifying market (stickiness stops hopping when new nearer markets are listed)."""
    cutoff = at + timedelta(days=MIN_HORIZON_DAYS)
    cands = [m for m in markets if _start(m) <= at and _end(m) >= cutoff and (not live or _is_open(m))]
    for m in cands:
        if m["id"] == current_id:
            return m
    return min(cands, key=_end) if cands else None


def il_prob(yes: float, days_to_end: float) -> tuple[float, float]:
    """(P(strike before market end), P(strike within HORIZON_DAYS)) from the 'ceasefire holds' price."""
    p_hold = min(max(yes, 0.0), 1.0)
    if days_to_end <= HORIZON_DAYS or p_hold == 0:
        return 1 - p_hold, 1 - p_hold
    return 1 - p_hold, 1 - math.pow(p_hold, HORIZON_DAYS / days_to_end)


# ---- US: survival curve from all open maturities ------------------------------------------------
CONTAMINATION_MARGIN = 0.05
MIN_AGE_H_US = 12        # a newly listed market has thin, arbitrary prices for its first hours
MIN_DAYS_US = 0.25       # a market in its last hours says nothing about the coming week


def _in_resolution(m) -> bool:
    """A proposal or dispute is pending: the price is about a past event, not the coming week."""
    st = m.get("umaResolutionStatuses") or "[]"
    return bool(json.loads(st) if isinstance(st, str) else st)


def clean_us_markets(markets, prices, live):
    """Split into (clean, excluded). "Holds through D" can only get less likely as D grows, so a market priced
    clearly *below* a later-ending one must be pricing something before the later market was created. That
    event lies in the window of every market created before that witness, so all of those are dropped."""
    use, excluded = [], []
    for m in markets:
        (excluded if live and _in_resolution(m) else use).append(m)
    witnesses = [w for w in markets for m in markets
                 if _end(m) < _end(w) and _start(m) < _start(w)
                 and prices[m["id"]] < prices[w["id"]] - CONTAMINATION_MARGIN]
    if witnesses:
        cutoff = min(_start(w) for w in witnesses)
        excluded += [m for m in use if _start(m) < cutoff]
        use = [m for m in use if _start(m) >= cutoff]
    return sorted(use, key=_end), sorted(excluded, key=_end)


def survival_prob(points, days):
    """P(no strike within `days`) from [(days_to_end, yes)], constant hazard between maturities (and at the
    average rate beyond the last one)."""
    t0, h0, rate = 0.0, 0.0, 0.0
    for t, yes in sorted(points):
        h = max(-math.log(min(max(yes, 1e-4), 1.0)), h0)   # cumulative hazard never decreases
        if t > t0:
            rate = (h - h0) / (t - t0)
        if days <= t:
            return math.exp(-(h0 + rate * (days - t0)))
        t0, h0 = t, h
    return math.exp(-h0 * days / t0)


def us_estimate(markets, at, prices_at, live=False):
    """prices_at: {market_id: yes price at `at`}. Returns dict or None when no usable market is open."""
    opened = [m for m in markets if m["id"] in prices_at and _start(m) + timedelta(hours=MIN_AGE_H_US) <= at
              and _end(m) > at + timedelta(days=MIN_DAYS_US)]
    use, excluded = clean_us_markets(opened, prices_at, live)
    if not use:
        return None
    points = [((_end(m) - at).total_seconds() / 86400, prices_at[m["id"]]) for m in use]
    info = lambda ms: [_market_info(m, prices_at[m["id"]]) for m in ms]
    return {"method": "survival", "p_7d": round(1 - survival_prob(points, HORIZON_DAYS), 5),
            "n_markets": len(use), "markets": info(use), "excluded": info(excluded), "url": market_url(use[0])}


# ---- Combination -------------------------------------------------------------------------------
def combine(p_il, p_us):
    if p_il is None or p_us is None:
        return None
    return 1 - (1 - p_il) * (1 - p_us)


def _last_raw(con, source):
    row = con.execute("SELECT raw_json FROM observations WHERE source=? AND ok=1 AND value IS NOT NULL"
                      " ORDER BY observed_at DESC LIMIT 1", (source,)).fetchone()
    return json.loads(row[0]) if row else {}


# ---- Live collection ---------------------------------------------------------------------------
_run_values: dict = {}


def collect_il(con):
    fetched = now_iso()
    now = parse_iso(fetched)
    m = pick_il_market(series_markets(IL), now, live=True, current_id=_last_raw(con, SOURCE_IL).get("market_id"))
    if m is None:
        raise RuntimeError(f"no open '{IL['title_prefix']}' market ending >= {MIN_HORIZON_DAYS}d out")
    yes = _yes(m)
    days = (_end(m) - now).total_seconds() / 86400
    p_window, p_7d = il_prob(yes, days)
    raw = {**_market_info(m, yes), "days_to_end": round(days, 3), "p_window": round(p_window, 5),
           "p_7d": round(p_7d, 5)}
    write_obs(con, SOURCE_IL, p_7d, raw, ok=True, observed_at=fetched, fetched_at=fetched)
    _run_values["il"] = p_7d


def collect_us(con):
    fetched = now_iso()
    now = parse_iso(fetched)
    markets = [m for m in series_markets(US) if _is_open(m) and _end(m) > now]
    if not markets:
        raise RuntimeError(f"no open '{US['title_prefix']}' market")
    est = us_estimate(markets, now, {m["id"]: _yes(m) for m in markets}, live=True)
    if est is None:
        raise RuntimeError(f"all {len(markets)} open US markets are disputed or price a past event")
    write_obs(con, SOURCE_US, est["p_7d"], est, ok=True, observed_at=fetched, fetched_at=fetched)
    _run_values["us"] = est["p_7d"]


PROXY_PATTERN = r"Will Iran target (a Gulf State|Kuwait) by"
PROXY_MAX_AGE_H = 72


def collect_us_range(con):
    """While no US market is usable: a range from indirect readings, never mixed into the market series.
      paused   last price of a US market whose trading is suspended (average rate over a long window: leans low)
      gulf     "Will Iran target a Gulf state / Kuwait": a likely reaction to a US strike, though not only to that
      last     the last clean US market value"""
    if "us" in _run_values:
        return
    fetched = now_iso()
    now = parse_iso(fetched)
    oldest = now - timedelta(hours=PROXY_MAX_AGE_H)
    items = []

    def add(kind, m, p_window):
        days = (_end(m) - now).total_seconds() / 86400
        items.append({"kind": kind, "p_7d": round(il_prob(1 - p_window, days)[1], 4), "question": m["question"],
                      "url": market_url(m), "volume_24h": m.get("volume24hr")})

    paused = [m for m in series_markets(US) if not m.get("closed") and not _is_open(m) and not _in_resolution(m)
              and _end(m) >= now + timedelta(days=MIN_HORIZON_DAYS) and _yes(m) > 0.02
              and m.get("updatedAt") and parse_iso(m["updatedAt"]) >= oldest]
    if paused:
        m = min(paused, key=_end)
        add("paused", m, 1 - _yes(m))
    gulf = {}
    for m in series_markets({"search_query": "Will Iran target", "pattern": PROXY_PATTERN}):
        if _is_open(m) and not _in_resolution(m) and _end(m) >= now + timedelta(days=MIN_HORIZON_DAYS):
            key = re.match(PROXY_PATTERN, m["question"], re.I).group(1)
            if key not in gulf or _end(m) < _end(gulf[key]):
                gulf[key] = m
    for m in gulf.values():
        add("gulf", m, _yes(m))
    row = con.execute("SELECT observed_at, value FROM observations WHERE source=? AND ok=1 AND value IS NOT NULL"
                      " AND observed_at>=? ORDER BY observed_at DESC LIMIT 1", (SOURCE_US, to_iso(oldest))).fetchone()
    if row:
        items.append({"kind": "last", "p_7d": round(row["value"], 4), "observed_at": row["observed_at"]})
    if len(items) < 2:
        raise RuntimeError("fewer than two indirect readings; no range written")
    lo, hi = min(x["p_7d"] for x in items), max(x["p_7d"] for x in items)
    il = _run_values.get("il")
    raw = {"low": lo, "high": hi, "items": items,
           "combined_low": round(combine(il, lo), 4) if il is not None else None,
           "combined_high": round(combine(il, hi), 4) if il is not None else None}
    write_obs(con, SOURCE_US_RANGE, (lo + hi) / 2, raw, ok=True, observed_at=fetched, fetched_at=fetched)


def write_forecast(con):
    """After both collectors: store the combined market probability (Phase 0: model = market)."""
    p = combine(_run_values.get("il"), _run_values.get("us"))
    if p is None:
        raise RuntimeError("a component is missing this run; combined value not written")
    ts = now_iso()
    parts = {"p_il": _run_values["il"], "p_us": _run_values["us"]}
    con.execute("INSERT OR REPLACE INTO forecasts(ts, p_market, p_model, adjustments_json) VALUES (?,?,?,?)",
                (ts, p, p, json.dumps(parts)))
    write_obs(con, SOURCE_COMBINED, p, {**parts, "p_7d": round(p, 5)}, ok=True, observed_at=ts, fetched_at=ts)


def collect_kalshi(con):
    fetched = now_iso()
    if not KALSHI_EVENT_TICKERS:
        write_obs(con, SOURCE_KALSHI, None, {"note": "no Kalshi market with a comparable criterion"},
                  ok=True, observed_at=fetched, fetched_at=fetched)
        return
    out = []
    for t in KALSHI_EVENT_TICKERS:
        e = _get(f"{KALSHI}/events/{t}", {"with_nested_markets": "true"})
        for m in e.get("markets") or e.get("event", {}).get("markets") or []:
            out.append({k: m.get(k) for k in ("ticker", "yes_sub_title", "close_time", "last_price_dollars",
                                              "yes_bid_dollars", "yes_ask_dollars", "volume", "open_interest")})
    write_obs(con, SOURCE_KALSHI, None, {"markets": out}, ok=True, observed_at=fetched, fetched_at=fetched)


# ---- Backfill ----------------------------------------------------------------------------------
def _history(m) -> list[tuple[int, float]]:
    """Hourly prices. The API keeps this resolution for the last 30 days only."""
    token_yes = json.loads(m["clobTokenIds"])[0]
    h = _get(PRICE_HISTORY, {"token_id": token_yes, "interval": "max", "bucket_seconds": 3600})
    return sorted((int(x["timestamp"]), float(x["price"])) for x in h.get("data", []))


def _price_at(hist, ts, max_age=3 * 3600):
    pts = [p for (pt, p) in hist if ts - max_age <= pt <= ts]
    return pts[-1] if pts else None


def backfill(con, days: int = BACKFILL_DAYS) -> dict:
    """Rebuild hourly IL, US and combined series for the last `days` with the live rules."""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=days)
    fetched = now_iso()

    il_all = [m for m in series_markets(IL, include_closed=True)
              if _end(m) >= start + timedelta(days=MIN_HORIZON_DAYS) and _start(m) <= now]
    us_all = [m for m in series_markets(US, include_closed=True) if _end(m) >= start and _start(m) <= now]
    hist = {m["id"]: _history(m) for m in il_all + us_all}

    counts = {"il": 0, "us": 0, "combined": 0}
    il_cur, t = None, start
    while t <= now:
        ts = t.timestamp()
        p_il = p_us = None

        m = pick_il_market(il_all, t, live=False, current_id=il_cur)
        if m is not None and (yes := _price_at(hist[m["id"]], ts)) is not None:
            il_cur = m["id"]
            days_left = (_end(m) - t).total_seconds() / 86400
            p_window, p_il = il_prob(yes, days_left)
            write_obs(con, SOURCE_IL, p_il, {**_market_info(m, yes), "backfill": True,
                                             "days_to_end": round(days_left, 3), "p_window": round(p_window, 5),
                                             "p_7d": round(p_il, 5)},
                      ok=True, observed_at=to_iso(t), fetched_at=fetched)
            counts["il"] += 1

        prices = {}
        for um in us_all:
            if _start(um) <= t < _end(um) and (p := _price_at(hist[um["id"]], ts)) is not None:
                prices[um["id"]] = p
        if prices:
            est = us_estimate(us_all, t, prices)
            if est:
                p_us = est["p_7d"]
                write_obs(con, SOURCE_US, p_us, {**est, "backfill": True},
                          ok=True, observed_at=to_iso(t), fetched_at=fetched)
                counts["us"] += 1

        p = combine(p_il, p_us)
        if p is not None:
            parts = {"p_il": p_il, "p_us": p_us}
            con.execute("INSERT OR REPLACE INTO forecasts(ts, p_market, p_model, adjustments_json) VALUES (?,?,?,?)",
                        (to_iso(t), p, p, json.dumps({**parts, "backfill": True})))
            write_obs(con, SOURCE_COMBINED, p, {**parts, "p_7d": round(p, 5), "backfill": True},
                      ok=True, observed_at=to_iso(t), fetched_at=fetched)
            counts["combined"] += 1
        t += timedelta(hours=1)
    return counts


COLLECTORS = [(SOURCE_IL, collect_il), (SOURCE_US, collect_us), (SOURCE_US_RANGE, collect_us_range),
              (SOURCE_COMBINED, write_forecast),
              (SOURCE_KALSHI, collect_kalshi)]


def fill_us_gap(con) -> int:
    """Rebuild US and combined values for runs that stored an IL value but no US value (15-31 Dec 2026, when the
    previous US series had ended). Rows are marked backfill. Runs only while the newest US value still comes from
    the old series: later gaps stay gaps, because price history cannot tell which markets were in dispute."""
    if _last_raw(con, SOURCE_US).get("method") == "survival":
        return 0
    last = con.execute("SELECT MAX(observed_at) FROM observations WHERE source=? AND ok=1", (SOURCE_US,)).fetchone()[0]
    il = con.execute("SELECT observed_at, value FROM observations WHERE source=? AND ok=1 AND value IS NOT NULL"
                     " AND observed_at>? ORDER BY observed_at", (SOURCE_IL, last or "")).fetchall()
    il = [r for r in il if parse_iso(now_iso()) - parse_iso(r["observed_at"]) < timedelta(days=29)]
    if len(il) < 6:          # an ordinary short outage
        return 0
    first = parse_iso(il[0]["observed_at"])
    markets = [m for m in series_markets(US, include_closed=True) if _end(m) > first]
    hist = {m["id"]: _history(m) for m in markets}
    fetched, n = now_iso(), 0
    for r in il:
        t = parse_iso(r["observed_at"])
        prices = {m["id"]: p for m in markets
                  if _start(m) <= t < _end(m) and (p := _price_at(hist[m["id"]], t.timestamp())) is not None}
        est = us_estimate(markets, t, prices) if prices else None
        if est is None:
            continue
        p = combine(r["value"], est["p_7d"])
        for src, v, raw in ((SOURCE_US, est["p_7d"], est),
                            (SOURCE_COMBINED, p, {"p_il": r["value"], "p_us": est["p_7d"], "p_7d": round(p, 5)})):
            write_obs(con, src, v, {**raw, "backfill": True}, ok=True, observed_at=r["observed_at"], fetched_at=fetched)
        n += 1
    return n
