"""Bundle B: ledger snapshot lifecycle in common.js + stale CSS.

Node runs the real common.js slices against fake DOM/storage/network,
mirroring tests/test_phase4_frontend.py harness style. The ledger prefix
``portfoliarr_ledger_v1:<userId>:<pid>`` must be managed alongside the
summary prefix by clear/remove/prune, the 401 hook, logout submit, and
the embedded-boot prune path — without touching other users' keys.
"""

import json
import re
import shutil
import subprocess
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


# Only the snapshot helpers (no portfolio boot side effects).
HELPERS_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('const SUMMARY_SNAPSHOT_PREFIX');
const end = source.indexOf('function currentPortfolioId()', start);
assert(start >= 0 && end > start, 'helpers slice markers');
function target(extra = {}) {
    return Object.assign({handlers: {}, addEventListener(name, fn) {
        (this.handlers[name] ||= []).push(fn);
    }}, extra);
}
globalThis.window = target();
globalThis.document = target({body: {dataset: {userId: '42'}}});
const storageMap = new Map();
globalThis.localStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    key(i) { return [...storageMap.keys()][i] ?? null; },
    get length() { return storageMap.size; },
};
function seed() {
    storageMap.clear();
    for (const k of [
        'portfoliarr_summary_v1:42:7', 'portfoliarr_summary_v1:42:8',
        'portfoliarr_summary_v1:42:99', 'portfoliarr_summary_v1:7:7',
        'portfoliarr_summary_v1:7:99',
        'portfoliarr_ledger_v1:42:7', 'portfoliarr_ledger_v1:42:8',
        'portfoliarr_ledger_v1:42:99', 'portfoliarr_ledger_v1:7:7',
        'portfoliarr_ledger_v1:7:99',
        'other-key', 'portfoliarr_ledger_v1beta:42:7',
        'portfoliarr_summary_v1beta:42:7',
    ]) storageMap.set(k, 'x');
}
vm.runInThisContext(source.slice(start, end));
function has(k) { return storageMap.has(k); }
"""


def test_clear_removes_both_prefixes_all_users_keeps_other_keys():
    run_node(HELPERS_HARNESS, wrap(r"""
        seed();
        clearPortfolioSummarySnapshots();
        assert.equal(has('portfoliarr_summary_v1:42:7'), false);
        assert.equal(has('portfoliarr_summary_v1:7:99'), false);
        assert.equal(has('portfoliarr_ledger_v1:42:7'), false, 'ledger cleared for user 42');
        assert.equal(has('portfoliarr_ledger_v1:42:99'), false);
        assert.equal(has('portfoliarr_ledger_v1:7:7'), false, 'ledger cleared for other user too');
        assert.equal(has('other-key'), true);
        assert.equal(has('portfoliarr_ledger_v1beta:42:7'), true, 'similar prefix untouched');
        assert.equal(has('portfoliarr_summary_v1beta:42:7'), true);
    """))


def test_remove_single_portfolio_removes_both_prefixes_only():
    run_node(HELPERS_HARNESS, wrap(r"""
        seed();
        removePortfolioSummarySnapshot('42', 7);
        assert.equal(has('portfoliarr_summary_v1:42:7'), false);
        assert.equal(has('portfoliarr_ledger_v1:42:7'), false, 'ledger removed for deleted portfolio');
        assert.equal(has('portfoliarr_summary_v1:42:8'), true);
        assert.equal(has('portfoliarr_ledger_v1:42:8'), true);
        assert.equal(has('portfoliarr_summary_v1:7:7'), true, 'other user untouched');
        assert.equal(has('portfoliarr_ledger_v1:7:7'), true, 'other user ledger untouched');
        // No-op guards: missing ids must not throw or delete anything.
        removePortfolioSummarySnapshot(null, 7);
        removePortfolioSummarySnapshot('42', null);
        removePortfolioSummarySnapshot(undefined, undefined);
        removePortfolioSummarySnapshot('', '');
        assert.equal(has('portfoliarr_ledger_v1:42:8'), true);
        assert.equal(has('portfoliarr_summary_v1:42:8'), true);
    """))


def test_prune_removes_stale_both_prefixes_for_user_only():
    run_node(HELPERS_HARNESS, wrap(r"""
        seed();
        prunePortfolioSummarySnapshots('42', [7, '8']);
        assert.equal(has('portfoliarr_summary_v1:42:7'), true, 'valid kept');
        assert.equal(has('portfoliarr_ledger_v1:42:7'), true, 'valid ledger kept');
        assert.equal(has('portfoliarr_ledger_v1:42:8'), true);
        assert.equal(has('portfoliarr_summary_v1:42:99'), false, 'stale summary pruned');
        assert.equal(has('portfoliarr_ledger_v1:42:99'), false, 'stale ledger pruned');
        assert.equal(has('portfoliarr_summary_v1:7:99'), true, 'other user stale untouched');
        assert.equal(has('portfoliarr_ledger_v1:7:99'), true, 'other user stale ledger untouched');
        assert.equal(has('other-key'), true);
        // Empty valid list prunes everything for that user, both prefixes.
        prunePortfolioSummarySnapshots('42', []);
        assert.equal(has('portfoliarr_ledger_v1:42:7'), false);
        assert.equal(has('portfoliarr_summary_v1:42:7'), false);
        assert.equal(has('portfoliarr_ledger_v1:7:7'), true);
        // Invalid args are no-ops.
        prunePortfolioSummarySnapshots(null, [7]);
        prunePortfolioSummarySnapshots('7', null);
        prunePortfolioSummarySnapshots('7', 'not-an-array');
        assert.equal(has('portfoliarr_ledger_v1:7:7'), true);
        assert.equal(has('portfoliarr_summary_v1:7:7'), true);
    """))


def test_helpers_fallback_when_storage_has_no_key_length():
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('const SUMMARY_SNAPSHOT_PREFIX');
const end = source.indexOf('function currentPortfolioId()', start);
assert(start >= 0 && end > start);
globalThis.window = {};
globalThis.document = {body: {dataset: {userId: '42'}}};
// Plain-object storage: no .key(), no numeric .length -> Object.keys path.
globalThis.localStorage = {
    'portfoliarr_summary_v1:42:7': 'x',
    'portfoliarr_ledger_v1:42:7': 'x',
    'portfoliarr_ledger_v1:42:99': 'x',
    'portfoliarr_ledger_v1:7:7': 'x',
    'other-key': 'y',
    removeItem(k) { delete this[k]; },
};
vm.runInThisContext(source.slice(start, end));
"""
    run_node(harness, wrap(r"""
        prunePortfolioSummarySnapshots('42', [7]);
        assert.equal('portfoliarr_ledger_v1:42:99' in localStorage, false, 'fallback prune removes stale ledger');
        assert.equal('portfoliarr_summary_v1:42:7' in localStorage, true);
        assert.equal('portfoliarr_ledger_v1:42:7' in localStorage, true);
        assert.equal('portfoliarr_ledger_v1:7:7' in localStorage, true, 'other user untouched');
        clearPortfolioSummarySnapshots();
        assert.equal('portfoliarr_ledger_v1:42:7' in localStorage, false, 'fallback clear removes ledger');
        assert.equal('portfoliarr_summary_v1:42:7' in localStorage, false);
        assert.equal(localStorage['other-key'], 'y');
    """))


