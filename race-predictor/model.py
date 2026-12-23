#!/usr/bin/env python3
"""Race model: 5K-to-marathon predictions from Strava run summaries (not Strava's own estimate).

Four methods are each corrected on the athlete's past races, then blended:

  Your past races  The athlete's own all-out races, carried forward to today by four steps:
                   conditions  - neutralised to flat, 50F / dew point 40F, no challenge fatigue
                   distance    - two personal fade exponents, 5K..half and half..marathon
                   fitness     - pace held at a set heart-rate load, now vs. before the race
                   endurance   - mileage and long run, now vs. before the race (half and up)
                   Weighted by recency, effort quality and closeness of distance.
  Riegel           Neutral race times with the distance-varying exponent Vickers & Vertosick
                   (2016) found for recreational runners.
  Tanda (2011)     Marathon pace from 8 weeks of mileage and training pace, ending a week out.
  Critical speed   From 120-day best 1K / mile / 2-mile / 5K efforts, with the share of it held
                   in a marathon from Smyth & Muniz-Pumares (2020).

Each method is re-run as of the day before every past race. Its mean log miss, shrunk by
n/(n+1), is a personal correction; its error sets its weight (1/sd^2). The likely range
combines the methods' disagreement with their pooled error.

Usage: python3 model.py [--asof YYYY-MM-DD] [--out DIR] [--weeks N]
Reads  data/*.json and my-config.json (or config.example.json).
Writes predictions, history, anchors, backtest, state and methods .json, each {rows, meta}.
"""
import argparse
import glob
import json
import math
import os
import sys
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
KM_PER_MI = 1.609344
HALF_MI, MARATHON_MI = 13.109, 26.219
DISTANCES = {"5K": 3.107, "10K": 6.214, "Half Marathon": HALF_MI, "Marathon": MARATHON_MI}

# --- Conditions. dashboard/index.html repeats these three for the editable goal race: change both.
HEAT_COST = [(100, 0.0), (110, 0.005), (120, 0.010), (130, 0.020), (140, 0.030),
             (150, 0.045), (160, 0.065), (180, 0.10)]       # temp + dew point (F) -> slowdown at the half
HILL_S_PER_FT = 0.20
STAGE_FATIGUE = {1: 0.0, 2: 0.005, 3: 0.010, 4: 0.045}      # challenge day; day 4 follows an all-out half

# --- Anchor model
WINDOW_D, HALF_LIFE_D = 400, 120.0        # how old an anchor may be, and how fast it fades
KERNEL_SIGMA = 0.5                        # closeness of distance, in log miles
FADE_SHORT = dict(prior=1.07, weight=2.0, lo=1.03, hi=1.12)
FADE_LONG = dict(prior=1.12, weight=1.0, lo=1.06, hi=1.25)
FITNESS_D, FITNESS_LOAD, FITNESS_CAP = 42, 60.0, 0.06       # days, Relative Effort per hour, largest shift
VOLUME_D, LONG_RUN_D = 56, 70

# --- Other methods and the blend
RIEGEL_K = {"5K": 1.06, "10K": 1.06, "Half Marathon": 1.07, "Marathon": 1.08}
EFFORT_M = {"Fastest1k": 1000, "FastestMile": 1609.344, "Fastest2Mile": 3218.688, "Fastest5k": 5000}
EFFORT_D = 120
PRIOR_SD, MIN_SD = 0.06, 0.025            # a race predictor's typical error before we know better
ANCHOR, RIEGEL, TANDA, CRITICAL = "Your past races", "Riegel", "Tanda", "Critical speed"


# ---------- small maths ----------
def fit_line(points):
    """Weighted least squares over (x, y, w): slope, mean x, mean y, weighted variance of x."""
    total = sum(w for _, _, w in points)
    mx = sum(x * w for x, _, w in points) / total
    my = sum(y * w for _, y, w in points) / total
    sxx = sum(w * (x - mx) ** 2 for x, _, w in points)
    sxy = sum(w * (x - mx) * (y - my) for x, y, w in points)
    return (sxy / sxx if sxx > 1e-9 else 0.0), mx, my, sxx / total


