"""US military aircraft in the air, from adsb.lol (open ADS-B network, no key).

Strikes at this distance need aerial refuelling, and tankers usually broadcast their position while bombers do
not. Receiver coverage over the Middle East is close to nil, so the signal is tankers crossing to, or flying in,
Europe and the Atlantic. value = distinct US tankers seen outside North America in the last 24 hours.
"""
from datetime import timedelta
import json

from collectors.common import get
from db import now_iso, parse_iso, to_iso, write_obs

SOURCE = "aircraft"
API = "https://api.adsb.lol/v2/mil"
FREQ_MIN = {SOURCE: 30}
TANKERS = {"K35R", "K35E", "K46", "KC46", "KC10"}
AIRLIFT = {"C17", "C5M", "C5"}
OTHER = {"B52": "bombers", "B1": "bombers", "B2": "bombers", "E3TF": "awacs", "E3CF": "awacs", "R135": "recon"}
MIN_AIRCRAFT = 15        # the network normally shows 60+ military aircraft; far fewer means a broken feed


def region(lat, lon):
    if lat is None or lon is None:
        return "unknown"
    if lat < 5:
        return "other"
    if lon < -170 or lon > 75:
        return "pacific"
    if lon < -60:
        return "north_america"
    if lon < -12:
        return "atlantic"
    return "europe" if lon < 32 and lat > 34 else "middle_east"


ABROAD = {"atlantic", "europe", "middle_east"}


def parse(data) -> dict:
    out = {"total": 0, "tankers": {}, "airlift": {}, "tankers_abroad": [], "eastbound": 0,
           "bombers": 0, "awacs": 0, "recon": 0}
    for a in data.get("ac") or []:
        out["total"] += 1
        hx, t = (a.get("hex") or "").lower(), a.get("t")
        if not hx.startswith(("ae", "af")) or a.get("alt_baro") == "ground":   # ae/af = US military addresses
            continue
        r = region(a.get("lat"), a.get("lon"))
        if t in TANKERS:
            out["tankers"][r] = out["tankers"].get(r, 0) + 1
            if r in ABROAD:
                out["tankers_abroad"].append(hx)
            if r == "atlantic" and 30 <= (a.get("track") or 0) <= 150:
                out["eastbound"] += 1
        elif t in AIRLIFT:
            out["airlift"][r] = out["airlift"].get(r, 0) + 1
        elif t in OTHER:
            out[OTHER[t]] += 1
    return out


def collect(con):
    fetched = now_iso()
    snap = parse(get(API))
    if snap["total"] < MIN_AIRCRAFT:
        raise RuntimeError(f"only {snap['total']} military aircraft in the feed; treating it as broken")
    since = to_iso(parse_iso(fetched) - timedelta(hours=24))
    seen, runs = set(snap["tankers_abroad"]), 1
    for (raw,) in con.execute("SELECT raw_json FROM observations WHERE source=? AND ok=1 AND observed_at>=?",
                              (SOURCE, since)):
        seen.update(json.loads(raw).get("tankers_abroad", []))
        runs += 1
    write_obs(con, SOURCE, float(len(seen)), {**snap, "runs_24h": runs}, ok=True, observed_at=fetched,
              fetched_at=fetched)


COLLECTORS = [(SOURCE, collect)]
