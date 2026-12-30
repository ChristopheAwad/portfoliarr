# tests/test_search_speed_ui.py
# ==============================
# Tests for Issue #149 (Wave 1 Task W1-C): faster frontend search with a
# browser cache, request cancellation, and instant local-first matching.
#
# Source-level check for the debounce constant plus Node runtime behavior
# tests against the real extracted common.js code with a fake DOM and
# controllable timers / fetch.

import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / "static/js/common.js"
NODE = shutil.which("node")


def _read(path: Path) -> str:
    assert path.exists(), f"{path} is missing"
    return path.read_text()


def test_debounce_is_150ms():
    src = _read(COMMON)
    assert "const DEBOUNCE_MS = 150;" in src
    assert "const DEBOUNCE_MS = 300;" not in src


def test_compare_picker_passes_exclude_symbol():
    src = _read(COMMON)
    start = src.index("function setupComparePicker(")
    end = src.index("let navbarSearchDecorator", start)
    body = src[start:end]
    assert "excludeSymbol: primarySymbol" in body


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const rootDir = process.argv[1];
const commonSource = fs.readFileSync(rootDir + '/static/js/common.js', 'utf8');

function fn(source, name) {
    let start = source.indexOf('function ' + name + '(');
    assert(start >= 0, 'missing function ' + name);
    if (source.slice(Math.max(0, start - 6), start) === 'async ') {
        start -= 6;
    }
    return source.slice(start, source.indexOf('\n}', start) + 2);
}

function matchesSimple(el, sel) {
    let rest = sel;
    const tagMatch = rest.match(/^[a-zA-Z][a-zA-Z0-9-]*/);
    if (tagMatch) {
        if (el.tagName.toLowerCase() !== tagMatch[0].toLowerCase()) return false;
        rest = rest.slice(tagMatch[0].length);
    }
    while (rest.length) {
        if (rest[0] === '.') {
            const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
            if (!m || !el.classList.contains(m[1])) return false;
            rest = rest.slice(m[0].length);
        } else if (rest[0] === '#') {
            const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
            if (!m || el.id !== m[1]) return false;
            rest = rest.slice(m[0].length);
        } else {
            return false;
        }
    }
    return true;
}

