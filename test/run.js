// Builds every scenario and opens it at desktop, chat and phone width. Reports script errors, drawings that
// never filled in, labels that overlap or are cut off, sideways scrolling, wrong numbers and dead controls.
// Prints NO ERRORS when clean. Usage: node test/run.js [screenshot-prefix]
const { chromium } = require('playwright');
const { execFileSync } = require('child_process');
const fs = require('fs');
const path = require('path');
const shots = process.argv[2];

/* Scenarios, with what each is allowed to say or leave blank. */
const RING = /^(n-(readiness|sleep|hrv|lowest|vo2)|usual-|today-date|after-)/;
const SCENARIOS = {
  normal: {}, first_week: { blank: /^usual-|^after-/ }, race_passed: {}, no_race: { blank: /^race-/ },
  freddy_error: { error: /freddy_oura/, blank: RING }, no_oura: { blank: RING }, no_strava: { blank: /^after-/ }, no_plan: { blank: /^type-|^today-plan/ },
};

const inPage = {
  blanks: () => [...document.querySelectorAll('[data-draw]')].filter((e) => e.textContent.trim() === '—').map((e) => e.dataset.draw),
  labels: () => [...document.querySelectorAll('.hb-chart')].flatMap((chart) => {
    const box = chart.getBoundingClientRect(), found = [];
    const texts = [...chart.querySelectorAll('svg text')].map((t) => ({ t: t.textContent, r: t.getBoundingClientRect() }));
    texts.forEach((a, i) => {
      if (a.r.left < box.left - 1 || a.r.right > box.right + 9) found.push(`${chart.dataset.draw}: "${a.t}" is cut off`);
      for (const b of texts.slice(i + 1)) if (a.r.left < b.r.right && b.r.left < a.r.right && a.r.top < b.r.bottom - 2 && b.r.top < a.r.bottom - 2) found.push(`${chart.dataset.draw}: "${a.t}" overlaps "${b.t}"`);
    });
    return found;
  }),
  sideways: () => document.documentElement.scrollWidth - innerWidth,
};

/* The numbers that have been wrong before, and the controls. */
async function details(page, fail, touch) {
  const facts = await page.evaluate(() => {
    const rows = (id) => dash.data(id).data, daily = rows('daily'), oldest = window.__fixtures.strava_acts.activities.map((a) => a.start_local.slice(0, 10)).sort()[0];
    return { nap: rows('freddy_oura').some((r) => r.hrv === 23 || r.lowest_hr === 57), early: daily[0].date <= oldest, last: daily.at(-1).date, rows: daily.length };
  });
  if (facts.nap) fail('a nap replaced the night\'s HRV or heart rate');
  if (facts.early) fail('days before Strava\'s oldest activity are counted as rest');
  const dots = () => page.locator('[data-draw=load] circle').count();
  const six = await dots(); await page.click('#range-14'); const two = await dots(); await page.click('#range-0'); const every = await dots();
  if (!(two <= 14 && two < six && six <= 42 && six < every)) fail(`time range buttons: ${two}, ${six}, ${every} dots`);
  if (await page.getAttribute('#range-0', 'aria-pressed') !== 'true') fail('the pressed time range is not marked');
  for (const name of ['load', 'sleep', 'heart', 'weekly']) {
    await page.locator(`[data-draw=${name}] svg`).hover({ position: { x: 200, y: 80 } });
    if (!await page.locator(`[data-draw=${name}] .hb-tip`).isVisible()) fail(`${name} has no tooltip`);
  }
  const tip = page.locator('[data-draw=weekly] .hb-tip'), bars = page.locator('[data-draw=weekly] svg'), spot = { x: 60, y: 120 };
  await bars.hover({ position: spot }); await bars.click({ position: spot });
  if (await tip.isVisible()) fail('a click does not close the tooltip');
  if (touch) {
    const tap = async (what, how) => { await bars.tap({ position: spot }); if (!await tip.isVisible()) fail('a tap does not open the tooltip'); await what(); if (await tip.isVisible()) fail(`the tooltip stays open after a tap on ${how}`); };
    await page.locator('#mileage h2').tap();
    await tap(() => tip.tap(), 'the box');
    await tap(() => bars.tap({ position: spot }), 'the same bar');
    await tap(() => page.locator('#mileage h2').tap(), 'something else');
  }
  await page.click('#change-race summary');
  await page.waitForFunction(() => document.querySelector('#race-name').value === 'Spring marathon', null, { timeout: 2000 }).catch(() => fail('Change race does not start from the saved race'));
  await page.fill('#race-name', 'Next one'); await page.fill('#race-day', '2030-05-04');
  await page.click('.hb-form button'); // no store here yet, so this must say it was not saved
  if (!await page.locator('[data-said=no]').isVisible()) fail('a failed save says nothing');
  await page.evaluate(() => { window.claude = { use: async () => ({ doc: (p) => ({ set: async (v) => { window.saved = { p, ...v }; } }) }) }; });
  await page.click('.hb-form button');
  const saved = await page.evaluate(() => window.saved);
  if (saved?.p !== 'data/goal/races/next' || saved.name !== 'Next one' || saved.date !== '2030-05-04') fail(`saved the wrong race: ${JSON.stringify(saved)}`);
  if (!await page.locator('[data-said=yes]').isVisible()) fail('a save is not confirmed');
}

(async () => {
  const browser = await chromium.launch(), errors = [];
  const check = async ([scenario, allow]) => {
    const file = path.join(__dirname, `test-${scenario}.html`);
    execFileSync('python3', [path.join(__dirname, 'build.py'), scenario, file]);
    for (const width of [1200, 720, 380]) {
      const fail = (message) => errors.push(`${scenario} at ${width}px: ${message}`);
      const page = await browser.newPage({ viewport: { width, height: 900 }, hasTouch: width < 700 });
      page.setDefaultTimeout(4000);
      page.on('pageerror', (e) => fail(`the script stopped: ${e.message}`));
      await page.goto('file://' + file);
      (await page.evaluate(() => window.__run(window.__fixtures))).filter((e) => !allow.error?.test(e)).forEach(fail);
      const blank = [...new Set(await page.evaluate(inPage.blanks))].filter((n) => !allow.blank?.test(n));
      if (blank.length) fail(`never filled in: ${blank.join(', ')}`);
      (await page.evaluate(inPage.labels)).forEach(fail);
      const over = await page.evaluate(inPage.sideways);
      if (over > 0) fail(`the page scrolls sideways by ${over}px`);
      if (shots) await page.screenshot({ path: `${shots}-${scenario}-${width}.png`, fullPage: true });
      if (scenario === 'normal') await details(page, fail, width < 700).catch((e) => fail(e.message.split('\n')[0]));
      await page.close();
    }
    fs.unlinkSync(file);
  };
  /* Four scenarios at a time. */
  const queue = Object.entries(SCENARIOS);
  await Promise.all([1, 2, 3, 4].map(async () => { while (queue.length) await check(queue.shift()); }));
  await browser.close();
  console.log(errors.length ? errors.join('\n') : 'NO ERRORS');
  process.exitCode = errors.length ? 1 : 0;
})();
