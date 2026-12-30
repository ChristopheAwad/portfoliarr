# tests/test_search_star_ui.py
# ===============================
# Tests for Roadmap #34 (Quick-Watch Star in Search, GitHub issue #145).
#
# Two layers:
#   1. Source-level contract tests lock the wiring across common.js, main.js,
#      style.css, and ledger.js.
#   2. Runtime behavior tests run the real extracted JS in Node with a small
#      fake DOM and mocked fetch / showToast / refreshWatchlist.

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / "static/js/common.js"
MAIN = ROOT / "static/js/main.js"
LEDGER = ROOT / "static/js/ledger.js"
STYLE = ROOT / "static/style.css"
NODE = shutil.which("node")


def _read(path: Path) -> str:
    assert path.exists(), f"{path} is missing"
    return path.read_text()


def _function(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n}", start) + 2]


# ---------------------------------------------------------------------------
# Source-level contract tests
# ---------------------------------------------------------------------------

def test_common_defines_star_icon_as_polygon():
    src = _read(COMMON)
    star_block = re.search(
        r'star:\s*\[\s*\{\s*tag:\s*"polygon"',
        src,
        re.S,
    )
    assert star_block, "common.js must define ICONS.star as a polygon"


def test_common_defines_setnavbarsearchdecorator_and_onrender():
    src = _read(COMMON)
    assert "function setNavbarSearchDecorator(fn)" in src
    assert "options.onRender" in src
    assert 'typeof options.onRender === "function"' in src
    assert "if (onRender) onRender(resultsEl);" in src


def test_common_click_guard_precedes_search_row_pick():
    src = _read(COMMON)
    factory = src[src.index("function setupTickerSuggestions("):
                  src.index("function setupComparePicker(")]
    click_start = factory.index('resultsEl.addEventListener("click"')
    click_end = factory.index("\n    });", click_start) + len("\n    });")
    click_block = factory[click_start:click_end]
    guard = 'if (event.target.closest(".search-watch-btn")) return;'
    assert guard in click_block
    assert (click_block.index('closest(".search-watch-btn")')
            < click_block.index('closest(".search-row")')), (
        "the .search-watch-btn click guard must run before .search-row picking"
    )


def test_onrender_is_passed_only_for_navbar_search():
    src = _read(COMMON)
    navbar_call = re.search(
        r'setupTickerSuggestions\(\s*document\.getElementById\("ticker-search"\)'
        r'.*?\n\);',
        src,
        re.S,
    )
    assert navbar_call, "navbar setupTickerSuggestions call must exist"
    assert "onRender:" in navbar_call.group(0), (
        "the navbar search must pass onRender to decorate its rows"
    )
    compare_body = _function(src, "setupComparePicker")
    assert "onRender" not in compare_body, (
        "the comparison picker must not register the watch star decorator"
    )
    ledger_src = _read(LEDGER)
    assert "onRender" not in ledger_src, (
        "the ledger ticker field must not pass onRender"
    )


def test_main_uses_safe_dom_for_star_helpers():
    src = _read(MAIN)
    start = src.index("function applyWatchStarState(")
    end = src.index(
        'document.getElementById("search-results")?.addEventListener("click"',
        start,
    )
    helpers = src[start:end]
    assert 'createElement("button")' in helpers
    assert 'icon("star")' in helpers
    assert "innerHTML" not in helpers, (
        "star helpers must build DOM with createElement/icon, never innerHTML"
    )


def test_main_wires_delegated_click_and_navbar_decorator():
    src = _read(MAIN)
    assert 'document.getElementById("search-results")?.addEventListener("click"' in src
    assert "event.stopPropagation();" in src
    assert 'event.target.closest(".search-watch-btn")' in src
    assert "setNavbarSearchDecorator(decorateNavbarSearchResults);" in src


def test_style_defines_search_watch_rules_with_vars_only():
    css = _read(STYLE)
    assert ".search-row > div:first-child" in css
    assert re.search(
        r"\.search-watch-btn\.is-watched\s+svg\s*\{\s*"
        r"fill:\s*currentColor;\s*\}",
        css,
    ), "watched star must fill its SVG with currentColor"

    rules = re.findall(r"[^{}]*\.search-watch-btn[^{}]*\{[^}]*\}", css)
    assert rules, "style.css must define .search-watch-btn rules"
    combined = "\n".join(rules)
    assert ".search-watch-btn.is-watched" in combined
    assert "var(--" in combined, "star styles must use CSS variables"
    for rule in rules:
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rule), (
            f"hardcoded hex color in search-watch-btn rule: {rule}"
        )
        assert not re.search(r"\brgba?\(", rule), (
            f"hardcoded rgb color in search-watch-btn rule: {rule}"
        )


