"""SPEC Phase 3: market probability plus a small, bounded correction from the signals.

    logit(p) = logit(p_market) + clip(sum of w_i * z_i, -0.5, 0.5)

Weights are small and set by hand. The correction reaches the headline only while score() shows that it would
have helped: at past times t, was market+correction closer to where the market stood 24 hours later than the
market at t was? Until then it is computed and shown, but not applied.
"""
import json
import math
from datetime import timedelta

from db import now_iso, parse_iso, to_iso
from events import statements

# Effect of one standard deviation, in logits. Checked with model/weights.py on December 2026 data: every signal
# is weak and uncertain, so weights sit near the "suggested" value there. Not yet testable: aircraft (no history),
# advisories (no escalation happened). For scale: the market itself moves about 0.33 logits a day.
WEIGHTS = {"statements": 0.03, "events": 0.03, "aircraft": 0.08, "ovx": 0.04, "coverage": 0.05}
NEWS, NEWS_CLIP = ("statements", "events", "coverage"), 0.25   # all three read the same news: one shared cap
ADVISORY_WEIGHT = 0.20             # an escalated travel warning in the last 48h (yes/no, not a z-score)
CLIP, Z_CLIP = 0.5, 2.0
BASELINE_DAYS, MIN_BASELINE_DAYS = 30, 10
# News volume jumped when a second feed was added, so older counts are not a valid baseline for newer ones.
REGIME_START = {"events": "2026-12-31T20:30:00Z", "coverage": "2026-12-31T20:30:00Z"}
MAX_AGE_H = {"ovx": 120}
SCORE_FROM = "2026-12-15T23:30:00Z"   # start of the current US market series
STEP_H, AHEAD_H, MIN_POINTS = 6, 24, 120     # points overlap: 120 is about 30 independent days

logit = lambda p: math.log(min(max(p, 1e-4), 1 - 1e-4) / (1 - min(max(p, 1e-4), 1 - 1e-4)))
sigmoid = lambda x: 1 / (1 + math.exp(-x))