def test_helpers_survive_unavailable_storage():
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('const SUMMARY_SNAPSHOT_PREFIX');
const end = source.indexOf('function currentPortfolioId()', start);
assert(start >= 0 && end > start);
globalThis.window = {};
globalThis.document = {body: {dataset: {userId: '42'}}};
globalThis.localStorage = {
    get key() { throw new Error('denied'); },
    get length() { throw new Error('denied'); },
    removeItem() { throw new Error('denied'); },
};
vm.runInThisContext(source.slice(start, end));
"""
    run_node(harness, wrap(r"""
        // Must be best-effort: no throw escapes any helper.
        clearPortfolioSummarySnapshots();
        removePortfolioSummarySnapshot('42', 7);
        prunePortfolioSummarySnapshots('42', [7]);
    """))


# ---------------------------------------------------------------------------
# Embedded boot prune (publishPortfolioList -> prune)
# ---------------------------------------------------------------------------

COMMON_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const start = source.indexOf('// A selection belongs to this browser');
const end = source.indexOf('// How long after a finger LIFTS', start);
assert(start >= 0 && end > start);
const requests = [], events = [];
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
let embeddedText = null;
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
"""


def test_embedded_boot_prunes_stale_ledger_snapshots():
    prelude = (
        "embeddedText = " + json.dumps('[{"id":7,"name":"Main"},{"id":2,"name":"Other"}]') + ";\n"
        "storageMap.set('activePortfolioId', '2');\n"
        "storageMap.set('portfoliarr_summary_v1:42:7', 'x');\n"
        "storageMap.set('portfoliarr_ledger_v1:42:7', 'x');\n"
        "storageMap.set('portfoliarr_ledger_v1:42:99', 'x');\n"
        "storageMap.set('portfoliarr_summary_v1:42:99', 'x');\n"
        "storageMap.set('portfoliarr_ledger_v1:7:99', 'x');\n"
    )
    run_node(COMMON_HARNESS, prelude + "boot();\n" + wrap(r"""
        assert.equal(requests.length, 0, 'embedded boot skips fetch');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:42:7'), true, 'valid ledger kept');
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), true, 'valid summary kept');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:42:99'), false, 'stale ledger pruned on boot');
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:99'), false, 'stale summary pruned on boot');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:7:99'), true, 'other user ledger untouched');
    """))