def test_ledger_and_compare_picker_do_not_register_watch_star():
    ledger_src = _read(LEDGER)
    assert "setNavbarSearchDecorator" not in ledger_src
    assert ".search-watch-btn" not in ledger_src

    common_src = _read(COMMON)
    compare_body = _function(common_src, "setupComparePicker")
    assert "setNavbarSearchDecorator" not in compare_body
    assert ".search-watch-btn" not in compare_body


# ---------------------------------------------------------------------------
# Runtime behavior harness (Node + fake DOM + mocked fetch)
# ---------------------------------------------------------------------------

NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const rootDir = process.argv[1];
const mainSource = fs.readFileSync(rootDir + '/static/js/main.js', 'utf8');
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
        } else if (rest[0] === '[') {
            const end = rest.indexOf(']');
            if (end < 0) return false;
            const inside = rest.slice(1, end);
            rest = rest.slice(end + 1);
            const eq = inside.indexOf('=');
            const toKey = (name) => {
                const base = name.startsWith('data-') ? name.slice(5) : name;
                return base.replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            };
            if (eq < 0) {
                if (!(toKey(inside) in el.dataset)) return false;
            } else {
                const key = toKey(inside.slice(0, eq));
                let value = inside.slice(eq + 1);
                if (value.startsWith('"') && value.endsWith('"')) {
                    value = value.slice(1, -1);
                }
                if (String(el.dataset[key]) !== value) return false;
            }
        } else {
            return false;
        }
    }
    return true;
}

function matches(el, selector) {
    const parts = selector.trim().split(/\s+/);
    if (!matchesSimple(el, parts[parts.length - 1])) return false;
    let current = el.parentNode;
    for (let i = parts.length - 2; i >= 0; i--) {
        while (current && !matchesSimple(current, parts[i])) {
            current = current.parentNode;
        }
        if (!current) return false;
        current = current.parentNode;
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
        this.disabled = false;
        this.title = '';
        this.type = '';
        this.value = '';
        this.href = '';
        const self = this;
        this.classList = {
            add(...names) { names.forEach((n) => self._classes.add(n)); },
            remove(...names) { names.forEach((n) => self._classes.delete(n)); },
            toggle(name, force) {
                const on = force === undefined
                    ? !self._classes.has(name) : !!force;
                if (on) self._classes.add(name);
                else self._classes.delete(name);
                return on;
            },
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
        for (const child of this.children) child.parentNode = null;
        this.children = [];
    }
    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === 'class') this.className = value;
        if (name === 'id') this.id = String(value);
    }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name)
            ? this.attributes[name] : null;
    }
    hasAttribute(name) { return name in this.attributes; }
    append(...nodes) {
        for (const node of nodes) {
            if (node.parentNode) {
                node.parentNode.children = node.parentNode.children
                    .filter((c) => c !== node);
            }
            node.parentNode = this;
            this.children.push(node);
        }
    }
    remove() {
        if (this.parentNode) {
            this.parentNode.children = this.parentNode.children
                .filter((c) => c !== this);
            this.parentNode = null;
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
            if (matches(current, selector)) return current;
            current = current.parentNode;
        }
        return null;
    }
    querySelectorAll(selector) {
        const found = [];
        const walk = (node) => {
            for (const child of node.children) {
                if (matches(child, selector)) found.push(child);
                walk(child);
            }
        };
        walk(this);
        return found;
    }
    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }
}

const root = new FakeEl('body');
const resultsEl = new FakeEl('div');
resultsEl.id = 'search-results';
resultsEl.className = 'search-results';
resultsEl.hidden = false;
root.append(resultsEl);
const watchlistEl = new FakeEl('ul');
watchlistEl.id = 'watchlist';
root.append(watchlistEl);

const document = {
    body: root,
    hidden: false,
    createElement: (tag) => new FakeEl(tag),
    createElementNS: (namespace, tag) => new FakeEl(tag),
    getElementById: (id) => root.querySelector('#' + id),
    querySelector: (selector) => root.querySelector(selector),
    querySelectorAll: (selector) => root.querySelectorAll(selector),
    addEventListener: () => {},
    removeEventListener: () => {},
};