class Signals:
    """All signal history in memory, so past times can be evaluated without looking ahead."""

    def __init__(self, con, regimes=True):
        self.con = con
        self.obs = {}
        for s in list(WEIGHTS) + ["advisory_us", "advisory_uk"]:
            if s != "statements":
                self.obs[s] = [(r[0], r[1]) for r in con.execute(
                    "SELECT observed_at, value FROM observations WHERE source=? AND ok=1 AND value IS NOT NULL"
                    " AND observed_at>=? ORDER BY observed_at", (s, REGIME_START.get(s, "") if regimes else ""))]
        con.execute(statements.TABLE)
        self.pending = con.execute("SELECT COUNT(*) FROM statements WHERE done<?", (statements.VERSION,)).fetchone()[0]
        self.first_statement = con.execute("SELECT MIN(published_at) FROM statements WHERE speaker IS NOT NULL").fetchone()[0]
        self._tone = {}

    def tone(self, t):
        if t not in self._tone:
            self._tone[t] = statements.tone_at(self.con, t)["value"]
        return self._tone[t]

    def _history(self, source, t):
        """(current value or None, baseline values, days the baseline spans)"""
        at = parse_iso(t)
        start = to_iso(at - timedelta(days=BASELINE_DAYS))
        if source == "statements":
            if not self.first_statement:
                return None, [], 0
            lo = max(parse_iso(start), parse_iso(self.first_statement) + timedelta(days=1))
            grid = at.replace(hour=at.hour // 12 * 12, minute=0, second=0)
            base = []
            while (grid := grid - timedelta(hours=12)) >= lo:
                base.append(self.tone(to_iso(grid)))
            return self.tone(t), [v for v in base if v is not None], (at - lo).total_seconds() / 86400
        pts = [(o, v) for o, v in self.obs[source] if start <= o <= t]
        if not pts:
            return None, [], 0
        age = at - parse_iso(pts[-1][0])
        now = pts[-1][1] if age <= timedelta(hours=MAX_AGE_H.get(source, 3)) else None
        return now, [v for _, v in pts], (at - parse_iso(pts[0][0])).total_seconds() / 86400

    def zscore(self, s, t):
        """(z, value, baseline mean) or (None, reason, None)"""
        now, base, days = self._history(s, t)
        if now is None:
            return None, "missing", None
        if days < MIN_BASELINE_DAYS or len(base) < 8:
            return None, f"{max(MIN_BASELINE_DAYS - days, 0):.0f} more days of baseline", None
        mean = sum(base) / len(base)
        sd = math.sqrt(sum((v - mean) ** 2 for v in base) / (len(base) - 1))
        return (0.0 if sd < 1e-9 else max(min((now - mean) / sd, Z_CLIP), -Z_CLIP)), now, mean

    def adjustment(self, t) -> dict:
        parts, waiting = {}, {}
        for s, w in WEIGHTS.items():
            z, now, mean = self.zscore(s, t)
            if z is None:
                waiting[s] = now
            else:
                parts[s] = {"value": now, "mean": round(mean, 3), "z": round(z, 2), "logit": round(w * z, 3)}
        news = sum(parts[s]["logit"] for s in NEWS if s in parts)
        if abs(news) > NEWS_CLIP:
            for s in NEWS:
                if s in parts:
                    parts[s]["logit"] = round(parts[s]["logit"] * NEWS_CLIP / abs(news), 3)
        esc = [v for s in ("advisory_us", "advisory_uk") for _, v in [x for x in self.obs[s] if x[0] <= t][-1:]]
        if any(v > 0 for v in esc):
            parts["advisories"] = {"value": max(esc), "logit": ADVISORY_WEIGHT}
        total = sum(p["logit"] for p in parts.values())
        return {"logit": round(max(min(total, CLIP), -CLIP), 3), "parts": parts, "waiting": waiting}


def score(con, sig) -> dict:
    """Skill of market+correction against the market alone, judged by the market AHEAD_H later."""
    rows = [(parse_iso(r[0]), r[1]) for r in con.execute(
        "SELECT observed_at, value FROM observations WHERE source='combined' AND ok=1 AND value IS NOT NULL"
        " AND observed_at>=? ORDER BY observed_at", (SCORE_FROM,))]
    def near(t):
        c = min(rows, key=lambda r: abs(r[0] - t), default=None)
        return c[1] if c and abs(c[0] - t) <= timedelta(hours=2) else None
    err_m = err_a = 0.0
    n = moved = right = 0
    t = parse_iso(SCORE_FROM)
    end = parse_iso(now_iso()) - timedelta(hours=AHEAD_H)
    while t <= end:
        p0, p1 = near(t), near(t + timedelta(hours=AHEAD_H))
        if p0 is not None and p1 is not None:
            adj = sig.adjustment(to_iso(t))
            if adj["parts"]:
                move = logit(p1) - logit(p0)
                err_m += move ** 2
                err_a += (move - adj["logit"]) ** 2
                n += 1
                if abs(adj["logit"]) > 0.02 and abs(move) > 0.02:
                    moved += 1
                    right += (move > 0) == (adj["logit"] > 0)
        t += timedelta(hours=STEP_H)
    skill = 1 - err_a / err_m if err_m else None
    return {"n": n, "min_n": MIN_POINTS, "skill": round(skill, 4) if skill is not None else None,
            "direction_right": right, "direction_total": moved, "ahead_h": AHEAD_H,
            "active": bool(n >= MIN_POINTS and skill is not None and skill > 0)}


def run(con, p_market) -> dict:
    sig = Signals(con)
    adj = sig.adjustment(now_iso())
    sc = score(con, sig)
    if sig.pending > 50:         # the statement backlog is still being classified: scores are not meaningful yet
        sc["active"] = False
    adj["score"] = sc
    # What each weight can do at most, in probability points around the current level: for judging the weights.
    p = p_market if p_market is not None else 0.35
    effect = lambda x: round((sigmoid(logit(p) + x) - sigmoid(logit(p) - x)) / 2, 4)
    adj["max_effect"] = {**{s: effect(w * Z_CLIP) for s, w in WEIGHTS.items()}, "advisories": effect(ADVISORY_WEIGHT)}
    adj["max_total"], adj["effect_at"] = effect(CLIP), p
    if p_market is not None:
        adj["p_market"] = p_market
        adj["p_adjusted"] = round(sigmoid(logit(p_market) + adj["logit"]), 5)
        adj["p_model"] = adj["p_adjusted"] if sc["active"] else round(p_market, 5)
    return adj
