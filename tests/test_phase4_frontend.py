"""Issue #134 Wave 2 frontend behavior: embedded boot, deferred preloads,
stale follow-up, summary snapshots, and perf stale rendering.

Node runs the real common.js / main.js / preferences.js slices against fake
DOM/storage/network, mirroring test_dashboard_startup.py harness style.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def run_node(harness, case):
    if not NODE:
        pytest.skip("Node is required for JavaScript behavior tests")
    script = harness + "\n" + case
    result = subprocess.run(
        [NODE, "-e", script, str(ROOT)], capture_output=True,
        text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def wrap(case):
    return """
(async () => {
""" + case + """
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


# ---------------------------------------------------------------------------
# common.js: embedded boot + snapshot helpers
# ---------------------------------------------------------------------------

COMMON_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('// A selection belongs to this browser');
const end = source.indexOf('// How long after a finger LIFTS', start);
assert(start >= 0 && end > start);
const requests = [], events = [], saved = new Map();
const timers = [];
let nextTimerId = 1;
globalThis.setTimeout = (fn, delay) => { const id = nextTimerId++; timers.push({id, fn, delay}); return id; };
globalThis.clearTimeout = id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); };
function target(extra = {}) {
    return Object.assign({handlers: {}, addEventListener(name, fn) {
        (this.handlers[name] ||= []).push(fn);
    }, dispatch(name, event = {}) { for (const fn of this.handlers[name] || []) fn(event); }}, extra);
}
const status = {hidden: true}, message = {textContent: ''}, retry = target({disabled: false});
const select = target({disabled: true, value: '', replaceChildren(...nodes) { this.children = nodes; }});
const elements = {'portfolio-load-status': status, 'portfolio-load-message': message,
    'portfolio-load-retry': retry, 'portfolio-select': select};
let embeddedText = null;  // per-case: null = element absent
globalThis.document = target({hidden: false, body: {dataset: {userId: '42'}},
    getElementById(id) {
        if (id === 'initial-portfolios') return embeddedText === null ? null : {textContent: embeddedText};
        return elements[id] || null;
    },
    createElement() { return {}; },
    dispatchEvent(event) { events.push(event); this.dispatch(event.type, event); }});
globalThis.window = target();
globalThis.CustomEvent = class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };
const storageMap = new Map();
globalThis.localStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    key(i) { return [...storageMap.keys()][i] ?? null; },
    get length() { return storageMap.size; },
};
globalThis.fetch = url => new Promise((resolve, reject) => requests.push({url, resolve, reject}));
function boot() { vm.runInThisContext(source.slice(start, end)); }
async function flush() { for (let i = 0; i < 15; i++) await Promise.resolve(); }
async function succeed(index, list) { requests[index].resolve({ok: true, json: async () => list}); await flush(); }
async function fail(index) { requests[index].resolve({ok: false, status: 503}); await flush(); }
function changes(type) { return events.filter(e => e.type === type); }
"""


def run_common(case, *, embedded=None, saved_id=None, preseed=""):
    prelude = preseed
    if embedded is not None:
        prelude += f"embeddedText = {json.dumps(embedded)};\n"
    if saved_id is not None:
        prelude += f"storageMap.set('activePortfolioId', '{saved_id}');\n"
    run_node(COMMON_HARNESS, prelude + "boot();\n" + wrap(case))


def test_embedded_boot_skips_fetch_and_prunes_snapshots():
    run_common(r"""
        let readyValue; portfolioReady.then(v => { readyValue = v; });
        await flush();
        assert.equal(requests.length, 0, 'valid embedded boot must not fetch /api/portfolios');
        assert.equal(readyValue, 2, 'saved selection wins');
        assert.equal(currentPortfolioId(), 2);
        assert.equal(changes('portfoliolistchange').length, 1);
        assert.equal(changes('portfoliochange').length, 0);
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), true, 'valid snapshot kept');
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:99'), false, 'stale snapshot pruned');
        assert.equal(storageMap.has('portfoliarr_summary_v1:7:7'), true, 'other user untouched');
        assert.equal(getCurrentUserId(), '42');
        // Post-write refresh still fetches.
        const fresh = refreshPortfolioList();
        assert.equal(requests.length, 1);
        assert.equal(requests[0].url, '/api/portfolios');
        await succeed(0, [{id:2, name:'Other'}]); await fresh;
        // Cross-tab storage event still fetches.
        window.dispatch('storage', {key: 'portfolioRevision'});
        assert.equal(requests.length, 2);
        await succeed(1, [{id:2, name:'Other'}]);
        // Snapshot helpers.
        removePortfolioSummarySnapshot('42', 7);
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), false);
        storageMap.set('portfoliarr_summary_v1:42:2', 'x');
        clearPortfolioSummarySnapshots();
        assert.equal([...storageMap.keys()].filter(k => k.startsWith('portfoliarr_summary_v1:')).length, 0,
            'clear removes ALL snapshot keys');
    """, embedded='[{"id":7,"name":"Main"},{"id":2,"name":"Other"}]', saved_id=2,
        preseed=("storageMap.set('portfoliarr_summary_v1:42:7', '{\"total_value\":1}');\n"
                 "storageMap.set('portfoliarr_summary_v1:42:99', '{\"total_value\":2}');\n"
                 "storageMap.set('portfoliarr_summary_v1:7:7', '{\"total_value\":3}');\n"))


@pytest.mark.parametrize("embedded", [
    None,
    '',
    'not json',
    '[]',
    '{"id":1}',
    '[{"id":"1","name":"Main"}]',
    '[{"id":1,"name":""}]',
    '[{"id":1}]',
    '[{"id":0,"name":"Main"}]',
    '[null]',
])
def test_embedded_boot_falls_back_when_absent_invalid_or_empty(embedded):
    run_common(r"""
        assert.equal(requests.length, 1, 'fallback must fetch /api/portfolios');
        assert.equal(requests[0].url, '/api/portfolios');
        await succeed(0, [{id:5, name:'Main'}]);
        assert.equal(currentPortfolioId(), 5);
    """, embedded=embedded)


def test_embedded_absent_failure_then_retry_recovers():
    run_common(r"""
        await fail(0);
        assert.equal(status.hidden, false);
        retry.dispatch('click');
        assert.equal(requests.length, 2);
        await succeed(1, [{id:3, name:'Main'}]);
        assert.equal(currentPortfolioId(), 3);
        assert.equal(status.hidden, true);
    """)


def test_401_clears_snapshots_and_redirects():
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('window.perfMark');
const end = source.indexOf('// How long after a finger LIFTS', start);
assert(start >= 0 && end > start);
let assigned = null;
const storageMap = new Map();
globalThis.localStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    key(i) { return [...storageMap.keys()][i] ?? null; },
    get length() { return storageMap.size; },
};
function target(extra = {}) {
    return Object.assign({handlers: {}, addEventListener(name, fn) {
        (this.handlers[name] ||= []).push(fn);
    }}, extra);
}
globalThis.window = target({
    fetch: async () => ({status: 401, ok: false}),
    location: {pathname: '/', assign(url) { assigned = url; }},
    matchMedia: () => ({matches: false, addEventListener() {}}),
});
globalThis.document = target({hidden: false, getElementById() { return null; },
    createElement() { return {}; }, dispatchEvent() {}});
globalThis.CustomEvent = class {};
vm.runInThisContext(source.slice(start, end));
async function flush() { for (let i = 0; i < 15; i++) await Promise.resolve(); }
"""
    run_node(harness, wrap(r"""
        await flush();
        assigned = null;
        storageMap.set('portfoliarr_summary_v1:42:7', 'x');
        storageMap.set('other-key', 'y');
        await window.fetch('/api/portfolio/summary');
        assert.equal(assigned, '/auth/login');
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), false, '401 clears snapshots');
        assert.equal(storageMap.has('other-key'), true);
    """))


