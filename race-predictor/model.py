#!/usr/bin/env python3
"""PACE-ANCHOR race model: 5K-to-marathon predictions from Strava run summaries.

Not Strava's estimate and not a plain Riegel/VDOT lookup. Each prediction is built
from the athlete's own all-out races ("anchors"), and each anchor is carried forward
to today by four ratios, all "now vs. then":

  1. Conditions  - every anchor is first neutralised to 50F / dew point 40F on a flat
                   course: heat cost from (temp + dew point), hill cost from climb per
                   mile, and multi-day fatigue if it was day 3 or 4 of a challenge.
  2. Distance    - anchor time is scaled to the target with two PERSONAL fatigue
                   exponents: one for 5K..half (shrunk toward 1.07) and a steeper one for
                   half..marathon (shrunk toward 1.12), fitted to the athlete's own races.
  3. Fitness     - an aerobic-efficiency index from every outdoor run: pace is regressed
                   on Strava Relative Effort per hour (a heart-rate load), and the index
                   is the pace the athlete holds at a fixed effort. Fitness today vs. in
                   the 6 weeks before the anchor scales the anchor (capped at +/-6%).
  4. Endurance   - for half and marathon only: 8-week mileage and longest run of the
                   last 10 weeks, today vs. before the anchor.

Anchors are averaged geometrically, weighted by recency (120-day half-life), effort
quality, and how close the anchor distance is to the target.

v2 ensemble: that anchor model is blended with three published predictors -
  * Riegel with the distance-varying k Vickers & Vertosick (2016) found for recreational
    runners (1.06 to 10K, 1.07 half, 1.08 marathon), from neutralised race times;
  * Tanda (2011): marathon pace s/km = 17.1 + 140 exp(-0.0053 K) + 0.55 P over the 8 weeks
    ending a week out (K = km/week, P = training pace s/km);
  * critical speed (Smyth & Muniz-Pumares 2020) from 120-day best 1K/mile/2-mile/5K
    training efforts; marathon at 93% (150 min) to 78.9% (360 min) of CS.
Each method is re-run as of the day before each past race; its mean log miss (shrunk by
n/(n+1)) is a personal bias correction, and its residual spread sets weight 1/sd^2.
The band combines the methods' disagreement with their pooled error.

Usage: python3 model.py [--asof YYYY-MM-DD] [--out DIR]  (reads data/*.json + config.json)
Writes predictions.json (one row per distance) and history.json (weekly as-of re-runs).
"""
import argparse, glob, json, math, os
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
MI = 1609.344
DISTANCES = [("5K", 3.107), ("10K", 6.214), ("Half Marathon", 13.109), ("Marathon", 26.219)]
PRIOR_B, PRIOR_WEIGHT = 1.07, 2.0          # 5K..half segment
PRIOR_B_LONG, PRIOR_WEIGHT_LONG = 1.12, 1.0  # half..marathon segment (recreational runners fade more)
HALF_MI = 13.109
KERNEL_SIGMA = 0.5
HALF_LIFE_D, WINDOW_D = 120.0, 400
STAGE_FATIGUE = {1: 0.0, 2: 0.005, 3: 0.010, 4: 0.045}  # day 4 after an all-out day-3 half; calibrate on your own challenge results
NEUTRAL_T, NEUTRAL_DP = 50.0, 40.0
FIT_INTENSITY = 60.0  # Relative Effort per hour at which the fitness index is read
EPOCH = date(1970, 1, 1)


# ---------- inputs ----------
def load_runs():
    runs = {}
    for path in sorted(glob.glob(os.path.join(HERE, "data", "*.json"))):
        with open(path) as f:
            doc = json.load(f)
        if doc.get("format") == "compact":
            for a in doc["activities"]:
                i, start, name, d, mov, ela, gain, re_, t, h = a
                runs[i] = dict(id=i, start=start, name=name, dist=d, moving=mov, elapsed=ela,
                               gain=gain, re=re_, temp=t, hum=h)
            continue
        for a in doc.get("activities", []):
            if a.get("sport_type") not in ("Run", "TrailRun", "VirtualRun"):
                continue
            s, w = a.get("summary", {}), a.get("weather") or {}
            runs[a["id"]] = dict(id=a["id"], start=a["start_local"], name=a.get("name", ""),
                                 dist=s.get("distance", 0) or 0, moving=s.get("moving_time", 0) or 0,
                                 elapsed=s.get("elapsed_time", 0) or 0, gain=s.get("elevation_gain", 0) or 0,
                                 re=s.get("relative_effort"), temp=w.get("temperature"), hum=w.get("humidity"))
    for r in runs.values():
        r["day"] = datetime.fromisoformat(r["start"]).date()
    return sorted(runs.values(), key=lambda r: r["start"])