const state = {
    fetchCalls: [],
    fetchImpl: null,
    toasts: [],
    refreshCalls: 0,
    navCalls: 0,
    navbarDecorator: null,
};

function icon(name, className) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon' + (className ? ' ' + className : ''));
    if (name === 'star') {
        const shape = document.createElementNS(
            'http://www.w3.org/2000/svg', 'polygon'
        );
        shape.setAttribute('points',
            '12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 ' +
            '12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2');
        svg.append(shape);
    }
    return svg;
}

const sandbox = {
    console,
    document,
    icon,
    setTimeout: (callback) => { callback(); return 0; },
    clearTimeout: () => {},
    window: {
        location: {
            get href() { return ''; },
            set href(value) { state.navCalls += 1; },
        },
    },
    fetch: async (url, options) => {
        state.fetchCalls.push({ url, options });
        if (!state.fetchImpl) throw new Error('fetchImpl not configured');
        return state.fetchImpl(url, options);
    },
    showToast: (message, type) => state.toasts.push({ message, type }),
    refreshWatchlist: () => { state.refreshCalls += 1; },
    setNavbarSearchDecorator: (decorator) => {
        state.navbarDecorator = decorator;
    },
    renderWatchlistRows: () => {},
    updateWatchRow: () => {},
    setWatchlistMessage: () => {},
    markWatchlistUnavailable: () => {},
    perfMark: () => {},
};
vm.createContext(sandbox);
vm.runInContext(
    'var watchedSymbols = new Set(); var pendingWatchToggles = new Set();' +
    'var DEBOUNCE_MS = 0;',
    sandbox
);
for (const name of [
    'applyWatchStarState', 'syncSearchWatchStars',
    'decorateNavbarSearchResults', 'toggleSearchWatch', 'refreshWatchlist',
]) {
    vm.runInContext(fn(mainSource, name), sandbox);
}
for (const name of [
    'buildSearchRow', 'renderSearchResults', 'setupTickerSuggestions',
]) {
    vm.runInContext(fn(commonSource, name), sandbox);
}
const realRefreshWatchlist = sandbox.refreshWatchlist;
sandbox.refreshWatchlist = () => { state.refreshCalls += 1; };
sandbox.__realRefreshWatchlist = realRefreshWatchlist;
sandbox.watchlistEl = watchlistEl;

const wiringStart = mainSource.indexOf(
    'document.getElementById("search-results")?.addEventListener("click"'
);
assert(wiringStart >= 0, 'missing delegated search-results click listener');
const wiringEnd = mainSource.indexOf('// Privacy toggle', wiringStart);
assert(wiringEnd > wiringStart, 'missing end of search star wiring block');
vm.runInContext(mainSource.slice(wiringStart, wiringEnd), sandbox);
assert.equal(typeof state.navbarDecorator, 'function',
    'decorator not registered with setNavbarSearchDecorator');

function makeRow(symbol) {
    const row = document.createElement('div');
    row.className = 'search-row';
    row.dataset.symbol = symbol;
    const left = document.createElement('div');
    const strong = document.createElement('strong');
    strong.textContent = symbol;
    left.append(strong);
    row.append(left);
    return row;
}

function dispatchClick(target) {
    const event = {
        target,
        stopped: false,
        defaultPrevented: false,
        stopPropagation() { this.stopped = true; },
        preventDefault() { this.defaultPrevented = true; },
    };
    let node = target;
    while (node && !event.stopped) {
        const handlers = (node.listeners && node.listeners.click) || [];
        for (const handler of handlers) handler(event);
        node = node.parentNode;
    }
    return event;
}

function tick() {
    return new Promise((resolve) => setTimeout(resolve, 0));
}
"""


def _run_node(body: str):
    if not NODE:
        pytest.skip("Node is required for mocked search star tests")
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


# ---------------------------------------------------------------------------
# Runtime happy paths
# ---------------------------------------------------------------------------

def test_unwatched_result_gets_star_and_is_not_duplicated():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        assert.ok(btn, 'expected a .search-watch-btn');
        assert.equal(btn.type, 'button');
        assert.equal(btn.dataset.symbol, 'AAPL');
        assert.equal(btn.classList.contains('is-watched'), false);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.getAttribute('aria-label'),
            'Add AAPL to watchlist');
        assert.equal(btn.title, 'Add AAPL to watchlist');
        assert.ok(btn.querySelector('svg'), 'star button must contain SVG icon');

        sandbox.decorateNavbarSearchResults(resultsEl);
        assert.equal(row.querySelectorAll('.search-watch-btn').length, 1,
            'decorating twice must not duplicate the star button');
    """)


