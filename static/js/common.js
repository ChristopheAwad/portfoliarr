// common.js — code shared by EVERY page (dashboard + stock detail).
//
// This file is loaded by base.html BEFORE each page's own script, so
// everything defined here becomes a plain global the page scripts can
// use. It contains:
//   1. Formatting helpers (backend sends raw floats; formatting is
//      frontend-only — a permanent rule of this app)
//   2. paintChange — the signed "change pill" painter
//   3. The UI kit — SVG icons, promise-based modals (showConfirm /
//      showPrompt), and toasts: the styled replacements for the browser's
//      built-in prompt/confirm/alert dialogs
//   4. The navbar search dropdown (fetch -> JSON -> DOM, like everything
//      else here; knows nothing about yfinance, Flask, or Python)
//   5. The shared timeframe-chart factory (both pages' price charts)

// How often the page scripts re-fetch quotes, in milliseconds. Matches
// the backend's design: the 120s TTL means at most every other poll
// touches Yahoo.
const REFRESH_MS = 60000;

// ---------------------------------------------------------------------------
// AUTH REDIRECT — the ONE hook that notices "your session ended".
//
// When the server answers 401 (the auth gate's standard reply for /api/*
// requests), the SESSION is gone: logged out, expired (30-day cookie), or
// the account was deleted. Every page's polls and fetches must bring the
// browser back to /auth/login — otherwise every section just degrades to
// fetch errors and the person thinks the app is broken instead of
// signed out.
//
// ONE wrapper around window.fetch instead of per-callsite checks: every
// existing and future fetch inherits the redirect for free. The pathname
// guard matters because /auth/login itself NEVER sees a 401 (its form
// failures are 400 re-renders) — but if it someday did, redirecting a
// login page to itself would loop forever. The wrapper re-exports the
// same Response object, so no caller changes shape.
// ---------------------------------------------------------------------------
// Falls back to a no-op if perf.js ever fails to load, so page scripts can
// call perfMark() unconditionally.
window.perfMark = window.perfMark || function () {};

// Summary + ledger snapshots (main.js/ledger.js paint cached numbers from
// these before live data lands). Keys are `portfoliarr_summary_v1:<userId>:<pid>`
// and `portfoliarr_ledger_v1:<userId>:<pid>`; both prefixes share the
// clear/remove/prune lifecycle below (401 hook, logout, delete, boot prune).
const nativeFetch = window.fetch.bind(window);
window.fetch = async (...args) => {
    // perf.js (loaded before this file) times every request here; the
    // try/catch guarantees measurement can never break a fetch.
    const started = performance.now();
    const response = await nativeFetch(...args);
    try {
        if (window.PortfoliarrPerf) {
            window.PortfoliarrPerf.recordFetch(args[0], started, response);
        }
    } catch { /* measurement is best-effort */ }
    if (response.status === 401
        && !window.location.pathname.startsWith("/auth/")) {
        try { clearPortfolioSummarySnapshots(); } catch { /* best-effort */ }
        window.location.assign("/auth/login");
    }
    return response;
};

// A selection belongs to this browser, but portfolio data belongs to SQLite.
// Resolve the saved ID against the server's list before making scoped requests.
let activePortfolioId = null;
let knownPortfolios = [];
let portfoliosLoaded = false;
let portfolioGeneration = 0;
let portfolioListGeneration = 0;
let portfolioStartupFailed = false;
let portfolioRecoveryPending = null;
let latestPortfolioListPromise = null;
let finishPortfolioStartup = null;

// Summary + ledger snapshots (main.js paints header totals from these
// before the live summary lands; ledger.js paints group numbers from the
// ledger snapshot). Function declarations hoist, so the 401 fetch hook
// above can call clearPortfolioSummarySnapshots() at runtime.
const SUMMARY_SNAPSHOT_PREFIX = "portfoliarr_summary_v1:";
const LEDGER_SNAPSHOT_PREFIX = "portfoliarr_ledger_v1:";
const SNAPSHOT_PREFIXES = [SUMMARY_SNAPSHOT_PREFIX, LEDGER_SNAPSHOT_PREFIX];
function getCurrentUserId() {
    try {
        const value = document.body?.dataset?.userId;
        return value ? String(value) : null;
    } catch { return null; }
}
function snapshotKeys() {
    const keys = [];
    try {
        const storage = localStorage;
        if (!storage) return keys;
        const matches = (key) => SNAPSHOT_PREFIXES.some(
            (prefix) => key.startsWith(prefix));
        if (typeof storage.key === "function" && typeof storage.length === "number") {
            for (let i = 0; i < storage.length; i++) {
                const key = storage.key(i);
                if (key && matches(key)) keys.push(key);
            }
        } else {
            for (const key of Object.keys(storage)) {
                if (matches(key)) keys.push(key);
            }
        }
    } catch { /* storage unavailable — no snapshots to manage */ }
    return keys;
}
function removeSummarySnapshotKey(key) {
    try {
        if (typeof localStorage?.removeItem === "function") localStorage.removeItem(key);
    } catch { /* best-effort cleanup */ }
}
function clearPortfolioSummarySnapshots() {
    for (const key of snapshotKeys()) removeSummarySnapshotKey(key);
}
function removePortfolioSummarySnapshot(userId, portfolioId) {
    if (!userId || !portfolioId) return;
    for (const prefix of SNAPSHOT_PREFIXES) {
        removeSummarySnapshotKey(`${prefix}${userId}:${portfolioId}`);
    }
}
function prunePortfolioSummarySnapshots(userId, validPortfolioIds) {
    if (!userId || !Array.isArray(validPortfolioIds)) return;
    const valid = new Set(validPortfolioIds.map((id) => String(id)));
    for (const key of snapshotKeys()) {
        for (const prefix of SNAPSHOT_PREFIXES) {
            const userPrefix = `${prefix}${userId}:`;
            if (!key.startsWith(userPrefix)) continue;
            if (!valid.has(key.slice(userPrefix.length))) removeSummarySnapshotKey(key);
            break;
        }
    }
}
if (typeof window !== "undefined") {
    window.getCurrentUserId = getCurrentUserId;
    window.clearPortfolioSummarySnapshots = clearPortfolioSummarySnapshots;
    window.removePortfolioSummarySnapshot = removePortfolioSummarySnapshot;
    window.prunePortfolioSummarySnapshots = prunePortfolioSummarySnapshots;
    window.LEDGER_SNAPSHOT_PREFIX = LEDGER_SNAPSHOT_PREFIX;
    window.SUMMARY_SNAPSHOT_PREFIX = SUMMARY_SNAPSHOT_PREFIX;
}

function currentPortfolioId() { return activePortfolioId; }
function portfolioEpoch() { return portfolioGeneration; }
function currentPortfolioName() {
    return knownPortfolios.find((item) => item.id === activePortfolioId)?.name || "";
}
function portfolioQuery(separator = "?") {
    if (!activePortfolioId) throw new Error("Portfolio selection unavailable");
    return `${separator}portfolio_id=${activePortfolioId}`;
}
function paintPortfolioSelect() {
    const select = document.getElementById("portfolio-select");
    if (select) {
        select.replaceChildren(...knownPortfolios.map((portfolio) => {
            const option = document.createElement("option");
            option.value = portfolio.id;
            option.textContent = portfolio.name;
            return option;
        }));
        select.value = String(activePortfolioId);
        select.disabled = !activePortfolioId;
    }
    const destination = document.getElementById("portfolio-form-name");
    if (destination) destination.textContent = currentPortfolioName();
}
function setActivePortfolio(id) {
    if (!knownPortfolios.some((item) => item.id === id)) return;
    const previous = activePortfolioId;
    activePortfolioId = id;
    if (previous !== id) ++portfolioGeneration;
    localStorage.setItem("activePortfolioId", String(id));
    paintPortfolioSelect();
    if (previous !== null && previous !== id) {
        document.dispatchEvent(new CustomEvent("portfoliochange",
            { detail: { id, previous } }));
    }
}
function setPortfolioLoadStatus(message) {
    const status = document.getElementById("portfolio-load-status");
    const text = document.getElementById("portfolio-load-message");
    if (text) text.textContent = message;
    if (status) status.hidden = !message;
}

// Publish a validated portfolio list (from the network or the embedded
// boot script) into shared state and prune summary + ledger snapshots for
// portfolios that no longer exist. Returns the selected portfolio id.
function publishPortfolioList(list) {
    const recovering = portfolioStartupFailed && activePortfolioId === null;
    knownPortfolios = list;
    let saved = NaN;
    try { saved = Number(localStorage.getItem("activePortfolioId")); } catch { /* ignore */ }
    const wanted = list.some((item) => item.id === saved) ? saved : list[0].id;
    setActivePortfolio(wanted);
    portfoliosLoaded = true;
    portfolioStartupFailed = false;
    setPortfolioLoadStatus("");
    prunePortfolioSummarySnapshots(getCurrentUserId(),
        list.map((item) => item.id));
    document.dispatchEvent(new CustomEvent("portfoliolistchange"));
    if (recovering) {
        document.dispatchEvent(new CustomEvent("portfoliochange",
            { detail: { id: wanted, previous: null } }));
    }
    return wanted;
}

// This public read is always fresh: Preferences calls it after a write, so
// it must never join a request that could have started before that write.
function refreshPortfolioList() {
    const generation = ++portfolioListGeneration;
    const flight = loadPortfolioList(generation);
    latestPortfolioListPromise = flight;
    if (finishPortfolioStartup) {
        const finish = (result) => {
            if (generation !== portfolioListGeneration || !finishPortfolioStartup) return;
            const resolve = finishPortfolioStartup;
            finishPortfolioStartup = null;
            resolve(result);
        };
        flight.then(finish, () => finish(null));
    }
    // A fresh read during failed startup also serves as the recovery read.
    // Later forced reads replace its slot even if an older one never settles.
    if (portfolioRecoveryPending || (portfolioStartupFailed && !activePortfolioId)) {
        trackPortfolioRecovery(flight);
    }
    return flight;
}

// A stalled response or body must not keep startup (and Retry) pending forever.
const PORTFOLIO_LIST_TIMEOUT_MS = 10000;

async function loadPortfolioList(generation) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    let timer = null;
    let onAbort = null;
    let expired = false;
    let rejectDeadline;
    const deadline = new Promise((_, reject) => { rejectDeadline = reject; });
    const expire = () => {
        if (expired) return;
        expired = true;
        rejectDeadline(new Error("Portfolio list timeout"));
    };
    timer = setTimeout(() => {
        if (controller) controller.abort();
        expire();
    }, PORTFOLIO_LIST_TIMEOUT_MS);
    if (controller) {
        onAbort = expire;
        controller.signal.addEventListener("abort", onAbort);
    }
    try {
        const response = await Promise.race([
            fetch("/api/portfolios", controller ? { signal: controller.signal } : undefined),
            deadline,
        ]);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const list = await Promise.race([response.json(), deadline]);
        // A superseded boot read follows the newer read instead of resolving
        // readiness before any current list has been published.
        if (generation !== portfolioListGeneration) return latestPortfolioListPromise;
        if (!Array.isArray(list) || list.some((item) => !item ||
            !Number.isSafeInteger(item.id) || item.id <= 0 || typeof item.name !== "string")) {
            throw new Error("Invalid portfolio list");
        }
        if (!list.length) {
            const previous = activePortfolioId;
            knownPortfolios = [];
            if (previous !== null) ++portfolioGeneration;
            activePortfolioId = null;
            portfoliosLoaded = false;
            portfolioStartupFailed = true;
            paintPortfolioSelect();
            prunePortfolioSummarySnapshots(getCurrentUserId(), []);
            setPortfolioLoadStatus("No portfolios available.");
            document.dispatchEvent(new CustomEvent("portfoliolistchange"));
            if (previous !== null) {
                document.dispatchEvent(new CustomEvent("portfoliochange",
                    { detail: { id: null, previous } }));
            }
            return null;
        }
        return publishPortfolioList(list);
    } catch (error) {
        if (generation !== portfolioListGeneration) return latestPortfolioListPromise;
        if (!activePortfolioId) {
            portfolioStartupFailed = true;
            setPortfolioLoadStatus("Could not load portfolios. Try again.");
        }
        throw error;
    } finally {
        if (timer !== null) clearTimeout(timer);
        if (controller && onAbort) {
            controller.signal.removeEventListener("abort", onAbort);
        }
    }
}

// Only failed startup is retried here. Online, foreground and manual retries
// join one read; a direct post-write refresh above remains independent.
function trackPortfolioRecovery(flight) {
    const retry = document.getElementById("portfolio-load-retry");
    if (retry) retry.disabled = true;
    // The original caller owns error reporting. This tracking promise only
    // coordinates retry state and must settle on either success or failure.
    const pending = flight.catch(() => null);
    portfolioRecoveryPending = pending;
    pending.then(() => {
        if (portfolioRecoveryPending === pending) {
            portfolioRecoveryPending = null;
            if (retry) retry.disabled = false;
        }
    });
    return pending;
}

function retryInitialPortfolioList() {
    if (!portfolioStartupFailed || activePortfolioId) return portfolioRecoveryPending;
    if (portfolioRecoveryPending) return portfolioRecoveryPending;
    const flight = refreshPortfolioList();
    flight.catch((error) => {
        console.error("portfolio list failed", error);
    });
    return portfolioRecoveryPending;
}
document.getElementById("portfolio-select")?.addEventListener("change", (event) => {
    setActivePortfolio(Number(event.target.value));
});
document.getElementById("portfolio-load-retry")?.addEventListener("click", retryInitialPortfolioList);
window.addEventListener("online", retryInitialPortfolioList);
document.addEventListener("visibilitychange", () => {
    if (!document.hidden) retryInitialPortfolioList();
});
window.addEventListener("storage", (event) => {
    if (event.key === "portfolioRevision" || event.key === "activePortfolioId") {
        // Another tab can select a newly created portfolio before its revision
        // event arrives. Neither signal may reuse a pre-write list request.
        refreshPortfolioList().catch((error) => console.error("portfolio selection failed", error));
    }
});
const portfolioReady = new Promise((resolve) => { finishPortfolioStartup = resolve; });

// Synchronous embedded boot: base.html stamps the signed-in user's
// portfolios into #initial-portfolios so normal navigation skips the
// /api/portfolios round-trip entirely. Any doubt (absent element, empty
// text, invalid JSON, invalid shape) falls back to the network read.
function tryBootEmbeddedPortfolios() {
    let element = null;
    try { element = document.getElementById("initial-portfolios"); } catch { return false; }
    if (!element) return false;
    let parsed;
    try { parsed = JSON.parse(element.textContent || ""); } catch { return false; }
    if (!Array.isArray(parsed) || parsed.length === 0) return false;
    const valid = parsed.every((item) => item &&
        Number.isSafeInteger(item.id) && item.id > 0 &&
        typeof item.name === "string" && item.name.length > 0);
    if (!valid) return false;
    const wanted = publishPortfolioList(parsed);
    if (finishPortfolioStartup) {
        const resolve = finishPortfolioStartup;
        finishPortfolioStartup = null;
        resolve(wanted);
    }
    return true;
}
if (!tryBootEmbeddedPortfolios()) {
    refreshPortfolioList().catch((error) => {
        console.error("portfolio list failed", error);
    });
}

// How long after a finger LIFTS from the chart to keep treating mouse
// events as "ghosts" to swallow. The browser fires synthetic mouse events
// (mousemove, click, ...) at the spot where a touch ended; Chart.js sees
// the mousemove as a real hover and would resurrect the tooltip we just
// cleared on touchend. This window covers those ghosts across browsers
// and the Android WebView (iOS can delay them a few hundred ms). A real
// touch always passes through — touch events are never swallowed — so a
// fast second tap is unaffected. (See the touchGhostGuard plugin.)
const GHOST_EVENT_WINDOW_MS = 500;

// ---------------------------------------------------------------------------
// AUTO-REFRESH — the single shared heartbeat for every page.
//
// Every page that polls (dashboard, ledger, stock detail) used to call
// its own `setInterval(() => { ... }, REFRESH_MS)`. That worked on
// desktop but broke on Android:
//
//   1. Android throttles timers in background tabs / when the screen is
//      off (Doze). On return, stale data stays stale until the next tick
//      — up to 60 s of reading prices from an hour ago.
//
//   2. When the network drops (Wi-Fi sleep, cellular handoff, Doze cuts
//      connectivity), EVERY poll fails → a cascade of "Could not reach
//      the server" toasts that stack on top of each other.
//
//   3. When the user returns to the app, nothing triggers an immediate
//      refresh — the user sees stale data and has to wait or manually
//      pull-to-reload.
//
// setupAutoRefresh fixes all three by owning ONE interval per page and
// wiring the standard browser events that fire when the page becomes
// visible again or the network comes back. Page scripts pass their
// refresh callback and never touch setInterval directly.
//
// How it works:
//   - Starts the 60 s interval immediately.
//   - On `visibilitychange` → visible: clears + restarts the interval
//     (so the user never waits a full 60 s after returning) and fires
//     refreshFn right away.
//   - On `online` event (network recovered): fires refreshFn + shows a
//     "Back online" success toast so the user knows it worked.
//   - Pauses the interval while `document.hidden` is true — saves
//     battery and avoids the failure-toast storm during Doze.
//
// Both events fire in browsers AND Android WebView, so the same code
// serves the browser and the app.
// ---------------------------------------------------------------------------
function setupAutoRefresh(refreshFn) {
    // The live interval ID — null means "paused" (hidden or not started).
    let pollId = null;

    function start() {
        if (pollId !== null) return;           // already running
        pollId = setInterval(refreshFn, REFRESH_MS);
    }

    function stop() {
        if (pollId === null) return;           // already stopped
        clearInterval(pollId);
        pollId = null;
    }

    // --- Network reconnect ---
    // The `online` event fires on the window when the browser regains
    // connectivity (Wi-Fi restored, airplane mode off, Doze ends).
    // Fire immediately + toast so the user sees the recovery.
    window.addEventListener("online", () => {
        refreshFn();
        showToast("Back online", "success");
    });

    // --- Foreground refresh ---
    // The `visibilitychange` event fires on the document when the page
    // transitions between visible and hidden. When it becomes visible:
    //   1. Restart the interval (so the next tick is 60 s from NOW,
    //      not from whenever it was last fired in the background).
    //   2. Fire refreshFn immediately — the user sees fresh data the
    //      moment they look at the screen.
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            stop();                            // save battery
        } else {
            start();                           // restart interval
            refreshFn();                       // instant refresh
        }
    });

    // Kick off — the page's first data load is the caller's job (it
    // already happened before this runs); we just start the poll.
    start();
}