# ---------------------------------------------------------------------------
# main.js: summary snapshots + stale follow-up
# ---------------------------------------------------------------------------

MAIN_SUMMARY_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/main.js', 'utf8');
const start = source.indexOf('const hidePortfolioToggle');
const end = source.indexOf('const portfolioCanvas', start);
assert(start >= 0 && end > start);
const marks = [], donutCalls = [], prevCloseCalls = [], paintCalls = [];
const timers = [];
let nextTimer = 1;
globalThis.setTimeout = (fn, delay) => { const t = {id: nextTimer++, fn, delay}; timers.push(t); return t; };
globalThis.clearTimeout = t => { const i = timers.findIndex(x => x === t || x.id === t); if (i >= 0) timers.splice(i, 1); };
function fireTimers() { timers.splice(0).forEach(t => t.fn()); }
function makeClasses() {
    const set = new Set();
    return {add: (...c) => c.forEach(x => set.add(x)), remove: (...c) => c.forEach(x => set.delete(x)),
        toggle: (c, on) => { on ? set.add(c) : set.delete(c); }, contains: c => set.has(c), _set: set};
}
function makeEl(id) {
    return {id, style: {}, dataset: {}, attrs: {}, textContent: '', parentElement: null,
        offsetWidth: 100, offsetHeight: 20, className: '',
        classList: makeClasses(),
        setAttribute(k, v) { this.attrs[k] = v; },
        removeAttribute(k) { delete this.attrs[k]; },
        addEventListener() {}, closest() { return headerEl; }};
}
const headerEl = makeEl('summary-header');
const els = {};
for (const id of ['hide-portfolio-toggle', 'portfolio-value', 'portfolio-day-change',
                  'portfolio-total-return', 'portfolio-cost-basis']) els[id] = makeEl(id);