def test_click_unwatched_star_adds_and_keeps_dropdown_open():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        const svg = btn.querySelector('svg');
        let request = null;
        state.fetchImpl = async (url, options) => {
            request = { url, options };
            return { ok: true, status: 201, json: async () => ({}) };
        };

        dispatchClick(svg);
        await tick();

        assert.ok(request, 'POST should have been issued');
        assert.equal(request.url, '/api/watchlist');
        assert.equal(request.options.method, 'POST');
        assert.deepEqual(JSON.parse(request.options.body), { symbol: 'AAPL' });
        assert.equal(btn.classList.contains('is-watched'), true);
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.equal(btn.getAttribute('aria-label'),
            'Remove AAPL from watchlist');
        assert.equal(btn.title, 'Remove AAPL from watchlist');
        assert.equal(resultsEl.hidden, false,
            'dropdown must stay open after clicking the star');
        assert.equal(state.navCalls, 0, 'star click must not navigate');
        assert.equal(state.refreshCalls, 1, 'refreshWatchlist must be called');
        assert.equal(btn.querySelector('svg'), svg,
            'existing SVG node must not be replaced');
        assert.equal(btn.disabled, false);
    """)


def test_already_watched_result_renders_watched_state():
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['AAPL']);
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        assert.equal(btn.classList.contains('is-watched'), true);
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.equal(btn.getAttribute('aria-label'),
            'Remove AAPL from watchlist');
    """)


def test_click_watched_star_removes_and_keeps_dropdown_open():
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['AAPL']);
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        let request = null;
        state.fetchImpl = async (url, options) => {
            request = { url, options };
            return { ok: true, status: 204, json: async () => null };
        };

        dispatchClick(btn);
        await tick();

        assert.ok(request, 'DELETE should have been issued');
        assert.equal(request.url, '/api/watchlist/AAPL');
        assert.equal(request.options.method, 'DELETE');
        assert.equal(btn.classList.contains('is-watched'), false);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.getAttribute('aria-label'),
            'Add AAPL to watchlist');
        assert.equal(resultsEl.hidden, false);
        assert.equal(state.navCalls, 0);
        assert.equal(state.refreshCalls, 1);
        assert.equal(sandbox.watchedSymbols.has('AAPL'), false);
        assert.equal(btn.disabled, false);
    """)


def test_watchlist_refresh_removing_symbol_flips_open_star():
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['AAPL']);
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        assert.equal(btn.classList.contains('is-watched'), true);

        state.fetchImpl = async (url) => {
            assert.equal(url, '/api/watchlist');
            return {
                ok: true,
                status: 200,
                json: async () => ({ symbols: ['MSFT'], quotes: [] }),
            };
        };
        await sandbox.__realRefreshWatchlist();

        assert.equal(sandbox.watchedSymbols.has('AAPL'), false);
        assert.equal(resultsEl.hidden, false, 'dropdown must stay open');
        assert.equal(btn.classList.contains('is-watched'), false);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.getAttribute('aria-label'),
            'Add AAPL to watchlist');
    """)


# ---------------------------------------------------------------------------
# Runtime invalid / empty paths
# ---------------------------------------------------------------------------

def test_message_rows_get_no_star_button():
    _run_node(r"""
        for (const text of ['No matches', 'Search unavailable']) {
            const note = document.createElement('div');
            note.className = 'search-empty';
            note.textContent = text;
            resultsEl.append(note);
        }
        const blankRow = makeRow('   ');
        resultsEl.append(blankRow);

        sandbox.decorateNavbarSearchResults(resultsEl);

        assert.equal(resultsEl.querySelectorAll('.search-empty').length, 2);
        assert.equal(resultsEl.querySelectorAll('.search-watch-btn').length, 0,
            'message rows and blank-symbol rows must get no star');
    """)


def test_click_blank_symbol_does_nothing():
    _run_node(r"""
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'search-watch-btn';
        btn.dataset.symbol = '   ';
        resultsEl.append(btn);
        state.fetchImpl = async () => {
            throw new Error('fetch must not be called');
        };

        dispatchClick(btn);
        await tick();

        assert.equal(state.fetchCalls.length, 0);
        assert.equal(state.toasts.length, 0);
        assert.equal(state.refreshCalls, 0);
        assert.equal(btn.disabled, false);
    """)