// ---------------------------------------------------------------------------
// FORMATTERS — the browser's built-in human formatting engine.
// 7711.759765625 -> "7,711.76". This is why the backend sends raw floats.
// ---------------------------------------------------------------------------

const priceFormatter = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
});
const numberFormatters = new Map([[2, priceFormatter]]);

function formatPrice(value) {
    return priceFormatter.format(value);
}

function makeNumberFormatter(maxDigits) {
    return new Intl.NumberFormat("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: maxDigits,
    });
}

// Grouped-thousands formatter with a flexible decimal cap. Unlike
// formatPrice (fixed at 2), maxDigits lets a qty column show fractional
// amounts ("0.0050" BTC) without trailing-zero spam on whole numbers.
function formatNumber(value, maxDigits = 2) {
    // Exotic option values still go through Intl on every call, preserving
    // its coercion and exception behavior. The app uses integer precisions.
    if (!Number.isInteger(maxDigits) || maxDigits < 2 || maxDigits > 20) {
        return makeNumberFormatter(maxDigits).format(value);
    }
    if (!numberFormatters.has(maxDigits)) {
        numberFormatters.set(maxDigits, makeNumberFormatter(maxDigits));
    }
    return numberFormatters.get(maxDigits).format(value);
}

// Signed money text: 12.3 -> "+12.30 CAD", -7.1 -> "-7.10 CAD".
// Gains are signed in the DATA; the sign character is presentation,
// so it belongs here (same rule as the chips' "+" prefix).
function formatSigned(value, currency) {
    const sign = value >= 0 ? "+" : "";
    return `${sign}${formatNumber(value)} ${currency}`;
}

// Paint one signed "change pill" beside a big price:
//   "+30.00 (+5.00%) Today"
// Same presentation rules as the ledger's signed cells: the sign lives in
// the DATA as a raw float, so adding the "+" character here is presentation.
// pct === null means "no meaningful base to divide by" (e.g. a fully-sold
// portfolio) — the amount still shows, only the % degrades away.
// When hideValue is true, the dollar amount is suppressed and only the
// percentage label is shown (e.g. "(+5.00%) Today") — used by the privacy
// toggle to hide absolute figures while keeping relative performance visible.
function paintChange(el, value, pct, label, hideValue) {
    const sign = value >= 0 ? "+" : "";
    if (hideValue && pct !== null) {
        el.textContent = `(${sign}${pct.toFixed(2)}%) ${label}`;
    } else if (hideValue) {
        // pct is null — nothing meaningful to show without the dollar amount
        el.textContent = "****";
    } else {
        el.textContent = pct === null
            ? `${sign}${formatNumber(value)} ${label}`
            : `${sign}${formatNumber(value)} (${sign}${pct.toFixed(2)}%) ${label}`;
    }
    // One call each: set green (pos) or red (neg), replacing the other.
    el.classList.toggle("pos", value >= 0);
    el.classList.toggle("neg", value < 0);
}

// ---------------------------------------------------------------------------
// UI KIT — the app's small presentation toolbox: SVG icons, promise-based
// dialogs, and toasts. These exist so no page ever falls back to the
// browser's built-in prompt/confirm/alert dialogs, which freeze the whole
// page while open, can't be styled, and would look alien next to everything
// else here. Same iron rule as everywhere else: everything is built with
// createElement/createElementNS + textContent, never innerHTML — titles and
// messages here come from OUR code, but one DOM habit everywhere is easier
// to trust than two.
// ---------------------------------------------------------------------------

// SVG's namespace URI. HTML elements live in the HTML namespace, but an
// <svg> and its children belong to SVG's own — createElementNS must be told
// which to use. A plain createElement("svg") creates an element the browser
// refuses to render as graphics (a boring "HTMLUnknownElement").
const SVG_NS = "http://www.w3.org/2000/svg";

// The icon library: each name maps to a STATIC list of child shapes
// (tag + attributes) drawn inside the 24×24 viewBox. Path data is written
// out literally and never assembled from runtime strings — the same
// "no string-built DOM" rule as everywhere else, applied to SVG, so no
// runtime value could ever bend an icon into something else. The shapes
// are feather-style outlines: stroke-drawn, unfilled, inheriting their
// color from the text around them via stroke="currentColor" (CSS colors an
// icon exactly like it colors a word).
const ICONS = {
    pencil: [
        { tag: "path",
          attrs: { d: "M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z" } },
    ],
    trash: [
        { tag: "polyline", attrs: { points: "3 6 5 6 21 6" } },
        { tag: "path",
          attrs: { d: "M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" } },
        { tag: "line", attrs: { x1: "10", y1: "11", x2: "10", y2: "17" } },
        { tag: "line", attrs: { x1: "14", y1: "11", x2: "14", y2: "17" } },
    ],
    x: [
        { tag: "line", attrs: { x1: "18", y1: "6", x2: "6", y2: "18" } },
        { tag: "line", attrs: { x1: "6", y1: "6", x2: "18", y2: "18" } },
    ],
    plus: [
        { tag: "line", attrs: { x1: "12", y1: "5", x2: "12", y2: "19" } },
        { tag: "line", attrs: { x1: "5", y1: "12", x2: "19", y2: "12" } },
    ],
    search: [
        { tag: "circle", attrs: { cx: "11", cy: "11", r: "8" } },
        { tag: "line", attrs: { x1: "21", y1: "21", x2: "16.65", y2: "16.65" } },
    ],
    // A chevron pointing RIGHT. CSS rotates the wrapper (e.g. the ledger's
    // .caret span) for the expanded state, so one shape serves both.
    caret: [
        { tag: "polyline", attrs: { points: "9 18 15 12 9 6" } },
    ],
    check: [
        { tag: "polyline", attrs: { points: "20 6 9 17 4 12" } },
    ],
    star: [
        { tag: "polygon",
          attrs: { points: "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" } },
    ],
};

// Build one icon as a live SVG element (never an HTML string). className
// is optional extra styling layered on top of the shared "icon" base
// class. aria-hidden marks the picture as decorative for screen readers —
// the buttons carrying these icons announce themselves via title/label.
function icon(name, className) {
    const svg = document.createElementNS(SVG_NS, "svg");
    for (const [attr, value] of Object.entries({
        viewBox: "0 0 24 24",
        fill: "none",
        stroke: "currentColor",
        "stroke-width": "2",
        "stroke-linecap": "round",
        "stroke-linejoin": "round",
        class: "icon" + (className ? " " + className : ""),
        "aria-hidden": "true",
    })) {
        svg.setAttribute(attr, value);
    }
    // Stamp in the shape list. An unknown name degrades to a valid empty
    // SVG rather than a crash — same forgiving-degradation spirit as "—".
    for (const { tag, attrs } of ICONS[name] || []) {
        const shape = document.createElementNS(SVG_NS, tag);
        for (const [attr, value] of Object.entries(attrs)) {
            shape.setAttribute(attr, value);
        }
        svg.append(shape);
    }
    return svg;
}

// The ONE modal builder both dialogs share — internal to this kit: page
// scripts call showConfirm/showPrompt below, and this function exists so
// the overlay/dialog/input/focus plumbing is written exactly once.
//
// It returns a PROMISE, and that is what makes the swap from the browser's
// dialogs possible at all: the built-ins BLOCK the script (which is also
// why they can't be styled), while a promise lets the caller `await` the
// answer and lets this code paint real DOM for the question meanwhile.
function openModal({ title, message, wantsInput, placeholder = "",
                     confirmLabel = "Confirm", cancelLabel = "Cancel",
                     danger = false, body = null, infoOnly = false }) {
    return new Promise((resolve) => {
        // Remember where focus was BEFORE we took over, so it can go back
        // when the modal closes (usually the very button that opened us).
        const previouslyFocused = document.activeElement;

        // --- Build the pieces (createElement only — no innerHTML) ---
        const overlay = document.createElement("div");
        overlay.className = "modal-overlay"; // the dimmed backdrop

        const dialog = document.createElement("div");
        dialog.className = "modal";
        // ARIA: announce this as a modal dialog labelled by its question,
        // so screen readers introduce it properly.
        dialog.setAttribute("role", "dialog");
        dialog.setAttribute("aria-modal", "true");
        dialog.setAttribute("aria-label", title);

        const titleEl = document.createElement("h3");
        titleEl.className = "modal-title";
        titleEl.textContent = title;

        // Info cards pass a prebuilt BODY element (callers build it with
        // createElement so tickers/reasons stay text-only); the classic
        // dialogs pass a plain message string instead.
        const messageEl = body || document.createElement("p");
        if (!body) {
            messageEl.className = "modal-message";
            messageEl.textContent = message;
        }

        // The prompt-only piece: a text field. Created only when asked
        // for, so a confirm dialog ships no stray input.
        let inputEl = null;
        if (wantsInput) {
            inputEl = document.createElement("input");
            inputEl.type = "text";
            inputEl.className = "modal-input";
            inputEl.placeholder = placeholder;
        }

        const actionsEl = document.createElement("div");
        actionsEl.className = "modal-actions";
        let cancelBtn = null;
        let confirmBtn = null;
        let closeBtn = null;
        if (infoOnly) {
            // Info card: one Close button, no question to answer.
            closeBtn = document.createElement("button");
            closeBtn.type = "button";
            closeBtn.className = "btn btn-primary";
            closeBtn.textContent = "Close";
            actionsEl.append(closeBtn);
        } else {
            cancelBtn = document.createElement("button");
            cancelBtn.type = "button"; // type="button": never a form submit
            cancelBtn.className = "btn btn-quiet";
            cancelBtn.textContent = cancelLabel;
            confirmBtn = document.createElement("button");
            confirmBtn.type = "button";
            // danger=true hands the confirm button the destructive styling.
            confirmBtn.className = danger ? "btn btn-danger" : "btn btn-primary";
            confirmBtn.textContent = confirmLabel;
            actionsEl.append(cancelBtn, confirmBtn);
        }

        dialog.append(titleEl, messageEl);
        if (inputEl) dialog.append(inputEl);
        dialog.append(actionsEl);
        overlay.append(dialog);
        document.body.append(overlay);

        // --- One exit for every path ---
        // Every way out (confirm, cancel, Escape, backdrop click) funnels
        // through finish(): it cleans up listeners and DOM, restores
        // focus, and only THEN resolves — so a caller can never observe a
        // half-torn-down modal. (Resolving twice is harmless — a promise
        // keeps its first answer — but cleanup only ever needs doing once.)
        // The two flavors cancel differently: a prompt resolves null (the
        // old browser prompt's cancel value), a confirm resolves false.
        const cancelResult = wantsInput ? null : false;

        function finish(result) {
            document.removeEventListener("keydown", onKeyDown);
            overlay.remove();
            // Hand focus back — without this, focus would fall onto <body>
            // and keyboard users would lose their place in the page.
            if (previouslyFocused && previouslyFocused.focus) {
                previouslyFocused.focus();
            }
            resolve(result);
        }

        // Escape cancels, and Tab is TRAPPED inside the dialog. The
        // listener sits on DOCUMENT while the modal is open — keydowns
        // land wherever focus is (often inside the input), and only
        // document-level listeners see them regardless.
        //
        // The Tab half is the focus trap: aria-modal announces this as a
        // modal to screen readers, but the page behind the overlay is NOT
        // focus-inert, so a plain Tab would happily walk focus out of the
        // dialog and into invisible background controls. When focus would
        // step past the dialog's last (or, with Shift+Tab, before its
        // first) control, it wraps to the other end instead; if focus
        // somehow ended up outside the dialog entirely, it's pulled back
        // to the first control. The focusable set is every link, button,
        // and input inside the dialog, in DOM order (body links first,
        // then the action buttons).
        const focusables = [...dialog.querySelectorAll(
            "a[href], button, input")];

        function onKeyDown(event) {
            if (event.key === "Escape") {
                finish(cancelResult);
                return;
            }
            if (event.key === "Tab") {
                const first = focusables[0];
                const last = focusables[focusables.length - 1];
                if (!dialog.contains(document.activeElement)) {
                    event.preventDefault();
                    first.focus();
                } else if (event.shiftKey
                           && document.activeElement === first) {
                    event.preventDefault();
                    last.focus();
                } else if (!event.shiftKey
                           && document.activeElement === last) {
                    event.preventDefault();
                    first.focus();
                }
            }
        }
        document.addEventListener("keydown", onKeyDown);

        // A click on the dimmed BACKDROP cancels — but only when it truly
        // landed on the overlay: event.target is the topmost element
        // clicked, so a click anywhere inside the dialog reports the
        // dialog (or a button), not the overlay, and is ignored here.
        overlay.addEventListener("click", (event) => {
            if (event.target === overlay) finish(cancelResult);
        });

        if (cancelBtn) {
            cancelBtn.addEventListener("click", () => finish(cancelResult));
        }
        if (closeBtn) {
            closeBtn.addEventListener("click", () => finish(true));
        }
        if (confirmBtn) confirmBtn.addEventListener("click", () => {
            // The RAW input value, on purpose: trimming and casing are the
            // CALLER's policy (each call site normalizes to its own rules),
            // so the kit collects text but never interprets it.
            finish(wantsInput ? inputEl.value : true);
        });

        // Prompt convenience: Enter inside the input means confirm — the
        // same reflex the old browser prompt trained into everyone.
        if (inputEl) {
            inputEl.addEventListener("keydown", (event) => {
                if (event.key === "Enter") {
                    event.preventDefault(); // no form here; Enter = confirm
                    confirmBtn?.click();
                }
            });
        }

        // Focus the first thing the user needs — the input for a prompt,
        // the confirm button for a confirm — AFTER the overlay is in the
        // DOM: an element that isn't rendered cannot take focus.
        (inputEl || confirmBtn || closeBtn).focus();
    });
}

// Ask a yes/no question. Resolves true (Confirm) or false (cancelled).
function showConfirm({ title, message, confirmLabel = "Confirm",
                       cancelLabel = "Cancel", danger = false } = {}) {
    return openModal({
        title, message, confirmLabel, cancelLabel, danger,
        wantsInput: false,
    });
}

// Ask for a line of text. Resolves the RAW typed string, or null when
// cancelled — the exact null contract the old browser prompt had, so the
// callers' `=== null` abort checks survive the swap unchanged.
function showPrompt({ title, message, placeholder = "",
                      confirmLabel = "Confirm", danger = false } = {}) {
    return openModal({
        title, message, placeholder, confirmLabel, danger,
        wantsInput: true,
    });
}

// An info card: title + a caller-built body element + one Close button.
// Resolves true on Close, false on Escape/backdrop (callers ignore the
// answer — the card is read-only).
function showInfo({ title, body } = {}) {
    return openModal({ title, body, infoOnly: true });
}

// ---------------------------------------------------------------------------
// TOASTS — the small transient notices (bottom-right, per the CSS) that
// replaced the browser alert(). Fire-and-forget by design: showToast
// returns nothing, toasts stack with any others, and each removes itself
// after ~4 seconds.
// ---------------------------------------------------------------------------

// The shared container, created lazily on first use and reused forever —
// a module-level "singleton" that costs nothing until the first toast.
let toastContainer = null;

function showToast(message, type = "error") {
    if (!toastContainer) {
        toastContainer = document.createElement("div");
        toastContainer.id = "toast-container";
        document.body.append(toastContainer);
    }
    const toast = document.createElement("div");
    // The type picks the palette: "error" (the default) or "success" — and
    // the matching ARIA role makes screen readers announce the notice,
    // which the old alert() did for free. role="alert" is assertive
    // (failures are time-sensitive and the toast only lives ~4s);
    // role="status" is polite for success receipts. Both fire on the
    // element's insertion into the live page, no extra wiring needed.
    toast.setAttribute("role", type === "success" ? "status" : "alert");
    toast.className = type === "success"
        ? "toast toast-success"
        : "toast toast-error";
    toast.textContent = message;
    toastContainer.append(toast); // CSS animates it in
    // Each toast removes ITSELF — the timeout is scoped to this one
    // element, so stacked toasts never cancel each other's timers.
    setTimeout(() => toast.remove(), 4000);
}

// ---------------------------------------------------------------------------
// SUGGESTION DROPDOWN — the shared ticker-autocomplete factory.
//
// The navbar search box and the ledger's Ticker field BOTH need the same
// thing: type -> debounced GET /api/search -> a clickable suggestion
// dropdown. This factory supplies it once; each call site passes its own
// input element, dropdown element, and an onPick callback that decides
// what "choosing a suggestion" means (the navbar navigates to the detail
// page; the ledger fills its ticker field).
//
// Flow: typing (debounced) -> GET /api/search?q=... -> one clickable row
// per hit -> click (or Enter) calls onPick(symbol). Rows are rebuilt on
// every search, so the click listener is DELEGATED to the dropdown
// container — the same survive-a-rebuild trick the watchlist and ledger
// use. The dropdown only ever shows while the input has text.
//
// createElement + textContent only: suggestion names come from Yahoo and
// echo the user's own query — innerHTML would let any of it execute as
// markup.
//
// Every call site gets its OWN debounce timer, stale-guard, and listeners
// in a closure — two fields on one page cannot interfere (the ledger page
// runs both the navbar and the Ticker field through this factory).
// ---------------------------------------------------------------------------

// Debounce — the concept: wait for the user to STOP typing before spending
// a network call. Every keypress resets the timer; only a pause of
// DEBOUNCE_MS actually fires the fetch. Typing "apple" costs one request,
// not five.
const DEBOUNCE_MS = 150;
const SEARCH_CACHE_TTL_MS = 5 * 60 * 1000;
const SEARCH_CACHE_MAX = 100;
const searchCache = new Map();

function getCachedSearch(query) {
    const key = query.toLowerCase();
    const entry = searchCache.get(key);
    if (!entry) return null;
    if (Date.now() - entry.cachedAt >= SEARCH_CACHE_TTL_MS) {
        searchCache.delete(key);
        return null;
    }
    return entry.results;
}

function setCachedSearch(query, results) {
    const key = query.toLowerCase();
    if (searchCache.has(key)) searchCache.delete(key);
    if (searchCache.size >= SEARCH_CACHE_MAX) {
        searchCache.delete(searchCache.keys().next().value);
    }
    searchCache.set(key, { results, cachedAt: Date.now() });
}