def blend(pairs):
    """Weighted geometric mean of (time, weight) pairs and its log spread."""
    total = sum(w for _, w in pairs)
    mu = sum(w * math.log(t) for t, w in pairs) / total
    return math.exp(mu), math.sqrt(sum(w * (math.log(t) - mu) ** 2 for t, w in pairs) / total)


def clamp(x, lo, hi):
    return min(max(x, lo), hi)


# ---------- inputs ----------
def load_runs(folder=os.path.join(HERE, "data")):
    """Every run in data/, oldest first. A later file name wins where two hold the same run."""
    runs = {}
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        with open(path) as f:
            doc = json.load(f)
        if doc.get("format") == "compact":
            keys = ("id", "start", "name", "dist", "moving", "elapsed", "gain", "re", "temp", "hum")
            found = [dict(zip(keys, row)) for row in doc["activities"]]
        else:
            found = [from_strava(a) for a in doc.get("activities", [])
                     if a.get("sport_type") in ("Run", "TrailRun", "VirtualRun")]
        runs.update((r["id"], r) for r in found)
    for r in runs.values():
        r["day"] = datetime.fromisoformat(r["start"]).date()
    return sorted(runs.values(), key=lambda r: r["start"])


def from_strava(a):
    s, w = a.get("summary", {}), a.get("weather") or {}
    return dict(id=a["id"], start=a["start_local"], name=a.get("name", ""), dist=s.get("distance") or 0,
                moving=s.get("moving_time") or 0, elapsed=s.get("elapsed_time") or 0,
                gain=s.get("elevation_gain") or 0, re=s.get("relative_effort"),
                temp=w.get("temperature"), hum=w.get("humidity"))