# ---------------------------------------------------------------------------
# Runtime boundary paths
# ---------------------------------------------------------------------------

def test_lowercase_symbol_normalizes_for_matching_and_post():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow(' aapl ');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        assert.equal(btn.dataset.symbol, 'AAPL');

        let payload = null;
        state.fetchImpl = async (url, options) => {
            payload = JSON.parse(options.body);
            return { ok: true, status: 201, json: async () => ({}) };
        };
        dispatchClick(btn);
        await tick();
        assert.deepEqual(payload, { symbol: 'AAPL' });
        assert.equal(btn.getAttribute('aria-label'),
            'Remove AAPL from watchlist');

        const row2 = makeRow('aapl');
        resultsEl.append(row2);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn2 = row2.querySelector('.search-watch-btn');
        assert.equal(btn2.dataset.symbol, 'AAPL');
        assert.equal(btn2.classList.contains('is-watched'), true);
        assert.equal(btn2.getAttribute('aria-pressed'), 'true');
        assert.equal(btn2.getAttribute('aria-label'),
            'Remove AAPL from watchlist');
    """)


def test_special_symbols_are_percent_encoded_in_delete_url():
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['^GSPC', 'BRK.B']);
        const rows = ['^GSPC', 'BRK.B'].map((symbol) => {
            const row = makeRow(symbol);
            resultsEl.append(row);
            return row;
        });
        sandbox.decorateNavbarSearchResults(resultsEl);
        const urls = [];
        state.fetchImpl = async (url) => {
            urls.push(url);
            return { ok: true, status: 204, json: async () => null };
        };

        for (const row of rows) {
            dispatchClick(row.querySelector('.search-watch-btn'));
            await tick();
        }

        assert.deepEqual(urls, [
            '/api/watchlist/%5EGSPC',
            '/api/watchlist/BRK.B',
        ]);
    """)


def test_rapid_double_click_issues_one_request_and_locks_button():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        let release;
        state.fetchImpl = (url, options) => new Promise((resolve) => {
            release = resolve;
        });

        dispatchClick(btn);
        assert.equal(state.fetchCalls.length, 1);
        assert.equal(btn.disabled, true,
            'button must be disabled while request is in flight');
        assert.equal(sandbox.pendingWatchToggles.has('AAPL'), true);

        dispatchClick(btn);
        assert.equal(state.fetchCalls.length, 1,
            'second click while pending must not issue another fetch');

        release({ ok: true, status: 201, json: async () => ({}) });
        await tick();

        assert.equal(state.fetchCalls.length, 1);
        assert.equal(btn.disabled, false, 'button must re-enable in finally');
        assert.equal(sandbox.pendingWatchToggles.has('AAPL'), false);
        assert.equal(state.refreshCalls, 1);
    """)


def test_post_409_marks_watched_and_refreshes():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        state.fetchImpl = async () => ({
            ok: false,
            status: 409,
            json: async () => ({ error: 'Already watching' }),
        });

        dispatchClick(btn);
        await tick();

        assert.equal(btn.classList.contains('is-watched'), true);
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.equal(btn.getAttribute('aria-label'),
            'Remove AAPL from watchlist');
        assert.equal(state.refreshCalls, 1);
        assert.equal(state.toasts.length, 0);
        assert.equal(btn.disabled, false);
    """)


