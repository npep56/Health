"""Checks on model.py with made-up runs. Run: python3 -m unittest discover -s race-predictor"""
import math
import random
import unittest
from datetime import date, timedelta

import model as m

TODAY = date(2030, 6, 1)


def make_runs(days=600, seed=1):
    """A steady runner: easy days, a harder midweek run, a weekly long run. Nothing here is a real person."""
    rng, runs = random.Random(seed), []
    for k in range(days):
        day = TODAY - timedelta(days=k)
        if day.weekday() in (0, 4):
            continue
        hard, long_ = day.weekday() == 2, day.weekday() == 5
        dist = rng.uniform(13, 20) if long_ else rng.uniform(4, 8)
        pace = 500 if hard else 570 + rng.uniform(-10, 10)
        runs.append(dict(id=str(k), start=f"{day}T07:00:00", day=day, name="Run", dist=dist, moving=dist * pace,
                         elapsed=dist * pace, gain=dist * 20, re=dist * pace / 3600 * (90 if hard else 40), temp=50, hum=60))
    return sorted(runs, key=lambda r: r["start"])


def make_races(runs, spec):
    picked = {}
    for days_ago, extra in spec:
        run = min(runs, key=lambda r: abs((TODAY - r["day"]).days - days_ago))
        picked[run["id"]] = dict(quality=1.0, **extra)
    return m.load_races(runs, {"races": picked})


class Conditions(unittest.TestCase):
    def test_heat(self):
        self.assertEqual(m.heat_cost(50, 40, m.HALF_MI), 0)
        self.assertAlmostEqual(m.heat_cost(75, 65, m.HALF_MI), 0.030)
        self.assertAlmostEqual(m.heat_cost(110, 90, m.HALF_MI), 0.10)
        self.assertEqual(m.heat_cost(None, 60, m.HALF_MI), 0)

    def test_neutralise_undoes_apply(self):
        there = m.apply_conditions(6000, m.HALF_MI, 70, 65, 300, 3)
        self.assertGreater(there, 6000)
        self.assertAlmostEqual(m.neutralise(there, m.HALF_MI, 70, 65, 300, 3), 6000)


class Scaling(unittest.TestCase):
    def test_round_trip_across_the_half(self):
        up = m.scale_time(1400, 3.107, m.MARATHON_MI, 1.06, 1.15)
        self.assertAlmostEqual(m.scale_time(up, m.MARATHON_MI, 3.107, 1.06, 1.15), 1400)
        self.assertEqual(m.scale_time(1400, 3.107, 3.107, 1.06, 1.15), 1400)

    def test_steeper_only_beyond_the_half(self):
        self.assertAlmostEqual(m.scale_time(1000, 6.0, 12.0, 1.06, 1.15), 1000 * 2 ** 1.06)


class Prediction(unittest.TestCase):
    def setUp(self):
        self.runs = make_runs()
        self.races = make_races(self.runs, [(300, dict(label="5K", distance_mi=3.107, time_s=1380)),
                                            (200, dict(label="Half", distance_mi=m.HALF_MI, time_s=6200)),
                                            (100, dict(label="Marathon", distance_mi=m.MARATHON_MI, time_s=13300))])

    def test_sensible_and_ordered(self):
        rows, methods, _ = m.predict(self.runs, self.races, [], TODAY)
        self.assertEqual([r["distance"] for r in rows], list(m.DISTANCES))
        paces = [r["pace_s_per_mi"] for r in rows]
        self.assertEqual(paces, sorted(paces))
        for r in rows:
            self.assertLess(r["low_s"], r["predicted_s"])
            self.assertLess(r["predicted_s"], r["high_s"])
            total = sum(x["weight_pct"] for x in methods if x["distance"] == r["distance"])
            self.assertAlmostEqual(total, 100, delta=0.2)

    def test_uses_nothing_from_the_future(self):
        asof = TODAY - timedelta(days=150)
        past_runs = [r for r in self.runs if r["day"] <= asof]
        past_races = [r for r in self.races if r["day"] <= asof]
        self.assertEqual(m.predict(self.runs, self.races, [], asof)[0], m.predict(past_runs, past_races, [], asof)[0])

    def test_missing_history(self):
        self.assertEqual(m.missing_history(self.runs, self.races, TODAY), 0)
        recent = [r for r in self.runs if (TODAY - r["day"]).days <= 310]
        self.assertGreater(m.missing_history(recent, self.races, TODAY), 0)

    def test_no_races(self):
        self.assertEqual(m.predict(self.runs, [], [], TODAY)[0], [])

    def test_tables(self):
        tables = m.build_tables(self.runs, self.races, [], TODAY, 3)
        self.assertEqual(len(tables["history"]), 12)
        self.assertEqual(len(tables["backtest"]), 2)  # nothing to predict the first race from
        self.assertTrue(all("last_week" in r for r in tables["state"]))


class CriticalSpeed(unittest.TestCase):
    def test_recovers_a_known_speed(self):
        efforts = [dict(type=k, secs=(metres - 200) / 3.8, day=TODAY) for k, metres in m.EFFORT_M.items()]
        out = m.critical_speed_method(efforts, TODAY)
        self.assertAlmostEqual(out["10K"], (10000 - 200) / 3.8, places=3)
        self.assertTrue(math.isfinite(out["Marathon"]))


if __name__ == "__main__":
    unittest.main()