function loadInitialKnownTickers() {
    let el = null;
    try { el = document.getElementById("initial-known-tickers"); } catch { return []; }
    if (!el) return [];
    let parsed;
    try { parsed = JSON.parse(el.textContent || ""); } catch { return []; }
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item) => item && typeof item.symbol === "string" && item.symbol.trim());
}

function matchLocalTickers(query, candidates, limit = 8, excludeSymbol = null) {
    const needle = String(query || "").trim().toLowerCase();
    if (!needle || !Array.isArray(candidates) || candidates.length === 0) return [];
    const excluded = excludeSymbol ? String(excludeSymbol).toUpperCase() : null;
    const ranked = [];
    for (const item of candidates) {
        if (!item || typeof item !== "object") continue;
        const sym = String(item.symbol || "");
        if (!sym || (excluded && sym.toUpperCase() === excluded)) continue;
        const symLow = sym.toLowerCase();
        const nameLow = String(item.name || "").toLowerCase();
        let rank = null;
        if (symLow.startsWith(needle)) {
            rank = 0;
        } else if (symLow.includes(needle) || nameLow.startsWith(needle) || nameLow.includes(" " + needle)) {
            rank = 1;
        } else if (nameLow.includes(needle)) {
            rank = 2;
        }
        if (rank !== null) ranked.push({ rank, symLow, item });
    }
    ranked.sort((a, b) => a.rank - b.rank || a.symLow.localeCompare(b.symLow));
    return ranked.slice(0, limit).map((entry) => entry.item);
}

const knownTickers = loadInitialKnownTickers();

// Build one clickable suggestion row: symbol + name on the left, the
// security type and exchange on the right ("Equity · NASDAQ").
function buildSearchRow(result) {
    const row = document.createElement("div");
    row.className = "search-row";
    row.dataset.symbol = result.symbol; // the delegated click handler's hook

    const left = document.createElement("div");
    const symbolEl = document.createElement("strong");
    symbolEl.textContent = result.symbol;
    const nameEl = document.createElement("div");
    nameEl.className = "sub-text";
    // A missing name (Yahoo flake) degrades to blank, never an error.
    nameEl.textContent = result.name || "";
    left.append(symbolEl, nameEl);

    const right = document.createElement("span");
    right.className = "search-meta";
    // filter(Boolean) drops missing parts, so a hit with no exchange
    // renders "Equity" alone instead of "Equity · undefined".
    right.textContent =
        [result.type, result.exchange].filter(Boolean).join(" · ");

    row.append(left, right);
    return row;
}

// Fill a dropdown: one row per hit, plus (optionally) a status line
// ("No matches", "Search unavailable") that takes the dropdown's space so
// it never silently vanishes, plus an OPTIONAL heading label (e.g. the
// comparison picker's "Suggested" above its benchmark rows). The heading
// is built with createElement + textContent like every other piece of this
// dropdown — our code supplies the text, but one safe-DOM habit everywhere
// is easier to trust than two. Dropdown-agnostic: the container is a
// parameter, so the factory can serve the navbar, the ledger, and the
// comparison picker.
function renderSearchResults(resultsEl, results, message, heading) {
    resultsEl.textContent = "";
    if (heading) {
        const section = document.createElement("div");
        section.className = "search-section-label";
        section.textContent = heading;
        resultsEl.append(section);
    }
    if (message) {
        const note = document.createElement("div");
        note.className = "search-empty";
        note.textContent = message;
        resultsEl.append(note);
    }
    for (const result of results) {
        resultsEl.append(buildSearchRow(result));
    }
    resultsEl.hidden = false;
}

// Wire ONE suggestion dropdown to ONE input. The caller decides what a
// pick does via onPick(symbol). options:
//   scopeEl               — the element clicks are checked against before
//                           the dropdown closes; defaults to the input
//                           itself. The navbar passes its .search-container
//                           so clicks on the box's surroundings do not slam
//                           the dropdown shut.
//   pickTypedTextOnEnter  — true: Enter ALWAYS picks — the first
//                           suggestion, or the raw typed text when no
//                           suggestions have arrived (the navbar's old "go"
//                           reflex). false (default): Enter only intercepts
//                           while the dropdown is OPEN, so once it closes
//                           the browser's default runs — which, for an
//                           input inside a <form>, is submit. Each call
//                           site picks what fits its flow.
//   defaultResults        — optional rows to show whenever the field is
//                           FOCUSED AND EMPTY (the comparison picker offers
//                           benchmarks here). Defaults to none, so the
//                           navbar and ledger call sites behave exactly as
//                           before. Rows must match buildSearchRow's shape.
//   defaultHeading        — optional section label above defaultResults
//                           (e.g. "Suggested"). Ignored when no defaults
//                           are supplied.
function setupTickerSuggestions(inputEl, resultsEl, onPick, options = {}) {
    const scopeEl = options.scopeEl || inputEl;
    const pickTypedTextOnEnter = options.pickTypedTextOnEnter === true;
    const defaultResults = options.defaultResults || [];
    const defaultHeading = options.defaultHeading || null;
    const onRender = typeof options.onRender === "function" ? options.onRender : null;
    const localCandidates = options.localCandidates ?? (
        typeof knownTickers !== "undefined" ? knownTickers : []
    );
    const excludeSymbol = options.excludeSymbol || null;
    const cacheGet = typeof getCachedSearch === "function"
        ? getCachedSearch : () => null;
    const cacheSet = typeof setCachedSearch === "function"
        ? setCachedSearch : () => {};
    const findLocal = typeof matchLocalTickers === "function"
        ? matchLocalTickers : () => [];

    // Per-instance debounce timer — two dropdowns on one page cannot reset
    // each other's pending searches.
    let searchTimer = null;
    let activeController = null;

    function abortActiveSearch() {
        if (activeController) {
            activeController.abort();
            activeController = null;
        }
    }

    function hide() {
        clearTimeout(searchTimer);
        abortActiveSearch();
        resultsEl.hidden = true;
        resultsEl.textContent = "";
    }

    // Paint the local recommendation rows. Returns false when no defaults
    // were supplied, so callers fall back to the old hide() behavior.
    function showDefaults() {
        if (defaultResults.length === 0) return false;
        renderSearchResults(resultsEl, defaultResults, null, defaultHeading);
        if (onRender) onRender(resultsEl);
        return true;
    }

    // One search cycle: HTTP GET -> check status -> parse JSON -> paint.
    async function runSearch(query) {
        abortActiveSearch();
        const controller = typeof AbortController === "function"
            ? new AbortController() : null;
        activeController = controller;
        try {
            // encodeURIComponent: queries are user text and may contain
            // URL-hostile characters ("&", "#", spaces).
            const response = await fetch(
                `/api/search?q=${encodeURIComponent(query)}`,
                controller ? { signal: controller.signal } : undefined
            );
            // fetch does NOT throw on 4xx/5xx — only on network failure.
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const payload = await response.json();
            if (activeController === controller) activeController = null;

            // Stale-guard: while this request was in flight the user may
            // have kept typing, and a SLOWER EARLIER request can land
            // after a newer one. Only paint if this answer is still about
            // what the box shows NOW — otherwise drop it (the newer
            // runSearch will paint).
            if (inputEl.value.trim() !== query) return;

            if (!payload || !Array.isArray(payload.results)) {
                throw new Error("Invalid search payload");
            }
            cacheSet(query, payload.results);
            renderSearchResults(
                resultsEl,
                payload.results,
                payload.results.length === 0 ? "No matches" : null
            );
            if (onRender) onRender(resultsEl);
        } catch (err) {
            if (activeController === controller) activeController = null;
            if (err && err.name === "AbortError") return;
            console.error("search failed:", err);
            if (inputEl.value.trim() === query) {
                const localHits = findLocal(
                    query, localCandidates, 8, excludeSymbol
                );
                if (localHits.length > 0) {
                    renderSearchResults(
                        resultsEl,
                        localHits,
                        "Showing your tickers — live search unavailable"
                    );
                    if (onRender) onRender(resultsEl);
                } else {
                    renderSearchResults(resultsEl, [], "Search unavailable");
                }
            }
        }
    }

    inputEl.addEventListener("input", () => {
        const query = inputEl.value.trim();
        clearTimeout(searchTimer); // reset the debounce window
        abortActiveSearch();
        if (!query) {
            // The field went empty while focused: show local defaults when
            // the caller supplied them (the comparison picker), otherwise
            // close like the navbar/ledger always did.
            if (!showDefaults()) hide();
            return;
        }
        const cached = cacheGet(query);
        if (cached !== null) {
            renderSearchResults(
                resultsEl,
                cached,
                cached.length === 0 ? "No matches" : null
            );
            if (onRender) onRender(resultsEl);
            return;
        }
        const localHits = findLocal(
            query, localCandidates, 8, excludeSymbol
        );
        if (localHits.length > 0) {
            renderSearchResults(resultsEl, localHits, null, "Your tickers");
            if (onRender) onRender(resultsEl);
        }
        searchTimer = setTimeout(() => runSearch(query), DEBOUNCE_MS);
    });

    // Focusing an EMPTY field reveals local defaults before the user types
    // anything; a field that already has text keeps showing its search.
    inputEl.addEventListener("focus", () => {
        if (inputEl.value.trim() === "") showDefaults();
    });

    // One keydown handler, two keys that mean "stop browsing suggestions":
    //   Escape — just close the dropdown.
    //   Enter  — pick: the FIRST suggestion shown (or, for call sites that
    //            opt in, the raw typed text). A suggestion-less dropdown
    //            ("No matches") falls through to the browser default
    //            instead. preventDefault whenever we intercept: picking is
    //            "mid-thought" — a form must not submit under it. The
    //            ledger's Ticker field lives inside the tx-form; without
    //            this, Enter would log a transaction carrying the
    //            half-typed ticker the user was still correcting.
    inputEl.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
            hide();
            return;
        }
        if (event.key === "Enter") {
            const dropdownOpen = !resultsEl.hidden;
            const first = resultsEl.querySelector(".search-row");
            // Intercept only when a pick is actually meaningful: while the
            // dropdown shows a SUGGESTION, or always when the caller opted
            // in. With neither — including a "No matches" dropdown, which
            // has nothing to pick — let the browser's default run: for an
            // input in a form that default is submit.
            if ((!dropdownOpen || !first) && !pickTypedTextOnEnter) return;
            const symbol = first ? first.dataset.symbol : inputEl.value.trim();
            if (!symbol) return;
            event.preventDefault();
            hide();
            onPick(symbol);
        }
    });

    // Clicking a suggestion picks it. Delegated on the dropdown container:
    // the rows are rebuilt on every search, so listeners attached to the
    // rows themselves would die with each rebuild — delegation survives it.
    resultsEl.addEventListener("click", (event) => {
        if (event.target.closest(".search-watch-btn")) return;
        const row = event.target.closest(".search-row");
        if (!row) return; // click landed on the padding or a message row
        hide();
        onPick(row.dataset.symbol);
    });

    // Click anywhere OUTSIDE the field closes the dropdown (a new
    // keystroke in the input opens it again).
    document.addEventListener("click", (event) => {
        if (scopeEl.contains(event.target)
            || resultsEl.contains(event.target)) {
            return;
        }
        hide();
    });
}

// The comparison picker shared by the dashboard and stock page. It reuses
// the suggestion factory above: focusing the search field reveals benchmark
// recommendations, typing swaps them for /api/search results, and every
// selection becomes a removable chip. Its selection is PAGE-LOCAL: it starts
// empty on every navigation/reload and dies with the page, so a comparison
// can never leak a ghost overlay onto a later page view. It enforces the
// backend's three-line limit before a request is made.
const COMPARE_MAX = 3;

// The three benchmark recommendations offered inside the comparison search
// dropdown. Raw Yahoo symbols pair with friendly `name` labels; `type` fills
// the normal search-row meta text ("Index"). The stock detail page filters
// out its own symbol before wiring these in.
const COMPARE_RECOMMENDATIONS = [
    { symbol: "^GSPC", name: "S&P 500", type: "Index" },
    { symbol: "^IXIC", name: "Nasdaq", type: "Index" },
    { symbol: "^GSPTSE", name: "TSX", type: "Index" },
];

function setupComparePicker({
    inputEl, resultsEl, chipsEl,
    primarySymbol = null, onChange,
}) {
    if (!inputEl || !resultsEl || !chipsEl) return null;

    let symbols = [];

    function getSymbols() {
        return symbols.slice();
    }

    function renderChips() {
        chipsEl.textContent = "";
        for (const symbol of symbols) {
            const chip = document.createElement("span");
            chip.className = "compare-chip";
            chip.dataset.symbol = symbol;

            const rec = COMPARE_RECOMMENDATIONS.find(
                (item) => item.symbol === symbol,
            );
            // One friendly display name feeds both the visible chip label
            // and the remove button's accessible name, so the button never
            // reads "Remove ^GSPC comparison" beside a chip that says
            // "S&P 500".
            const displayName = rec ? rec.name : symbol;

            const label = document.createElement("span");
            label.textContent = displayName;

            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "compare-chip-remove";
            remove.setAttribute(
                "aria-label",
                `Remove ${displayName} comparison`,
            );
            remove.append(icon("x"));
            remove.addEventListener("click", () => removeSymbol(symbol));
            chip.append(label, remove);
            chipsEl.append(chip);
        }
        // An empty selection list hides the chip row entirely.
        chipsEl.hidden = symbols.length === 0;
    }

    function notify() {
        renderChips();
        if (onChange) onChange(getSymbols());
    }

    function addSymbol(raw) {
        const symbol = String(raw || "").trim().toUpperCase();
        if (!symbol) return;
        if (symbol === primarySymbol) {
            showToast("That symbol is already the chart", "error");
            return;
        }
        if (symbols.includes(symbol)) return;
        if (symbols.length >= COMPARE_MAX) {
            showToast(`Up to ${COMPARE_MAX} comparisons`, "error");
            return;
        }
        symbols.push(symbol);
        notify();
    }

    function removeSymbol(symbol) {
        const next = symbols.filter((item) => item !== symbol);
        if (next.length === symbols.length) return;
        symbols = next;
        notify();
    }

    function clearSymbols({ notifyChange = true } = {}) {
        if (symbols.length === 0) return;
        symbols = [];
        renderChips();
        if (notifyChange && onChange) onChange(getSymbols());
    }

    // Browser Back/Forward Cache can restore the whole page — including this
    // picker's in-memory symbols — WITHOUT re-running load handlers. A fresh
    // landing would then revive a stale comparison, so wipe the list on
    // restoration. onChange -> chart reload() therefore re-fetches without a
    // benchmark query parameter.
    window.addEventListener("pageshow", (event) => {
        if (!event.persisted) return;
        clearSymbols();
    });

    // Benchmarks are local suggestions inside the existing dropdown: the
    // primary symbol is never recommendable on its own detail page (typed
    // results still hit addSymbol's rejection as a backstop).
    const defaults = COMPARE_RECOMMENDATIONS.filter(
        (item) => item.symbol !== primarySymbol,
    );

    setupTickerSuggestions(inputEl, resultsEl, (symbol) => {
        addSymbol(symbol);
        inputEl.value = "";
    }, {
        scopeEl: inputEl,
        defaultResults: defaults,
        defaultHeading: "Suggested",
        excludeSymbol: primarySymbol,
    });

    renderChips();
    return { getSymbols, addSymbol, removeSymbol, clearSymbols };
}

// The navbar's search box is the original call site: typing shows
// suggestions, picking navigates to the stock detail page. Enter always
// means "go" here (the same reflex the box had before this factory
// existed): the first suggestion, or the raw typed text as a symbol — the
// detail page shows an honest "Unknown symbol" if Yahoo doesn't know it.
let navbarSearchDecorator = null;
function setNavbarSearchDecorator(fn) {
    navbarSearchDecorator = typeof fn === "function" ? fn : null;
    const resultsEl = document.getElementById("search-results");
    if (navbarSearchDecorator && resultsEl && !resultsEl.hidden) {
        navbarSearchDecorator(resultsEl);
    }
}
setupTickerSuggestions(
    document.getElementById("ticker-search"),
    document.getElementById("search-results"),
    (symbol) => {
        // encodeURIComponent: symbols can contain URL-hostile characters
        // ("^GSPC", "BRK.B") — encode the PATH segment, never the whole
        // URL.
        window.location.href = `/stock/${encodeURIComponent(symbol)}`;
    },
    { scopeEl: document.querySelector(".search-container"),
      pickTypedTextOnEnter: true,
      onRender: (el) => { if (navbarSearchDecorator) navbarSearchDecorator(el); } }
);

