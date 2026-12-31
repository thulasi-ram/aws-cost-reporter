// Draws the Costs pages from window.__COST_DATA__. Pages live in the URL hash
// (#costs, #costs/<company>, #account/<id>, #commitments; the brief is the bare URL) so Back works
// and links can be shared.
const DATA = window.__COST_DATA__;
const N = DATA.accounts.length ? DATA.accounts[0].services[0].days.length : 30;
const REPORT_DAY = new Date(DATA.report_date + 'T00:00:00Z');
const DAY_MS = 864e5;
const $ = id => document.getElementById(id);
const sum = xs => xs.reduce((a, b) => a + b, 0);
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const dateOf = i => new Date(REPORT_DAY - (N - 1 - i) * DAY_MS);
const fmtDate = (d, o = { month: 'short', day: 'numeric' }) =>
  d.toLocaleDateString('en-US', { ...o, timeZone: 'UTC' });
const fmtIso = iso => fmtDate(new Date(iso + 'T00:00:00Z'));
const MONTH = fmtDate(REPORT_DAY, { month: 'long' });

let currency = 'USD';
try { currency = localStorage.getItem('cost-report-currency') === 'INR' ? 'INR' : 'USD'; } catch (_) {}

// ---------------------------------------------------------------- figures
function derive(x) {
  x.day = x.days[N - 1];
  x.prev = x.days[N - 2];
  x.lastWeek = x.days[N - 8];
  x.avg7 = sum(x.days.slice(-7)) / 7;
  x.avg30 = sum(x.days.slice(-30)) / 30;
  return x;
}
function total(name, parts, extra = {}) {
  return derive({
    name,
    days: Array.from({ length: N }, (_, i) => sum(parts.map(p => p.days[i]))),
    partial: sum(parts.map(p => p.partial)),
    avg_90d: sum(parts.map(p => p.avg_90d)),
    ...extra,
  });
}
const months = parts => ({ mtd: sum(parts.map(p => p.mtd)), estimate: sum(parts.map(p => p.estimate)) });

const ACCOUNTS = DATA.accounts.map(a => {
  a.services.forEach(derive);
  return Object.assign(a, total(a.name, a.services));
}).sort((a, b) => b.day - a.day);
const ORG = total('All accounts', ACCOUNTS, months(ACCOUNTS));
const accountById = id => ACCOUNTS.find(a => a.id === id);
const ALERTS = DATA.alerts.filter(a => accountById(a.account_id));

// Entities in the order they were published, then anything unassigned.
const GROUPS = [...DATA.companies, '']
  .map(c => ({ name: c || (DATA.companies.length ? 'Other accounts' : 'Accounts'), accounts: ACCOUNTS.filter(a => a.company === c) }))
  .filter(g => g.accounts.length)
  .map(g => total(g.name, g.accounts, { accounts: g.accounts, ...months(g.accounts) }));

// ------------------------------------------------------------- formatting
function money(v, cur = currency) {
  if (cur === 'INR') {
    v *= DATA.fx.rate;
    if (v >= 1e7) return '₹' + (v / 1e7).toFixed(2) + ' Cr';
    if (v >= 1e5) return '₹' + (v / 1e5).toFixed(1) + 'L';
    return '₹' + Math.round(v).toLocaleString('en-IN');
  }
  if (v < 0.05) return v > -0.05 ? '–' : '-$' + (-v).toFixed(1);
  return '$' + (v >= 9.95 ? Math.round(v).toLocaleString('en-US') : v.toFixed(1));
}
const exact = v => currency === 'INR'
  ? '₹' + Math.round(v * DATA.fx.rate).toLocaleString('en-IN')
  : '$' + v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
// Alert sentences: cents matter on small services, not on large ones.
const perDay = v => currency === 'INR' || v >= 100 ? money(v) : exact(v);

// One rule for every percentage: the report day against that figure, shown
// only when the difference is at least 10% and $1.
function delta(day, ref, suffix = '', cls = '') {
  if (ref <= 0 || Math.abs(day - ref) < 1 || Math.abs(day - ref) / ref < 0.1) return '';
  const up = day > ref;
  const size = day / ref >= 10 ? Math.round(day / ref) + 'x' : Math.round(Math.abs(day - ref) / ref * 100) + '%';
  return `<span class="${cls} ${up ? 'up' : 'down'}">${up ? '↑' : '↓'}${size}${suffix}</span>`;
}
const versus = (day, ref, label) =>
  delta(day, ref, ' vs ' + label) || `<span class="mut">In line with ${label}</span>`;