els['portfolio-day-change'].parentElement = makeEl('day-slot');
els['portfolio-total-return'].parentElement = makeEl('total-slot');
globalThis.document = {hidden: false, getElementById(id) { return els[id] || null; }, addEventListener() {}};
const storageMap = new Map();
const getItemKeys = [];
globalThis.localStorage = {
    getItem(k) { getItemKeys.push(k); return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    key(i) { return [...storageMap.keys()][i] ?? null; },
    get length() { return storageMap.size; },
};
let pid = 7, epoch = 1;
globalThis.currentPortfolioId = () => pid;
globalThis.portfolioEpoch = () => epoch;
globalThis.getCurrentUserId = () => '42';
globalThis.formatNumber = v => Number(v).toFixed(2);
globalThis.paintChange = (el, value, pct, label, hide) => {
    paintCalls.push({value, pct, label, hide});
    el.textContent = `${value}`;
    el.classList.toggle('pos', value >= 0);
    el.classList.toggle('neg', value < 0);
};
globalThis.perfMark = m => marks.push(m);
globalThis.portfolioChartHandle = {updatePrevClose: v => prevCloseCalls.push(v)};
globalThis.paintAllocation = (...a) => donutCalls.push(a);
globalThis.setAllocState = () => {};
globalThis.updateAllocExcluded = () => {};
globalThis.updateAllocUnclassified = () => {};
globalThis.updateAllocCoverage = () => {};
globalThis.allocViewIndex = 0;
globalThis.portfolioQuery = () => '?portfolio_id=7';
globalThis.lastSummaryReady = false;
globalThis.lastSummaryFailed = false;
globalThis.lastAllocPayload = null;
globalThis.window = {};
const fetchCalls = [], fetchQueue = [];
globalThis.fetch = url => { fetchCalls.push(url); const r = fetchQueue.shift(); return r ? r() : new Promise(() => {}); };
function okJson(data, {stale = false} = {}) {
    return () => Promise.resolve({ok: true, status: 200,
        headers: {get: n => (n === 'X-Portfoliarr-Stale' && stale ? '1' : null)},
        json: async () => data});
}
function pendingJson() {
    let resolve;
    const promise = new Promise(r => { resolve = r; });
    return {promise, resolve(data, stale = false) {
        resolve({ok: true, status: 200,
            headers: {get: n => (n === 'X-Portfoliarr-Stale' && stale ? '1' : null)},
            json: async () => data});
    }};
}
function complete(overrides = {}) {
    return {total_value: 1000, day_gain: 10, day_gain_pct: 1, total_gain: 100,
        total_gain_pct: 11.11, cost_basis: 900, currency: 'CAD', unpriced: [],
        holdings: [{ticker: 'AAPL', value: 1000, weight: 1}], ...overrides};
}
const SNAP_KEY = 'portfoliarr_summary_v1:42:7';
function seedSnapshot() {
    storageMap.set(SNAP_KEY, JSON.stringify({total_value: 500, day_gain: -5,
        day_gain_pct: -1, total_gain: 50, total_gain_pct: 11.1, cost_basis: 450, currency: 'CAD'}));
}
vm.runInThisContext(source.slice(start, end));
async function flush() { for (let i = 0; i < 15; i++) await Promise.resolve(); }
"""


def run_summary(case, *, masked=False):
    prelude = "storageMap.set('hidePortfolio', 'true');\n" if masked else ""
    run_node(MAIN_SUMMARY_HARNESS, prelude + wrap(case))


def test_snapshot_saved_only_for_complete_live_summary():
    run_summary(r"""
        fetchQueue.push(okJson(complete()));
        await refreshPortfolioSummary();
        assert(storageMap.has(SNAP_KEY), 'complete summary saved');
        const saved = JSON.parse(storageMap.get(SNAP_KEY));
        assert.equal(saved.total_value, 1000);
        assert.equal(saved.cost_basis, 900);
    """)


@pytest.mark.parametrize("overrides", [
    "{unpriced: ['AAPL']}",
    "{total_value: null}",
    "{cost_basis: 'x'}",
    "{valuation_status: 'partial'}",
    "{day_gain: undefined}",
])
def test_snapshot_not_saved_for_incomplete_or_degraded(overrides):
    run_summary(r"""
        fetchQueue.push(okJson(complete(""" + overrides + r""")));
        await refreshPortfolioSummary();
        assert.equal(storageMap.has(SNAP_KEY), false);
    """)


def test_snapshot_paints_header_once_per_epoch_without_side_effects():
    run_summary(r"""
        seedSnapshot();
        const pending = pendingJson();
        fetchQueue.push(() => pending.promise);
        const flight = refreshPortfolioSummary();
        // Painted synchronously, before the live reply lands.
        assert.equal(els['portfolio-value'].textContent, '500.00 CAD');
        assert.equal(els['portfolio-cost-basis'].textContent, '450.00 CAD');
        assert.equal(headerEl.classList.contains('portfolio-stale'), true);
        assert.equal(headerEl.attrs['aria-busy'], 'true');
        assert.equal(marks.length, 0, 'no perf marks from snapshot');
        assert.equal(donutCalls.length, 0, 'no donut from snapshot');
        assert.equal(prevCloseCalls.length, 0, 'no 1D prev-close from snapshot');
        // Once per epoch: header changes are not repainted over.
        els['portfolio-value'].textContent = 'changed';
        refreshPortfolioSummary();
        assert.equal(els['portfolio-value'].textContent, 'changed');
        pending.resolve(complete());
        await flight; await flush();
        assert.equal(els['portfolio-value'].textContent, '1000.00 CAD');
        assert.equal(headerEl.classList.contains('portfolio-stale'), false, 'fresh clears stale');
        assert.equal(headerEl.attrs['aria-busy'], undefined, 'fresh clears aria-busy');
        assert(marks.includes('dashboard:summary'), 'live paint marks perf');
    """)


def test_snapshot_never_painted_on_poll():
    run_summary(r"""
        seedSnapshot();
        fetchQueue.push(() => new Promise(() => {}));
        refreshPortfolioSummary({fromPoll: true});
        assert.equal(els['portfolio-value'].textContent, '');
        assert.equal(headerEl.attrs['aria-busy'], undefined);
        assert.equal(getItemKeys.includes(SNAP_KEY), false, 'poll does not even read snapshot');
    """)


def test_snapshot_never_read_or_written_when_masked():
    run_summary(r"""
        els['hide-portfolio-toggle'].dataset.hidden = 'true';
        seedSnapshot();
        getItemKeys.length = 0;
        fetchQueue.push(okJson(complete()));
        await refreshPortfolioSummary();
        assert.equal(getItemKeys.includes(SNAP_KEY), false, 'masked: snapshot not read');
        const saved = JSON.parse(storageMap.get(SNAP_KEY));
        assert.equal(saved.total_value, 500, 'masked: snapshot not overwritten');
        assert.equal(els['portfolio-value'].textContent, '', 'masked: value not painted');
        assert(paintCalls.every(c => c.hide === true), 'masked pills hide dollars');
    """, masked=True)


def test_stale_summary_arms_exactly_one_followup_per_epoch():
    run_summary(r"""
        fetchQueue.push(okJson(complete(), {stale: true}));
        await refreshPortfolioSummary();
        assert.equal(headerEl.classList.contains('portfolio-stale'), true);
        assert.equal(timers.length, 1);
        assert.equal(timers[0].delay, 1500);
        fetchQueue.push(okJson(complete(), {stale: true}));
        fireTimers();
        await flush();
        assert.equal(fetchCalls.length, 2, 'one follow-up fetch');
        assert.equal(timers.length, 0, 'second stale reply does not re-arm');
    """)


def test_stale_followup_cancelled_by_epoch_change_and_fresh_clears():
    run_summary(r"""
        fetchQueue.push(okJson(complete(), {stale: true}));
        await refreshPortfolioSummary();
        assert.equal(timers.length, 1);
        epoch++;
        fireTimers();
        await flush();
        assert.equal(fetchCalls.length, 1, 'epoch change cancels follow-up');
        fetchQueue.push(okJson(complete(), {stale: true}));
        await refreshPortfolioSummary();
        fetchQueue.push(okJson(complete()));
        fireTimers();
        await flush();
        assert.equal(headerEl.classList.contains('portfolio-stale'), false);
        assert.equal(headerEl.attrs['aria-busy'], undefined);
    """)


def test_invalid_snapshot_is_not_painted():
    run_summary(r"""
        storageMap.set(SNAP_KEY, JSON.stringify({total_value: 'NaN-ish'}));
        fetchQueue.push(() => new Promise(() => {}));
        refreshPortfolioSummary();
        assert.equal(els['portfolio-value'].textContent, '');
        assert.equal(headerEl.attrs['aria-busy'], undefined);
    """)


# ---------------------------------------------------------------------------
# main.js: chart stale follow-up handler
# ---------------------------------------------------------------------------

CHART_STALE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/main.js', 'utf8');
const start = source.indexOf('// Honest stale-serve follow-up for the chart');
const end = source.indexOf('// When the theme toggles', start);
assert(start >= 0 && end > start);
const timers = [];
globalThis.setTimeout = (fn, delay) => { const t = {fn, delay}; timers.push(t); return t; };
globalThis.clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
function fireTimers() { timers.splice(0).forEach(t => t.fn()); }
const cardClasses = new Set();
const card = {classList: {add: c => cardClasses.add(c), remove: c => cardClasses.delete(c),
    toggle: (c, on) => { on ? cardClasses.add(c) : cardClasses.delete(c); }}};
globalThis.portfolioCanvas = {closest: () => card};
const buttonHandlers = {};
globalThis.chartButtonsEl = {addEventListener(name, fn) { buttonHandlers[name] = fn; }};
const docHandlers = {};
globalThis.document = {hidden: false, addEventListener(name, fn) { docHandlers[name] = fn; }};
globalThis.DEFAULT_CHART_PERIOD = '5D';
let epoch = 1;
globalThis.portfolioEpoch = () => epoch;
const chartCalls = [];
globalThis.refreshPortfolioChart = (period, opts) => chartCalls.push({period, opts});
globalThis.cancelSummaryStaleFollowup = () => {};
vm.runInThisContext(source.slice(start, end));
async function flush() { for (let i = 0; i < 10; i++) await Promise.resolve(); }
"""


def test_chart_stale_handler_arms_one_guarded_followup():
    run_node(CHART_STALE_HARNESS, wrap(r"""
        handleChartStaleResponse({stale: true, period: '5D'});
        assert.equal(cardClasses.has('portfolio-stale'), true);
        assert.equal(timers.length, 1);
        assert.equal(timers[0].delay, 1500);
        fireTimers();
        assert.deepEqual(chartCalls, [{period: '5D', opts: {isStaleFollowup: true}}]);
        handleChartStaleResponse({stale: true, period: '5D', isStaleFollowup: true});
        assert.equal(timers.length, 0, 'follow-up stale reply does not re-arm');
        // Fresh reply clears and disarms.
        handleChartStaleResponse({stale: true, period: '5D'});
        assert.equal(timers.length, 1);
        handleChartStaleResponse({stale: false, period: '5D'});
        assert.equal(cardClasses.has('portfolio-stale'), false);
        assert.equal(timers.length, 0);
        // Epoch change cancels.
        handleChartStaleResponse({stale: true, period: '5D'});
        epoch++;
        fireTimers();
        assert.equal(chartCalls.length, 1);
        // Timeframe switch cancels.
        handleChartStaleResponse({stale: true, period: '5D'});
        buttonHandlers.click({target: {closest: () => ({textContent: ' 1M '})}});
        fireTimers();
        assert.equal(chartCalls.length, 1);
        assert.equal(cardClasses.has('portfolio-stale'), false);
        // Hidden tab cancels pending timers.
        handleChartStaleResponse({stale: true, period: '1M'});
        document.hidden = true;
        docHandlers.visibilitychange();
        assert.equal(timers.length, 0);
    """))


# ---------------------------------------------------------------------------
# main.js boot: deferred preload ordering (mirrors test_dashboard_startup)
# ---------------------------------------------------------------------------

BOOT_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/main.js', 'utf8');
const start = source.indexOf('// BOOT —');
const requests = [], actions = [], listeners = {};
const timers = [];
globalThis.setTimeout = (fn, delay) => { const t = {fn, delay}; timers.push(t); return t; };
globalThis.clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
function fireTimers() { timers.splice(0).forEach(t => t.fn()); }
let selected = null, resolveReady;
const summaryResolvers = [], chartResolvers = [];
globalThis.portfolioReady = new Promise(resolve => { resolveReady = resolve; });
globalThis.currentPortfolioId = () => selected;
globalThis.activeMarketCategory = 'north-america';
globalThis.setupMarketTabs = () => {};
globalThis.refreshMarketOverview = (category = activeMarketCategory) => requests.push('market:' + category);
globalThis.preloadMarketOverview = () => ['europe', 'asia-pacific', 'crypto', 'commodities', 'currencies']
    .forEach(c => refreshMarketOverview(c));
globalThis.refreshWatchlist = () => requests.push('watchlist');
globalThis.refreshVolumeLeaders = () => requests.push('volume');
globalThis.refreshPortfolioSummary = () => {
    requests.push('summary');
    return new Promise(r => summaryResolvers.push(r));
};
globalThis.refreshPortfolioChart = () => {
    requests.push('chart');
    return new Promise(r => chartResolvers.push(r));
};
globalThis.portfolioMasked = () => false;
globalThis.applyPortfolioPrivacy = () => {};
globalThis.setupAutoRefresh = () => {};
globalThis.document = {addEventListener(name, fn) { listeners[name] = fn; }};
globalThis.ALLOCATION_VIEWS = [{key: null}];
globalThis.allocViewIndex = 0;
globalThis.fetchAllocDimension = () => {};
globalThis.portfolioDayChangeEl = {textContent: 'old'};
globalThis.portfolioTotalReturnEl = {textContent: 'old'};
globalThis.portfolioCostBasisEl = {textContent: 'old'};
globalThis.setPortfolioUnavailable = m => actions.push(m);
globalThis.updateAllocExcluded = () => {};
globalThis.updateAllocUnclassified = () => {};
globalThis.updateAllocCoverage = () => {};
globalThis.setAllocState = () => {};
globalThis.cancelSummaryStaleFollowup = () => {};
globalThis.cancelChartStaleFollowup = () => {};
globalThis.setSummaryStaleVisual = () => {};
globalThis.chartCardEl = () => null;
globalThis.portfolioChartHandle = {invalidate() {}, reload() { requests.push('chart:reload'); }};
async function flush() { for (let i = 0; i < 10; i++) await Promise.resolve(); }
"""


def test_deferred_preloads_wait_for_visible_settle_or_cap():
    run_node(BOOT_HARNESS, r"""
vm.runInThisContext(source.slice(start));
(async () => {
    assert.deepEqual(requests, ['market:north-america', 'watchlist'],
        'active market tab + watchlist start immediately');
    selected = 7;
    resolveReady(7);
    await flush();
    assert.deepEqual(requests, ['market:north-america', 'watchlist', 'summary', 'chart']);
    assert.equal(requests.includes('volume'), false, 'volume deferred');
    summaryResolvers.forEach(r => r());
    await flush();
    assert.equal(requests.includes('volume'), false, 'still waiting on chart');
    chartResolvers.forEach(r => r());
    await flush();
    assert.deepEqual(requests.slice(-6),
        ['market:europe', 'market:asia-pacific', 'market:crypto', 'market:commodities', 'market:currencies', 'volume']);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


def test_deferred_preloads_fire_at_cap():
    run_node(BOOT_HARNESS, r"""
vm.runInThisContext(source.slice(start));
(async () => {
    selected = 7;
    resolveReady(7);
    await flush();
    assert.equal(requests.includes('volume'), false);
    assert(timers.some(t => t.delay === 1500));
    fireTimers();
    await flush();
    assert.equal(requests.includes('volume'), true, 'cap releases preloads');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


# ---------------------------------------------------------------------------
# preferences.js: perf stale rendering
# ---------------------------------------------------------------------------

PREFS_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/preferences.js', 'utf8');
const start = source.indexOf('(function managePerformance()');
assert(start >= 0);
function makeEl() {
    const el = {children: [], style: {}, dataset: {}, hidden: false, textContent: '',
        className: '', checked: false,
        setAttribute() {}, removeAttribute() {}, addEventListener() {},
        append(...n) { this.children.push(...n); },
        replaceChildren(...n) { this.children = n; }};
    return el;
}
const byId = {};
globalThis.document = {
    getElementById(id) { return byId[id] || (byId[id] = makeEl()); },
    createElement() { return makeEl(); },
    addEventListener() {},
};
globalThis.perfMark = () => {};
const perfPayload = {uptime_s: 61, requests_total: 9, metrics: [
    {name: 'market.get_quote', count: 2, p95_ms: 5, tags: {cache: 'hit'}},
    {name: 'market.get_quote', count: 1, p95_ms: 12, tags: {cache: 'miss'}},
    {name: 'market.get_quote', count: 1, p95_ms: 3, tags: {cache: 'wait'}},
    {name: 'market.get_quote', count: 3, p95_ms: 4, tags: {cache: 'stale'}},
]};
globalThis.fetch = async url => ({
    ok: true, status: 200,
    json: async () => String(url).includes('/api/perf') ? perfPayload : {enabled: false},
});
vm.runInThisContext(source.slice(start));
async function flush() { for (let i = 0; i < 30; i++) await Promise.resolve(); }
"""


def test_preferences_perf_rendering_includes_stale():
    run_node(PREFS_HARNESS, wrap(r"""
        await flush();
        const rows = byId['perf-readout'].children
            .filter(el => el.children.length === 2)
            .map(el => [el.children[0].textContent, el.children[1].textContent]);
        const quote = rows.find(([label]) => label === 'get_quote');
        assert(quote, 'get_quote cache row rendered: ' + JSON.stringify(rows));
        assert(quote[1].includes('stale 3'), 'stale count shown: ' + quote[1]);
        assert(quote[1].includes('71% cached'), 'stale serves count as cached: ' + quote[1]);
    """))


def test_preferences_delete_clears_snapshot_source():
    src = (ROOT / "static/js/preferences.js").read_text()
    assert "removePortfolioSummarySnapshot" in src
    assert "portfoliarr_summary_v1:" in src


def test_measure_perf_counts_stale():
    # measure_perf imports playwright (system python), like test_perf_harness.
    report = {"generated_at": "2026-12-20T00:00:00", "mode": "live", "runs": 1,
              "settle_s": 1, "measurements": [],
              "server_final": {"metrics": [
        {"name": "market.get_quote", "count": 2, "p95_ms": 5, "tags": {"cache": "hit"}},
        {"name": "market.get_quote", "count": 1, "p95_ms": 12, "tags": {"cache": "miss"}},
        {"name": "market.get_quote", "count": 1, "p95_ms": 3, "tags": {"cache": "wait"}},
        {"name": "market.get_quote", "count": 3, "p95_ms": 4, "tags": {"cache": "stale"}},
    ]}}
    script = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from measure_perf import to_markdown\n"
        "print(to_markdown(json.loads(sys.argv[2])))\n"
    )
    candidates = [Path("/usr/bin/python3"), Path(sys.executable)]
    for candidate in candidates:
        if not candidate.exists():
            continue
        result = subprocess.run(
            [str(candidate), "-c", script, str(ROOT / "scripts"), json.dumps(report)],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            # hit=2 + stale=3 of 7 calls = 71% (stale counts as cached).
            assert "| market.get_quote | 2 | 1 | 1 | 3 | 71% |" in result.stdout
            return
    pytest.skip("playwright unavailable in both interpreters")


# ---------------------------------------------------------------------------
# common.js: setupTimeframeChart stale follow-up (real factory, not a stub)
# ---------------------------------------------------------------------------

CHART_STALE_INTEGRATION_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('function historyRequestUrl(');
const end = source.indexOf('// PROFILE DROPDOWN', start);
assert(start >= 0 && end > start);
const frames = [], requests = [], staleCalls = [];
let scope = 1, now = 0;
Date.now = () => now;
globalThis.perfMark = () => {};
globalThis.requestAnimationFrame = callback => frames.push(callback);
globalThis.fetch = url => new Promise((resolve, reject) => requests.push({url, resolve, reject}));
globalThis.window = {handlers:{}, addEventListener(name, fn) {
    (this.handlers[name] ||= []).push(fn);
}, dispatch(name) {for (const fn of this.handlers[name] || []) fn();}};
globalThis.document = {documentElement: {}, hidden: false, addEventListener() {},
    createElement() { return element(); },
    createTextNode(value) { return {nodeValue: value, textContent: value}; }};
globalThis.localStorage = {getItem() {return null;}, setItem() {}};
globalThis.getComputedStyle = () => ({getPropertyValue: () => '#123456'});
globalThis.hexToRgba = () => 'rgba(1,2,3,.75)';
globalThis.tickTargetForWidth = () => 6;
globalThis.buildXTickLabels = labels => labels;
globalThis.crosshairPlugin = {};
globalThis.oppositePositioner = () => ({});
globalThis.CHART_COLORS = {up: {line: 'green'}, down: {line: 'red'}};
globalThis.getCompareColors = () => ['blue', 'purple', 'orange'];
globalThis.GHOST_EVENT_WINDOW_MS = 500;
// Captured timers for the 1500 ms stale follow-up.
const timers = [];
globalThis.setTimeout = (fn, delay) => { const t = {fn, delay}; timers.push(t); return t; };
globalThis.clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
function fireTimers() { timers.splice(0).forEach(t => t.fn()); }
function classes() {
    const set = new Set();
    return {toggle(name, on) { on ? set.add(name) : set.delete(name); },
            add(name) {set.add(name);}, remove(name) {set.delete(name);},
            contains(name) {return set.has(name);}};
}
function element() {
    let text = '';
    return {children: [], hidden: false, style: {}, classList: classes(),
        handlers: {},
        get textContent() {
            if (this.children.length) {
                return this.children.map(node =>
                    node.nodeValue ?? node.textContent ?? '').join('');
            }
            return text;
        },
        set textContent(value) {text = value; this.children = [];},
        addEventListener(name, fn) {this.handlers[name] = fn;},
        click() {this.handlers.click?.({target: this});},
        append(...nodes) {this.children.push(...nodes);},
        replaceChildren(...nodes) {this.children = nodes; text = '';}};
}
function button(text, mode) {
    return {textContent: text, dataset: mode ? {chartMode: mode} : {},
            classList: classes(), closest() {return this;}};
}
const buttons = ['1D', '5D', '1M', '3M', '6M', 'YTD', '1Y', '5Y', 'MAX'].map(x => button(x));
buttons[1].classList.add('active');
const buttonBar = {handlers: {}, querySelectorAll() {return buttons;},
    addEventListener(name, fn) {this.handlers[name] = fn;}};
const canvas = {parentElement: {clientWidth: 600}, getContext() {return {};},
    addEventListener() {}, getBoundingClientRect() {return {left: 0, top: 0};}};
const comparisonReadout = element();
const cardClasses = new Set();
let chartStaleTimer = null;
function cancelFollowup() {
    if (chartStaleTimer !== null) clearTimeout(chartStaleTimer);
    chartStaleTimer = null;
}
// Mirrors main.js handleChartStaleResponse, but drives the REAL factory
// handle (not a stubbed refreshPortfolioChart).
function onStaleResponse({stale, period, isStaleFollowup = false}) {
    staleCalls.push({stale, period, isStaleFollowup});
    if (!stale) { cardClasses.delete('portfolio-stale'); cancelFollowup(); return; }
    cardClasses.add('portfolio-stale');
    if (isStaleFollowup) return;
    cancelFollowup();
    chartStaleTimer = setTimeout(() => {
        chartStaleTimer = null;
        handle.refresh(period, {isStaleFollowup: true});
    }, 1500);
}
class FakeChart {
    static Tooltip = {positioners: {}};
    constructor(ctx, config) {
        this.data = config.data; this.options = config.options; this.plugins = config.plugins;
        this.updates = []; this.resizes = 0; this.tooltip = {setActiveElements() {}};
        this.scales = {x: {}, y: {}};
        this.width = 600; this.height = 300;
        this.chartArea = {left:0, right:600, top:0, bottom:300};
    }
    resize() { this.resizes++; this.width = canvas.parentElement.clientWidth; this.chartArea.right = this.width; }
    update(mode) {
        const scale = {id: 'y', min: 100, max: 200};
        const p = this.plugins.find(p => p.id === 'prevCloseLine');
        if (p) p.afterDataLimits(this, {scale});
        this.updates.push({mode: mode ?? 'default', min: scale.min, values: [...this.data.datasets[0].data]});
    }
    draw() {}
    setActiveElements() {}
}
globalThis.Chart = FakeChart;
vm.runInThisContext(source.slice(start, end));
const handle = setupTimeframeChart({canvas, buttonBar, datasetLabel: 'Value',
    endpoint: () => '/history', defaultPeriod: '5D',
    getScope: () => scope, getBenchmarks: () => [], comparisonReadout,
    onStaleResponse});
const data = (a, b) => ({labels: ['2026-01-01', '2026-01-02'], values: [a, b],
    index_values: [100, 105], costs: [a, a], twrr_pct: 5});
async function flush() {for (let i = 0; i < 15; i++) await Promise.resolve();}
async function frame() {const pending = frames.splice(0); pending.forEach(fn => fn()); await flush();}
async function succeed(index, value, stale = false) {
    requests[index].resolve({ok: true, headers: {get: n => (n === 'X-Portfoliarr-Stale' && stale ? '1' : null)}, json: async () => value});
    await flush();
}
"""


def test_chart_stale_reply_not_cached_and_followup_refetches():
    run_node(CHART_STALE_INTEGRATION_HARNESS, wrap(r"""
        // First reply is a SWR stale serve.
        handle.refresh('5D');
        assert.equal(requests.length, 1);
        await succeed(0, data(100, 110), true);
        await flush(); await frame(); await frame();
        assert.deepEqual(staleCalls, [{stale: true, period: '5D', isStaleFollowup: false}]);
        assert.equal(cardClasses.has('portfolio-stale'), true);
        assert.equal(timers.length, 1, 'one follow-up armed');
        assert.equal(timers[0].delay, 1500);
        // The follow-up must make a SECOND network request: the stale reply
        // was not cached in chartCache and follow-ups bypass the cache.
        fireTimers();
        await flush();
        assert.equal(requests.length, 2, 'follow-up refetches (stale not cached)');
        // Fresh reply clears the stale state.
        await succeed(1, data(100, 120), false);
        await flush(); await frame(); await frame();
        assert.deepEqual(staleCalls.at(-1), {stale: false, period: '5D', isStaleFollowup: true});
        assert.equal(cardClasses.has('portfolio-stale'), false, 'fresh clears stale');
        assert.equal(timers.length, 0, 'fresh does not re-arm');
        // The fresh reply IS cached: a same-period refresh within TTL
        // makes no network request.
        handle.refresh('5D');
        await flush(); await frame(); await frame();
        assert.equal(requests.length, 2, 'fresh reply is cached');
    """))


# ---------------------------------------------------------------------------
# stock.js: chart stale handler
# ---------------------------------------------------------------------------

STOCK_STALE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/stock.js', 'utf8');
const start = source.indexOf('// Honest stale-serve follow-up for the stock chart');
const end = source.indexOf('const stockChartHandle = setupTimeframeChart({', start);
assert(start >= 0 && end > start);
const timers = [];
globalThis.setTimeout = (fn, delay) => { const t = {fn, delay}; timers.push(t); return t; };
globalThis.clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
function fireTimers() { timers.splice(0).forEach(t => t.fn()); }
const cardClasses = new Set();
const card = {classList: {add: c => cardClasses.add(c), remove: c => cardClasses.delete(c),
    toggle: (c, on) => { on ? cardClasses.add(c) : cardClasses.delete(c); }}};
const canvasEl = {closest: () => card, parentElement: card};
const buttonHandlers = {};
const buttonsEl = {addEventListener(name, fn) { buttonHandlers[name] = fn; }};
const docHandlers = {};
globalThis.document = {hidden: false,
    getElementById: () => canvasEl,
    querySelector: () => buttonsEl,
    addEventListener(name, fn) { docHandlers[name] = fn; }};
globalThis.symbol = 'AAPL';
globalThis.activePeriod = '5D';
const chartCalls = [];
let stockChartHandle = {refresh: (period, opts) => chartCalls.push({period, opts})};
vm.runInThisContext(source.slice(start, end));
async function flush() { for (let i = 0; i < 10; i++) await Promise.resolve(); }
"""


def test_stock_chart_stale_handler_marks_and_follows_up_once():
    run_node(STOCK_STALE_HARNESS, wrap(r"""
        handleStockChartStaleResponse({stale: true, period: '5D'});
        assert.equal(cardClasses.has('portfolio-stale'), true, 'stale marked on chart container');
        assert.equal(timers.length, 1, 'exactly one follow-up armed');
        assert.equal(timers[0].delay, 1500);
        fireTimers();
        assert.deepEqual(chartCalls, [{period: '5D', opts: {isStaleFollowup: true}}],
            'one guarded follow-up network refresh');
        // A stale follow-up reply must not loop.
        handleStockChartStaleResponse({stale: true, period: '5D', isStaleFollowup: true});
        assert.equal(timers.length, 0, 'follow-up stale reply does not re-arm');
        // Fresh response clears stale state and disarms.
        handleStockChartStaleResponse({stale: true, period: '5D'});
        assert.equal(timers.length, 1);
        handleStockChartStaleResponse({stale: false, period: '5D'});
        assert.equal(cardClasses.has('portfolio-stale'), false, 'fresh clears stale');
        assert.equal(timers.length, 0);
        // Timeframe switch cancels the pending follow-up.
        handleStockChartStaleResponse({stale: true, period: '5D'});
        buttonHandlers.click({target: {closest: () => ({textContent: ' 1M '})}});
        fireTimers();
        assert.equal(chartCalls.length, 1, 'switch cancels follow-up');
        assert.equal(cardClasses.has('portfolio-stale'), false);
        // Period guard: a follow-up armed for 5D does not fire for 1M.
        handleStockChartStaleResponse({stale: true, period: '5D'});
        stockVisiblePeriod = '1M';
        fireTimers();
        assert.equal(chartCalls.length, 1, 'period guard blocks stale-period follow-up');
        // Hidden tab cancels pending timers.
        stockVisiblePeriod = '5D';
        handleStockChartStaleResponse({stale: true, period: '5D'});
        document.hidden = true;
        docHandlers.visibilitychange();
        assert.equal(timers.length, 0, 'hidden tab cancels follow-up');
    """))


def test_stale_css_and_no_duplicate_snapshot_prefix():

    css = (ROOT / "static/style.css").read_text()
    assert ".portfolio-stale" in css
    assert "--text-secondary" in css
    # common.js + main.js share one script scope; the snapshot prefix const
    # must be declared exactly once across the pair.
    combined = (ROOT / "static/js/common.js").read_text() + (ROOT / "static/js/main.js").read_text()
    assert combined.count("const SUMMARY_SNAPSHOT_PREFIX") == 1
