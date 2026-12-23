// Opens dashboard/index.html on made-up data at desktop and phone width, reusing test/mock.js.
// Checks for script errors, drawings that never filled in, sideways scrolling and the race-day maths.
const fs = require('fs'), path = require('path');
const testDir = path.join(__dirname, '..', 'test'), from = (name) => require(require.resolve(name, { paths: [testDir, __dirname] }));
const { chromium } = from('playwright');
const read = (...parts) => fs.readFileSync(path.join(...parts), 'utf8');

const DISTANCES = [['5K', 3.107, 1400], ['10K', 6.214, 2900], ['Half Marathon', 13.109, 6400], ['Marathon', 26.219, 13800]];
const METHODS = ['Your past races', 'Riegel', 'Tanda', 'Critical speed'];
const week = (k) => new Date(Date.UTC(2030, 0, 5 + 7 * k)).toISOString().slice(0, 10);
const range = (s) => ({ predicted_s: s, low_s: Math.round(s * 0.95), high_s: Math.round(s * 1.05) });
const data = {
  predictions: DISTANCES.map(([distance, distance_mi, s]) => ({ distance, distance_mi, ...range(s), pace_s_per_mi: s / distance_mi, band_pct: 5, asof: week(13) })),
  history: [...Array(14)].flatMap((_, k) => DISTANCES.map(([distance, , s]) => ({ week: week(k), distance, ...range(s + (13 - k) * 5), weekly_miles_8wk: 40 }))),
  methods: DISTANCES.flatMap(([distance, , s]) => METHODS.map((method) => ({ distance, method, raw_s: s, bias_pct: 1.5, calibrated_s: s, weight_pct: 25 }))),
  state: ['weekly_miles_8wk', 'longest_run_10wk', 'fitness_index_s_per_mi', 'fade_short_pct', 'fade_long_pct'].map((metric) => ({ metric, value: 12, last_week: 11 })),
  backtest: [{ race: 'Made-up Half', date: week(0), actual_s: 6400, predicted_s: 6600, error_pct: 3.1 }],
  anchors: [{ label: 'Made-up Half', date: week(0), time_s: 6400, neutral_s: 6300, fitness_ratio: 0.99, weight: 0.8 }],
};
const goal = { name: 'Made-up Marathon', date: '2030-06-02', distance: 'Marathon', goal_time: '3:50:00', stage_day: 4, temp_f: 50, dewpoint_f: 40, course_gain_ft: 0,
  plan_day1_pace: '9:00', plan_day2_pace: '10:00', plan_day3_pace: '10:00', plan_day3_mp_miles: 3, plan_mp_pace: '8:45' };
const SCENARIOS = { challenge: goal, single: { ...goal, distance: '10K', goal_time: '48:00', stage_day: 0 } };

(async () => {
  const browser = await chromium.launch(), errors = [];
  const d3 = path.join(testDir, 'node_modules/d3/dist/d3.min.js');
  for (const [name, row] of Object.entries(SCENARIOS)) for (const width of [1200, 400]) {
    const tag = `[${name} ${width}]`, page = await browser.newPage({ viewport: { width, height: 900 } });
    page.on('pageerror', (e) => errors.push(`${tag} ${e.message}`));
    await page.setContent(`<!doctype html><style>[hidden]{display:none}</style><script>${read(d3)}</script><script>${read(testDir, 'mock.js')}</script><div id="dash-root">${read(__dirname, 'dashboard/index.html')}</div>`);
    (await page.evaluate((f) => window.__run(f), { ...data, goal: [row] })).forEach((e) => errors.push(`${tag} ${e}`));
    const seen = await page.evaluate(() => ({
      blank: [...document.querySelectorAll('[data-draw]')].filter((el) => ['', '—'].includes(el.textContent.trim()) && !el.closest('[hidden]')).map((el) => el.dataset.draw),
      over: document.documentElement.scrollWidth - window.innerWidth,
      days: dash.data('challenge_days').data, goal: dash.data('goal_projection').data[0],
    }));
    if (seen.blank.length) errors.push(`${tag} never filled in: ${seen.blank.join(', ')}`);
    if (seen.over > 0) errors.push(`${tag} scrolls sideways by ${seen.over}px`);
    // On a cool, flat day only challenge fatigue separates the projection from the fresh prediction.
    const expected = name === 'single' ? { rows: 1, projected: 2900, goal: 2880 } : { rows: 4, projected: Math.round(13800 * (1 + seen.days[3].fatigue_pct / 100)), goal: 13800 };
    if (seen.days.length !== expected.rows) errors.push(`${tag} ${seen.days.length} days, expected ${expected.rows}`);
    if (Math.abs(seen.goal.projected_s - expected.projected) > 7) errors.push(`${tag} projected ${seen.goal.projected_s}, expected ${expected.projected}`);
    if (seen.goal.goal_s !== expected.goal) errors.push(`${tag} goal ${seen.goal.goal_s}, expected ${expected.goal}`);
    if (process.argv[2]) await page.screenshot({ path: `${process.argv[2]}-${name}-${width}.png`, fullPage: true });
    await page.close();
  }
  await browser.close();
  console.log(errors.length ? errors.join('\n') : 'NO ERRORS');
  process.exitCode = errors.length ? 1 : 0;
})();