def config_path():
    """Your own race list lives in my-config.json (git-ignored); config.example.json shows the format."""
    mine = os.path.join(HERE, "my-config.json")
    return mine if os.path.exists(mine) else os.path.join(HERE, "config.example.json")


def load_config():
    with open(config_path()) as f:
        return json.load(f)


# ---------- conditions ----------
def dewpoint_f(temp_f, hum):
    if temp_f is None or hum is None:
        return None
    tc = (temp_f - 32) / 1.8
    a, b = 17.62, 243.12
    g = math.log(max(hum, 1) / 100.0) + a * tc / (b + tc)
    return (b * g / (a - g)) * 1.8 + 32


def heat_cost(temp_f, dp_f, dist_mi):
    """Fractional slowdown from heat + humidity, scaled for race length."""
    if temp_f is None or dp_f is None:
        return 0.0
    s = temp_f + dp_f
    pts = [(100, 0.0), (110, 0.005), (120, 0.010), (130, 0.020), (140, 0.030),
           (150, 0.045), (160, 0.065), (180, 0.10)]
    if s <= pts[0][0]:
        base = 0.0
    else:
        base = pts[-1][1]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if s <= x1:
                base = y0 + (y1 - y0) * (s - x0) / (x1 - x0)
                break
    neutral = 0.0  # 50F + 40F = 90 -> no cost
    return max(0.0, base - neutral) * (dist_mi / 13.109) ** 0.2


def hill_cost_s(gain_ft):
    """Seconds lost on a loop/out-and-back course with this much climbing."""
    return 0.20 * max(0.0, gain_ft or 0.0)


def neutralise(time_s, dist_mi, temp_f, hum, gain_ft, stage_day=None):
    dp = dewpoint_f(temp_f, hum)
    t = time_s - hill_cost_s(gain_ft)
    t /= (1 + heat_cost(temp_f, dp, dist_mi))
    t /= (1 + STAGE_FATIGUE.get(stage_day or 1, 0.0))
    return t


def apply_conditions(neutral_s, dist_mi, temp_f, dp_f, gain_ft, stage_day=None):
    t = neutral_s * (1 + heat_cost(temp_f, dp_f, dist_mi))
    t *= (1 + STAGE_FATIGUE.get(stage_day or 1, 0.0))
    return t + hill_cost_s(gain_ft)


# ---------- training state ----------
def window(runs, end, days):
    start = end - timedelta(days=days)
    return [r for r in runs if start < r["day"] <= end]


def volume_state(runs, asof):
    w8 = window(runs, asof, 56)
    vol = sum(r["dist"] for r in w8) / 8.0
    longest = max([r["dist"] for r in window(runs, asof, 70)] or [0.0])
    return vol, longest


def endurance_factor(vol, longest, dist_mi):
    """Fractional slowdown from missing endurance; 0 for a well-prepared runner."""
    if dist_mi < 13.0:
        return 0.0
    scale = 1.0 if dist_mi > 20 else 0.35
    pen = max(0.0, (45.0 - vol) / 10.0) * 0.015 + max(0.0, 20.0 - longest) * 0.004
    return pen * scale


def fitness_index(runs, asof, days=42):
    """Neutral-condition pace (s/mi) at FIT_INTENSITY RE/hour, from outdoor runs >= 3 mi."""
    pts = []
    for r in window(runs, asof, days):
        if r["dist"] < 3 or not r["re"] or r["temp"] is None or r["moving"] <= 0:
            continue
        pace = neutralise(r["moving"], r["dist"], r["temp"], r["hum"], r["gain"]) / r["dist"]
        inten = r["re"] / (r["moving"] / 3600.0)
        if inten < 5:
            continue
        pts.append((math.log(inten), pace))
    if len(pts) < 6:
        return None, len(pts)
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pts)
    slope = sxy / sxx if sxx > 1e-9 else 0.0
    slope = min(slope, 0.0)  # harder effort can't be slower pace
    return my + slope * (math.log(FIT_INTENSITY) - mx), n


