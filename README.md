# Training Health dashboard

A live dashboard that puts your **Strava** training, your **Oura Ring** recovery and your **training plan** on one page, color-coded green / amber / red so you can see at a glance what's good and what needs attention.

It's built as a Claude **Data** artifact (a dashboard page on claude.ai), so it pulls fresh numbers through your own connectors every time you open it.

## What's on it

- **Header**: this morning's readiness with a suggestion and today's planned workout, plus what's going well and what to keep an eye on
- **Tiles**: sleep score, readiness, hours of sleep, overnight HRV, lowest heart rate and VO₂ max, each with its status and a 14-day trend
- **Race countdown**, with **Change race** to pick your next one on the page
- **This week's plan**: a card per day with the plan, what Strava recorded and that morning's readiness, sleep score and HRV, then next week and last week
- **Weekly mileage** against the plan, with the long run and any big jump marked
- **Trends** over 2 weeks, 6 weeks or all time: readiness against training load, sleep, HRV and resting heart rate, each with a 7-day average
- **The morning after** hard, easy and rest days, and a **last 14 days** table

## What you need

| | Why |
|---|---|
| A claude.ai account with Artifacts | The dashboard is a Data artifact |
| **Strava** connector (needs a Strava subscription) | Activities |
| **Freddy - Oura** custom connector (`https://freddy.coach/mcp`) | Oura readiness, sleep, HRV, steps, VO₂ max. Freddy's free plan serves the last 7 days |
| Your training plan as a CSV (optional) | The plan section. A screenshot works too: Claude can type it up |

Add the Freddy connector on claude.ai under **Settings → Connectors → Add custom connector**, then sign in to Freddy and connect your Oura Ring there.

## Set it up

The easiest way is to let Claude do it. In a Claude Code session with this repository attached, say:

> Create a Data dashboard from the files in this repo: use `datasets/*.json` as the datasets, `index.html` as the page, upload `samples/oura_history.empty.json` as the Oura history file and my training plan as the plan file, and point those two datasets at the uploads.

By hand, the pieces map like this:

| File | Goes to |
|---|---|
| `index.html` | the dashboard's `files/index.html` |
| `datasets/_dash_meta.json` | `dash/meta` (rename the title to make it yours) |
| `datasets/<id>.json` | `datasets/<id>` |
| `samples/oura_history.empty.json` | upload as an asset, put its `/_blob/...` url in `datasets/oura_history.json` |
| your plan CSV | upload as an asset, put its url in `datasets/training_plan.json` |

Then create the daily scheduled task in [`scheduled-task.md`](scheduled-task.md) so your Oura history keeps growing past Freddy's 7 days. Week-to-week comparisons appear once two weeks are saved.

## Training plan format

One row per day. See [`samples/training_plan.example.csv`](samples/training_plan.example.csv).

| Column | Example | Notes |
|---|---|---|
| `date` | `2027-03-03` | YYYY-MM-DD |
| `day` | `Wed` | |
| `week_of` | `2027-03-01` | the Monday of that week |
| `week_type` | `Build` | `Build`, `Cutback`, `Taper`, `Recovery`, `Simulation`, `Race week` (sets the card colors; combine with ` · `) |
| `planned_mi` | `7` | empty for a rest day |
| `workout` | `7 mi w/ 4 x 1 mi @ 10K pace` | `@`, `hard`, `pace`, `tempo` or 12+ miles marks a hard day |
| `week_total` | `35` | |

## Make it yours

Every cutoff is in one object, `T`, at the top of the first script in `index.html`: score bands (Oura's own), sleep hours, how far HRV and heart rate may drift from your usual, what counts as a hard day, a big mileage jump, a done workout, and the length of your build. The words and colors on the page read from it, so they stay in step.

Rename the `<h1>` in `index.html` and the title in `datasets/_dash_meta.json`. Set your race with **Change race** on the page.

## How the page is put together

1. **Script 1, numbers**: loaders turn each source into rows (Freddy answers in plain text, parsed here), and calcs work out every figure. `oura_all` joins saved and live Oura days, and `daily` joins them with Strava. Everything else comes from those two. The dashboard's Sources panel shows readers each formula.
2. **Script 2, drawing**: status rules, words, plan cards and charts. Text you can read without data lives in the HTML.

## Test it offline

`test/` runs the page in a headless browser with **made-up data**, at desktop, chat and phone width:

```bash
npm install --prefix test d3@7.9.0 playwright
```

```bash
node test/run.js
```

It runs every scenario (first week, no race, race passed, no plan, no Strava, no Oura, Freddy failing), uses the controls, and prints `NO ERRORS` or what is wrong. `node test/run.js shot` also saves screenshots. `python3 test/build.py` only builds `test/test.html`, to open in a browser.

## Privacy

- Each person who opens the dashboard sees Strava and Oura data through **their own** connectors.
- **Attached files (your plan and Oura history) can be read by anyone who can open the dashboard.** Keep the dashboard private, or share it knowing that.
- Never commit your own plan or history to a public repo. Files named `my-*` are git-ignored here for that reason.

## License

MIT, see [LICENSE](LICENSE). Not medical advice: the colors are training cues, not health guidance.
