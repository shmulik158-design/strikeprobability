"""How big a weight does each signal deserve?   python -m model.weights   (TRACKER_DB selects the database)

For each signal: regress the market's next 24-hour move (in logits) on the signal's z-score. The slope is the
weight the data would have picked. Its uncertainty comes from a block bootstrap over days, because points six
hours apart share most of their 24-hour window. The slope is then pulled toward a cautious prior; with little
data the prior dominates, so a short lucky streak cannot buy a large weight.
"""
import math
import random
from datetime import timedelta

from db import connect, parse_iso, to_iso
from model.combine import AHEAD_H, STEP_H, WEIGHTS, Signals, logit

PRIOR_MEAN, PRIOR_SD = 0.05, 0.05
START = "2026-12-02T00:00:00Z"
BREAKS = ["2026-12-15T23:20:00Z"]        # the US market series changed here: not a real move
BOOT, BLOCK_DAYS = 800, 3


def _slope(xy):
    mx, my = sum(x for x, _ in xy) / len(xy), sum(y for _, y in xy) / len(xy)
    vx = sum((x - mx) ** 2 for x, _ in xy)
    return sum((x - mx) * (y - my) for x, y in xy) / vx if vx > 1e-9 else None


def report(con) -> dict:
    sig = Signals(con, regimes=False)
    rows = [(parse_iso(r[0]), r[1]) for r in con.execute(
        "SELECT observed_at, value FROM observations WHERE source='combined' AND ok=1 AND value IS NOT NULL"
        " AND observed_at>=? ORDER BY observed_at", (START,))]
    ahead, breaks = timedelta(hours=AHEAD_H), [parse_iso(b) for b in BREAKS]

    def near(t):
        c = min(rows, key=lambda r: abs(r[0] - t))
        return c[1] if abs(c[0] - t) <= timedelta(hours=2) else None

    days = {s: {} for s in WEIGHTS}
    t = parse_iso(START)
    while rows and t + ahead <= rows[-1][0]:
        p0, p1 = near(t), near(t + ahead)
        if p0 and p1 and not any(t - timedelta(hours=2) <= b <= t + ahead + timedelta(hours=2) for b in breaks):
            for s in WEIGHTS:
                if (z := sig.zscore(s, to_iso(t))[0]) is not None:
                    days[s].setdefault(t.date(), []).append((z, logit(p1) - logit(p0)))
        t += timedelta(hours=STEP_H)

    rng, out = random.Random(1), {}
    for s, d in days.items():
        keys, xy = sorted(d), [p for k in sorted(d) for p in d[k]]
        slope = _slope(xy) if len(keys) >= 10 else None
        if slope is None:
            out[s] = {"days": len(keys), "used": WEIGHTS[s]}
            continue
        boot = []
        for _ in range(BOOT):
            sample = []
            while len(sample) < len(xy):
                i = rng.randrange(len(keys))
                for j in range(BLOCK_DAYS):
                    sample += d[keys[(i + j) % len(keys)]]
            if (b := _slope(sample)) is not None:
                boot.append(b)
        boot.sort()
        se = math.sqrt(sum((b - sum(boot) / len(boot)) ** 2 for b in boot) / (len(boot) - 1))
        k = PRIOR_SD ** 2 / (PRIOR_SD ** 2 + se ** 2)
        out[s] = {"days": len(keys), "n": len(xy), "slope": round(slope, 3), "low": round(boot[len(boot) // 40], 3),
                  "high": round(boot[-len(boot) // 40], 3), "suggested": round(max(PRIOR_MEAN + k * (slope - PRIOR_MEAN), 0), 3),
                  "used": WEIGHTS[s]}
    return out


if __name__ == "__main__":
    for name, r in report(connect()).items():
        print(f"{name:11}", r)
