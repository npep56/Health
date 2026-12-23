# Race predictor (5K → marathon)

A race-time model built on Strava run summaries, deliberately **not** Strava's own estimate, with a
companion Claude **Data** dashboard page (`dashboard/index.html`) for a goal race, including multi-day
challenges such as Disney's Dopey (5K, 10K, half, marathon on four days).

## How it works
See the docstring at the top of `model.py`. In short: all-out races are neutralised for weather,
hills and challenge-day fatigue, scaled across distances with the runner's own fitted fade
exponents (one up to the half, a steeper one beyond), moved forward by a heart-rate-based fitness
index and an endurance (mileage / long-run) factor, and blended by recency and distance. That anchor
model is then blended with Riegel (Vickers–Vertosick k), Tanda (2011) and critical speed
(Smyth & Muniz-Pumares 2020), each bias-corrected and weighted by how well it called the runner's past races.

## Files
- `model.py`: the model. `python3 model.py [--asof YYYY-MM-DD]` reads `data/*.json` and your config, writes `out/*.json`.
- `config.example.json`: the config format. Your own race list goes in `my-config.json` (git-ignored):
  official times/distances, challenge day, effort discounts. Add each new race there.
- `dashboard/index.html`: the dashboard page (`files/index.html` of the Data artifact). Datasets:
  `predictions`, `history`, `anchors`, `backtest`, `state`, `methods` (JSON files from `out/`) and
  `goal` (saved rows at `data/goal`, edited on the page).
- `data/`, `out/`: Strava exports and model output. Git-ignored; personal activity data stays out of this public repo.

## Weekly refresh
1. Pull runs with Strava `search_activities` (`sport_types` Run/TrailRun/VirtualRun,
   `use_preferred_units: true`, `include_tags: true`, `first: 100`, paging by `offset`), saving each page's
   JSON unchanged as `data/runs_pN.json`. **Go back 570 days**: races count for 400 days, each needs the 70 days
   of training before it, and the history chart reaches back 14 weeks. If `data/` still holds the earlier
   pages, fetch only the newest 100 runs and save them as `data/runs_recent.json`; duplicates are dropped.
2. Save `get_athlete_best_efforts` (Run; Fastest1k, FastestMile, Fastest2Mile, Fastest5k; this year and the two before;
   top_n 10) as `data/best_efforts_compact.json`: `{"format":"best_efforts","efforts":[[type, seconds, date, activity_id], ...]}`.
3. Restore `my-config.json` from wherever you keep it (the companion dashboard stores it at `data/model_config`),
   add any new RACE-tagged runs, and save it back.
4. `python3 model.py`. If it warns that days of runs are missing, fetch further back and run it again.
5. Upload the six files in `out/` to the dashboard and point its datasets at the new URLs in one write.

## Tests
From the repo root, all on made-up data:
- `python3 -m unittest discover -s race-predictor` checks the model.
- `npm install --prefix test d3@7.9.0 playwright` once, then `node race-predictor/test_page.js [screenshot-prefix]`
  opens the page at desktop and phone width (expect `NO ERRORS`).

The heat table, hill cost and day fatigue are in both `model.py` and the page's `challenge_days` calc. Change both together.