// ----------------------------------------------------------------- charts
let charts = [];
function chart(series, o = {}) {
  const w = o.w || 210, h = o.h || 56;
  // With `labels` the points are months, drawn as bars under the line, and the
  // last one is an estimate.
  const slot = o.labels ? w / series.length : 0;
  const pad = o.axis ? { l: 48, r: 96, t: 10, b: 22 }
    : o.labels ? { l: slot / 2, r: slot / 2, t: 6, b: 1 } : { l: 2, r: 6, t: 6, b: 4 };
  const top = Math.max(...series, o.avg || 0, 0.01) * 1.08;
  let step = 0, max = top;
  if (o.axis) {
    const p = 10 ** Math.floor(Math.log10(top / 3));
    step = [1, 2, 2.5, 5, 10].map(k => k * p).find(k => k >= top / 3);
    max = step * Math.ceil(top / step);
  }
  const n = series.length;
  const X = i => pad.l + i * (w - pad.l - pad.r) / (n - 1 + (o.axis ? 1 : 0));
  const Y = v => h - pad.b - Math.max(v, 0) / max * (h - pad.t - pad.b);
  const id = charts.push({ series, X, Y, w, labels: o.labels }) - 1;
  const pts = series.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`);
  const base = o.labels
    ? series.map((v, i) => `<rect x="${(X(i) - slot / 2 + 1).toFixed(1)}" y="${Y(v).toFixed(1)}" width="${(slot - 2).toFixed(1)}" height="${(Y(0) - Y(v)).toFixed(1)}" rx="1.5" fill="var(--accent)" opacity="${i === n - 1 ? 0.14 : 0.28}"/>`).join('')
    : `<path d="M${pts.join('L')}L${X(n - 1)},${Y(0)}L${X(0)},${Y(0)}Z" fill="var(--accent)" opacity=".1"/>`;
  const solid = o.labels ? pts.slice(0, -1) : pts;
  const about = o.labels ? `monthly cost, ${o.labels.map((l, i) => `${l} ${exact(series[i])}`).join(', ')}`
    : `daily cost over ${n} days, latest ${exact(series[n - 1])}`;
  let axis = '';
  if (o.axis) {
    for (let v = 0; v <= max + 1e-9; v += step) {
      const label = v ? money(v) : currency === 'INR' ? '₹0' : '$0';
      axis += `<line x1="${pad.l}" x2="${w - pad.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/>`
        + `<text x="${pad.l - 8}" y="${Y(v) + 4}" text-anchor="end">${label}</text>`;
    }
    for (let i = (n - 1) % 7; i < n; i += 7) {
      axis += `<text x="${X(i)}" y="${h - 5}" text-anchor="middle">${fmtDate(dateOf(N - n + i))}</text>`;
    }
    axis += `<line x1="${pad.l}" x2="${w - pad.r}" y1="${Y(o.avg)}" y2="${Y(o.avg)}" stroke="var(--ink2)" stroke-width="1.5" stroke-dasharray="6 4"/>`
      + `<text x="${w - pad.r + 8}" y="${Y(o.avg) + 4}">30d avg ${money(o.avg)}</text>`
      + `<line x1="${X(n - 1)}" y1="${Y(series[n - 1])}" x2="${X(n)}" y2="${Y(o.partial)}" stroke="var(--axis)" stroke-width="2" stroke-dasharray="2 4"/>`;
  }
  return `<svg data-chart="${id}" viewBox="0 0 ${w} ${h}" width="${o.axis ? '100%' : w}" ${o.axis ? '' : `height="${h}"`} role="img"
    aria-label="${esc(o.name)}: ${about}">${axis}
    ${base}
    ${o.labels ? `<polyline points="${pts.slice(-2).join(' ')}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-dasharray="2 4" stroke-linecap="round"/>` : ''}
    <polyline points="${solid.join(' ')}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${X(n - 1)}" cy="${Y(series[n - 1])}" r="4" fill="var(--accent)" stroke="var(--surface)" stroke-width="2"/>
    <rect width="${w}" height="${h}" fill="transparent"/></svg>`;
}

// ------------------------------------------------------------------ parts
const LABEL = { new: 'New', early: 'Early sign', ongoing: 'Ongoing', resolved: 'Resolved', expected: 'Expected' };
const tag = kind => `<span class="tag ${kind}"><i></i>${LABEL[kind]}</span>`;
const accountHref = id => '#account/' + encodeURIComponent(id);

function alertText(a) {
  if (a.kind === 'resolved') return `${perDay(a.now)} a day, after ${a.peak > a.was ? 'reaching' : 'dropping to'} ${perDay(a.peak)}`;
  if (a.kind === 'early') return `Already ${perDay(a.now)} on ${fmtIso(a.since)}, which is still filling in${a.was < 0.01 ? '' : `. Usually ${perDay(a.was)}`}`;
  return a.was < 0.01 ? `${perDay(a.now)} a day` : `${perDay(a.now)} a day, was ${perDay(a.was)}`;
}
const since = a => a.kind === 'ongoing' || a.kind === 'expected' ? `, since ${fmtIso(a.since)}` : '';
function quietList(alerts, withAccount) {
  if (!alerts.length) return '';
  return `<div class="quiet">${alerts.map(a => {
    const where = withAccount ? `, ${esc(accountById(a.account_id).name)}` : '';
    const note = a.note ? `. ${esc(a.note)}` : '';
    return `<a href="${accountHref(a.account_id)}">${tag(a.kind)}<span><b>${esc(a.title)}</b>
      <span class="mut">${alertText(a)}${since(a)}${where}${note}</span></span></a>`;
  }).join('')}</div>`;
}
function whatChanged() {
  const loud = ALERTS.filter(a => a.kind === 'new' || a.kind === 'early');
  const quiet = ALERTS.filter(a => !loud.includes(a));
  const items = loud.map(a => `<a class="change" href="${accountHref(a.account_id)}"><div>${tag(a.kind)}
    <h3>${esc(a.title)}</h3><p class="mut">${alertText(a)}. ${esc(accountById(a.account_id).name)}</p></div>
    ${chart(a.days, { name: a.title })}</a>`).join('');
  return `${items || '<p class="mut" style="padding-bottom:12px">Nothing new today.</p>'}${quietList(quiet, true)}`;
}
const stat = (label, value, sub) =>
  `<div><div class="mut small">${label}</div><div class="big">${value}</div><div class="small">${sub}</div></div>`;

const PRETAX = '<p class="mut small pretax">Daily costs and averages are pre-tax, without Support.</p>';

function monthTable(x) {
  const pair = v => `<b>${money(v, 'USD')}</b> <span class="mut">${money(v, 'INR')}</span>`;
  const line = (label, v) =>
    `<tr><td>${label}</td><td>${pair(v)}</td><td>${pair(v * (1 + DATA.gst_rate))}</td></tr>`;
  const pct = v => +(v * 100).toFixed(1) + '%';
  const rateMonth = DATA.fx.month === DATA.report_date.slice(0, 7) ? ''
    : ` (${fmtDate(new Date(DATA.fx.month + '-01T00:00:00Z'), { month: 'short', year: 'numeric' })} average)`;
  return `<div class="month"><table><tr><th>${MONTH}, day ${REPORT_DAY.getUTCDate()} of ${DATA.days_in_month}</th>
    <th>Pre-tax</th><th>With ${pct(DATA.gst_rate)} GST</th></tr>
    ${line('Month to date', x.mtd)}${line('Estimated month', x.estimate)}</table>
    <div class="mut" style="font-size:12px;margin-top:4px">Includes Support at ${pct(DATA.support_rate)} of usage.
    ₹${DATA.fx.rate.toFixed(2)} per dollar${rateMonth}.</div></div>`;
}

function daysTable(rows) {
  const recent = Array.from({ length: 8 }, (_, k) => N - 1 - k);
  const cell = (x, v, cls, compare) =>
    `<td class="${cls}" title="${exact(v)}">${money(v)}${compare ? delta(x.day, v, '', 'delta') : ''}</td>`;
  const head = recent.map((i, k) => `<th class="${k ? '' : 'day'}">${fmtDate(dateOf(i), { weekday: 'short' })}${k === 7 ? ', last wk' : ''}<br>${fmtDate(dateOf(i))}</th>`).join('');
  const body = rows.map(x => `<tr><td title="${esc(x.full || '')}">${esc(x.name)}</td>
    <td class="partial" title="${exact(x.partial)}">${money(x.partial)}</td>
    ${recent.map((i, k) => cell(x, x.days[i], k === 0 ? 'day' : k === 7 ? '' : 'quietcol', k === 1 || k === 7)).join('')}
    ${cell(x, x.avg7, 'gap', true)}${cell(x, x.avg30, '', true)}${cell(x, x.avg_90d, '', true)}</tr>`).join('');
  return `<div class="card scroll"><table class="days"><thead><tr><th>Service</th>
    <th title="Still being billed, so not compared">${fmtDate(new Date(+REPORT_DAY + DAY_MS))}<br>partial</th>${head}
    <th class="gap">7-day<br>avg</th><th>30-day<br>avg</th><th>90-day<br>avg</th></tr></thead><tbody>${body}</tbody></table></div>`;
}

function accountCard(a) {
  const top = a.services.slice(0, 3);
  const kind = (ALERTS.find(x => x.account_id === a.id && x.kind !== 'expected') || {}).kind;
  return `<a class="card acct" href="${accountHref(a.id)}"><div class="row"><h2>${esc(a.name)}</h2>${kind ? tag(kind) : ''}</div>
    <div class="row" style="align-items:center"><div><div class="big">${money(a.day)}</div>
    <div class="small">${versus(a.day, a.avg30, '30d avg')}</div></div>${chart(a.days, { w: 130, h: 44, name: a.name })}</div>
    <div>${top.map(s => `<div class="svc"><span title="${esc(s.full)}">${esc(s.name)}</span><span class="bar"><i style="width:${Math.max(0, s.day) / (top[0].day || 1) * 100}%"></i></span><b>${money(s.day)}</b></div>`).join('')}</div>
    <div class="row foot small mut"><span>${MONTH} so far ${money(a.mtd)}</span><span>Estimate ${money(a.estimate)}</span></div></a>`;
}

// ------------------------------------------------------------------ pages
// "+$732 (4%) vs November". Coloured only when it is worth a look: 10% or more
// in total and per day, so that a longer month alone never is. `days` is now's length over before's.
function variance(now, before, label, days = 1) {
  if (before < 1) return `<span class="mut">Nothing in ${label}</span>`;
  const diff = now - before, pct = Math.abs(diff) / before * 100;
  if (Math.abs(diff) < 1 || pct < 0.5) return `<span class="mut">Same as ${label}</span>`;
  const perDay = now / days / before - 1;
  const cls = pct < 10 || Math.abs(perDay) < 0.1 ? 'mut' : perDay > 0 ? 'up' : 'down';
  return `<span class="${cls}" title="${label}: ${exact(before)}">${diff > 0 ? '+' : '−'}${money(Math.abs(diff))} (${Math.round(pct)}%) <span style="white-space:nowrap">vs ${label}</span></span>`;
}
function burnTable() {
  const day = iso => new Date(iso + 'T00:00:00Z');
  const [first, last] = DATA.burn.same_days;
  const sameDays = first === last ? fmtIso(first) : `${fmtIso(first)}–${day(last).getUTCDate()}`;
  const daysLastMonth = new Date(Date.UTC(REPORT_DAY.getUTCFullYear(), REPORT_DAY.getUTCMonth(), 0)).getUTCDate();
  const cell = (label, value, sub) => `<div><div class="mut small">${label}</div><b>${money(value)}</b><div class="small">${sub}</div></div>`;
  const row = (x, name) => {
    const href = GROUPS.some(g => g.name === name) ? '#costs/' + encodeURIComponent(name) : '#costs';
    const past = x.full_months.map(m => ({ ...m, name: fmtDate(day(m.month + '-01'), { month: 'long' }), label: fmtDate(day(m.month + '-01'), { month: 'long', year: 'numeric' }) }));
    const lastMonth = past[past.length - 1];
    // The line starts at the same month last year when the history reaches it.
    const [y, m] = past[0].month.split('-').map(Number);
    const isYearAgo = m === REPORT_DAY.getUTCMonth() + 1 && y === REPORT_DAY.getUTCFullYear() - 1;
    const yearAgo = !isYearAgo || past[0].total < 1 ? '' : `<div class="small"><span class="mut">${past[0].name} ${y} was ${money(past[0].total)}</span><br>${variance(x.estimate, past[0].total, 'last year')}</div>`;
    return `<a class="company" href="${href}"><h3>${esc(name)}</h3><div class="figures">
      ${past.slice(-2).map(m => cell(m.name, m.total, '')).join('')}
      ${cell(`${MONTH} so far`, x.to_date, variance(x.to_date, x.previous_same_days, sameDays))}
      ${cell(`${MONTH} estimated`, x.estimate, variance(x.estimate, lastMonth.total, lastMonth.name, DATA.days_in_month / daysLastMonth))}
      <div class="trend">${chart([...past.map(m => m.total), x.estimate], { w: 160, h: 60, name, labels: [...past.map(m => m.label), MONTH + ' estimated'] })}
        <div class="mut small">Last ${past.length + 1} months</div>${yearAgo}</div></div></a>`;
  };
  const companies = DATA.burn.companies;
  const blocks = companies.length > 1 ? [...companies, { company: 'Together', ...DATA.burn.total }]
    : [{ company: companies.length ? companies[0].company : 'All accounts', ...DATA.burn.total }];
  return `<h2>Burn and forecast</h2><p class="mut small">Monthly cost of each company. Open one to see its accounts</p>${blocks.map(x => row(x, x.company)).join('')}
    <p class="mut small">Pre-tax, Support included. The estimate uses the 7-day average for the days left in ${MONTH}.</p>`;
}
// Tabs inside "What changed": the changes themselves, then the AI's sections.
const PANELS = [...document.querySelectorAll('[data-tab]')];
let briefTab = PANELS[0].dataset.tab;
let showAll = false;
// Every tab gets the same height, about that of the changes, so that what is
// below stays put when switching. Longer ones fade out above "Show all".
function sizePanels() {
  const box = $('panels'), more = $('more');
  if (PANELS.length < 2) { more.hidden = true; return; }
  PANELS.forEach(p => { p.hidden = p.dataset.tab !== 'Changes'; });
  box.style.cssText = '';
  const height = Math.min(Math.max($('changes').offsetHeight, 200), 460);
  PANELS.forEach(p => { p.hidden = p.dataset.tab !== briefTab; });
  const long = box.scrollHeight > height + 4;
  box.style.minHeight = height + 'px';
  box.style.height = showAll ? '' : height + 'px';
  box.classList.toggle('cut', long && !showAll);
  more.style.visibility = long ? '' : 'hidden';
  more.textContent = showAll ? 'Show less' : 'Show all';
}
function briefTabs() {
  $('tabs').hidden = PANELS.length < 2;
  $('tabs').innerHTML = PANELS.map(({ dataset: { tab } }) =>
    `<button data-open="${tab}" aria-pressed="${tab === briefTab}">${tab}</button>`).join('');
  sizePanels();
}
function briefPage() {
  const off = Math.round((ORG.day - ORG.avg30) / (ORG.avg30 || 1) * 100);
  const against = Math.abs(off) < 3 ? 'about the same as' : `${Math.abs(off)}% ${off < 0 ? 'below' : 'above'}`;
  const heading = ORG.estimate * (1 + DATA.gst_rate);
  return `<p class="mut">${fmtDate(REPORT_DAY, { weekday: 'long', month: 'long', day: 'numeric' })}</p>
    <p class="lede">AWS cost ${money(ORG.day)} before tax, ${against} the 30-day average. ${MONTH} is heading for ${money(ORG.estimate, 'USD')}, or ${money(heading, 'USD')} (${money(heading, 'INR')}) with GST.</p>`;
}
function costsPage() {
  const groups = GROUPS.map(g => {
    const small = g.accounts.filter(a => Math.max(a.day, a.avg30) < 10);
    const cards = g.accounts.filter(a => !small.includes(a)).map(accountCard).join('');
    const few = !small.length ? '' : `<div class="card acct few"><div><h2>Small accounts</h2><div class="mut small">Under ${money(10)} a day each</div></div>
      ${small.map(a => `<a class="row" href="${accountHref(a.id)}"><span>${esc(a.name)}</span><span>${money(a.day)}</span></a>`).join('')}</div>`;
    return `<div class="group" data-company="${esc(g.name)}"><h2>${esc(g.name)}</h2><span class="mut">${money(g.day)} a day, ${MONTH} estimate ${money(g.estimate)} pre-tax</span></div>
      <div class="grid">${cards}${few}</div>`;
  }).join('');
  return `<div class="strip">
    ${stat(fmtDate(REPORT_DAY, { weekday: 'long', month: 'short', day: 'numeric' }), money(ORG.day), versus(ORG.day, ORG.avg30, '30d avg'))}
    ${stat('Same day last week', money(ORG.lastWeek), delta(ORG.day, ORG.lastWeek) || '<span class="mut">About the same</span>')}
    ${stat('7-day average', money(ORG.avg7), `<span class="mut">30-day ${money(ORG.avg30)}, 90-day ${money(ORG.avg_90d)}</span>`)}
    ${monthTable(ORG)}</div>${PRETAX}${groups}`;
}
function accountPage(a) {
  const services = a.services.filter(s => Math.max(s.day, s.avg30, s.partial) >= 0.05);
  return `<div class="page"><a class="back" href="#costs">← All accounts</a><h2>${esc(a.name)}</h2><span class="mut small">${esc(a.id)}</span>
    ${quietList(ALERTS.filter(x => x.account_id === a.id), false)}
    <div class="strip">
    ${stat(fmtDate(REPORT_DAY, { weekday: 'long', month: 'short', day: 'numeric' }), money(a.day), versus(a.day, a.avg30, '30d avg'))}
    ${stat('Same day last week', money(a.lastWeek), delta(a.day, a.lastWeek) || '<span class="mut">About the same</span>')}
    ${monthTable(a)}</div>${PRETAX}
    ${chart(a.days, { w: 1180, h: 210, axis: true, avg: a.avg30, partial: a.partial, name: a.name })}
    ${daysTable([...services, { ...a, name: 'Total', full: '' }])}</div>`;
}

const TABS = [['brief', '', 'Brief'], ['costs', 'costs', 'Costs'], ['commitments', 'commitments', 'Commitments']];
function header(page) {
  const dark = document.documentElement.dataset.theme === 'dark';
  $('top').innerHTML = `<h1>AWS cost report</h1><nav>${TABS.map(([id, hash, label]) =>
    `<a href="#${hash}" ${id === page ? 'aria-current="page"' : ''}>${label}</a>`).join('')}</nav>
    <div class="seg" role="group" aria-label="Currency">${['USD', 'INR'].map(c =>
    `<button data-currency="${c}" aria-pressed="${c === currency}">${c}</button>`).join('')}</div>
    <button class="mut small" data-theme-toggle>${dark ? 'Light' : 'Dark'} mode</button>`;
}
function render() {
  const [route, id] = location.hash.slice(1).split('/');
  const account = route === 'account' ? accountById(decodeURIComponent(id || '')) : null;
  const page = route === 'commitments' ? route : route === 'costs' || route === 'account' ? 'costs' : 'brief';
  header(page);
  charts = [];
  for (const [name] of TABS) $(name).hidden = name !== page;
  if (page === 'brief') {
    $('lede').innerHTML = briefPage();
    $('changes').innerHTML = whatChanged();
    briefTabs();
    $('burn').innerHTML = burnTable();
  }
  if (page === 'costs') $('costs').innerHTML = account ? accountPage(account) : costsPage();
  if (page === 'commitments') drawCommitments();
}

// ---------------------------------------------------- commitments (Apex)
let apex = [];
function drawCommitments() {
  apex.forEach(c => c.destroy());
  apex = [];
  const c = DATA.commitments;
  if (!c || !window.ApexCharts) return;
  const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const muted = css('--ink2'), axisLabels = { style: { colors: muted, fontSize: '11px' } };
  const draw = (elId, series, yaxis, fmt, dash) => {
    const el = $(elId);
    if (!el || !series.some(s => s.data.length)) return;
    const ch = new ApexCharts(el, {
      chart: { type: 'line', height: 250, toolbar: { show: false }, animations: { enabled: false }, fontFamily: 'inherit', foreColor: muted },
      stroke: { curve: 'straight', width: 2, dashArray: dash },
      colors: [css('--accent'), css('--bar-2')],
      grid: { borderColor: css('--line') },
      legend: { position: 'top', horizontalAlign: 'left' },
      xaxis: { type: 'datetime', labels: axisLabels, axisBorder: { show: false }, axisTicks: { show: false } },
      yaxis: { min: 0, ...yaxis, labels: { ...axisLabels, formatter: v => fmt(Math.round(v)) } },
      tooltip: { theme: document.documentElement.dataset.theme, x: { format: 'dd MMM yyyy' }, y: { formatter: v => fmt(+v.toFixed(1)) } },
      series,
    });
    ch.render();
    apex.push(ch);
  };
  const usd = v => '$' + v.toLocaleString('en-US'), pct = v => v + '%';
  const line = (rows, key) => rows.map(d => [d.date, d[key]]);
  draw('on-demand-trend-chart', [
    { name: 'On-demand per day', data: line(c.on_demand_actual, 'on_demand') },
    { name: 'Projected', data: line(c.on_demand_projection || [], 'on_demand') },
  ], {}, usd, [0, 6]);
  for (const k of ['sp', 'ri']) {
    draw(k + '-util-chart', [
      { name: 'Utilization', data: line(c[k + '_daily'], 'util_pct') },
      { name: 'Coverage', data: line(c[k + '_daily'], 'coverage_pct') },
    ], { max: 100 }, pct, [0, 0]);
  }
}

// ----------------------------------------------------------------- events
function store(key, value) { try { localStorage.setItem(key, value); } catch (_) {} }
document.addEventListener('click', e => {
  const cur = e.target.closest('[data-currency]');
  if (cur) { currency = cur.dataset.currency; store('cost-report-currency', currency); render(); }
  if (e.target.id === 'more') { showAll = !showAll; sizePanels(); }
  const tab = e.target.closest('[data-open]');
  if (tab) {
    briefTab = tab.dataset.open;
    briefTabs();
    document.querySelector(`[data-open="${briefTab}"]`).focus();
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches) $('panels').animate({ opacity: [0, 1] }, 150);
  }
  if (e.target.closest('[data-theme-toggle]')) {
    const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = theme;
    store('cost-report-theme', theme);
    render();
  }
});
document.addEventListener('mousemove', e => {
  const svg = e.target.closest('svg[data-chart]'), tip = $('tip');
  tip.style.opacity = svg ? 1 : 0;
  if (!svg) return;
  const c = charts[svg.dataset.chart], box = svg.getBoundingClientRect();
  const x = (e.clientX - box.left) / box.width * c.w;
  let best = 0;
  c.series.forEach((_, i) => { if (Math.abs(c.X(i) - x) < Math.abs(c.X(best) - x)) best = i; });
  const dot = svg.querySelector('circle');
  dot.setAttribute('cx', c.X(best));
  dot.setAttribute('cy', c.Y(c.series[best]));
  const label = c.labels ? c.labels[best] : fmtDate(dateOf(N - c.series.length + best), { weekday: 'short', month: 'short', day: 'numeric' });
  tip.textContent = `${label}: ${exact(c.series[best])}`;
  tip.style.left = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8) + 'px';
  tip.style.top = e.clientY + 16 + 'px';
});
// The browser restores the scroll position on Back; a page opened by a click
// should start at the top.
let clicked = false;
document.addEventListener('click', e => { clicked = !!e.target.closest('a[href^="#"]'); }, true);
function land() {
  const [route, name] = location.hash.slice(1).split('/');
  const group = route === 'costs' && name
    && [...document.querySelectorAll('.group')].find(g => g.dataset.company === decodeURIComponent(name));
  if (group) group.scrollIntoView(); else scrollTo(0, 0);
}
addEventListener('hashchange', () => { render(); if (clicked) land(); clicked = false; });
addEventListener('resize', () => { if (!$('brief').hidden) sizePanels(); });
addEventListener('DOMContentLoaded', () => { if (location.hash === '#commitments') drawCommitments(); });
render();
if (location.hash.startsWith('#costs/')) land();