class FakeEl {
    constructor(tag) {
        this.tagName = String(tag).toUpperCase();
        this.children = [];
        this.parentNode = null;
        this.id = '';
        this.dataset = {};
        this.attributes = {};
        this.listeners = {};
        this._classes = new Set();
        this._text = '';
        this.hidden = false;
        const self = this;
        this.classList = {
            add(...names) { names.forEach((n) => self._classes.add(n)); },
            remove(...names) { names.forEach((n) => self._classes.delete(n)); },
            contains(name) { return self._classes.has(name); },
        };
    }
    get className() { return [...this._classes].join(' '); }
    set className(value) {
        this._classes = new Set(
            String(value || '').trim().split(/\s+/).filter(Boolean)
        );
    }
    get textContent() {
        if (this.children.length === 0) return this._text;
        return this._text + this.children.map((c) => c.textContent).join('');
    }
    set textContent(value) {
        this._text = String(value);
        this.children = [];
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name)
            ? this.attributes[name] : null;
    }
    append(...nodes) {
        for (const node of nodes) {
            node.parentNode = this;
            this.children.push(node);
        }
    }
    addEventListener(type, handler) {
        (this.listeners[type] = this.listeners[type] || []).push(handler);
    }
    contains(node) {
        let current = node;
        while (current) {
            if (current === this) return true;
            current = current.parentNode;
        }
        return false;
    }
    closest(selector) {
        let current = this;
        while (current) {
            if (matchesSimple(current, selector)) return current;
            current = current.parentNode;
        }
        return null;
    }
    querySelectorAll(selector) {
        const found = [];
        const walk = (node) => {
            for (const child of node.children) {
                if (matchesSimple(child, selector)) found.push(child);
                walk(child);
            }
        };
        walk(this);
        return found;
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const root = new FakeEl('body');
const knownEl = new FakeEl('script');
knownEl.id = 'initial-known-tickers';
knownEl.textContent = JSON.stringify([
    { symbol: 'AAPL', name: 'Apple Inc.', exchange: null, type: 'Equity' },
    { symbol: 'APLE', name: 'Apple Hospitality REIT', exchange: 'NYSE', type: 'Equity' },
    { symbol: 'MSFT', name: 'Microsoft Corporation', exchange: 'NASDAQ', type: 'Equity' },
]);
root.append(knownEl);
const resultsEl = new FakeEl('div');
resultsEl.id = 'search-results';
resultsEl.hidden = true;
root.append(resultsEl);

const document = {
    body: root,
    createElement: (tag) => new FakeEl(tag),
    getElementById: (id) => root.querySelector('#' + id),
    querySelector: (selector) => root.querySelector(selector),
    addEventListener: () => {},
};

const timers = new Map();
let nextTimerId = 1;
const state = {
    fetchCalls: [],
    fetchImpl: null,
    errors: [],
    renders: 0,
};

const sandbox = {
    console: {
        log: console.log,
        error: (...args) => { state.errors.push(args.join(' ')); },
    },
    document,
    setTimeout: (callback, delay) => {
        const id = nextTimerId++;
        timers.set(id, { callback, delay });
        return id;
    },
    clearTimeout: (id) => { timers.delete(id); },
    AbortController,
    fetch: async (url, options) => {
        state.fetchCalls.push({ url, options });
        if (!state.fetchImpl) throw new Error('fetchImpl not configured');
        return state.fetchImpl(url, options);
    },
};
vm.createContext(sandbox);

// Load the cache constants and Map, then the helpers and factory.
for (const line of [
    'const DEBOUNCE_MS = 150;',
    'const SEARCH_CACHE_TTL_MS = 5 * 60 * 1000;',
    'const SEARCH_CACHE_MAX = 100;',
    'const searchCache = new Map();',
]) {
    assert(commonSource.includes(line), 'missing line: ' + line);
    vm.runInContext(line, sandbox);
}
for (const name of [
    'getCachedSearch', 'setCachedSearch', 'loadInitialKnownTickers',
    'matchLocalTickers', 'buildSearchRow', 'renderSearchResults',
    'setupTickerSuggestions',
]) {
    vm.runInContext(fn(commonSource, name), sandbox);
}
vm.runInContext(
    'var knownTickers = loadInitialKnownTickers();',
    sandbox
);

function dispatchInput(input, value) {
    input.value = value;
    for (const handler of (input.listeners.input || [])) handler({});
}

function dispatchKeydown(input, key) {
    let prevented = false;
    const event = {
        key,
        preventDefault() { prevented = true; },
    };
    for (const handler of (input.listeners.keydown || [])) handler(event);
    return prevented;
}

function flushTimers() {
    const pending = [...timers.entries()];
    timers.clear();
    for (const [, timer] of pending) timer.callback();
}

function tick() {
    return new Promise((resolve) => setImmediate(resolve));
}

function makeInput() {
    const input = new FakeEl('input');
    return input;
}

function makeSuggestions(options = {}) {
    const input = options.input || makeInput();
    resultsEl.textContent = '';
    resultsEl.hidden = true;
    state.renders = 0;
    const config = {
        scopeEl: input,
        onRender: () => { state.renders += 1; },
        ...options,
    };
    sandbox.setupTickerSuggestions(input, resultsEl, () => {}, config);
    return input;
}
"""


def _run_node(body: str):
    if not NODE:
        pytest.skip("Node is required for search speed runtime tests")
    script = (
        NODE_HARNESS
        + "\n(async () => {\n"
        + body
        + "\n})().catch((error) => { console.error(error); "
          "process.exitCode = 1; });\n"
    )
    result = subprocess.run(
        [NODE, "-e", script, str(ROOT)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_known_tickers_load_and_local_matches_render_before_debounce():
    _run_node(r"""
        assert.equal(vm.runInContext('DEBOUNCE_MS', sandbox), 150);
        assert.equal(sandbox.knownTickers.length, 3);
        const input = makeSuggestions();
        let remoteResolve;
        state.fetchImpl = (url, options) => new Promise((resolve) => {
            remoteResolve = resolve;
        });

        dispatchInput(input, 'ap');
        assert.equal(state.fetchCalls.length, 0,
            'fetch must wait for the debounce timer');
        assert.equal(timers.size, 1);
        assert.equal([...timers.values()][0].delay, 150);
        assert.ok(resultsEl.querySelector('.search-section-label'),
            'local matches must render a heading');
        assert.equal(resultsEl.querySelector('.search-section-label').textContent,
            'Your tickers');
        const symbols = resultsEl.querySelectorAll('.search-row')
            .map((row) => row.dataset.symbol);
        assert.deepEqual(symbols, ['APLE', 'AAPL']);
        assert.equal(state.renders, 1,
            'onRender must run for instant local matches');
        assert.equal(resultsEl.hidden, false);

        flushTimers();
        assert.equal(state.fetchCalls.length, 1);
        assert.match(state.fetchCalls[0].url, /^\/api\/search\?q=ap$/);
        assert.ok(state.fetchCalls[0].options.signal,
            'search fetch must carry an abort signal');
        remoteResolve({
            ok: true,
            status: 200,
            json: async () => ({
                results: [{
                    symbol: 'MSFT', name: 'Microsoft',
                    type: 'Equity', exchange: 'NASDAQ',
                }],
            }),
        });
        await tick();

        assert.equal(resultsEl.querySelector('.search-section-label'), null,
            'remote results must replace the local-first heading');
        const after = resultsEl.querySelectorAll('.search-row')
            .map((row) => row.dataset.symbol);
        assert.deepEqual(after, ['MSFT']);
        assert.equal(state.renders, 2);
    """)


def test_repeat_query_hits_browser_cache_without_fetch_and_calls_onrender():
    _run_node(r"""
        const input = makeSuggestions();
        state.fetchImpl = async () => ({
            ok: true,
            status: 200,
            json: async () => ({
                results: [{
                    symbol: 'MSFT', name: 'Microsoft',
                    type: 'Equity', exchange: 'NASDAQ',
                }],
            }),
        });

        dispatchInput(input, 'msft');
        flushTimers();
        await tick();
        assert.equal(state.fetchCalls.length, 1);
        assert.equal(state.renders, 2);

        // Type another query and let the first input handler run, then
        // backspace to the cached query before the timer fires.
        dispatchInput(input, 'msftx');
        assert.equal(timers.size, 1);
        dispatchInput(input, 'msft');

        assert.equal(state.fetchCalls.length, 1,
            'cached query must not issue a new fetch');
        assert.equal(timers.size, 0,
            'cache hit must not schedule a debounced fetch');
        const symbols = resultsEl.querySelectorAll('.search-row')
            .map((row) => row.dataset.symbol);
        assert.deepEqual(symbols, ['MSFT']);
        assert.equal(state.renders, 3,
            'onRender must run on cache-hit renders');
        assert.equal(resultsEl.hidden, false);

        // Case-insensitive cache key.
        dispatchInput(input, 'MSFT');
        assert.equal(state.fetchCalls.length, 1);
        assert.equal(state.renders, 4);
    """)


def test_rapid_typing_aborts_previous_request_and_ignores_abort_error():
    _run_node(r"""
        const input = makeSuggestions();
        const pending = [];
        state.fetchImpl = (url, options) => new Promise((resolve, reject) => {
            pending.push({ url, options, resolve, reject });
            options.signal.addEventListener('abort', () => {
                const error = new Error('Aborted');
                error.name = 'AbortError';
                reject(error);
            });
        });

        dispatchInput(input, 'zz');
        flushTimers();
        assert.equal(pending.length, 1);
        const firstSignal = pending[0].options.signal;
        assert.equal(firstSignal.aborted, false);

        dispatchInput(input, 'zzz');
        assert.equal(firstSignal.aborted, true,
            'typing a new query must abort the earlier in-flight request');
        await tick();

        assert.equal(resultsEl.querySelector('.search-empty'), null,
            'AbortError must be ignored silently');
        assert.equal(resultsEl.textContent.includes('Search unavailable'), false);
        assert.equal(state.renders, 0,
            'aborted request must not render an error');

        flushTimers();
        assert.equal(pending.length, 2);
        pending[1].resolve({
            ok: true,
            status: 200,
            json: async () => ({
                results: [{
                    symbol: 'AAPL', name: 'Apple',
                    type: 'Equity', exchange: 'NASDAQ',
                }],
            }),
        });
        await tick();
        assert.deepEqual(
            resultsEl.querySelectorAll('.search-row')
                .map((row) => row.dataset.symbol),
            ['AAPL']
        );
    """)


def test_yahoo_503_keeps_local_hits_with_message_and_calls_onrender():
    _run_node(r"""
        const input = makeSuggestions();
        state.fetchImpl = async () => ({ ok: false, status: 503 });

        dispatchInput(input, 'ap');
        assert.equal(state.renders, 1);
        flushTimers();
        await tick();

        const symbols = resultsEl.querySelectorAll('.search-row')
            .map((row) => row.dataset.symbol);
        assert.deepEqual(symbols, ['APLE', 'AAPL']);
        const note = resultsEl.querySelector('.search-empty');
        assert.ok(note);
        assert.equal(note.textContent,
            'Showing your tickers — live search unavailable');
        assert.equal(state.renders, 2,
            'onRender must decorate local fallback rows too');
    """)


def test_yahoo_503_without_local_hits_shows_search_unavailable():
    _run_node(r"""
        const input = makeSuggestions();
        state.fetchImpl = async () => ({ ok: false, status: 503 });

        dispatchInput(input, 'zzzz');
        assert.equal(state.renders, 0);
        flushTimers();
        await tick();

        assert.equal(resultsEl.querySelectorAll('.search-row').length, 0);
        const note = resultsEl.querySelector('.search-empty');
        assert.ok(note);
        assert.equal(note.textContent, 'Search unavailable');
        assert.equal(state.renders, 0);
    """)


def test_match_local_tickers_ranking_exclusion_and_missing_names():
    _run_node(r"""
        const candidates = [
            { symbol: 'APPLE', name: 'Apple Inc.' },
            { symbol: 'APLE', name: 'Apple Hospitality' },
            { symbol: 'XAPP', name: 'X Corp' },
            { symbol: 'ZZZ', name: 'Widget App' },
            { symbol: 'SNIP', name: 'Snapple Corp' },
            { symbol: 'ZAP', name: 'Big Zapple' },
            { symbol: 'NONAME' },
            { symbol: 'BROKEN', name: null },
            { symbol: '' },
            null,
        ];
        const ranked = sandbox.matchLocalTickers('app', candidates, 8);
        assert.deepEqual(
            Array.from(ranked, (item) => item.symbol),
            ['APPLE', 'APLE', 'XAPP', 'ZZZ', 'SNIP', 'ZAP']
        );

        const excluded = sandbox.matchLocalTickers(
            'app', candidates, 8, 'APPLE'
        );
        assert.equal(excluded.some((item) => item.symbol === 'APPLE'), false,
            'excludeSymbol must be respected');

        assert.equal(sandbox.matchLocalTickers('', candidates).length, 0);
        assert.equal(sandbox.matchLocalTickers('   ', candidates).length, 0);
        assert.equal(sandbox.matchLocalTickers('app', null).length, 0);
        assert.equal(
            sandbox.matchLocalTickers('app', candidates, 2).length, 2
        );
        assert.equal(sandbox.matchLocalTickers('nomatch', candidates).length, 0);
    """)


def test_escape_aborts_in_flight_request_and_hides_dropdown():
    _run_node(r"""
        const input = makeSuggestions();
        let signal = null;
        state.fetchImpl = (url, options) => {
            signal = options.signal;
            return new Promise(() => {});
        };

        dispatchInput(input, 'aa');
        flushTimers();
        assert.ok(signal);
        assert.equal(signal.aborted, false);

        dispatchKeydown(input, 'Escape');
        assert.equal(signal.aborted, true,
            'Escape/hide must abort the in-flight search');
        assert.equal(resultsEl.hidden, true);
    """)