def test_delete_404_marks_unwatched_and_refreshes():
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['AAPL']);
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        state.fetchImpl = async () => ({
            ok: false,
            status: 404,
            json: async () => ({ error: 'Not in watchlist' }),
        });

        dispatchClick(btn);
        await tick();

        assert.equal(btn.classList.contains('is-watched'), false);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.getAttribute('aria-label'),
            'Add AAPL to watchlist');
        assert.equal(state.refreshCalls, 1);
        assert.equal(state.toasts.length, 0);
        assert.equal(btn.disabled, false);
    """)


def test_navbar_factory_renders_stars_and_click_guard_preserves_dropdown():
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const input = document.createElement('input');
        input.value = '';
        let picked = null;
        sandbox.setupTickerSuggestions(
            input,
            resultsEl,
            (symbol) => { picked = symbol; },
            {
                scopeEl: input,
                onRender: sandbox.decorateNavbarSearchResults,
            }
        );
        state.fetchImpl = async (url, options) => {
            if (url.startsWith('/api/search')) {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        results: [{
                            symbol: 'AAPL', name: 'Apple',
                            type: 'Equity', exchange: 'NASDAQ',
                        }],
                    }),
                };
            }
            return { ok: true, status: 201, json: async () => ({}) };
        };

        input.value = 'AAPL';
        for (const handler of input.listeners.input) handler({});
        await tick();

        const row = resultsEl.querySelector('.search-row');
        assert.ok(row, 'search result row should render');
        const btn = row.querySelector('.search-watch-btn');
        assert.ok(btn, 'onRender should decorate the row with a star');

        dispatchClick(btn);
        await tick();
        assert.equal(picked, null,
            'clicking the star must not call onPick');
        assert.equal(resultsEl.hidden, false,
            'clicking the star must not close the dropdown');
        assert.equal(btn.classList.contains('is-watched'), true);
        assert.equal(state.fetchCalls[1].url, '/api/watchlist');
        assert.equal(state.fetchCalls[1].options.method, 'POST');

        dispatchClick(row.querySelector('strong'));
        assert.equal(picked, 'AAPL',
            'clicking the row itself must still pick the symbol');
        assert.equal(resultsEl.hidden, true);
    """)


# ---------------------------------------------------------------------------
# Runtime failure paths
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode, expected_message", [
    ("404_json", "Unknown symbol"),
    ("500", "Could not add AAPL (HTTP 500)"),
    ("network", "Could not reach the server — is it running?"),
])
def test_add_star_failure_keeps_unwatched_and_toasts(
    mode, expected_message
):
    fetch_impl = {
        "404_json": (
            "state.fetchImpl = async () => ({ ok: false, status: 404, "
            "json: async () => ({ error: 'Unknown symbol' }) });"
        ),
        "500": (
            "state.fetchImpl = async () => ({ ok: false, status: 500, "
            "json: async () => ({}) });"
        ),
        "network": (
            "state.fetchImpl = async () => { "
            "throw new Error('offline'); };"
        ),
    }[mode]
    _run_node(r"""
        sandbox.watchedSymbols = new Set();
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        __FETCH_IMPL__

        dispatchClick(btn);
        await tick();

        assert.equal(btn.classList.contains('is-watched'), false);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.getAttribute('aria-label'),
            'Add AAPL to watchlist');
        assert.equal(sandbox.watchedSymbols.has('AAPL'), false);
        assert.equal(state.refreshCalls, 0);
        assert.equal(btn.disabled, false);
        assert.equal(state.toasts.length, 1);
        assert.equal(state.toasts[0].type, 'error');
        assert.equal(state.toasts[0].message, __EXPECTED__);
    """.replace("__FETCH_IMPL__", fetch_impl)
       .replace("__EXPECTED__", json.dumps(expected_message)))


@pytest.mark.parametrize("mode, expected_message", [
    ("500", "Could not remove AAPL (HTTP 500)"),
    ("network", "Could not reach the server — is it running?"),
])
def test_delete_star_failure_keeps_watched_and_toasts(
    mode, expected_message
):
    fetch_impl = {
        "500": (
            "state.fetchImpl = async () => ({ ok: false, status: 500, "
            "json: async () => ({}) });"
        ),
        "network": (
            "state.fetchImpl = async () => { "
            "throw new Error('offline'); };"
        ),
    }[mode]
    _run_node(r"""
        sandbox.watchedSymbols = new Set(['AAPL']);
        const row = makeRow('AAPL');
        resultsEl.append(row);
        sandbox.decorateNavbarSearchResults(resultsEl);
        const btn = row.querySelector('.search-watch-btn');
        __FETCH_IMPL__

        dispatchClick(btn);
        await tick();

        assert.equal(btn.classList.contains('is-watched'), true);
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.equal(btn.getAttribute('aria-label'),
            'Remove AAPL from watchlist');
        assert.equal(sandbox.watchedSymbols.has('AAPL'), true);
        assert.equal(state.refreshCalls, 0);
        assert.equal(btn.disabled, false);
        assert.equal(state.toasts.length, 1);
        assert.equal(state.toasts[0].type, 'error');
        assert.equal(state.toasts[0].message, __EXPECTED__);
    """.replace("__FETCH_IMPL__", fetch_impl)
       .replace("__EXPECTED__", json.dumps(expected_message)))