// ---------------------------------------------------------------------------
// SHARED CHART FACTORY — the timeframe chart both pages plot.
//
// The dashboard and the stock detail page draw the SAME picture: a line
// over time, a 1D–MAX button bar, data fetched once per button click (not
// polled — history doesn't change on a 60s cadence, and re-fetching it
// would hammer Yahoo). Only the data's SOURCE differs, so that's the one
// thing the caller passes in: setupTimeframeChart({canvas, buttonBar,
// datasetLabel, endpoint, defaultPeriod}) builds the Chart.js line, wires
// the buttons, and hands back { chart, refresh }.
//
// The LOOK is the Google Finance signature: straight segments (no curve),
// no dots except under the cursor, a gradient fading out below the line,
// and — the part the eye reads first — the line is GREEN when the plotted
// period gained and RED when it lost, matching the change pills' palette.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// CHART COLORS — read from CSS custom properties so they follow the theme.
//
// Canvas code can't use var(--green-pos) directly, so we read the computed
// value at call time. getComputedStyle(document.documentElement) gives us
// the live value from whichever theme (.dark or light) is active.
// ---------------------------------------------------------------------------
function hexToRgba(hex, alpha) {
    // Strip # and parse RGB components from a 6-digit hex string.
    const h = hex.replace("#", "");
    const r = parseInt(h.substring(0, 2), 16);
    const g = parseInt(h.substring(2, 4), 16);
    const b = parseInt(h.substring(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function getChartColors() {
    const style = getComputedStyle(document.documentElement);
    const up = style.getPropertyValue("--green-pos").trim();
    const down = style.getPropertyValue("--red-neg").trim();
    return {
        up:   { line: up, fill: hexToRgba(up, 0.12) },
        down: { line: down, fill: hexToRgba(down, 0.10) },
    };
}

// Keep a live reference so chart updates can swap colors without
// re-reading CSS on every frame. refresh() updates this when data lands.
let CHART_COLORS = getChartColors();

// The ALLOCATION DONUT's categorical palette. Unlike CHART_COLORS (a live
// reference, because lots of code reads it between repaints), this is a
// FUNCTION the donut calls at build time — theme flips rebuild the donut
// through the same "themechange" listener that rebuilds the line chart,
// so there is no second piece of state to keep in sync and no way for a
// stale light-mode wedge to survive into dark mode.
//
// The sets are drawn from the "printed money" identity: light mode wears
// the engraved-ink family (navy, spruce, ochre, oxblood...), dark mode
// lifts each hue so it reads against slate. Ten slots = ten holdings get
// unique wedges; beyond that Chart.js wraps around (the legend's order
// still disambiguates), which is an acceptable horizon for a personal
// portfolio.
function getAllocationColors() {
    const dark = document.documentElement.classList.contains("dark");
    return dark
        ? ["#d0a959", "#34d399", "#e2984f", "#a78bfa", "#67c3d8",
           "#e28aa0", "#a3c98a", "#9fb0c7", "#f0916f", "#8ea8e8"]
        : ["#1c3a5e", "#047857", "#b45309", "#6d28d9", "#0e7490",
           "#9f1239", "#4d7c0f", "#374151", "#c2410c", "#4338ca"];
}

// Three categorical colors for the maximum three comparison overlays.
// These deliberately avoid the primary line's green/red direction colors.
function getCompareColors() {
    const dark = document.documentElement.classList.contains("dark");
    return dark
        ? ["#67c3d8", "#d0a959", "#a78bfa"]
        : ["#0e7490", "#b45309", "#6d28d9"];
}

// The hover CROSSHAIR: a thin vertical line through whatever point the
// tooltip is showing, drawn the full height of the plot. A Chart.js plugin
// is just an object with an id and hook functions the chart calls during
// its draw cycle — afterDatasetsDraw runs after the line is painted (so
// the crosshair sits on top of it) but before the tooltip. Passed only to
// this factory's charts, so nothing else on any page is affected.
const crosshairPlugin = {
    id: "crosshair",
    afterDatasetsDraw(chart) {
        // Hide the crosshair while the ruler is moving or pinned; otherwise
        // its vertical line would compete with the measurement guides.
        if (chart._priceDiffMeasuring || chart._priceDiffPinned) return;
        const active = chart.tooltip?.getActiveElements();
        if (!active || active.length === 0) return;
        const x = active[0].element.x;
        const { top, bottom } = chart.chartArea;
        const ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x, top);
        ctx.lineTo(x, bottom);
        // Read --border-color from CSS so the crosshair follows the theme.
        ctx.strokeStyle = getComputedStyle(document.documentElement)
            .getPropertyValue("--border-color").trim();
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.restore();
    },
};

// ---------------------------------------------------------------------------
// X-AXIS LABELS — short, sparse, and placed by US.
//
// The backend's history replies label each bar with a plain string in
// one of three fixed shapes (PERIOD_MAP's "label" format, market_data.py):
//   1D   -> "2026-09-04 09:30"  date + time (one trading day)
//   5D   -> "2026-09-04 14:30"  date + time (one day carries many bars)
//   rest -> "2026-09-04"        date (one bar per day)
// Painted verbatim, those strings crowd the axis — eight 16-character
// labels is noise, not information. So the axis text is REFORMATTED at
// display time here. The raw labels themselves are never touched: they
// are load-bearing backend-side (merge keys for the portfolio series,
// lexicographic sort keys, transaction-date comparisons) — the app's
// "backend sends data, the browser formats" rule applied to ticks.
//
// The format is keyed on the DATA, not on which button was clicked:
//   - a window spanning 3+ calendar years shows only the YEAR ("2022") at
//     the first bar of each year. 5Y's weekly and MAX's monthly bars cannot
//     land on Jan 1, so a boundary is the first trading bar of the new year
//     — a few days late by design. The partial first year is unlabeled, and
//     the tooltip still has the exact day (5Y/MAX always);
//   - a window spanning exactly 2 calendar years shows "Sep 2025" — the
//     month is the natural unit at that zoom (1Y always; 3M/6M/1M flip
//     across New Year);
//   - a window inside one calendar year shows "Sep 4";
//   - an intraday series with SEVERAL dates shows the DATE at each day's
//     FIRST bar only ("Sep 3", "Sep 4") — the Google Finance 5D look (5D,
//     or a 1D union across markets); across New Year it still reads
//     "Dec 30, Jan 2" with no year needed;
//   - an intraday series inside ONE date (1D) shows its clock times.
// ---------------------------------------------------------------------------

// Month number -> abbreviation. Our ISO labels carry months as "01".."12"
// but humans read "Sep". (+n on the parsed slice turns "09" into 9 here.)
const MONTHS = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

// How many labels the x-axis paints, at most — scaled by the chart's
// pixel width so narrow mobile screens don't crowd. Desktop keeps 6;
// phones shrink to 3–4. Fewer than the old maxTicksLimit: 8 — real
// stock charts show a handful of sparse ticks, not a ruler.
const X_TICK_TARGET_DEFAULT = 6;
function tickTargetForWidth(width) {
    if (width <= 380) return 3;
    if (width <= 500) return 4;
    if (width <= 700) return 5;
    return X_TICK_TARGET_DEFAULT;
}

// The two parseable shapes above, as anchored regexes. exec() hands
// back capture groups to parse with; a label matching NEITHER (anything
// malformed) parses to null and falls through to pass-through. Anchored ($ at the end) so a weird label can't
// partially match and get mangled — it passes through raw.
const DATETIME_RE = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})$/;
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

// The regexes only check the SHAPE. Month 13 and day 40 have the right
// digits but are not real calendar parts, and MONTHS[12] would print
// "undefined". Such labels parse to null and take the raw-passthrough
// path, the same forgiving treatment as any other malformed text.
function validDateParts(mo, d) {
    return mo >= 1 && mo <= 12 && d >= 1 && d <= 31;
}

// One parsed date-ish label -> short text. The numeric month/day also
// strip the ISO leading zero ("Sep 04" would read wrong).
function monthDay(p) {
    return `${MONTHS[p.mo - 1]} ${p.d}`;
}

function monthYear(p) {
    return `${MONTHS[p.mo - 1]} ${p.y}`;
}

// One raw backend bar label -> the app's human date text. This is the
// SINGLE formatter for hover tooltips and the measurement ruler, so the two
// cannot drift: daily bars omit the year inside one calendar year and add
// it when the series spans years; intraday bars always show the time.
// Anything malformed passes through raw, matching the axis fallback.
function formatBarDate(raw, spansYears) {
    let m = DATETIME_RE.exec(raw);
    if (m) {
        const p = { y: +m[1], mo: +m[2], d: +m[3] };
        if (!validDateParts(p.mo, p.d)) return raw;
        return `${monthDay(p)}, ${m[4]}:${m[5]}`;
    }
    m = DATE_RE.exec(raw);
    if (m) {
        const p = { y: +m[1], mo: +m[2], d: +m[3] };
        if (!validDateParts(p.mo, p.d)) return raw;
        return spansYears ? `${monthDay(p)}, ${p.y}` : monthDay(p);
    }
    return raw;
}

// Does a daily series cross a calendar year? Only DATE_RE labels count:
// intraday labels never gain a year, so a 5D window across New Year must
// stay year-free. Null/junk labels are skipped instead of breaking the scan.
function labelsSpanYears(labels) {
    const isDate = (label) =>
        typeof label === "string" && DATE_RE.test(label)
        && validDateParts(+label.slice(5, 7), +label.slice(8, 10));
    const first = labels.find(isDate);
    const last = labels.findLast(isDate);
    return Boolean(first && last && first.slice(0, 4) !== last.slice(0, 4));
}

// A measurement is a comparison, not a direction: the earlier point comes
// first no matter which way the user dragged or which finger landed first.
// Equal indices keep their original order.
function orderMeasurementPoints(a, b) {
    return a.dataIndex <= b.dataIndex ? [a, b] : [b, a];
}

// Which bar indices get text when spreading `count` bars over the tick
// target? Even stride from index 0, then the LAST index forced in — but
// only when it sits at least half a stride away from the previous pick,
// so "the freshest point" (what 1D's last time tells you) never crowds
// the tick before it.
function stridedIndices(count, target) {
    const stride = Math.max(1, Math.ceil(count / target));
    const picks = [];
    for (let i = 0; i < count; i += stride) {
        picks.push(i);
    }
    const lastPick = picks[picks.length - 1];
    if (lastPick !== count - 1
        && (count - 1) - lastPick >= Math.ceil(stride / 2)) {
        picks.push(count - 1);
    }
    return picks;
}

// Multi-year windows (5Y/MAX) label YEARS, not months. A boundary is the
// first bar after the year changes; index 0 is never one, because a 5Y
// window starts mid-year and its partial first year is not worth a tick.
// Null/malformed entries are skipped and compared against the nearest
// prior parseable one, so a data gap cannot throw or invent a boundary.
function yearBoundaryIndices(parsed) {
    const boundaries = [];
    let prev = null;
    for (let i = 0; i < parsed.length; i++) {
        const p = parsed[i];
        if (!p) continue;
        if (prev && p.y !== prev.y) boundaries.push(i);
        prev = p;
    }
    return boundaries;
}

// Spread the year boundaries over the tick target. Unlike stridedIndices
// (oldest-anchored), this walks BACKWARD from the newest boundary: on a
// phone the current year must stay visible, and dropping it to keep 2019
// would be the wrong trade. Deliberately not unified with stridedIndices.
// A 5Y window has only five or six boundaries; the caller raises the
// target so those are never thinned (a missing year reads as a data gap).
function yearTickIndices(boundaries, target) {
    if (!boundaries.length) return [];
    const step = Math.max(1, Math.ceil(boundaries.length / target));
    const picks = [];
    for (let k = boundaries.length - 1; k >= 0; k -= step) {
        picks.unshift(boundaries[k]);
    }
    return picks;
}

// Build the axis-text plan: one entry per label, "" meaning "paint
// nothing on this bar". PURE — it reads only the labels array, which is
// what lets the chart factory rebuild the plan before every redraw and
// keeps the formatting testable in isolation. A series' labels are
// homogeneous by construction (one PERIOD_MAP format per request), but
// dispatch is defensive: anything unparseable passes through raw rather
// than crashing the chart (same forgiving spirit as the "—" path).
// `target` = max labels to paint (from tickTargetForWidth).
function buildXTickLabels(labels, target = X_TICK_TARGET_DEFAULT) {
    // Parse every label ONCE. Date-ish shapes keep their parts as
    // numbers plus a kind ("datetime" covers 1D/5D/1M, "date" is
    // daily); unparseable labels parse to null.
    const parsed = labels.map((label) => {
        let m = DATETIME_RE.exec(label);
        if (m) {
            const mo = +m[2];
            const d = +m[3];
            return validDateParts(mo, d)
                ? { kind: "datetime", y: +m[1], mo, d } : null;
        }
        m = DATE_RE.exec(label);
        if (m) {
            const mo = +m[2];
            const d = +m[3];
            return validDateParts(mo, d)
                ? { kind: "date", y: +m[1], mo, d } : null;
        }
        return null;
    });

    // The year-span flags: first/last PARSEABLE labels decide the format —
    // no per-button special cases.
    //   spansYears -> month + year ("Sep 2025") for 1Y and cross-year shorts.
    //   yearSpan >= 2 -> bare years ("2022") for 5Y/MAX. Exactly two
    //   calendar years (diff 1) stays on month + year.
    const firstYear = parsed.find(Boolean)?.y;
    const lastYear = parsed.findLast(Boolean)?.y;
    const spansYears = firstYear !== undefined && lastYear !== undefined
        && firstYear !== lastYear;
    const yearSpan = firstYear !== undefined && lastYear !== undefined
        ? lastYear - firstYear : 0;

    // Date-time series (1D 5-minute, 5D 30-minute, 1M hourly bars). All
    // carry a date. A SINGLE date (1D) is a clock-face series: show times.
    // MULTIPLE dates (5D, or a 1D union across markets) label each day
    // boundary so the day — not the minute — is the story.
    if (parsed[0]?.kind === "datetime") {
        const axisText = labels.map(() => "");
        const first = parsed.find(Boolean);
        const singleDate = first && parsed.every((p) =>
            p && p.y === first.y && p.mo === first.mo && p.d === first.d);
        if (singleDate) {
            for (const i of stridedIndices(parsed.length, target)) {
                if (!parsed[i]) continue;
                axisText[i] = labels[i].slice(11, 16);  // "YYYY-MM-DD HH:MM"
            }
            return axisText;
        }
        const boundaries = [];
        let prev = null;
        for (let i = 0; i < parsed.length; i++) {
            const p = parsed[i];
            if (!p) continue;
            if (!prev || prev.y !== p.y || prev.mo !== p.mo
                || prev.d !== p.d) {
                boundaries.push(i);
            }
            prev = p;
        }
        // Five trading days give ~5 boundaries — under the target, so
        // this thinning is purely defensive: if the shape ever yields
        // more boundaries than the target, stride the boundary LIST.
        const shown = boundaries.length > target
            ? boundaries.filter((unused, k) =>
                  k % Math.ceil(boundaries.length / target) === 0)
            : boundaries;
        for (const i of shown) axisText[i] = monthDay(parsed[i]);
        return axisText;
    }

    // Daily bars (one per day): multi-year -> bare years at year
    // boundaries; otherwise sparse stride, "Sep 4" or "Sep 2025".
    if (parsed[0]?.kind === "date") {
        const axisText = labels.map(() => "");
        if (yearSpan >= 2) {
            // Bare years are short, and 5Y must not skip one: keep at
            // least six year slots even when the width target is 3.
            const yearTarget = Math.max(target, 6);
            for (const i of yearTickIndices(
                yearBoundaryIndices(parsed), yearTarget)) {
                axisText[i] = `${parsed[i].y}`;
            }
            return axisText;
        }
        for (const i of stridedIndices(parsed.length, target)) {
            if (!parsed[i]) continue;
            axisText[i] = spansYears
                ? monthYear(parsed[i])
                : monthDay(parsed[i]);
        }
        return axisText;
    }

    // Fully unparseable labels: pass the raw text through on the strided
    // picks only.
    const axisText = labels.map(() => "");
    for (const i of stridedIndices(parsed.length, target)) {
        axisText[i] = labels[i];
    }
    return axisText;
}

// ---------------------------------------------------------------------------
// CUSTOM TOOLTIP POSITIONER — "opposite".
//
// Chart.js's built-in positioners ("average", "nearest") only decide the
// ANCHOR of the tooltip; the BOX is then aligned automatically right beside
// that anchor. On a line chart the anchor IS the hovered point, so the box
// ends up sitting on top of the crosshair/line — the exact spot the eye is
// tracking. Shifting it one side or the other doesn't help: the line runs
// horizontally, so it's covered whichever side the box takes.
//
// This positioner instead parks the box at the plot EDGE farthest from the
// crosshair: a point in the left half gets its box pinned to the RIGHT edge,
// a point in the right half to the LEFT edge. A deadband around the midpoint
// keeps the current edge latched until the crosshair clearly enters the other
// half. Without it, the two bars nearest the midpoint can alternate sides on
// a one-pixel mouse movement and send the card across the whole plot.
//
// The crosshair is NOT moved by this: the crosshair plugin draws at
// `active[0].element.x` (the real data point's x), independent of where the
// tooltip anchor sits. So the vertical line stays glued to the point while
// the readout lives at the far edge.
//
// Chart.js calls a positioner as `positioners[name].call(this, elements,
// eventPosition)`, so `this` is the Tooltip. A returned xAlign / yAlign
// overrides the built-in alignment (chart.js's Tooltip.update:
// `Object.assign({}, position, size)`). xAlign names the box edge the anchor
// sits on: "left" grows the box rightward from the anchor, "right" grows it
// leftward. We set x at the chosen edge plus the matching xAlign. Vertically,
// the card follows the continuous pointer position rather than hopping among
// the discrete bar heights; the crosshair still marks the exact data point.
// Chart.js clamps the resulting box inside the canvas. The caret is suppressed
// by the tooltip options (caretSize 0), because an arrow pointing from the far
// edge into empty space reads wrong.
//
// Registered once on the global Chart.Tooltip.positioners map (the documented
// extension point) under the name "opposite"; only this factory's charts opt
// in, so no other chart on any page is affected.
// ---------------------------------------------------------------------------
function oppositePositioner(items, eventPosition) {
    if (!items.length) return false;
    // Chart.js invokes positioners via `.call(this, ...)`, so `this` is the
    // Tooltip — its `.chart` is how we reach the chart area's edges.
    const chart = this.chart;
    const { left, right, top, bottom } = chart.chartArea;
    const midX = (left + right) / 2;

    // Same anchor math as Chart.js's own "average" positioner: average every
    // element that actually carries a value (a gap-filled / null point has
    // none, and would otherwise drag the anchor off the line).
    let x = 0;
    let y = 0;
    let count = 0;
    for (const item of items) {
        const el = item.element;
        if (el && el.hasValue()) {
            const pos = el.tooltipPosition();
            x += pos.x;
            y += pos.y;
            count++;
        }
    }
    if (count === 0) return false;
    x /= count;
    y /= count;

    // Crosshair on the left half -> target the RIGHT edge, and vice versa.
    // Keep the current edge throughout the center deadband so tiny mouse
    // movements cannot make the card rattle from one side to the other.
    const targetSide = x <= midX ? "right" : "left";
    const deadband = Math.max(40, (right - left) * 0.08);
    let side = chart._tooltipSide;
    if (!side || Math.abs(x - midX) > deadband) side = targetSide;
    chart._tooltipSide = side;

    // eventPosition is in the same canvas-pixel coordinate space as the plot.
    // The fallback protects programmatic tooltip activation without a pointer.
    const pointerY = eventPosition
        ? Math.max(top, Math.min(eventPosition.y, bottom))
        : y;
    return {
        x: side === "right" ? right : left,
        y: pointerY,
        xAlign: side === "right" ? "right" : "left",
    };
}

// Stock history has no query string; portfolio history already carries its
// selected portfolio ID. Append period with the delimiter each URL needs.
function historyRequestUrl(endpointUrl, period, benchmarkParam) {
    const separator = endpointUrl.includes("?") ? "&" : "?";
    return `${endpointUrl}${separator}period=${encodeURIComponent(period)}${benchmarkParam}`;
}