# ---------------------------------------------------------------------------
# 401 hook
# ---------------------------------------------------------------------------

def test_401_clears_ledger_and_summary_and_redirects():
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
globalThis.document = target({hidden: false, body: {dataset: {userId: '42'}},
    getElementById() { return null; },
    createElement() { return {}; }, dispatchEvent() {}});
globalThis.CustomEvent = class {};
vm.runInThisContext(source.slice(start, end));
async function flush() { for (let i = 0; i < 15; i++) await Promise.resolve(); }
"""
    run_node(harness, wrap(r"""
        await flush();
        assigned = null;
        storageMap.set('portfoliarr_summary_v1:42:7', 'x');
        storageMap.set('portfoliarr_ledger_v1:42:7', 'x');
        storageMap.set('portfoliarr_ledger_v1:7:3', 'x');
        storageMap.set('other-key', 'y');
        await window.fetch('/api/transactions');
        assert.equal(assigned, '/auth/login', '401 redirects to login');
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), false, '401 clears summary');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:42:7'), false, '401 clears ledger');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:7:3'), false, '401 clears all users ledger');
        assert.equal(storageMap.has('other-key'), true);
        // On /auth/* the hook stays inert: no redirect, no clear.
        storageMap.set('portfoliarr_ledger_v1:42:7', 'x');
        window.location.pathname = '/auth/login';
        assigned = null;
        await window.fetch('/api/transactions');
        assert.equal(assigned, null, 'auth page does not redirect to itself');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:42:7'), true, 'auth page does not clear');
    """))


# ---------------------------------------------------------------------------
# Logout submit (real helpers + real initProfileMenu slice)
# ---------------------------------------------------------------------------

def test_logout_submit_clears_ledger_and_summary():
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/static/js/common.js', 'utf8');
const hStart = source.indexOf('const SUMMARY_SNAPSHOT_PREFIX');
const hEnd = source.indexOf('function currentPortfolioId()', hStart);
const pStart = source.indexOf('(function initProfileMenu()');
assert(hStart >= 0 && hEnd > hStart && pStart > hEnd, 'slice markers');
function target(extra = {}) {
    return Object.assign({handlers: {}, addEventListener(name, fn) {
        (this.handlers[name] ||= []).push(fn);
    }}, extra);
}
const storageMap = new Map();
globalThis.localStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    key(i) { return [...storageMap.keys()][i] ?? null; },
    get length() { return storageMap.size; },
};
const logoutForm = target();
const dropdown = target({hidden: true, querySelector(sel) { return sel === 'form' ? logoutForm : null; },
    contains() { return false; },
    setAttribute() {}, focus() {}});
const profileBtn = target({setAttribute() {}, focus() {}});
globalThis.window = target({matchMedia: () => ({matches: false, addEventListener() {}})});
globalThis.document = target({hidden: false, body: {dataset: {userId: '42'}},
    documentElement: {classList: {toggle() {}}},
    getElementById(id) {
        if (id === 'profile-btn') return profileBtn;
        if (id === 'profile-dropdown') return dropdown;
        return null;
    }});
globalThis.CustomEvent = class {};
vm.runInThisContext(source.slice(hStart, hEnd));
vm.runInThisContext(source.slice(pStart));
"""
    run_node(harness, wrap(r"""
        storageMap.set('portfoliarr_summary_v1:42:7', 'x');
        storageMap.set('portfoliarr_ledger_v1:42:7', 'x');
        storageMap.set('portfoliarr_ledger_v1:7:7', 'x');
        storageMap.set('other-key', 'y');
        assert.equal((logoutForm.handlers.submit || []).length, 1, 'logout submit wired');
        for (const fn of logoutForm.handlers.submit) fn({});
        assert.equal(storageMap.has('portfoliarr_summary_v1:42:7'), false, 'logout clears summary');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:42:7'), false, 'logout clears ledger');
        assert.equal(storageMap.has('portfoliarr_ledger_v1:7:7'), false, 'logout clears all users ledger');
        assert.equal(storageMap.has('other-key'), true);
    """))