def load_efforts(folder=os.path.join(HERE, "data")):
    path = os.path.join(folder, "best_efforts_compact.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [dict(type=t, secs=s, day=date.fromisoformat(d)) for t, s, d, _ in json.load(f)["efforts"]]


def config_path():
    """Your own race list lives in my-config.json (git-ignored); config.example.json shows the format."""
    mine = os.path.join(HERE, "my-config.json")
    return mine if os.path.exists(mine) else os.path.join(HERE, "config.example.json")


def load_races(runs, cfg):
    """The configured races that count, with official figures in place of the watch's, oldest first."""
    by_id = {r["id"]: r for r in runs}
    races = []
    for rid, meta in cfg["races"].items():
        run, quality = by_id.get(rid), meta.get("quality", 1.0)
        if run is None or quality <= 0:
            continue
        dist, time_s = meta.get("distance_mi", run["dist"]), meta.get("time_s", run["elapsed"])
        dew, gain, stage = dewpoint_f(run["temp"], run["hum"]), meta.get("course_gain_ft", run["gain"]), meta.get("stage_day")
        effort = meta.get("effort_pct", 1.0)
        races.append(dict(label=meta.get("label", run["name"]), day=run["day"], dist=dist, time=time_s,
                          temp=run["temp"], dew=dew, gain=gain, stage=stage, quality=quality, all_out=effort >= 1.0,
                          neutral=neutralise(time_s * effort, dist, run["temp"], dew, gain, stage)))
    return sorted(races, key=lambda r: r["day"])


def missing_history(runs, races, asof):
    """Days of training missing before the oldest race in use. Anything above 0 skews that race's anchor."""
    used = [r["day"] for r in races if 0 <= (asof - r["day"]).days <= WINDOW_D]
    if not used:
        return 0
    return max(0, (runs[0]["day"] - (min(used) - timedelta(days=LONG_RUN_D))).days)


# ---------- conditions ----------
def dewpoint_f(temp_f, humidity):
    if temp_f is None or humidity is None:
        return None
    c, a, b = (temp_f - 32) / 1.8, 17.62, 243.12
    g = math.log(max(humidity, 1) / 100.0) + a * c / (b + c)
    return b * g / (a - g) * 1.8 + 32


def heat_cost(temp_f, dew_f, dist_mi):
    """Fractional slowdown from heat and humidity, scaled for race length."""
    if temp_f is None or dew_f is None:
        return 0.0
    s = clamp(temp_f + dew_f, HEAT_COST[0][0], HEAT_COST[-1][0])
    for (x0, y0), (x1, y1) in zip(HEAT_COST, HEAT_COST[1:]):
        if s <= x1:
            return (y0 + (y1 - y0) * (s - x0) / (x1 - x0)) * (dist_mi / HALF_MI) ** 0.2


def slowdown(dist_mi, temp_f, dew_f, stage):
    return (1 + heat_cost(temp_f, dew_f, dist_mi)) * (1 + STAGE_FATIGUE.get(stage or 1, 0.0))


def neutralise(time_s, dist_mi, temp_f, dew_f, gain_ft, stage=None):
    """Flat, cool, rested equivalent of a time run in these conditions."""
    return (time_s - HILL_S_PER_FT * max(0.0, gain_ft or 0.0)) / slowdown(dist_mi, temp_f, dew_f, stage)


def apply_conditions(neutral_s, dist_mi, temp_f, dew_f, gain_ft, stage=None):
    return neutral_s * slowdown(dist_mi, temp_f, dew_f, stage) + HILL_S_PER_FT * max(0.0, gain_ft or 0.0)


# ---------- training state ----------
def window(runs, end, days):
    start = end - timedelta(days=days)
    return [r for r in runs if start < r["day"] <= end]


def fitness_index(runs, asof):
    """Neutral pace (s/mi) at a set Relative Effort per hour, from outdoor runs of 3+ miles."""
    points = []
    for r in window(runs, asof, FITNESS_D):
        if r["dist"] < 3 or not r["re"] or r["temp"] is None or r["moving"] <= 0:
            continue
        load = r["re"] / (r["moving"] / 3600.0)
        if load >= 5:
            neutral = neutralise(r["moving"], r["dist"], r["temp"], dewpoint_f(r["temp"], r["hum"]), r["gain"])
            points.append((math.log(load), neutral / r["dist"], 1.0))
    if len(points) < 6:
        return None
    slope, mx, my, _ = fit_line(points)
    return my + min(slope, 0.0) * (math.log(FITNESS_LOAD) - mx)  # harder effort can't be a slower pace


def training_state(runs, asof):
    return dict(fitness=fitness_index(runs, asof),
                volume=sum(r["dist"] for r in window(runs, asof, VOLUME_D)) / (VOLUME_D / 7),
                longest=max((r["dist"] for r in window(runs, asof, LONG_RUN_D)), default=0.0))


def endurance_cost(state, dist_mi):
    """Fractional slowdown from thin mileage or long runs; 0 below the half or for a well-prepared runner."""
    if dist_mi < 13:
        return 0.0
    cost = max(0.0, 45 - state["volume"]) * 0.0015 + max(0.0, 20 - state["longest"]) * 0.004
    return cost * (1.0 if dist_mi > 20 else 0.35)


# ---------- method 1: the athlete's own races ----------
def build_anchors(runs, races, asof, now):
    """Races in the window, each moved to today's fitness and given a recency weight."""
    anchors = []
    for race in races:
        age = (asof - race["day"]).days
        if not 0 <= age <= WINDOW_D:
            continue
        then = training_state(runs, race["day"] - timedelta(days=1))
        ratio = now["fitness"] / then["fitness"] if now["fitness"] and then["fitness"] else 1.0
        ratio = clamp(ratio, 1 - FITNESS_CAP, 1 + FITNESS_CAP)
        anchors.append(dict(race, then=then, fitness_ratio=ratio, today=race["neutral"] * ratio,
                            weight=race["quality"] * 0.5 ** (age / HALF_LIFE_D)))
    return anchors


def closeness(d_from, d_to):
    return math.exp(-math.log(d_to / d_from) ** 2 / (2 * KERNEL_SIGMA ** 2))


def scale_time(t, d_from, d_to, b, b_long):
    """Riegel scaling, with a steeper exponent for the part beyond the half."""
    lo, hi = sorted((d_from, d_to))
    short = math.log(max(min(hi, HALF_MI) / lo, 1.0))
    long_ = math.log(max(hi / max(lo, HALF_MI), 1.0))
    return t * math.exp(math.copysign(b * short + b_long * long_, d_to - d_from))


def shrink(fitted, data_weight, fade):
    """Pull a fitted exponent toward its typical value while the data is thin."""
    b = (fitted * data_weight + fade["prior"] * fade["weight"]) / (data_weight + fade["weight"])
    return clamp(b, fade["lo"], fade["hi"])


def fit_fade(anchors):
    """Personal exponents: b from races up to the half, b_long from marathons against them."""
    shorts = [a for a in anchors if a["dist"] <= HALF_MI + 0.2]
    longs = [a for a in anchors if a["dist"] > 20]
    b, b_long = FADE_SHORT["prior"], FADE_LONG["prior"]
    points = [(math.log(a["dist"]), math.log(a["today"]), a["weight"]) for a in shorts]
    if len({round(x, 2) for x, _, _ in points}) >= 2:
        slope, _, _, var = fit_line(points)
        b = shrink(slope, var * 8, FADE_SHORT)
    if shorts and longs:
        half, _ = blend([(scale_time(a["today"], a["dist"], HALF_MI, b, b), a["weight"]) for a in shorts])
        n = sum(a["quality"] for a in longs)
        fitted = sum(a["quality"] * math.log(a["today"] / half) / math.log(a["dist"] / HALF_MI) for a in longs) / n
        b_long = shrink(fitted, n, FADE_LONG)
    return b, b_long


def anchor_method(anchors, now, b, b_long):
    """Per distance: the blended time and its own fractional uncertainty."""
    out = {}
    for name, d in DISTANCES.items():
        if not anchors:
            continue
        t, spread = blend([(scale_time(a["today"], a["dist"], d, b, b_long)
                            * (1 + endurance_cost(now, d)) / (1 + endurance_cost(a["then"], a["dist"])),
                            a["weight"] * closeness(a["dist"], d)) for a in anchors])
        base = 0.02 + 0.02 * math.log(d / DISTANCES["5K"]) / math.log(MARATHON_MI / DISTANCES["5K"])
        out[name] = (t, math.hypot(spread, base))
    return out


# ---------- methods 2-4: published predictors ----------
def riegel_method(anchors):
    return {name: blend([(a["neutral"] * (d / a["dist"]) ** RIEGEL_K[name], a["weight"] * closeness(a["dist"], d))
                         for a in anchors])[0] for name, d in DISTANCES.items() if anchors}


def tanda_method(runs, asof):
    """Marathon pace (s/km) = 17.1 + 140 exp(-0.0053 km/week) + 0.55 training pace."""
    block = window(runs, asof - timedelta(days=7), VOLUME_D)
    km = sum(r["dist"] for r in block) * KM_PER_MI
    if km < 64:
        return {}
    pace = sum(r["moving"] for r in block) / km
    return {"Marathon": (17.1 + 140 * math.exp(-0.0053 * km / (VOLUME_D / 7)) + 0.55 * pace) * 42.195}


def critical_speed_method(efforts, asof):
    best = {}
    for e in efforts:
        if asof - timedelta(days=EFFORT_D) < e["day"] <= asof:
            best[e["type"]] = min(e["secs"], best.get(e["type"], e["secs"]))
    if len(best) < 3:
        return {}
    cs, mean_t, mean_m, _ = fit_line([(secs, EFFORT_M[kind], 1.0) for kind, secs in best.items()])
    if cs <= 0:
        return {}
    reserve = mean_m - cs * mean_t  # metres available above critical speed
    t = 42195 / (0.85 * cs)
    for _ in range(20):  # share held falls from 93% at 150 min to 78.9% at 360 min
        t = 42195 / (clamp(0.93 - (t / 60 - 150) / 210 * 0.141, 0.75, 0.96) * cs)
    return {"5K": (5000 - reserve) / cs, "10K": (10000 - reserve) / cs, "Marathon": t}


# ---------- the blend ----------
def run_methods(runs, races, efforts, asof):
    now = training_state(runs, asof)
    anchors = build_anchors(runs, races, asof, now)
    b, b_long = fit_fade(anchors)
    own = anchor_method(anchors, now, b, b_long)
    methods = {ANCHOR: {name: t for name, (t, _) in own.items()}, RIEGEL: riegel_method(anchors),
               TANDA: tanda_method(runs, asof), CRITICAL: critical_speed_method(efforts, asof)}
    return methods, dict(now=now, anchors=anchors, b=b, b_long=b_long, own_band={k: v[1] for k, v in own.items()})


def nearest_distance(dist_mi):
    return min(DISTANCES, key=lambda name: abs(DISTANCES[name] - dist_mi))


def calibrate(runs, races, efforts, asof):
    """Each method's correction and error on past races, using only data from before each one."""
    misses = {m: [] for m in (ANCHOR, RIEGEL, TANDA, CRITICAL)}
    for race in races:
        if not race["all_out"] or not 0 < (asof - race["day"]).days <= WINDOW_D:
            continue
        name = nearest_distance(race["dist"])
        methods, _ = run_methods(runs, races, efforts, race["day"] - timedelta(days=1))
        for method, times in methods.items():
            if name in times:
                misses[method].append(math.log(race["neutral"] / times[name]))
    out = {}
    for method, m in misses.items():
        n = len(m)
        bias = sum(m) / (n + 1)
        # Two prior races at PRIOR_SD, plus half the mean squared raw miss so a large correction costs weight.
        sse = sum((x - bias) ** 2 for x in m) + 2 * PRIOR_SD ** 2 + 0.5 * sum(x * x for x in m) / max(n, 1)
        out[method] = dict(bias=bias, sd=max(math.sqrt(sse / (n + 2)), MIN_SD), n=n)
    return out


def predict(runs, races, efforts, asof):
    """Blended fresh, flat, cool predictions, the methods behind them, and the training state used."""
    methods, state = run_methods(runs, races, efforts, asof)
    cal = calibrate(runs, races, efforts, asof)
    rows, method_rows = [], []
    for name, d in DISTANCES.items():
        used = {m: (times[name] * math.exp(cal[m]["bias"]), cal[m]["sd"] ** -2)
                for m, times in methods.items() if name in times}
        if name not in state["own_band"]:
            continue
        t, spread = blend(list(used.values()))
        total = sum(w for _, w in used.values())
        band = math.sqrt(spread ** 2 + 1 / total + state["own_band"][name] ** 2 / 2)
        rows.append(dict(distance=name, distance_mi=d, predicted_s=round(t), low_s=round(t * (1 - band)),
                         high_s=round(t * (1 + band)), pace_s_per_mi=round(t / d, 1), band_pct=round(band * 100, 1)))
        method_rows += [dict(distance=name, method=m, raw_s=round(methods[m][name]), calibrated_s=round(adjusted),
                             bias_pct=round(math.expm1(cal[m]["bias"]) * 100, 1), error_sd_pct=round(cal[m]["sd"] * 100, 1),
                             races_checked=cal[m]["n"], weight_pct=round(100 * w / total, 1))
                        for m, (adjusted, w) in used.items()]
    return rows, method_rows, state


def backtest(runs, races, efforts):
    """Predict each all-out race from the day before it, in that day's conditions."""
    out = []
    for race in races:
        if not race["all_out"]:
            continue
        rows, _, _ = predict(runs, races, efforts, race["day"] - timedelta(days=1))
        row = next((r for r in rows if r["distance"] == nearest_distance(race["dist"])), None)
        if row:
            said = apply_conditions(row["predicted_s"], race["dist"], race["temp"], race["dew"], race["gain"], race["stage"])
            out.append(dict(race=race["label"], date=race["day"].isoformat(), actual_s=race["time"],
                            predicted_s=round(said), error_pct=round((said / race["time"] - 1) * 100, 1)))
    return out


# ---------- output ----------
def state_metrics(state):
    """What the training log says, as one flat record."""
    now = state["now"]
    fade = lambda b: round((2 ** (b - 1) - 1) * 100, 1)  # how much pace slows when distance doubles
    return dict(weekly_miles_8wk=round(now["volume"], 1), longest_run_10wk=round(now["longest"], 1),
                fitness_index_s_per_mi=round(now["fitness"], 1) if now["fitness"] else None,
                fade_short_pct=fade(state["b"]), fade_long_pct=fade(state["b_long"]))


def build_tables(runs, races, efforts, asof, weeks):
    days = [asof - timedelta(days=7 * k) for k in reversed(range(max(weeks, 2)))]
    weekly = [(day, *predict(runs, races, efforts, day)) for day in days]
    history = [dict(week=day.isoformat(), distance=r["distance"], predicted_s=r["predicted_s"], low_s=r["low_s"],
                    high_s=r["high_s"], weekly_miles_8wk=state_metrics(state)["weekly_miles_8wk"])
               for day, rows, _, state in weekly for r in rows]
    _, rows, method_rows, state = weekly[-1]
    before = state_metrics(weekly[-2][3])
    return dict(
        predictions=[dict(r, asof=asof.isoformat()) for r in rows],
        history=history,
        methods=method_rows,
        state=[dict(metric=k, value=v, last_week=before[k]) for k, v in state_metrics(state).items()],
        anchors=[dict(label=a["label"], date=a["day"].isoformat(), distance_mi=a["dist"], time_s=a["time"],
                      neutral_s=round(a["neutral"]), fitness_ratio=round(a["fitness_ratio"], 4),
                      weight=round(a["weight"], 3)) for a in state["anchors"]],
        backtest=backtest(runs, races, efforts))


def main():
    ap = argparse.ArgumentParser(description="5K-to-marathon predictions from Strava run summaries")
    ap.add_argument("--asof", type=date.fromisoformat, help="predict as of this day (default: the last run's)")
    ap.add_argument("--out", default=os.path.join(HERE, "out"))
    ap.add_argument("--weeks", type=int, default=14, help="weeks of history to re-run")
    args = ap.parse_args()

    runs, efforts = load_runs(), load_efforts()
    if not runs:
        sys.exit("No runs found in data/. See README.md.")
    with open(config_path()) as f:
        config_text = f.read()
    races = load_races(runs, json.loads(config_text))
    asof = args.asof or runs[-1]["day"]
    gap = missing_history(runs, races, asof)
    if gap:
        print("WARNING: %d days of runs are missing before the oldest race in use; fetch further back." % gap, file=sys.stderr)

    tables = build_tables(runs, races, efforts, asof, args.weeks)
    with open(os.path.abspath(__file__)) as f:
        code = f.read()
    meta = [dict(label="model.py", value=code, type="code", lang="python"),
            dict(label=os.path.basename(config_path()), value=config_text, type="code", lang="json"),
            dict(label="Input", value="Strava run summaries, %s to %s (%d runs)" % (runs[0]["day"], runs[-1]["day"], len(runs))),
            dict(label="As of", value=asof.isoformat())]
    os.makedirs(args.out, exist_ok=True)
    for name, rows in tables.items():
        with open(os.path.join(args.out, name + ".json"), "w") as f:
            json.dump(dict(rows=rows, meta=meta), f, separators=(",", ":"))
    print(json.dumps({k: tables[k] for k in ("predictions", "state", "backtest")}, indent=1))


if __name__ == "__main__":
    main()