# ---------- anchors & prediction ----------
def build_anchors(runs, cfg, asof):
    by_id = {r["id"]: r for r in runs}
    out = []
    for rid, meta in cfg["races"].items():
        r = by_id.get(rid)
        q = meta.get("quality", 1.0)
        if r is None or q <= 0 or r["day"] > asof:
            continue
        age = (asof - r["day"]).days
        if age > WINDOW_D:
            continue
        dist = meta.get("distance_mi", r["dist"])
        time_s = meta.get("time_s", r["elapsed"]) * meta.get("effort_pct", 1.0)
        gain = meta.get("course_gain_ft", r["gain"])
        neutral = neutralise(time_s, dist, r["temp"], r["hum"], gain, meta.get("stage_day"))
        before = r["day"] - timedelta(days=1)
        fit_then, _ = fitness_index(runs, before)
        vol_then, long_then = volume_state(runs, before)
        out.append(dict(id=rid, label=meta.get("label", r["name"]), day=r["day"], age=age,
                        dist=dist, time=meta.get("time_s", r["elapsed"]), neutral=neutral, quality=q,
                        fit_then=fit_then, vol_then=vol_then, long_then=long_then))
    return out


def scale_time(t, d_from, d_to, b, b_long):
    """Riegel-style scaling with a steeper exponent for the part beyond the half."""
    lf, lt, lh = math.log(d_from), math.log(d_to), math.log(HALF_MI)
    lo, hi = sorted((lf, lt))
    short = max(0.0, min(hi, lh) - lo)
    long_ = max(0.0, hi - max(lo, lh))
    sign = 1 if lt >= lf else -1
    return t * math.exp(sign * (b * short + b_long * long_))


def fit_exponents(anchors):
    """Personal exponents: b from anchors up to the half, b_long from marathons vs. halves."""
    shorts = [a for a in anchors if a["dist"] <= HALF_MI + 0.2]
    pts = [(math.log(a["dist"]), math.log(a["adj_neutral"]), a["w_rec"]) for a in shorts]
    b, b_fit = PRIOR_B, None
    if len({round(p[0], 2) for p in pts}) >= 2:
        sw = sum(p[2] for p in pts)
        mx = sum(p[0] * p[2] for p in pts) / sw
        my = sum(p[1] * p[2] for p in pts) / sw
        sxx = sum(p[2] * (p[0] - mx) ** 2 for p in pts)
        sxy = sum(p[2] * (p[0] - mx) * (p[1] - my) for p in pts)
        b_fit = sxy / sxx
        data_w = sxx / sw * 8
        b = (b_fit * data_w + PRIOR_B * PRIOR_WEIGHT) / (data_w + PRIOR_WEIGHT)
        b = min(max(b, 1.03), 1.12)
    # half-marathon level implied by the short anchors
    longs = [a for a in anchors if a["dist"] > 20]
    b_long, b_long_fit = PRIOR_B_LONG, None
    if shorts and longs:
        sw = sum(a["w_rec"] for a in shorts)
        h_eq = math.exp(sum(a["w_rec"] * math.log(scale_time(a["adj_neutral"], a["dist"], HALF_MI, b, b))
                            for a in shorts) / sw)
        lw = sum(a["quality"] for a in longs)
        b_long_fit = sum(a["quality"] * math.log(a["adj_neutral"] / h_eq) / math.log(a["dist"] / HALF_MI)
                         for a in longs) / lw
        b_long = (b_long_fit * lw + PRIOR_B_LONG * PRIOR_WEIGHT_LONG) / (lw + PRIOR_WEIGHT_LONG)
        b_long = min(max(b_long, 1.06), 1.25)
    return b, b_fit, b_long, b_long_fit