// Align the chart's comparison overlays with the picker after a FAILED
// refresh: for each currently selected symbol reuse the painted reply's
// data when it exists, otherwise mark the line unavailable. Pure — no DOM,
// no chart — so a failed refresh can never leave a removed chip's line or
// readout on screen, nor silently omit an added one.
function reconcileOverlays(replyBenchmarks, pickerSymbols) {
    const bySymbol = new Map(
        (replyBenchmarks || []).map((b) => [b.symbol, b]));
    return (pickerSymbols || []).map((symbol) =>
        bySymbol.get(symbol)
        || { symbol, values: null, error: "refresh failed" });
}

function setupTimeframeChart(
    { canvas, buttonBar, datasetLabel, endpoint, defaultPeriod, onPeriodData,
      onPeriodSummary, onPaintComplete, onVisibleFailure, modeBar, getBenchmarks, comparisonReadout,
      comparisonPrimaryLabel = datasetLabel, getScope = () => "global",
      chartStatus = null, chartRetry = null, onStaleResponse = null }
) {
    // Guard: the CDN could be unreachable (offline, blocked, down).
    // Without this, "new Chart(...)" would throw and kill EVERYTHING in
    // the page script below — one if/else buys graceful degradation.
    if (typeof Chart === "undefined") {
        console.error("Chart.js failed to load from the CDN — chart skipped");
        return null;
    }

    // Register the custom "opposite" tooltip positioner (defined above) on
    // Chart.js's global positioner map. Done HERE, past the guard, so a CDN
    // outage can't throw on a missing `Chart`; re-assigning on every call is
    // idempotent and keeps the factory self-contained. The tooltip config
    // below opts in with position: "opposite".
    Chart.Tooltip.positioners.opposite = oppositePositioner;

    // Which way the CURRENT period moved — "up" (green) or "down" (red).
    // refresh() recomputes it from the data and BOTH presentational
    // readers below (borderColor, the gradient's fill color) derive from
    // it, so one flip recolors line + fill together.
    let direction = "up";

    // The previous day's closing price — fed in by callers (stock.js,
    // main.js) via updatePrevClose(). The prevCloseLine plugin reads
    // this and draws a horizontal dashed reference line, but ONLY when
    // the active period is "1D" (intraday).
    let prevClose = null;

    // Which period is currently displayed — tracked so the prevCloseLine
    // plugin can short-circuit when the user is on any timeframe except 1D.
    let currentPeriod = defaultPeriod;

    // Which period the user most recently ASKED for. This normally matches
    // currentPeriod, but stays ahead of it when a request fails: the old line
    // remains honest while reconnect/foreground recovery retries the selected
    // button instead of the last successfully painted period.
    let requestedPeriod = defaultPeriod;

    // Visible requests use one monotonically increasing generation so an
    // A -> B -> A sequence cannot mistake the first A response for the last.
    // Per-period generations separately protect each cache entry from an
    // older request for the same period finishing last.
    let visibleRequestGeneration = 0;
    let scopeGeneration = 0;
    const chartRequestGenerations = {};
    let pendingPaint = null;
    let paintGeneration = 0;

    function isLatestChartRequest(period, generation) {
        return chartRequestGenerations[period] === generation;
    }

    // A degraded history reply still has HTTP 200. "unavailable" means no
    // held position priced at all (the chart must not replace a real one);
    // "partial" means some priced and is drawn WITH a warning. Either way
    // the reply must not be cached. The stock endpoint never sends this.
    function isDegradedReply(reply) {
        return Boolean(reply) && (
            reply.valuation_status === "partial" ||
            reply.valuation_status === "unavailable"
        );
    }

    // The server names the tickers that kept a reply from being complete.
    // Guard the shape: an older reply or the empty-axis path may omit it.
    function unpricedSymbols(reply) {
        if (!reply || !Array.isArray(reply.unpriced_symbols)) return [];
        return reply.unpriced_symbols.filter(
            (symbol) => typeof symbol === "string" && symbol.length > 0);
    }

    // The status line lives beside the period-return readout on the
    // dashboard only. A stock chart passes no elements, so these helpers
    // are inert there. `symbols`, when present, become stock-page links
    // after `message`, so the warning names the culprit without adding a
    // wall of text.
    function setChartStatus(message, symbols = null) {
        if (chartStatus) {
            // Older Android WebViews may not support :has(), so the
            // wrapper is hidden explicitly. Guard closest(): the Node
            // chart harnesses use a plain fake node.
            const line = chartStatus.closest
                ? chartStatus.closest(".chart-status-line") : null;
            if (message) {
                // Unhide the live region BEFORE the text lands, so the
                // new text is inside a visible node when it is set and
                // aria-live announces it.
                chartStatus.hidden = false;
                if (line) line.hidden = false;
                if (symbols && symbols.length) {
                    const nodes = [document.createTextNode(message)];
                    symbols.forEach((symbol, index) => {
                        if (index) nodes.push(document.createTextNode(", "));
                        const link = document.createElement("a");
                        link.className = "chart-status-symbol";
                        link.href = `/stock/${encodeURIComponent(symbol)}`;
                        link.textContent = symbol;
                        nodes.push(link);
                    });
                    nodes.push(document.createTextNode("."));
                    chartStatus.replaceChildren(...nodes);
                } else {
                    chartStatus.textContent = message;
                }
            } else {
                // Clear the text first, then hide the live region.
                chartStatus.textContent = "";
                chartStatus.hidden = true;
                if (line) line.hidden = true;
            }
        }
        if (chartRetry) chartRetry.hidden = !message;
    }

    // Retry must not fall back to a cache entry that predates the failed
    // read. Remove this scope/period/comparison entry, then run the normal
    // guarded visible refresh (which re-checks in-flight and generations).
    function forgetCachedPeriod(period) {
        const scope = getScope();
        if (scope === null || scope === undefined) return;
        const benchmarks = (getBenchmarks && getBenchmarks()) || [];
        delete chartCache[JSON.stringify([scope, period, benchmarks])];
    }

    // The x-axis text plan: one entry per bar, "" = paint nothing there.
    // buildXTickLabels (above) rebuilds it inside refresh() BEFORE each
    // redraw; the tick callback below reads it at draw time — which is
    // why it lives in a closure the callback can see.
    let xTickLabels = [];

    // The raw labels from the last successful fetch — needed by the
    // resize plugin to rebuild the tick plan at the new width without
    // re-fetching data from the backend.
    let lastLabels = [];

    // The portfolio chart's cost-basis series (net money put in at each
    // bar), fed by refresh(). The STOCK page's endpoint sends NO costs —
    // lastCosts stays null there, which is the switch that keeps that
    // chart plain: no tooltip cost/gain lines and no hover cost line (the
    // "money in" story is a portfolio concept). The cost line is drawn
    // ONLY while hovering (see the costLine plugin below), never as a
    // persistent dataset — so the y-axis stays sized to the value line
    // alone and the chart looks unchanged when you're not inspecting a bar.
    let lastCosts = null;

    // The stock route marks growth-of-$100 comparison replies normalized.
    // Raw-price-only tools are hidden while that axis is active.
    let chartNormalized = false;

    // True only while comparison overlays are actually ON the chart:
    // dashboard Performance with at least one benchmark, or a stock chart
    // with data.normalized === true. It is the single switch that makes
    // the tooltip date-only and shows the bottom readout. Portfolio
    // Performance WITHOUT overlays keeps its normal Return tooltip.
    let comparisonMode = false;

    // The chart.x index the user is hovering (shown in the bottom readout).
    // null restores the latest available point per line.
    let comparisonReadoutIndex = null;

    // Which periods get the hover cost LINE. The tooltip's Cost Basis /
    // Gain text is never gated — it's always available. The LINE is:
    // it maps cost through the value-only y-axis, and on short windows
    // (1D, 5D, 1M) the cost basis sits entirely BELOW the plotted value
    // range, so the plugin's clip rect would swallow it — the line looked
    // broken rather than absent. Only from 3M up is the window long enough
    // that net contributions fall inside the value range and the line
    // actually lands on the plot. Short windows deliberately show no line;
    // the hover numbers still tell the full story there. Mirrors
    // PERIOD_MAP's keys — kept in sync by
    // tests/test_chart_cost_line.py (which asserts this set equals
    // set(PERIOD_MAP) - {1D, 5D, 1M}), so adding a timeframe fails the
    // suite until this list is updated too.
    const COST_LINE_PERIODS = new Set(["3M", "6M", "YTD", "1Y", "5Y", "MAX"]);

    // ── Value / Performance view state (PORTFOLIO chart only) ────────────
    // The portfolio endpoint answers BOTH a money-weighted value line
    // (values/costs — "all the money I put in vs. what it's worth now")
    // and a time-weighted growth-of-$100 index (index_values — cash flows
    // removed, so deposits can't fake or dilute a gain). `mode` picks
    // which one paints. modeBar is the Value/Performance button tray in
    // index.html; the STOCK page passes no modeBar, so its chart stays on
    // "value" forever — zero extra branches on its code path.
    //
    // Persisted like every other user preference (allocationDimension,
    // ledgerDefaultSort…), so the chart reopens on the view you left.
    let mode = "value";
    if (modeBar) {
        const savedMode = localStorage.getItem("chartMode");
        if (savedMode === "value" || savedMode === "performance") {
            mode = savedMode;
        }
    }
    let requestedMode = mode;
    // The last fetched reply, kept whole — a view swap repaints from it
    // with NO second network request (both series ride one fetch).
    let lastReply = null;
    // Remember a failed picker state when repainting the last valid reply.
    let failedComparisonSymbols = null;

    // ── Frontend chart cache ──────────────────────────────────────────
    // Avoids redundant network requests when the user toggles back and
    // forth between timeframes. Each key includes scope, period and ordered
    // benchmarks. Entries last until their TTL expires, which mirrors the backend's
    // _HISTORY_TTL_LIVE / _HISTORY_TTL_SETTLED so the client never
    // serves data older than the server would.
    const chartCache = {};
    const chartPending = new Map();
    const TTL_LIVE_MS = 120_000;     // 1D, 5D, 1M: live bars still moving
    const TTL_SETTLED_MS = 600_000;  // 3M–MAX: settled daily/weekly/monthly bars
    const LIVE_PERIODS = new Set(["1D", "5D", "1M"]);

    // ── Price-difference measurement state ────────────────────────────────
    // measureStart / measureEnd hold the two endpoints the user picked
    // (pixel coords + data values). measuring is true while a gesture is
    // active — the crosshair and tooltip skip when it's set.
    let measureStart = null;
    let measureEnd = null;
    let measuring = false;
    let mousePress = null;
    const MOUSE_DRAG_THRESHOLD = 5;

    function canMeasurePrice() {
        return mode === "value" && !chartNormalized;
    }

    // Chart.js paints onto the canvas's "2D context" — the object whose
    // methods actually put pixels on it.
    const chart = new Chart(canvas.getContext("2d"), {
        // "line" connects each point to the next — the classic stock-chart
        // look. (Other families: "bar", "doughnut".)
        type: "line",

        // Chart-local plugins: passed HERE they apply to this chart only
        // (a global registry would leak into every chart we don't own).
        // crosshairPlugin draws the hover line; the resize plugin
        // recomputes the x-axis tick plan when the chart's width changes
        // (e.g. phone rotation) so labels never overlap at the new size;
        // prevCloseLine draws a horizontal dashed reference at yesterday's
        // close on 1D charts.
        plugins: [crosshairPlugin, {
            id: "responsiveXTicks",
            afterResize(chart) {
                const target = tickTargetForWidth(canvas.parentElement.clientWidth);
                xTickLabels = buildXTickLabels(lastLabels, target);
                chart.update("none");
            },
        }, {
            id: "prevCloseLine",
            // Fires DURING the scale update (before layout computes pixel
            // positions) — the only safe place to mutate scale limits.
            // beforeDraw is too late: the pixel mapping is already baked.
            afterDataLimits(chart, { scale }) {
                if (currentPeriod !== "1D" || prevClose == null) return;
                if (mode === "performance" || chartNormalized) return;
                if (scale.id !== "y") return;
                const lo = scale.min;
                const hi = scale.max;
                if (prevClose < lo || prevClose > hi) {
                    const range = hi - lo || hi * 0.05;
                    const pad = range * 0.1;
                    scale.min = Math.min(lo, prevClose - pad);
                    scale.max = Math.max(hi, prevClose + pad);
                }
            },
            afterDraw(chart) {
                if (currentPeriod !== "1D" || prevClose == null) return;
                if (mode === "performance" || chartNormalized) return;
                const y = chart.scales.y.getPixelForValue(prevClose);
                const { left, right, top } = chart.chartArea;
                const ctx = chart.ctx;
                ctx.save();
                // Dashed horizontal line across the full chart width.
                ctx.beginPath();
                ctx.setLineDash([5, 3]);
                ctx.moveTo(left, y);
                ctx.lineTo(right, y);
                ctx.strokeStyle = getComputedStyle(document.documentElement)
                    .getPropertyValue("--prev-close").trim();
                ctx.lineWidth = 1;
                ctx.stroke();
                // "Prev close $X.XX" label — positioned above the line by
                // default, but flipped below when too close to the top edge
                // to prevent clipping.
                const labelAbove = y - 18 > top;
                ctx.setLineDash([]);
                ctx.font = "11px sans-serif";
                ctx.textAlign = "right";
                ctx.textBaseline = labelAbove ? "bottom" : "top";
                ctx.fillStyle = getComputedStyle(document.documentElement)
                    .getPropertyValue("--prev-close").trim();
                ctx.fillText(
                    `Prev close ${formatPrice(prevClose)}`,
                    right, labelAbove ? y - 4 : y + 4
                );
                ctx.restore();
            },
        }, {
            // ── Price-difference ruler ────────────────────────────────────
            // Draws a dashed line between two user-picked points with a
            // floating label naming both compared dates and showing the
            // price difference and % change.
            // Desktop: mousedown → mousemove → mouseup.
            // Mobile: two-finger touch (touches[0] + touches[1]).
            id: "priceDiff",
            afterDatasetsDraw(chart) {
                if (!measureStart || !measureEnd) return;
                const ctx = chart.ctx;
                const { left, right, top, bottom } = chart.chartArea;
                const x1 = measureStart.x, y1 = measureStart.y;
                const x2 = measureEnd.x, y2 = measureEnd.y;
                const spansYears = labelsSpanYears(chart.data.labels);
                const [first, second] = orderMeasurementPoints(measureStart, measureEnd);

                // Vertical dashed lines at each point's X position,
                // running from the chart bottom up to the data point.
                // This makes it clear which date each endpoint corresponds to.
                ctx.save();
                ctx.beginPath();
                ctx.setLineDash([5, 3]);
                ctx.strokeStyle = getComputedStyle(document.documentElement)
                    .getPropertyValue("--text-secondary").trim();
                ctx.lineWidth = 1;
                ctx.moveTo(x1, bottom);
                ctx.lineTo(x1, y1);
                ctx.moveTo(x2, bottom);
                ctx.lineTo(x2, y2);
                ctx.stroke();
                ctx.setLineDash([]);

                // Small filled circles at each endpoint.
                ctx.beginPath();
                ctx.arc(x1, y1, 4, 0, Math.PI * 2);
                ctx.fillStyle = getComputedStyle(document.documentElement)
                    .getPropertyValue("--text-secondary").trim();
                ctx.fill();
                ctx.beginPath();
                ctx.arc(x2, y2, 4, 0, Math.PI * 2);
                ctx.fill();

                // Price-difference label at the midpoint of the line.
                // first/second are chronological, so the date range and
                // the sign agree even when the gesture ran right-to-left.
                const val1 = first.dataY;
                const val2 = second.dataY;
                const diff = val2 - val1;
                const pct = val1 !== 0 ? (diff / val1) * 100 : 0;
                const sign = diff >= 0 ? "+" : "";
                const diffText = `${sign}${formatPrice(diff)}`;
                const pctText = `${sign}${pct.toFixed(2)}%`;
                const samePoint = first.dataIndex === second.dataIndex;
                const dateText = samePoint
                    ? formatBarDate(first.label, spansYears)
                    : `${formatBarDate(first.label, spansYears)} → ` +
                      `${formatBarDate(second.label, spansYears)}`;

                const midX = (x1 + x2) / 2;
                const midY = (y1 + y2) / 2;

                // Measure each line with the font it will be drawn in, so
                // the widest line decides the box. The date falls back one
                // pixel size on very narrow phones; the final box width is
                // capped at the plot width so it cannot overflow the canvas.
                ctx.font = "bold 12px sans-serif";
                const diffW = ctx.measureText(diffText).width;
                ctx.font = "11px sans-serif";
                const pctW = ctx.measureText(pctText).width;
                let dateFont = "10px sans-serif";
                ctx.font = dateFont;
                let dateW = ctx.measureText(dateText).width;
                if (dateW + 16 > right - left) {
                    dateFont = "9px sans-serif";
                    ctx.font = dateFont;
                    dateW = ctx.measureText(dateText).width;
                }
                const boxW = Math.min(
                    Math.max(diffW, pctW, dateW) + 16, right - left
                );
                const boxH = 52;
                const boxX = midX - boxW / 2;
                const boxY = midY - boxH / 2;

                // Clamp the label box inside the chart area so it never
                // clips off the edges.
                const clampedX = Math.max(left, Math.min(boxX, right - boxW));
                const clampedY = Math.max(top, Math.min(boxY, bottom - boxH));

                // Rounded background pill.
                const r = 6;
                ctx.beginPath();
                ctx.moveTo(clampedX + r, clampedY);
                ctx.lineTo(clampedX + boxW - r, clampedY);
                ctx.arcTo(clampedX + boxW, clampedY, clampedX + boxW, clampedY + r, r);
                ctx.lineTo(clampedX + boxW, clampedY + boxH - r);
                ctx.arcTo(clampedX + boxW, clampedY + boxH, clampedX + boxW - r, clampedY + boxH, r);
                ctx.lineTo(clampedX + r, clampedY + boxH);
                ctx.arcTo(clampedX, clampedY + boxH, clampedX, clampedY + boxH - r, r);
                ctx.lineTo(clampedX, clampedY + r);
                ctx.arcTo(clampedX, clampedY, clampedX + r, clampedY, r);
                ctx.closePath();
                ctx.fillStyle = "#1a1f36";
                ctx.fill();

                // Date range first, then the numbers. The date stays
                // neutral; only the result wears the direction color.
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
                ctx.fillStyle = "#e5e7eb";
                ctx.font = dateFont;
                ctx.fillText(dateText, clampedX + boxW / 2, clampedY + 13);
                const positive = diff >= 0;
                const color = getComputedStyle(document.documentElement)
                    .getPropertyValue(positive ? "--green-pos" : "--red-neg")
                    .trim();
                ctx.fillStyle = color;
                ctx.font = "bold 12px sans-serif";
                ctx.fillText(diffText, clampedX + boxW / 2, clampedY + 28);
                ctx.font = "11px sans-serif";
                ctx.fillText(pctText, clampedX + boxW / 2, clampedY + 43);
                ctx.restore();
            },
            // Suppress the Chart.js tooltip while a ruler is moving or
            // pinned: its date/price card would cover the measurement.
            // Must RETURN false (not args.cancel) — Chart.js checks the
            // hook's return value, not args.cancel, for this hook.
            beforeTooltipDraw(chart) {
                if (chart._priceDiffMeasuring || chart._priceDiffPinned) return false;
            },
            // Block Chart.js hover while the ruler is moving or pinned.
            // A click or tap can still clear it through the native listeners.
            beforeEvent(chart, args) {
                if (!chart._priceDiffMeasuring && !chart._priceDiffPinned) return;
                // Nuke the tooltip active elements directly so the floating
                // date/price label cannot appear, no matter how Chart.js
                // internally resolves hover state.
                if (chart.tooltip) {
                    chart.tooltip.setActiveElements([], { x: 0, y: 0 });
                }
                chart.setActiveElements([]);
                // RETURN false — the only way to actually cancel the event.
                // args.cancel = true is dead API: core.plugins.js _notify
                // aborts the hook chain ONLY when a plugin returns false,
                // and without that abort _handleEvent keeps running and
                // re-activates whatever we just cleared.
                return false;
            },
        }, {
            // ── Touch "hover end" ghost guard ─────────────────────────
            // On a touch screen "hover" means finger-down: Chart.js shows
            // the tooltip while the finger moves, and we clear it the
            // moment the last finger lifts (see the touchend handler
            // below) — the tooltip exists ONLY while the finger is on the
            // chart.
            //
            // Clearing on touchend is not enough for a TAP, because the
            // browser then fires SYNTHETIC mouse events (mousemove, click)
            // at the spot where the finger lifted, and Chart.js — whose
            // events list includes mousemove/click — reads those as genuine
            // hovers and re-shows the tooltip the same instant we cleared
            // it. A drag escapes this only because moving the finger past
            // the tap threshold makes the browser suppress those compat
            // events entirely. (Touchstart can also be replayed by Chart.js's
            // rAF-throttled platform proxy after our synchronous clear, so
            // we guard both.) This plugin swallows BOTH kinds of ghost:
            //   - replayed touchstart/touchmove while `_hoverDormant` is
            //     true (the all-fingers-lifted state set by our touchend/
            //     touchcancel handlers). The next GENUINE finger-down
            //     dispatches a fresh touchstart through our DIRECT
            //     listener, which flips the flag off before Chart.js's
            //     throttled handler runs.
            //   - synthetic MOUSE events (mousemove, click, ...) while the
            //     time window `_ghostEventsUntil` is open. The window
            //     expires on its own, so a stray touch can never wedge a
            //     real desktop mouse out of its hover.
            // Both branches cancel by RETURNING false: core.plugins.js
            // _notify aborts the event only on a false return — args.cancel
            // is dead API (this was the actual bug: the guard cleared the
            // active elements but the un-aborted _handleEvent immediately
            // recomputed and re-lit them).
            // The price-diff ruler is untouched either way.
            id: "touchGhostGuard",
            beforeEvent(chart, args) {
                const type = args.event.native && args.event.native.type;
                if (chart._priceDiffMeasuring || chart._priceDiffPinned) return;
                const isTouchMove =
                    type === "touchstart" || type === "touchmove";
                if (isTouchMove) {
                    // A gesture whose finger has already lifted (the
                    // rAF-replay case above) is a ghost — kill it instead
                    // of letting Chart.js light the hover back up.
                    if (chart._hoverDormant) {
                        if (chart.tooltip) {
                            chart.tooltip.setActiveElements([], { x: 0, y: 0 });
                        }
                        chart.setActiveElements([]);
                        return false;
                    }
                    return;
                }
                // Window closed (or never opened — desktop mouse) — nothing
                // to swallow.
                if (Date.now() >= chart._ghostEventsUntil) return;
                // A synthetic mouse event from the platform (browser or
                // Android WebView alike) that would resurrect the
                // just-cleared hover.
                if (chart.tooltip) {
                    chart.tooltip.setActiveElements([], { x: 0, y: 0 });
                }
                chart.setActiveElements([]);
                return false;
            },
        }, {
            // ── Cost-basis line (hover reveal) ──────────────────────────
            // The portfolio chart's netted cost basis is drawn ONLY while
            // the user hovers: a faint dashed polyline that pops in with
            // the tooltip and vanishes on mouse-out (or finger-lift on
            // touch). It is a canvas DECORATION, not a Chart.js dataset —
            // so the y-axis is sized to the value line alone and never
            // reserves blank vertical headroom for an invisible hover line
            // or reflows as it appears/disappears. Same pattern as the
            // crosshair and price-diff ruler: draw after the datasets, read
            // the CSS var per frame for theme safety. Skipped while
            // measuring (the crosshair rule too), and absent entirely on
            // the stock page — lastCosts is null there. Also EXCLUDED on
            // short windows (see COST_LINE_PERIODS above): on 1D/5D/1M the
            // cost basis maps below the value range, so no line is drawn.
            id: "costLine",
            afterDatasetsDraw(chart) {
                if (chart._priceDiffMeasuring || chart._priceDiffPinned) return;
                if (!lastCosts || lastCosts.length === 0) return;
                if (!COST_LINE_PERIODS.has(currentPeriod)) return;
                const active = chart.tooltip?.getActiveElements();
                if (!active || active.length === 0) return;   // not hovering
                const xScale = chart.scales.x;
                const yScale = chart.scales.y;
                const { left, right, top, bottom } = chart.chartArea;
                const ctx = chart.ctx;
                ctx.save();
                // Clip to the plot so a cost point above/below the value
                // range doesn't bleed into the title or tick areas.
                ctx.beginPath();
                ctx.rect(left, top, right - left, bottom - top);
                ctx.clip();
                // Map every (label, cost) pair through the SAME scales the
                // value line uses — one flat coordinate space.
                ctx.beginPath();
                ctx.setLineDash([5, 3]);
                ctx.strokeStyle = getComputedStyle(document.documentElement)
                    .getPropertyValue("--text-secondary").trim();
                ctx.lineWidth = 1.5;
                const n = Math.min(lastLabels.length, lastCosts.length);
                for (let i = 0; i < n; i++) {
                    const x = xScale.getPixelForValue(lastLabels[i]);
                    const y = yScale.getPixelForValue(lastCosts[i]);
                    if (i === 0) ctx.moveTo(x, y);
                    else ctx.lineTo(x, y);
                }
                ctx.stroke();
                ctx.restore();
            },
        }],

        // Empty by design — refresh() fills these in. The dataset object is
        // created here so its presentational config lives in ONE place and
        // survives every refresh.
        data: {
            // labels = x-axis slots, one per data point, from the backend's
            // {"labels": [...], "values": [...]} reply.
            labels: [],
            datasets: [
                {
                    // ONE dataset = one line. datasetLabel names it (only
                    // visible in tooltips, since the legend is off below).
                    label: datasetLabel,
                    data: [],
                    // Direction-driven: refresh() swaps this between the
                    // green/red pair as soon as data lands.
                    borderColor: CHART_COLORS.up.line,
                    // A SCRIPTABLE option: Chart.js CALLS this function on
                    // every redraw instead of using a fixed value. That's
                    // how the fill stays a live gradient anchored to the
                    // plot area — the area's pixel bounds don't exist until
                    // the chart has laid out, hence the guard — and it
                    // picks up the current direction color.
                    backgroundColor: (ctx) => {
                        const area = ctx.chart.chartArea;
                        if (!area) return "transparent";
                        const gradient = ctx.chart.ctx.createLinearGradient(
                            0, area.top, 0, area.bottom
                        );
                        // Colored tint at the top fading to nothing at the
                        // bottom: the classic "glow under the line".
                        gradient.addColorStop(0, CHART_COLORS[direction].fill);
                        // Fade to the page background color (transparent).
                        // Using --bg-color keeps the gradient seamless in dark mode.
                        const bg = getComputedStyle(document.documentElement)
                            .getPropertyValue("--bg-color").trim();
                        gradient.addColorStop(1, hexToRgba(bg, 0));
                        return gradient;
                    },
                    fill: true,
                    // tension 0 = straight segments between points — the
                    // data as it IS, not a smoothed impression of it.
                    tension: 0,
                    // pointRadius 0 hides the per-point dots entirely (on
                    // MAX there are hundreds — they turned the line fuzzy);
                    // the hover dot appears only under the cursor.
                    pointRadius: 0,
                    pointHoverRadius: 4,
                },
            ],
        },

        options: {
            // responsive: redraw to match the parent .chart-box's size.
            // maintainAspectRatio: false lets the CSS height (300px) win —
            // otherwise Chart.js locks in its own width:height ratio.
            responsive: true,
            maintainAspectRatio: false,
            // Chart.js's default draw is a 1 s sweep. A 500 ms sweep still
            // reads as motion on first load and timeframe/view changes
            // without making the chart feel slow. Reduced-motion users get
            // no animation at all. The typeof guard keeps the factory safe
            // in test runtimes that provide a minimal `window`.
            animation: typeof window.matchMedia === "function"
                && window.matchMedia("(prefers-reduced-motion: reduce)").matches
                ? false : { duration: 500 },
            // A tick label is centered on its tick. The newest year sits
            // almost at the plot's right edge on MAX, so half a 4-digit
            // label would paint past the canvas on a phone. This padding
            // gives that label room at the cost of 16px of plot width.
            layout: { padding: { right: 16 } },
            // The hover contract: mode "index" snaps to the nearest x slot
            // and intersect: false means the cursor does NOT have to touch
            // a point — the readout follows you anywhere on the chart.
            interaction: { mode: "index", intersect: false },
            // Live hover hook for the bottom comparison readout: as the
            // crosshair moves, the legend shows that date's performance per
            // line. An empty elements array means the pointer left the plot,
            // so the readout falls back to each line's latest value. The
            // external DOM update is side-effect-free for Chart.js — no
            // update() — so hover never causes a redraw loop.
            onHover: (event, elements) => {
                if (!comparisonMode) return;
                const index = elements.length
                    ? elements[0].index : null;
                if (comparisonReadoutIndex === index) return;
                comparisonReadoutIndex = index;
                renderComparisonReadout(index);
            },
            plugins: {
                // With only one dataset, the legend swatch adds nothing.
                legend: {
                    display: false,
                },
                tooltip: {
                    // Custom positioner (registered above): park the box at
                    // the plot edge farthest from the crosshair, so the
                    // readout and the hover line stay as far apart as the
                    // chart allows.
                    position: "opposite",
                    // Suppress the caret. The positioner anchors at the far
                    // edge, so an arrow there would point into empty space
                    // instead of at the hovered point — the crosshair already
                    // marks the point, so the card reads cleanly without it.
                    caretSize: 0,
                    // Chart.js normally animates tooltip coordinates for
                    // 400ms. Here that would drag the card ACROSS the plot
                    // when the crosshair crosses the midpoint and the chosen
                    // edge flips — briefly covering the exact line this
                    // positioner exists to keep clear. Numeric geometry must
                    // jump immediately; the separate opacity animation still
                    // provides the normal fade in/out.
                    animations: {
                        numbers: {
                            duration: 0,
                            properties: [
                                "x", "y", "width", "height",
                                "caretX", "caretY",
                            ],
                        },
                    },
                    displayColors: false,
                    // Semi-transparent dark tooltip with white text — keeps
                    // consistent contrast in both themes while letting the
                    // chart show through, so the card no longer hides the
                    // line it describes. The fixed color (not a theme
                    // variable) keeps the canvas text readable either way.
                    backgroundColor: hexToRgba("#1a1f36", 0.75),
                    titleColor: "#fff",
                    bodyColor: "#fff",
                    padding: 10,
                    cornerRadius: 8,
                    titleFont: { size: 11, weight: "normal" },
                    bodyFont: { size: 13, weight: 600 },
                    callbacks: {
                        // Tooltip title: reformat the raw ISO label
                        // (e.g. "2026-09-13" or "2026-09-13 14:30")
                        // into human-friendly text ("Sep 13, 14:30" for
                        // 1D/5D/1M intraday; "Sep 13" for daily bars). The
                        // date disambiguates a 1D union that spans two
                        // sessions. formatBarDate is the same formatter the
                        // measurement ruler uses.
                        title(items) {
                            const raw = lastLabels[items[0].dataIndex] || "";
                            return formatBarDate(raw, labelsSpanYears(lastLabels));
                        },
                        // Same formatting rule as everywhere else in the
                        // app: the backend sends raw floats, the browser
                        // formats ("7711.759" -> "7,711.76"). The value
                        // line is prefixed with its dataset label (callers
                        // set it per page). WITH a cost series (portfolio
                        // chart only) an array of TWO lines comes back, and
                        // Chart.js renders each entry as its own body line:
                        // "Portfolio Value (CAD): $X / Cost Basis (CAD): $Y".
                        // Without it (stock page) it's a single line as
                        // before.
                        label(item) {
                            // Comparison mode: the hovered date is the only
                            // floating tooltip content. The percentage for
                            // each line lives in the bottom readout instead.
                            if (comparisonMode) return [];
                            // Performance view: a growth-of-$100 line, so
                            // show it as itself — the dataset label names
                            // the unit, the number is the index level.
                            if (mode === "performance") {
                                return [
                                    `${item.dataset.label}: ${formatPrice(item.parsed.y)}`,
                                ];
                            }
                            // The dataset-label prefix exists to tell the
                            // value line apart from the cost line in the
                            // portfolio chart's two-line body. WITHOUT a
                            // cost series (the stock page), the tooltip
                            // stays the bare price it always showed — a
                            // single line needs no label.
                            if (lastCosts) {
                                const i = item.dataIndex;
                                const cost = lastCosts[i];
                                if (cost !== undefined) {
                                    return [
                                        `${item.dataset.label}: ${formatPrice(item.parsed.y)}`,
                                        `Cost Basis (CAD): ${formatPrice(cost)}`,
                                    ];
                                }
                            }
                            return formatPrice(item.parsed.y);
                        },
                        // The GAIN line — portfolio chart only (guarded by
                        // lastCosts): value − netted cost at this bar = the
                        // blended realized+unrealized gain-to-date, the same
                        // definition as the summary strip's total return.
                        // footerColor below paints it green/red by sign.
                        footer(items) {
                            // Comparison mode: no floating footer — the
                            // performance reads below the chart.
                            if (comparisonMode) return [];
                            // Performance view: the index is anchored at
                            // 100, so the % return from the start is just
                            // level/100 − 1 — no cost basis to subtract.
                            if (mode === "performance") {
                                const v = items[0]?.parsed.y;
                                if (v === undefined) return [];
                                const pct = (v / 100 - 1) * 100;
                                const sign = pct >= 0 ? "+" : "";
                                return [`Return: ${sign}${pct.toFixed(2)}%`];
                            }
                            if (!lastCosts) return [];
                            const i = items[0].dataIndex;
                            const cost = lastCosts[i];
                            if (cost === undefined) return [];
                            return [
                                `Gain: ${formatPrice(items[0].parsed.y - cost)}`,
                            ];
                        },
                        footerColor(items) {
                            if (comparisonMode) return "#fff";
                            if (mode === "performance") {
                                const v = items[0]?.parsed.y;
                                if (v === undefined) return "#fff";
                                return v >= 100
                                    ? CHART_COLORS.up.line
                                    : CHART_COLORS.down.line;
                            }
                            if (!lastCosts) return "#fff";
                            const i = items[0].dataIndex;
                            const cost = lastCosts[i];
                            if (cost === undefined) return "#fff";
                            return (items[0].parsed.y - cost) >= 0
                                ? CHART_COLORS.up.line
                                : CHART_COLORS.down.line;
                        },
                    },
                },
            },
            scales: {
                x: {
                    grid: { display: false },   // no vertical gridlines
                    border: { display: false }, // no axis line either
                    // Tick placement is OURS, not Chart.js's: autoSkip
                    // off (its skipper would pick arbitrary bars), no
                    // rotation (labels never slant), and the callback
                    // paints the precomputed plan — "" for bars we
                    // didn't pick, which paints NOTHING (with grid and
                    // border hidden, an empty tick leaves no trace).
                    ticks: {
                        maxRotation: 0,
                        autoSkip: false,
                        callback: (value, index) => xTickLabels[index] || "",
                    },
                },
                y: {
                    // Read --border-subtle from CSS so grid lines follow the theme.
                    grid: { color: getComputedStyle(document.documentElement)
                        .getPropertyValue("--border-subtle").trim() },
                    border: { display: false },
                    // beginAtZero: false starts the y-axis near the data's
                    // minimum instead of 0 — exactly how real stock charts
                    // make small daily moves visible.
                    beginAtZero: false,
                    ticks: { maxTicksLimit: 6 },
                },
            },
        },
    });

    // Expose gesture and pinned states so the shared crosshair plugin can
    // suppress hover without access to this factory's closure.
    chart._priceDiffMeasuring = false;
    chart._priceDiffPinned = false;

    // Ghost-event window cursor for the touchGhostGuard plugin: the
    // Date.now() timestamp until which synthetic post-touch mouse events
    // are swallowed. 0 = never — a desktop mouse never opens a window, so
    // real mouse hover is completely untouched.
    chart._ghostEventsUntil = 0;

    // Which plot edge the tooltip currently occupies. The positioner keeps
    // this latched through its midpoint deadband to prevent side-to-side
    // chatter from one-pixel mouse movements.
    chart._tooltipSide = null;

    // Touch "hover dormant" flag for the touchGhostGuard plugin: true
    // while NO finger is on the chart, so a rAF-replayed touchstart of a
    // just-ended gesture stays dead. Flip-FLOPS on real touch events only —
    // our DIRECT touchstart handler sets it false the moment a genuine
    // finger lands; our touchend/touchcancel handlers set it true when the
    // last finger lifts.
    chart._hoverDormant = false;

    // ── Price-difference gesture handlers ─────────────────────────────────
    // Desktop: mousedown → mousemove (live preview) → mouseup (finalize).
    // Mobile: two-finger touchstart → touchmove → touchend (finalize).
    // These are native canvas listeners, not Chart.js events, because
    // Chart.js only passes one touch point in its event system.

    function pixelToData(px, py) {
        // Find the nearest data point by X position — the same index
        // lookup Chart.js hover uses (mode: "index"). For a category
        // scale, getValueForPixel returns the tick index.
        const values = chart.data.datasets[0].data;
        if (values.length === 0) return null;
        let index = Math.round(chart.scales.x.getValueForPixel(px));
        // Clamp to valid range so edges don't read past the array.
        index = Math.max(0, Math.min(index, values.length - 1));
        const dataValue = values[index];
        if (!Number.isFinite(dataValue)) return null;
        // Snap both coordinates to this bar: the guides and the value in
        // the label must identify the same observation, even on MAX.
        const snappedY = chart.scales.y.getPixelForValue(dataValue);
        return {
            x: chart.scales.x.getPixelForValue(index),
            y: snappedY,
            dataY: dataValue,   // actual price at this date
            label: chart.data.labels[index] || "",
            dataIndex: index,
        };
    }

    function clearHover() {
        if (chart.tooltip) {
            chart.tooltip.setActiveElements([], { x: 0, y: 0 });
        }
        chart.setActiveElements([]);
        comparisonReadoutIndex = null;
        renderComparisonReadout();
    }

    function clearMeasurement() {
        mousePress = null;
        measureStart = null;
        measureEnd = null;
        measuring = false;
        chart._priceDiffMeasuring = false;
        chart._priceDiffPinned = false;
        chart.draw();
    }

    function finishMouseGesture() {
        if (!mousePress && !measuring) return;
        mousePress = null;
        if (measuring) {
            measuring = false;
            chart._priceDiffMeasuring = false;
            chart._priceDiffPinned = Boolean(measureStart && measureEnd);
            chart.draw();
        }
    }

    canvas.addEventListener("mousedown", (e) => {
        // Touch devices can emit a synthetic mousedown after touchend.
        if (Date.now() < chart._ghostEventsUntil) return;
        if (!canMeasurePrice()) return;
        if (e.button !== 0) return; // left button only
        const rect = canvas.getBoundingClientRect();
        const px = e.clientX - rect.left;
        const py = e.clientY - rect.top;
        // Only start inside the chart area.
        const { left, right, top, bottom } = chart.chartArea;
        if (px < left || px > right || py < top || py > bottom) return;
        if (!pixelToData(px, py)) return;
        if (chart._priceDiffPinned) clearMeasurement();
        mousePress = { x: px, y: py };
    });

    canvas.addEventListener("mousemove", (e) => {
        if (!mousePress) return;
        const rect = canvas.getBoundingClientRect();
        const px = e.clientX - rect.left;
        const py = e.clientY - rect.top;
        if (!measuring && Math.hypot(px - mousePress.x, py - mousePress.y)
            < MOUSE_DRAG_THRESHOLD) return;
        const next = pixelToData(px, py);
        if (!next) return;
        if (!measuring) {
            measureStart = pixelToData(mousePress.x, mousePress.y);
            if (!measureStart) return;
            measuring = true;
            chart._priceDiffMeasuring = true;
        }
        measureEnd = next;
        clearHover();
        chart.draw();
    });

    canvas.addEventListener("mouseup", () => {
        finishMouseGesture();
    });

    // If the user starts a drag inside the chart but releases outside the
    // canvas, the canvas mouseup never fires. A document-level listener
    // catches that edge case and prevents the measuring state from sticking.
    document.addEventListener("mouseup", () => {
        finishMouseGesture();
    });

    // Mobile: detect two-finger touch for measurement.
    canvas.addEventListener("touchstart", (e) => {
        // A REAL finger just landed on the canvas — the hover is no longer
        // dormant. (This direct listener only ever fires on a genuine
        // dispatch; Chart.js's throttled replays never get here, which is
        // exactly the distinction the touchGhostGuard plugin relies on.)
        chart._hoverDormant = false;
        if (e.touches.length >= 2) {
            if (!canMeasurePrice()) return;
            const t0 = e.touches[0], t1 = e.touches[1];
            const rect = canvas.getBoundingClientRect();
            const start = pixelToData(
                t0.clientX - rect.left, t0.clientY - rect.top
            );
            const end = pixelToData(
                t1.clientX - rect.left, t1.clientY - rect.top
            );
            if (!start || !end) return;
            e.preventDefault(); // block Chart.js from processing this
            measureStart = start;
            measureEnd = end;
            measuring = true;
            chart._priceDiffMeasuring = true;
            chart._priceDiffPinned = false;
            clearHover();
            chart.draw();
        } else if (e.touches.length === 1 && chart._priceDiffPinned) {
            // Single finger tap while measurement is showing — dismiss.
            clearMeasurement();
        }
    }, { passive: false });

    canvas.addEventListener("touchmove", (e) => {
        if (!measuring) return;
        // The ruler began with two fingers. Keep the remaining finger from
        // turning into a page scroll (and touchcancel) after the first lifts.
        e.preventDefault();
        if (e.touches.length < 2) return;
        const t0 = e.touches[0], t1 = e.touches[1];
        const rect = canvas.getBoundingClientRect();
        const start = pixelToData(
            t0.clientX - rect.left, t0.clientY - rect.top
        );
        const end = pixelToData(
            t1.clientX - rect.left, t1.clientY - rect.top
        );
        if (start && end) {
            measureStart = start;
            measureEnd = end;
        }
        clearHover();
        chart.draw();
    }, { passive: false });

    canvas.addEventListener("touchend", (e) => {
        if (e.touches.length === 0 && measuring) {
            // Keep hover blocked after the first finger lifts; the remaining
            // finger must not reopen a tooltip over the frozen ruler.
            measuring = false;
            chart._priceDiffMeasuring = false;
            chart._priceDiffPinned = Boolean(measureStart && measureEnd);
            chart.draw();
        }
        // "Hover" on a touch screen means finger-down. The LAST finger
        // lifting must dismiss the tooltip exactly like a mouse-out does
        // on desktop — Chart.js deliberately never listens to touchend
        // (its touch tooltips are meant to pin on tap), so WE clear the
        // active elements here. touchGhostGuard then swallows the
        // rAF-replayed touchstart and the synthetic mouse events the
        // browser fires at the lift spot, which would otherwise resurrect
        // the tooltip immediately.
        if (e.touches.length === 0) {
            chart._hoverDormant = true;
            chart._ghostEventsUntil = Date.now() + GHOST_EVENT_WINDOW_MS;
            clearHover();
            chart.draw();
        }
    });

    canvas.addEventListener("touchcancel", () => {
        // The gesture was interrupted (a scroll took over, Android back,
        // an incoming call) — the finger is gone exactly as if it lifted,
        // so run the same "hover ended" cleanup. Without this, a cancelled
        // drag could leave the tooltip stuck the same way touchend does.
        // ALSO finalize any two-finger measurement: a cancelled gesture
        // never gets its touchend, so without this `measuring` stays true
        // and a phantom ruler would persist while the tooltip/crosshair
        // remain suppressed (the priceDiff guards key on that flag).
        if (measuring) {
            measuring = false;
            chart._priceDiffMeasuring = false;
            measureStart = null;
            measureEnd = null;
            chart._priceDiffPinned = false;
        }
        chart._hoverDormant = true;
        chart._ghostEventsUntil = Date.now() + GHOST_EVENT_WINDOW_MS;
        clearHover();
        chart.draw();
    });

    // One refresh cycle: GET endpoint?period=... then swap the arrays and
    // redraw. The presentational config was set once at creation and is
    // untouched — except the direction color, which is DATA-derived and
    // therefore refreshed WITH the data.
    async function refresh(period = defaultPeriod, { silent = false, isStaleFollowup = false, force = false } = {}) {
        const scope = getScope();
        // A portfolio may have disappeared while this page stayed open.
        // Stock charts use their default "global" scope and remain available.
        if (scope === null || scope === undefined) return null;
        const scopeAtStart = scopeGeneration;
        const benchmarks = (getBenchmarks && getBenchmarks()) || [];
        const benchmarkParam = benchmarks.length
            ? `&benchmark=${encodeURIComponent(benchmarks.join(","))}`
            : "";
        const cacheKey = JSON.stringify([scope, period, benchmarks]);
        const requestGeneration =
            (chartRequestGenerations[period] || 0) + 1;
        chartRequestGenerations[period] = requestGeneration;

        // Background prefetches warm other periods without changing the
        // user's selection. Every visible request becomes the recovery target,
        // even if its network call below fails.
        let visibleGeneration = null;
        if (!silent) {
            requestedPeriod = period;
            visibleGeneration = ++visibleRequestGeneration;
        }

        // Only a visible request clears the ruler, even if it later fails.
        // Background prefetches must not alter the current interaction.
        if (!silent) clearMeasurement();

        try {
            // Check the frontend cache first — if the data is still
            // within its TTL, use it directly and skip the network round-
            // trip. This makes back-and-forth timeframe toggling instant.
            const ttl = LIVE_PERIODS.has(period)
                ? TTL_LIVE_MS : TTL_SETTLED_MS;
            const cached = chartCache[cacheKey];
            let data;
            let degraded = false;
            let fetchedFresh = false;
            // A stale follow-up (or explicit force) must ALWAYS hit the
            // network — never replay a cache entry, fresh or stale.
            const bypassCache = isStaleFollowup || force;
            if (cached && !bypassCache && (Date.now() - cached.fetchedAt) < ttl) {
                data = cached.data;
            } else {
                // Scope generation is part of the flight key: returning to
                // the same portfolio after invalidation must not join a read
                // that started before the change.
                const flightKey = JSON.stringify([scopeAtStart, cacheKey]);
                // A follow-up/forced refresh must not join a pending flight
                // that may itself resolve as a stale serve.
                let flight = bypassCache ? null : chartPending.get(flightKey);
                if (!flight) {
                    flight = (async () => {
                        const endpointUrl = typeof endpoint === "function"
                            ? endpoint() : endpoint;
                        const response = await fetch(
                            historyRequestUrl(endpointUrl, period, benchmarkParam)
                        );
                        if (!response.ok) throw new Error(`HTTP ${response.status}`);
                        const payload = await response.json();
                        // Stale-while-revalidate marker: non-enumerable so
                        // the reply object still serializes/compares as-is.
                        try {
                            const stale = typeof response.headers?.get === "function"
                                && response.headers.get("X-Portfoliarr-Stale") === "1";
                            Object.defineProperty(payload, "__portfoliarrStale",
                                { value: stale, enumerable: false });
                        } catch { /* marker is best-effort */ }
                        return payload;
                    })();
                    chartPending.set(flightKey, flight);
                    const cleanup = () => {
                        if (chartPending.get(flightKey) === flight) chartPending.delete(flightKey);
                    };
                    flight.then(cleanup, cleanup);
                }
                data = await flight;
                fetchedFresh = true;
                degraded = isDegradedReply(data);
                // A degraded 200 is not a complete chart. Never let it
                // poison the cache: retry and later switches must fetch a
                // real reply. An older same-period response must not replace
                // fresher data either.
                // A stale serve is painted with its indicator but NEVER
                // cached — including silent preloads — so switching to a
                // preloaded period cannot replay un-indicated stale data,
                // and the follow-up refresh always refetches.
                const servedStale = Boolean(data && data.__portfoliarrStale === true);
                if (!degraded && !servedStale && scopeAtStart === scopeGeneration &&
                    scope === getScope() &&
                    isLatestChartRequest(period, requestGeneration)) {
                    chartCache[cacheKey] = { data, fetchedAt: Date.now() };
                }
            }

            if (scopeAtStart !== scopeGeneration || scope !== getScope()) return;

            // Honest stale-serve notification (dashboard only passes the
            // callback): a fresh network reply says whether its data was
            // soft-expired. Cached replays and silent preloads stay quiet.
            if (onStaleResponse && fetchedFresh && !silent
                && visibleGeneration === visibleRequestGeneration) {
                try {
                    onStaleResponse({
                        stale: data?.__portfoliarrStale === true,
                        period, isStaleFollowup,
                    });
                } catch { /* stale UI is best-effort */ }
            }

            // Silent mode: fetch + cache only, don't repaint the chart.
            // Used by the pre-fetch loop to warm the cache without
            // causing the visible chart to jump between timeframes. A
            // degraded prefetch is dropped by the cache guard above.
            if (silent) return;

            // A slower, older request may finish after any newer visible
            // request, including another request for the SAME period.
            if (visibleGeneration !== visibleRequestGeneration) return;

            // A PARTIAL reply still priced at least one held position, so
            // it is drawn with a warning rather than discarded. Retry stays
            // available and the reply is never cached (the cache guard
            // above), so a later request can recover to a complete chart.
            if (data.valuation_status === "partial") {
                const symbols = unpricedSymbols(data);
                const message = symbols.length
                    ? `${period} chart is partial — could not price `
                    : `${period} chart is partial — some holdings could not be priced.`;
                return await schedulePaint(data, period, () =>
                    scopeAtStart === scopeGeneration && scope === getScope() &&
                    visibleGeneration === visibleRequestGeneration,
                    { statusMessage: message,
                      statusSymbols: symbols.length ? symbols : null });
            }

            // UNAVAILABLE (nothing priced anywhere in the window) is a
            // visible failure: take the same path as an HTTP error, after
            // every generation/scope guard and before any paint. A prior
            // complete chart stays on screen with its readout; the status
            // line names both timeframes.
            if (degraded) {
                const symbols = unpricedSymbols(data);
                if (lastReply === null) {
                    if (onVisibleFailure) onVisibleFailure();
                    emitPeriodSummary(period, null);
                    if (requestedMode !== mode) applyRequestedMode();
                    setChartStatus(
                        symbols.length
                            ? `${period} unavailable — could not price `
                            : `${period} unavailable.`,
                        symbols.length ? symbols : null);
                } else {
                    failedComparisonSymbols = [
                        ...((getBenchmarks && getBenchmarks()) || []),
                    ];
                    reconcileOverlaysOnFailure();
                    if (requestedMode !== mode) repaintRequestedMode();
                    const prefix =
                        `Showing ${currentPeriod} data — ${period} unavailable.`;
                    setChartStatus(
                        symbols.length ? `${prefix} Could not price ` : prefix,
                        symbols.length ? symbols : null);
                }
                return null;
            }

            // Repaint with this reply — the render half of a refresh
            // lives in paint() below so the view toggle can reuse it
            // without refetching.
            return await schedulePaint(data, period, () =>
                scopeAtStart === scopeGeneration && scope === getScope() &&
                visibleGeneration === visibleRequestGeneration);
        } catch (err) {
            if (scopeAtStart !== scopeGeneration || scope !== getScope()) return;
            console.error("chart refresh failed:", err);
            // Initial-load failure: no chart ever painted, so the readout
            // must say "unavailable" rather than appear to load forever.
            // A LATER failure keeps the old chart and its number — the old
            // active timeframe button is still on screen — but the benchmark
            // PICKER may have changed, so reconcile the overlays to match it
            // (a removed chip must not leave its line; an added chip shows
            // unavailable). Only the latest visible request may report; a
            // stale failure cannot blank a newer success.
            if (silent || visibleGeneration !== visibleRequestGeneration) return;
            if (lastReply === null) {
                if (onVisibleFailure) onVisibleFailure();
                emitPeriodSummary(period, null);
                // The initial queued draw can be superseded before any data
                // reaches the canvas. Keep the chosen view usable for retry.
                if (requestedMode !== mode) {
                    applyRequestedMode();
                }
            } else {
                failedComparisonSymbols = [...((getBenchmarks && getBenchmarks()) || [])];
                reconcileOverlaysOnFailure();
                // A newer failed timeframe may have invalidated the frame
                // that was going to apply the user's requested view.
                if (requestedMode !== mode) repaintRequestedMode();
            }
        }
    }

    // ── The render half of a refresh ────────────────────────────────────
    // Picks which series the ACTIVE VIEW paints and repaints. Extracted
    // from refresh() because the Value/Performance toggle swaps views
    // without a network round-trip: both series arrived in the same
    // reply, so a swap is a pure repaint of what we already hold.
    function resizeAndUpdateChart() {
        // A restored mobile tab can report stale or zero geometry until its
        // first layout frame. schedulePaint calls this on that frame.
        // A plain update() runs the short draw animation, so the first
        // paint and timeframe/view changes sweep in instead of snapping.
        chart.resize();
        chart.update();
    }

    // Keep every visible state change inside the accepted draw frame. The
    // second frame is the browser's next paint opportunity, not evidence
    // that pixels have physically appeared on a display.
    function applyRequestedMode() {
        mode = requestedMode;
        if (modeBar) {
            modeBar.querySelectorAll("[data-chart-mode]").forEach((b) =>
                b.classList.toggle("active", b.dataset.chartMode === mode));
        }
    }

    function schedulePaint(data, period, isCurrent,
            { reuseReply = false, statusMessage = null,
              statusSymbols = null } = {}) {
        const ticket = { isCurrent, generation: ++paintGeneration,
            scope: getScope(), scopeGeneration };
        pendingPaint = ticket;
        return new Promise((resolve, reject) => {
            requestAnimationFrame(() => {
                if (pendingPaint !== ticket || !isCurrent()) {
                    if (pendingPaint === ticket) {
                        pendingPaint = null;
                        // A newer timeframe may still be waiting on the
                        // network. Do not make a view toggle wait for it.
                        if (ticket.scopeGeneration === scopeGeneration &&
                            ticket.scope === getScope() && requestedMode !== mode) {
                            if (lastReply) repaintRequestedMode();
                            else applyRequestedMode();
                        }
                    }
                    resolve(null);
                    return;
                }
                pendingPaint = null;
                try {
                    if (!reuseReply) failedComparisonSymbols = null;
                    applyRequestedMode();
                    paint(data, period);
                    // Only an accepted visible-fetch paint sets the status:
                    // null clears a notice, a partial reply passes its
                    // warning. A view repaint passes reuseReply, and scope
                    // invalidation clears it separately.
                    if (!reuseReply) setChartStatus(statusMessage, statusSymbols);
                    syncTimeframeButtons(period);
                    const drawable = () => {
                        const area = chart.chartArea;
                        return chart.width > 0 && chart.height > 0 && area &&
                            area.right > area.left && area.bottom > area.top;
                    };
                    // A hidden or zero-sized canvas has not drawn usable
                    // content. Foreground recovery will resize and retry.
                    if (!drawable()) {
                        resolve(null);
                        return;
                    }
                    const hasData = chart.data.datasets[0].data.some((value, index) =>
                        index < chart.data.labels.length && Number.isFinite(value));
                    requestAnimationFrame(() => {
                        if (ticket.generation !== paintGeneration || !isCurrent() || !drawable()) {
                            resolve(null);
                            return;
                        }
                        try {
                            const result = { period, hasData };
                            if (hasData) perfMark("chart:paint");
                            if (onPaintComplete) onPaintComplete(result);
                            resolve(result);
                        } catch (error) {
                            reject(error);
                        }
                    });
                } catch (error) {
                    reject(error);
                }
            });
        });
    }

    function repaintRequestedMode() {
        const reply = lastReply;
        const period = currentPeriod;
        const scope = getScope();
        const epoch = scopeGeneration;
        if (!reply || scope === null || scope === undefined) return;
        schedulePaint(reply, period, () =>
            epoch === scopeGeneration && scope === getScope() && lastReply === reply,
            { reuseReply: true })
            .catch((error) => console.error("chart repaint failed:", error));
    }

    // Reconcile the chart to exactly one primary dataset plus the currently
    // visible overlays. Clearing comparisons therefore restores a true
    // single-line chart instead of leaving hidden stale datasets behind.
    function syncOverlayDatasets(overlays, plotLabels) {
        while (chart.data.datasets.length > 1 + overlays.length) {
            chart.data.datasets.pop();
        }
        for (let i = 0; i < overlays.length; i++) {
            let dataset = chart.data.datasets[i + 1];
            if (!dataset) {
                dataset = {
                    label: "",
                    data: [],
                    borderColor: () => getCompareColors()[i],
                    backgroundColor: "transparent",
                    fill: false,
                    tension: 0,
                    pointRadius: 0,
                    pointHoverRadius: 4,
                    borderWidth: 1.5,
                };
                chart.data.datasets.push(dataset);
            }
            dataset.label = overlays[i].symbol;
            // Preserve a failed benchmark's route-boundary explanation so
            // the readout can distinguish failure from a valid line that has
            // not started at the hovered date. Reset to null when a later
            // request succeeds so stale failure text cannot survive.
            dataset.compareError = overlays[i].error || null;
            const values = overlays[i].values;
            dataset.data = Array.isArray(values)
                ? values.slice(0, plotLabels.length)
                : [];
        }
    }

    // After a FAILED visible refresh, the picker may have changed since the
    // painted reply. Reconcile the overlays so the chart matches the chips:
    // a removed chip's line and readout row disappear; an added chip shows
    // an "unavailable" row. The primary line, buttons, current/requested
    // period and the caches stay untouched (the pinned "keep the old chart
    // on failure" policy).
    function reconcileOverlaysOnFailure() {
        const painted = Array.isArray(lastReply && lastReply.benchmarks)
            ? lastReply.benchmarks : [];
        const current = (getBenchmarks && getBenchmarks()) || [];
        const reconciled = reconcileOverlays(painted, current);
        comparisonMode = reconciled.length > 0
            && (chartNormalized === true || mode === "performance");
        syncOverlayDatasets(comparisonMode ? reconciled : [], chart.data.labels);
        renderComparisonReadout(comparisonReadoutIndex);
        chart.update("none");
    }

    // Render the bottom comparison readout — the legend AND live
    // performance display for every line currently on the chart. Each row
    // is marker (the line's exact color) → percentage at the requested
    // index → label (primary keeps its paint() label; overlays their
    // symbols). With no index it shows the LATEST valid point per line, so
    // the row is always meaningful, before and after any hover.
    function renderComparisonReadout(index = null) {
        if (!comparisonReadout) return;
        if (!comparisonMode) {
            comparisonReadout.hidden = true;
            comparisonReadout.textContent = "";
            return;
        }
        comparisonReadout.hidden = false;
        comparisonReadout.textContent = "";

        chart.data.datasets.forEach((dataset, datasetIndex) => {
            const values = dataset.data;
            const hasHoverIndex = index !== null && index !== undefined;
            // A hovered date is exact: if this line has not started yet,
            // show unavailable instead of borrowing a future value. Only the
            // no-hover state intentionally falls back to the latest point.
            const value = hasHoverIndex
                ? (Number.isFinite(values[index]) ? values[index] : null)
                : (() => {
                    for (let i = values.length - 1; i >= 0; i--) {
                        if (Number.isFinite(values[i])) return values[i];
                    }
                    return null;
                })();

            const item = document.createElement("div");
            item.className = "comparison-readout-item";

            const marker = document.createElement("span");
            marker.className = "comparison-readout-marker";
            // Resolve the exact same option the line uses, so a future
            // palette or dataset-order change cannot separate marker color
            // from line color.
            marker.style.background = typeof dataset.borderColor === "function"
                ? dataset.borderColor() : dataset.borderColor;

            const valueEl = document.createElement("span");
            valueEl.className = "comparison-readout-value";
            if (value === null || !Number.isFinite(value)) {
                valueEl.textContent = "—";
            } else {
                const pct = (value / 100 - 1) * 100;
                const sign = pct >= 0 ? "+" : "";
                valueEl.textContent = `${sign}${pct.toFixed(2)}%`;
                valueEl.classList.add(pct >= 0 ? "pos" : "neg");
            }

            const name = document.createElement("span");
            name.className = "comparison-readout-name";
            if (dataset.compareError) {
                name.textContent = `${dataset.label} unavailable`;
                name.title = dataset.compareError;
            } else {
                name.textContent = datasetIndex === 0
                    ? comparisonPrimaryLabel : (dataset.label || "—");
            }

            item.append(marker, valueEl, name);
            comparisonReadout.append(item);
        });
    }

    // Report the selected period's cash-flow-neutral return to the page.
    // The backend's twrr_pct is the authority: it removes buys and sells so
    // a deposit can neither fake nor dilute a return. A non-finite or
    // missing value becomes null (unavailable) — never 0, which would read
    // as a real flat result. The stock page passes no callback and is
    // untouched.
    function emitPeriodSummary(period, reply) {
        if (!onPeriodSummary) return;
        const raw = reply ? reply.twrr_pct : null;
        onPeriodSummary({
            period,
            returnPct: Number.isFinite(raw) ? raw : null,
        });
    }

    function paint(data, period) {
        lastReply = data;  // kept for instant view swaps (see modeBar)

        // A fresh series resets the readout to "latest point" until the
        // pointer moves again.
        comparisonReadoutIndex = null;

        // A new series can have different geometry. Let its first hover pick
        // the correct edge rather than inheriting the previous series' latch.
        chart._tooltipSide = null;

        // Green for a gaining period, red for a losing one: compare the
        // FIRST and LAST point of whatever series is on screen. The
        // length guard keeps an empty reply from NaN-comparing (empty
        // data just keeps the previous color). Performance view compares
        // the growth index; value view the CAD line.
        const plottingIndex = mode === "performance";
        const plotValues = plottingIndex ? data.index_values : data.values;
        const finitePlotValues = Array.isArray(plotValues)
            ? plotValues.filter(Number.isFinite) : [];
        // The TWR index may be TRUNCATED (the backend stops chaining at a
        // non-positive base — an oversold short, a withdrawn portfolio).
        // The x-axis must end where the line ends, so labels are sliced
        // to match; an absent/null index paints nothing (honest, not a
        // confident wrong line).
        const plotLabels = Array.isArray(plotValues)
            ? data.labels.slice(0, plotValues.length)
            : [];
        if (finitePlotValues.length > 0) {
            direction = finitePlotValues.at(-1) >= finitePlotValues[0]
                ? "up" : "down";
            chart.data.datasets[0].borderColor =
                CHART_COLORS[direction].line;
        }
        chart.data.labels = plotLabels;
        chart.data.datasets[0].data =
            Array.isArray(plotValues) ? plotValues : [];
        chart.data.datasets[0].label = data.normalized === true
            ? `${datasetLabel} (growth of $100)`
            : (plottingIndex ? "Growth of $100 (TWR)" : datasetLabel);
        // Cost-basis series: present ONLY on the portfolio endpoint
        // (data.costs) — the stock page's reply lacks it, so lastCosts
        // stays null and the chart stays a single line. The cost LINE
        // is drawn by the costLine plugin (afterDatasetsDraw), not a
        // Chart.js dataset, so the y-axis never reflows when it
        // appears/disappears. Performance view SUPPRESSES it too: a
        // growth index has no "cost basis" left to compare — the flows
        // were already removed, so showing one would double-count.
        lastCosts = (!plottingIndex && Array.isArray(data.costs))
            ? data.costs : null;
        // Dashboard comparisons belong only beside the TWR index. Stock
        // comparison replies explicitly mark their primary line normalized.
        // comparisonMode is the ONE switch for date-only tooltips + the
        // bottom readout, so both pages behave identically.
        const paintedOverlays = Array.isArray(data.benchmarks) ? data.benchmarks : [];
        const selectedOverlays = (getBenchmarks && getBenchmarks()) || [];
        const failedSelection = failedComparisonSymbols &&
            failedComparisonSymbols.length === selectedOverlays.length &&
            failedComparisonSymbols.every((symbol, i) => symbol === selectedOverlays[i]);
        const overlays = failedSelection
            ? reconcileOverlays(paintedOverlays, selectedOverlays) : paintedOverlays;
        comparisonMode = overlays.length > 0
            && (data.normalized === true || plottingIndex);
        syncOverlayDatasets(comparisonMode ? overlays : [], plotLabels);
        chartNormalized = data.normalized === true;
        // The Chart.js legend stays off always — the bottom DOM readout is
        // the comparison legend, and a plain single-line chart needs none.
        chart.options.plugins.legend.display = false;
        renderComparisonReadout();
        // Rebuild the axis-text plan BEFORE the redraw: the tick
        // callback reads xTickLabels at draw time, so it must
        // describe the NEW series, not the previous one. The target
        // adapts to the chart's current width (fewer labels on phones).
        lastLabels = plotLabels;
        const target = tickTargetForWidth(canvas.parentElement.clientWidth);
        xTickLabels = buildXTickLabels(plotLabels, target);
        // Set currentPeriod BEFORE chart.update() so the prevCloseLine
        // plugin sees the correct period during the synchronous redraw.
        // If the fetch failed, we never reach here (the throw skips
        // this line), so the period stays correct for the old data.
        currentPeriod = period;
        resizeAndUpdateChart();
        // Hand the period's first/last values back to the caller so
        // page scripts can derive a period return (e.g. the stock
        // page's change pill). Only fires when there are at least two
        // points — a single bar can't define a direction.
        if (onPeriodData && finitePlotValues.length > 1) {
            onPeriodData({
                firstValue: finitePlotValues[0],
                lastValue: finitePlotValues.at(-1),
                period,
            });
        }
        // The readout follows the data that actually reached the canvas.
        // Runs on a mode-only repaint too, handing back the same twrr_pct —
        // the metric is mode-independent.
        emitPeriodSummary(period, data);
    }

    // The highlighted button describes the data that successfully reached
    // the canvas, not merely the last button clicked. A failed request leaves
    // the previous chart and its matching button intact.
    function syncTimeframeButtons(period) {
        buttonBar.querySelectorAll(".time-btn").forEach((button) => {
            button.classList.toggle(
                "active", button.textContent.trim() === period
            );
        });
    }

    // Timeframe buttons: ONE delegated listener on the button bar. The
    // buttons are static HTML (never rebuilt), so a direct listener would
    // work too — delegation simply matches the watchlist/ledger pattern
    // and keeps every click handler in the same style.
    buttonBar.addEventListener("click", (event) => {
        // Ignore clicks that land on the bar itself (the gap between
        // buttons).
        const btn = event.target.closest(".time-btn");
        if (!btn) return;

        // textContent is the period key: "1D", "5D", "3M"... — exactly
        // what the backend's PERIOD_MAP expects. No separate map to keep
        // in sync.
        const period = btn.textContent.trim();

        // Keep the current button selected until this request succeeds. The
        // refresh path selects the new button only after its data paints.
        refresh(period);
    });

    // Retry the active request, not whatever button happens to be
    // highlighted: the old chart and its button stay on screen while a
    // newer period was unavailable. The cached entry is removed first so
    // the retry always reaches the network, then the normal guarded
    // refresh keeps every in-flight and generation rule.
    if (chartRetry) {
        chartRetry.addEventListener("click", () => {
            const period = requestedPeriod;
            forgetCachedPeriod(period);
            refresh(period);
        });
    }

    // History is not part of the 60-second quote poll, but a failed initial
    // request must recover when a stale mobile tab reconnects or returns to
    // the foreground. A cache hit is useful too: paint() still forces the
    // layout-aware resize that repairs a canvas measured while hidden.
    function recoverActiveChart() {
        refresh(requestedPeriod);
    }
    window.addEventListener("online", recoverActiveChart);
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) recoverActiveChart();
    });

    // ── View toggle (portfolio chart only) ─────────────────────────────
    // The stock page passes no modeBar, so this whole block never exists
    // there. Swapping Value ⇄ Performance NEVER re-fetches — the value
    // line and the growth index arrived in the same reply, so a swap is
    // a pure repaint. The choice is persisted (like every preference),
    // so the chart reopens on the view you left open.
    if (modeBar) {
        // Sync the buttons to the view we START on (localStorage, default
        // "value") so the toggle never disagrees with the line it owns.
        modeBar.querySelectorAll("[data-chart-mode]").forEach((b) =>
            b.classList.toggle("active", b.dataset.chartMode === mode));
        modeBar.addEventListener("click", (event) => {
            const btn = event.target.closest("[data-chart-mode]");
            if (!btn || btn.dataset.chartMode === requestedMode) return;
            clearMeasurement();
            requestedMode = btn.dataset.chartMode;
            localStorage.setItem("chartMode", requestedMode);
            // Nothing fetched yet (first load failed) → just the buttons
            // are switched; the next successful refresh paints the view.
            if (!lastReply && !pendingPaint) {
                applyRequestedMode();
            } else if (!pendingPaint || !pendingPaint.isCurrent()) {
                repaintRequestedMode();
            }
        });
    }

    return {
        chart,
        refresh,
        invalidate() {
            ++scopeGeneration;
            ++visibleRequestGeneration;
            ++paintGeneration;
            pendingPaint = null;
            lastReply = null;
            failedComparisonSymbols = null;
            lastCosts = null;
            // The old portfolio's previous close must not be drawn over the
            // new scope's 1D line before its summary arrives.
            prevClose = null;
            setChartStatus(null);
            clearMeasurement();
            chart.data.labels = [];
            chart.data.datasets.forEach((dataset) => { dataset.data = []; });
            // With no old data left to show, keep the selected view in sync
            // while the new portfolio's history is still pending.
            applyRequestedMode();
            chart.update("none");
            if (comparisonReadout) comparisonReadout.replaceChildren();
            emitPeriodSummary(requestedPeriod, null);
        },
        reload() {
            return refresh(requestedPeriod);
        },
        repaintComparisonReadout() {
            // Primary borderColor is a resolved string, while overlay colors
            // are scriptable functions. Refresh both sides of that contract:
            // replace the primary color, rebuild DOM markers from the live
            // palette, then redraw scriptable overlay lines and the gradient.
            chart.data.datasets[0].borderColor =
                CHART_COLORS[direction].line;
            // The y-grid color is read from CSS ONCE at build time; a theme
            // flip must re-read it here or the horizontal grid lines keep
            // the old theme's color until a full page reload.
            chart.options.scales.y.grid.color =
                getComputedStyle(document.documentElement)
                    .getPropertyValue("--border-subtle").trim();
            renderComparisonReadout(comparisonReadoutIndex);
            chart.update("none");
        },
        updatePrevClose(val) {
            const changed = !Object.is(prevClose, val);
            prevClose = val;
            if (changed && currentPeriod === "1D" && mode !== "performance" &&
                !chartNormalized && chart.data.datasets[0].data.length) {
                chart.update("none");
            }
        },
        clearMeasurement() {
            clearMeasurement();
        },
    };
}