# ---------------------------------------------------------------------------
# Static / CSS checks
# ---------------------------------------------------------------------------

def test_ledger_prefix_declared_once_in_common():
    src = (ROOT / "static/js/common.js").read_text()
    assert src.count('const LEDGER_SNAPSHOT_PREFIX') == 1
    assert '"portfoliarr_ledger_v1:"' in src
    # Summary prefix declaration stays unique in common.js (existing guard
    # counts common+main together in test_phase4_frontend).
    assert src.count("const SUMMARY_SNAPSHOT_PREFIX") == 1


_LAYOUT_PROPS = (
    "margin", "padding", "border", "width", "height", "display",
    "font-size", "font-weight", "position", "top", "left", "right",
    "bottom", "gap", "flex", "grid",
)


def _css_blocks(css, selector_fragment):
    """Return list of declaration-block bodies whose selector mentions fragment."""
    bodies = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        if selector_fragment in m.group(1):
            bodies.append(m.group(2))
    return bodies


def test_stale_css_covers_ledger_card_and_closed_sales_total():
    css = (ROOT / "static/style.css").read_text()
    ledger = _css_blocks(css, ".ledger-card.portfolio-stale")
    closed = _css_blocks(css, ".closed-sales-total.portfolio-stale")
    assert ledger, ".ledger-card.portfolio-stale rule missing"
    assert closed, ".closed-sales-total.portfolio-stale rule missing"
    for body in ledger + closed:
        props = [d.split(":")[0].strip() for d in body.split(";") if ":" in d]
        for prop in props:
            assert not any(prop == p or prop.startswith(p + "-") or p == prop
                           for p in _LAYOUT_PROPS if p not in ("border",)), (
                f"stale rule must not shift layout via {prop!r}: {body!r}")
            # border-width/color would shift/change box; reject border* too.
            assert not prop.startswith("border"), f"stale border prop shifts box: {prop}"
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", body), (
            f"stale rule must be theme-token based, not hardcoded hex: {body!r}")
        assert "var(--text-secondary)" in body or "opacity" in body, (
            f"stale rule should mute via theme token or opacity: {body!r}")


def test_stale_css_mutes_ledger_numbers_in_both_themes():
    css = (ROOT / "static/style.css").read_text()
    # --text-secondary is redefined under .dark, so var()-based muting
    # follows both themes automatically.
    dark = re.search(r"\.dark\s*\{([^}]*)\}", css)
    assert dark and "--text-secondary:" in dark.group(1)
    light = re.search(r":root\s*\{([^}]*)\}", css)
    assert light and "--text-secondary:" in light.group(1)
    # The generic stale opacity must not be overridden away for ledger.
    generic = _css_blocks(css, ".portfolio-stale")
    assert any("opacity" in b for b in generic)