def predict_anchor(runs, cfg, asof):
    anchors = build_anchors(runs, cfg, asof)
    fit_now, fit_n = fitness_index(runs, asof)
    vol_now, long_now = volume_state(runs, asof)
    for a in anchors:
        a["w_rec"] = a["quality"] * 0.5 ** (a["age"] / HALF_LIFE_D)
        if fit_now and a["fit_then"]:
            ratio = fit_now / a["fit_then"]
            a["fitness_ratio"] = min(max(ratio, 0.94), 1.06)
        else:
            a["fitness_ratio"] = 1.0
        a["adj_neutral"] = a["neutral"] * a["fitness_ratio"]
    b, b_fit, b_long, b_long_fit = fit_exponents(anchors) if anchors else (PRIOR_B, None, PRIOR_B_LONG, None)
    rows = []
    for name, d in DISTANCES:
        num = den = 0.0
        ests = []
        for a in anchors:
            dk = math.exp(-(math.log(d / a["dist"]) ** 2) / (2 * KERNEL_SIGMA ** 2))
            w = a["w_rec"] * dk
            end_now = endurance_factor(vol_now, long_now, d)
            end_then = endurance_factor(a["vol_then"], a["long_then"], a["dist"]) if a["dist"] >= 13 else 0.0
            est = scale_time(a["adj_neutral"], a["dist"], d, b, b_long) * (1 + end_now) / (1 + end_then)
            ests.append((est, w, a))
            num += w * math.log(est)
            den += w
        if den == 0:
            continue
        t = math.exp(num / den)
        spread = math.sqrt(sum(w * (math.log(e) - num / den) ** 2 for e, w, _ in ests) / den)
        base = 0.02 + 0.02 * math.log(d / 3.107) / math.log(26.219 / 3.107)
        band = math.sqrt(spread ** 2 + base ** 2)
        top = max(ests, key=lambda x: x[1])[2]
        rows.append(dict(distance=name, distance_mi=d, predicted_s=round(t), low_s=round(t * (1 - band)),
                         high_s=round(t * (1 + band)), pace_s_per_mi=round(t / d, 1),
                         band_pct=round(band * 100, 1), main_anchor=top["label"],
                         endurance_cost_pct=round(endurance_factor(vol_now, long_now, d) * 100, 2)))
    rnd = lambda x: round(x, 4) if x is not None else None
    state = dict(asof=asof.isoformat(), exponent=rnd(b), exponent_fit=rnd(b_fit),
                 exponent_long=rnd(b_long), exponent_long_fit=rnd(b_long_fit),
                 fitness_index_s_per_mi=round(fit_now, 1) if fit_now else None, fitness_runs=fit_n,
                 weekly_miles_8wk=round(vol_now, 1), longest_run_10wk=round(long_now, 2),
                 anchors=[dict(label=a["label"], date=a["day"].isoformat(), distance_mi=a["dist"],
                               time_s=a["time"], neutral_s=round(a["neutral"]),
                               fitness_ratio=round(a["fitness_ratio"], 4),
                               weight=round(a["w_rec"], 3)) for a in anchors])
    return rows, state



# ---------- other published methods, for the ensemble ----------
RIEGEL_K = {"5K": 1.06, "10K": 1.06, "Half Marathon": 1.07, "Marathon": 1.08}  # distance-varying k (Vickers & Vertosick 2016 finding)
KM = 1.609344