// ---------------------------------------------------------------------------
// PROFILE DROPDOWN — wires the user-menu dropdown in the navbar's
// top-right corner. The dropdown contains a single "Preferences" link
// that navigates to /preferences. All preference logic lives in
// preferences.js (loaded only on that page).
// ---------------------------------------------------------------------------

(function initProfileMenu() {
    const profileBtn = document.getElementById("profile-btn");
    const dropdown = document.getElementById("profile-dropdown");
    if (!profileBtn || !dropdown) return;

    // Log out (the POST form in the dropdown): drop this browser's summary
    // and ledger snapshots before the session ends.
    const logoutForm = typeof dropdown.querySelector === "function"
        ? dropdown.querySelector("form") : null;
    logoutForm?.addEventListener("submit", () => {
        try { clearPortfolioSummarySnapshots(); } catch { /* best-effort */ }
    });

    // --- Dropdown open/close ---
    profileBtn.addEventListener("click", () => {
        const open = !dropdown.hidden;
        dropdown.hidden = open;
        profileBtn.setAttribute("aria-expanded", !open);
    });

    // Close on click outside (but not on the button or inside the dropdown).
    document.addEventListener("click", (e) => {
        if (!dropdown.hidden &&
            !dropdown.contains(e.target) &&
            !profileBtn.contains(e.target)) {
            dropdown.hidden = true;
            profileBtn.setAttribute("aria-expanded", "false");
        }
    });

    // Escape key closes the dropdown and returns focus to the button.
    dropdown.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            dropdown.hidden = true;
            profileBtn.setAttribute("aria-expanded", "false");
            profileBtn.focus();
        }
    });

    // Follow OS theme changes live when no explicit choice is saved.
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    mql.addEventListener("change", (e) => {
        if (!localStorage.getItem("theme")) {
            document.documentElement.classList.toggle("dark", e.matches);
            CHART_COLORS = getChartColors();
            document.dispatchEvent(new CustomEvent("themechange",
                { detail: { dark: e.matches } }));
        }
    });
})();