def load_efforts():
    path = os.path.join(HERE, "data", "best_efforts_compact.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        doc = json.load(f)
    return [dict(type=t, secs=v, day=date.fromisoformat(d), id=i) for t, v, d, i in doc["efforts"]]


EFFORT_M = {"Fastest1k": 1000, "FastestMile": 1609.344, "Fastest2Mile": 3218.688, "Fastest5k": 5000}


def method_riegel(runs, cfg, asof):
    """Riegel with Vickers-Vertosick distance-varying k, from recency-weighted neutral race times."""
    anchors = build_anchors(runs, cfg, asof)
    out = {}
    for name, d in DISTANCES:
        num = den = 0.0
        for a in anchors:
            w = a["quality"] * 0.5 ** (a["age"] / HALF_LIFE_D) * math.exp(-(math.log(d / a["dist"]) ** 2) / (2 * KERNEL_SIGMA ** 2))
            num += w * math.log(a["neutral"] * (d / a["dist"]) ** RIEGEL_K[name])
            den += w
        if den > 0:
            out[name] = math.exp(num / den)
    return out


def method_tanda(runs, asof):
    """Tanda (2011): marathon pace (s/km) = 17.1 + 140 exp(-0.0053 K) + 0.55 P, 8 weeks ending a week out."""
    end = asof - timedelta(days=7)
    w = window(runs, end, 56)
    dist = sum(r["dist"] for r in w)
    mov = sum(r["moving"] for r in w)
    if dist < 40:
        return {}
    K = dist * KM / 8.0
    P = mov / (dist * KM)
    pm = 17.1 + 140.0 * math.exp(-0.0053 * K) + 0.55 * P
    return {"Marathon": pm * 42.195}


def method_critical_speed(efforts, asof, days=120):
    """Critical speed from training best efforts (Smyth & Muniz-Pumares 2020)."""
    best = {}
    for e in efforts:
        if asof - timedelta(days=days) < e["day"] <= asof:
            if e["type"] not in best or e["secs"] < best[e["type"]]:
                best[e["type"]] = e["secs"]
    if len(best) < 3:
        return {}
    pts = [(best[t], EFFORT_M[t]) for t in best]
    n = len(pts)
    mt = sum(p[0] for p in pts) / n
    md = sum(p[1] for p in pts) / n
    cs = sum((p[0] - mt) * (p[1] - md) for p in pts) / sum((p[0] - mt) ** 2 for p in pts)
    dprime = md - cs * mt
    if cs <= 0:
        return {}
    out = {"5K": (5000 - dprime) / cs, "10K": (10000 - dprime) / cs}
    t = 42195 / (0.85 * cs)
    for _ in range(20):  # % of CS held falls from 93% at 150 min to 78.9% at 360 min
        frac = 0.93 - (t / 60 - 150) / 210 * (0.93 - 0.789)
        frac = min(max(frac, 0.75), 0.96)
        t = 42195 / (frac * cs)
    out["Marathon"] = t
    return out


def method_predictions(runs, cfg, efforts, asof):
    rows, state = predict_anchor(runs, cfg, asof)
    m = {"Anchor model": {r["distance"]: r["predicted_s"] for r in rows}}
    m["Riegel (Vickers-Vertosick k)"] = method_riegel(runs, cfg, asof)
    m["Tanda training formula"] = method_tanda(runs, asof)
    m["Critical speed"] = method_critical_speed(efforts, asof)
    return m, rows, state


def calibrate(runs, cfg, efforts, asof):
    """Per-method bias and error on this athlete's own past races (data before each race only)."""
    by_id = {r["id"]: r for r in runs}
    resid = {}
    for rid, meta in cfg["races"].items():
        r = by_id.get(rid)
        if r is None or meta.get("quality", 1) <= 0 or meta.get("effort_pct", 1.0) < 1.0 or r["day"] >= asof:
            continue
        if (asof - r["day"]).days > WINDOW_D:
            continue
        dist = meta.get("distance_mi", r["dist"])
        name = min(DISTANCES, key=lambda x: abs(x[1] - dist))[0]
        actual = neutralise(meta.get("time_s", r["elapsed"]), dist, r["temp"], r["hum"],
                            meta.get("course_gain_ft", r["gain"]), meta.get("stage_day"))
        sub = dict(cfg, races={k: v for k, v in cfg["races"].items() if k != rid})
        m, _, _ = method_predictions(runs, sub, efforts, r["day"] - timedelta(days=1))
        for meth, preds in m.items():
            if name in preds:
                resid.setdefault(meth, []).append(math.log(actual / preds[name]))
    cal = {}
    for meth in ["Anchor model", "Riegel (Vickers-Vertosick k)", "Tanda training formula", "Critical speed"]:
        rs = resid.get(meth, [])
        n = len(rs)
        bias = (sum(rs) / n) * n / (n + 1.0) if n else 0.0
        sse = sum((x - bias) ** 2 for x in rs)
        prior_sd = 0.06  # 6% typical error of a race predictor before we know better
        sd = math.sqrt((sse + 2 * prior_sd ** 2 + sum(x * x for x in rs) * 0.5 / max(n, 1)) / (n + 2))
        cal[meth] = dict(bias=bias, sd=max(sd, 0.025), n=n, raw_errors=[round(math.exp(-x) * 100 - 100, 1) for x in rs])
    return cal


def predict(runs, cfg, asof, efforts=None):
    """Ensemble: each method's fresh/flat prediction, corrected by its bias on this athlete's races,
    blended with weights 1/error^2."""
    efforts = load_efforts() if efforts is None else efforts
    m, arows, state = method_predictions(runs, cfg, efforts, asof)
    cal = calibrate(runs, cfg, efforts, asof)
    rows, mrows = [], []
    for ar in arows:
        name, d = ar["distance"], ar["distance_mi"]
        ests = []
        for meth, preds in m.items():
            if name not in preds:
                continue
            c = cal[meth]
            adj = preds[name] * math.exp(c["bias"])
            w = 1.0 / c["sd"] ** 2
            ests.append((adj, w, meth))
            mrows.append(dict(distance=name, method=meth, raw_s=round(preds[name]), calibrated_s=round(adj),
                              bias_pct=round((math.exp(c["bias"]) - 1) * 100, 1), error_sd_pct=round(c["sd"] * 100, 1),
                              races_checked=c["n"]))
        W = sum(e[1] for e in ests)
        mu = sum(e[1] * math.log(e[0]) for e in ests) / W
        spread = math.sqrt(sum(e[1] * (math.log(e[0]) - mu) ** 2 for e in ests) / W)
        se = math.sqrt(1.0 / W)
        band = math.sqrt(spread ** 2 + se ** 2 + (ar["band_pct"] / 100) ** 2 * 0.5)
        t = math.exp(mu)
        for mr in mrows:
            if mr["distance"] == name and mr["method"] in [e[2] for e in ests]:
                mr["weight_pct"] = round(100 * [e[1] for e in ests if e[2] == mr["method"]][0] / W, 1)
        rows.append(dict(ar, predicted_s=round(t), low_s=round(t * (1 - band)), high_s=round(t * (1 + band)),
                         pace_s_per_mi=round(t / d, 1), band_pct=round(band * 100, 1),
                         anchor_model_s=ar["predicted_s"], methods_used=len(ests)))
    state["methods"] = mrows
    return rows, state


def backtest(runs, cfg):
    """Predict each race from data before it; report the error."""
    out = []
    by_id = {r["id"]: r for r in runs}
    for rid, meta in cfg["races"].items():
        r = by_id.get(rid)
        if r is None or meta.get("quality", 1) <= 0 or meta.get("effort_pct", 1.0) < 1.0:
            continue
        sub = dict(cfg, races={k: v for k, v in cfg["races"].items() if k != rid})
        rows, _ = predict(runs, sub, r["day"] - timedelta(days=1))
        dist = meta.get("distance_mi", r["dist"])
        row = min(rows, key=lambda x: abs(x["distance_mi"] - dist)) if rows else None
        if not row:
            continue
        pred = apply_conditions(row["predicted_s"], dist, r["temp"], dewpoint_f(r["temp"], r["hum"]),
                                meta.get("course_gain_ft", r["gain"]), meta.get("stage_day"))
        actual = meta.get("time_s", r["elapsed"])
        out.append(dict(race=meta.get("label"), date=r["day"].isoformat(), actual_s=actual,
                        predicted_s=round(pred), error_pct=round((pred - actual) / actual * 100, 1)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof")
    ap.add_argument("--out", default=os.path.join(HERE, "out"))
    ap.add_argument("--weeks", type=int, default=14)
    args = ap.parse_args()
    runs, cfg = load_runs(), load_config()
    asof = date.fromisoformat(args.asof) if args.asof else max(r["day"] for r in runs)
    rows, state = predict(runs, cfg, asof)
    hist = []
    for k in range(args.weeks - 1, -1, -1):
        d = asof - timedelta(days=7 * k)
        hrows, hstate = predict(runs, cfg, d)
        for r in hrows:
            hist.append(dict(week=d.isoformat(), distance=r["distance"], predicted_s=r["predicted_s"],
                             low_s=r["low_s"], high_s=r["high_s"],
                             weekly_miles_8wk=hstate["weekly_miles_8wk"],
                             fitness_index_s_per_mi=hstate["fitness_index_s_per_mi"]))
    bt = backtest(runs, cfg)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.abspath(__file__)) as f:
        code = f.read()
    with open(config_path()) as f:
        cfg_text = f.read()
    meta = [dict(label="model.py", value=code, type="code", lang="python"),
            dict(label=os.path.basename(config_path()), value=cfg_text, type="code", lang="json"),
            dict(label="Input", value="Strava run summaries, %s to %s (%d runs)" % (
                min(r["day"] for r in runs), max(r["day"] for r in runs), len(runs))),
            dict(label="As of", value=asof.isoformat())]
    for r in rows:
        r["asof"] = asof.isoformat()
    json.dump(dict(rows=rows, meta=meta), open(os.path.join(args.out, "predictions.json"), "w"), indent=1)
    json.dump(dict(rows=hist, meta=meta), open(os.path.join(args.out, "history.json"), "w"), indent=1)
    srows = [dict(metric=k, value=v) for k, v in state.items() if k not in ("anchors", "methods")]
    json.dump(dict(rows=state["anchors"], meta=meta), open(os.path.join(args.out, "anchors.json"), "w"), indent=1)
    json.dump(dict(rows=srows, meta=meta), open(os.path.join(args.out, "state.json"), "w"), indent=1)
    json.dump(dict(rows=bt, meta=meta), open(os.path.join(args.out, "backtest.json"), "w"), indent=1)
    json.dump(dict(rows=state["methods"], meta=meta), open(os.path.join(args.out, "methods.json"), "w"), indent=1)
    print(json.dumps(dict(state=state, rows=rows, backtest=bt), indent=1, default=str))


if __name__ == "__main__":
    main()
