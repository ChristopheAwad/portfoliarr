// ---------------------------------------------------------------------------
// PREFERENCES PAGE — reads/writes localStorage for theme and default
// ledger sort. Runs only on /preferences (preferences.html).
// ---------------------------------------------------------------------------

(function initPreferences() {
    const root = document.documentElement;
    const mql = window.matchMedia("(prefers-color-scheme: dark)");

    // --- Theme ---
    const themeSelect = document.getElementById("pref-theme");
    if (themeSelect) {
        // Sync to current state.
        const saved = localStorage.getItem("theme");
        themeSelect.value = saved === "dark" || saved === "light" ? saved : "system";

        themeSelect.addEventListener("change", () => {
            const value = themeSelect.value;
            if (value === "system") {
                localStorage.removeItem("theme");
                root.classList.toggle("dark", mql.matches);
            } else {
                localStorage.setItem("theme", value);
                root.classList.toggle("dark", value === "dark");
            }
            // Refresh chart colors and notify page scripts.
            if (typeof getChartColors === "function") {
                CHART_COLORS = getChartColors();
            }
            document.dispatchEvent(new CustomEvent("themechange",
                { detail: { dark: root.classList.contains("dark") } }));
        });
    }

    // --- Default ledger sort ---
    const sortColSelect = document.getElementById("pref-sort-col");
    const sortDirBtn = document.getElementById("pref-sort-dir-btn");
    const sortDirIcon = document.getElementById("pref-sort-dir-icon");

    if (sortColSelect && sortDirBtn && sortDirIcon) {
        // Load saved default sort.
        let defaultSort = null;
        try {
            const raw = localStorage.getItem("ledgerDefaultSort");
            if (raw) {
                defaultSort = JSON.parse(raw);
                if (!defaultSort.col || !["asc", "desc"].includes(defaultSort.dir)) {
                    defaultSort = null;
                }
            }
        } catch { /* corrupt data — ignore */ }

        // Sync UI.
        function syncUI() {
            if (defaultSort) {
                sortColSelect.value = defaultSort.col;
                sortDirBtn.disabled = false;
                sortDirIcon.textContent = defaultSort.dir === "asc" ? "▲" : "▼";
            } else {
                sortColSelect.value = "";
                sortDirBtn.disabled = true;
                sortDirIcon.textContent = "▼";
            }
        }
        syncUI();

        // Column change.
        sortColSelect.addEventListener("change", () => {
            const col = sortColSelect.value;
            if (!col) {
                defaultSort = null;
                localStorage.removeItem("ledgerDefaultSort");
            } else {
                const dir = col === "ticker" ? "asc" : "desc";
                defaultSort = { col, dir };
                localStorage.setItem("ledgerDefaultSort", JSON.stringify(defaultSort));
            }
            sortDirBtn.disabled = !col;
            syncUI();
        });

        // Direction toggle.
        sortDirBtn.addEventListener("click", () => {
            if (!defaultSort) return;
            defaultSort.dir = defaultSort.dir === "asc" ? "desc" : "asc";
            localStorage.setItem("ledgerDefaultSort", JSON.stringify(defaultSort));
            syncUI();
        });
    }

    // --- Show closed positions ---
    // OFF (default): the ledger hides tickers you hold zero shares of.
    // Stored as the STRING "true"/"false" — the privacy-eye convention:
    // compared with === "true", so an absent key cleanly means OFF and a
    // corrupt value can never mean ON. ledger.js re-reads this key on
    // every render, so a flip here reaches the ledger page (even open in
    // another tab) within one 60s poll — no storage events, no reload.
    const showClosedToggle = document.getElementById("pref-show-closed");
    if (showClosedToggle) {
        showClosedToggle.checked =
            localStorage.getItem("showClosedPositions") === "true";

        showClosedToggle.addEventListener("change", () => {
            localStorage.setItem(
                "showClosedPositions", String(showClosedToggle.checked));
        });
    }
})();

// Portfolios are stored on the server. This page edits the ordered list;
// common.js keeps the browser's selected ID in sync with other tabs.
(function managePortfolios() {
    const list = document.getElementById("portfolio-list");
    const form = document.getElementById("portfolio-create");
    const errorEl = document.getElementById("portfolio-error");
    if (!list || !form) return;

    function report(message) {
        errorEl.textContent = message;
        errorEl.hidden = !message;
    }
    function broadcast() {
        localStorage.setItem("portfolioRevision", String(Date.now()));
    }
    async function mutate(url, method, body) {
        report("");
        try {
            const response = await fetch(url, {
                method, headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
            });
            if (!response.ok) {
                const payload = await response.json().catch(() => null);
                report(payload?.error || `Could not update portfolio (HTTP ${response.status})`);
                return null;
            }
            const result = response.status === 204 ? true : await response.json();
            await refreshPortfolioList();
            broadcast();
            return result;
        } catch (error) {
            report("Could not reach the server.");
            return null;
        }
    }
    function button(text, action, label, disabled = false) {
        const el = document.createElement("button");
        el.type = "button";
        el.textContent = text;
        el.dataset.action = action;
        el.setAttribute("aria-label", label);
        el.disabled = disabled;
        return el;
    }
    function render() {
        list.replaceChildren();
        knownPortfolios.forEach((portfolio, index) => {
            const row = document.createElement("li");
            row.dataset.id = portfolio.id;
            const name = document.createElement("span");
            name.textContent = portfolio.name;
            row.append(name,
                button("↑", "up", `Move ${portfolio.name} up`, index === 0),
                button("↓", "down", `Move ${portfolio.name} down`,
                       index === knownPortfolios.length - 1),
                button("Rename", "rename", `Rename ${portfolio.name}`),
                button("Delete", "delete", `Delete ${portfolio.name}`,
                       knownPortfolios.length === 1));
            list.append(row);
        });
    }
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const created = await mutate("/api/portfolios", "POST",
            { name: form.elements.name.value });
        if (created) {
            form.reset();
            setActivePortfolio(created.id);
        }
    });
    list.addEventListener("click", async (event) => {
        const target = event.target.closest("button[data-action]");
        const row = target?.closest("li[data-id]");
        if (!row) return;
        const id = Number(row.dataset.id);
        const portfolio = knownPortfolios.find((item) => item.id === id);
        if (!portfolio) return;
        const action = target.dataset.action;
        if (action === "up" || action === "down") {
            await mutate(`/api/portfolios/${id}/move`, "PATCH", { direction: action });
        } else if (action === "rename") {
            const name = await showPrompt({ title: `Rename ${portfolio.name}`,
                message: "Enter a unique portfolio name (up to 60 characters).",
                placeholder: portfolio.name, confirmLabel: "Rename" });
            if (name !== null) {
                const renamed = await mutate(`/api/portfolios/${id}`, "PATCH", { name });
                if (renamed) {
                    window.dispatchEvent(
                        new CustomEvent("portfoliarr:widgets-reload"));
                }
            }
        } else if (action === "delete") {
            const name = await showPrompt({ title: `Delete ${portfolio.name}?`,
                message: `Type ${portfolio.name} to delete this portfolio and ALL its transactions. This cannot be undone.`,
                placeholder: portfolio.name, confirmLabel: "Delete", danger: true });
            if (name === null) return;
            if (name !== portfolio.name) {
                report("The typed name does not match.");
                return;
            }
            const deleted = await mutate(`/api/portfolios/${id}`, "DELETE", { name });
            if (deleted) {
                const userId = (typeof getCurrentUserId === "function")
                    ? getCurrentUserId() : null;
                if (typeof removePortfolioSummarySnapshot === "function") {
                    removePortfolioSummarySnapshot(userId, id);
                } else if (userId) {
                    try {
                        localStorage.removeItem(`portfoliarr_summary_v1:${userId}:${id}`);
                    } catch { /* best-effort */ }
                }
                window.dispatchEvent(
                    new CustomEvent("portfoliarr:widgets-reload"));
            }
        }
    });
    document.addEventListener("portfoliolistchange", render);
    portfolioReady.then(render);
})();

// ---------------------------------------------------------------------------
// PEOPLE — user accounts for this server (the People card above the
// password and About cards). Same shapes as managePortfolios on purpose:
// one fetch helper per form, one error element per form, and
// typed-confirmation prompts for anything destructive. The SERVER
// re-checks every rule (owner role, self-delete, last user, confirming
// name); the JS simply never shows the controls that would be refused —
// you only see Delete on OTHER people's rows, because deleting your own
// signed-in account is always refused.
//
// The template renders this card for the OWNER only. For everyone else
// there is no card here, so this IIFE returns before any /api/users
// request — regular accounts never touch the People endpoints.
//
// 401s never reach our handlers: common.js's fetch hook bounces the
// browser to /auth/login the moment the session is gone.
// ---------------------------------------------------------------------------
(function managePeople() {
    const card = document.getElementById("people-card");
    if (!card) return;
    // The signed-in person's id (stamped by the template): the owner of
    // THIS session's rows. It drives which rows get a Delete control.
    const currentUid = Number(card.dataset.currentUid);

    const list = document.getElementById("people-list");
    const form = document.getElementById("people-create");
    const peopleError = document.getElementById("people-error");
    const signupToggle = document.getElementById("allow-signup");
    if (!list || !form || !peopleError) return;

    function reportPeople(message) {
        peopleError.textContent = message;
        peopleError.hidden = !message;
    }

    async function request(path, options, onFail) {
        try {
            const response = await fetch(path, options);
            if (!response.ok && response.status !== 401) {
                const payload = await response.json().catch(() => null);
                onFail(payload?.error
                    || `Could not update people (HTTP ${response.status})`);
                return null;
            }
            return response;
        } catch {
            onFail("Could not reach the server.");
            return null;
        }
    }

    async function loadPeople() {
        reportPeople("");
        loadSignupSetting();
        const response = await request("/api/users", { method: "GET" },
            reportPeople);
        if (!response || !response.ok) return;
        const users = await response.json();
        list.replaceChildren();
        for (const user of users) {
            const row = document.createElement("li");
            row.dataset.id = user.id;
            const name = document.createElement("span");
            name.textContent = user.id === currentUid
                ? `${user.username} (you)` : user.username;
            row.append(name);
            // Only OTHER people's rows carry a Delete control — the
            // signed-in account is its own (the server would refuse a
            // self-delete with 400 anyway). Self sign-out is the
            // navbar's Log out button.
            if (user.id !== currentUid) {
                row.append(button("Delete", `Delete ${user.username}`));
            }
            list.append(row);
        }
    }

    function button(text, label, disabled = false) {
        const el = document.createElement("button");
        el.type = "button";
        el.dataset.action = "delete";
        el.textContent = text;
        el.setAttribute("aria-label", label);
        el.disabled = disabled;
        return el;
    }

    // The open sign-up switch: read once per card boot, flip on change.
    // A failed toggle reports in the note line and reverts the checkbox
    // so the picture never lies about the server's state.
    function loadSignupSetting() {
        if (!signupToggle) return;
        request("/api/auth/signup-toggle", { method: "GET" },
            reportPeople).then((response) => {
            if (response && response.ok) {
                response.json().then((payload) => {
                    signupToggle.checked = payload.allow === true;
                });
            }
        });
    }

    if (signupToggle) signupToggle.addEventListener("change", async () => {
        const on = signupToggle.checked;
        const response = await request("/api/auth/signup-toggle", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ allow: on }),
        }, reportPeople);
        if (response && response.ok) {
            // Re-pin the acknowledged value: a slow boot-time GET could
            // otherwise repaint the stale (pre-click) state.
            signupToggle.checked = on;
            showToast(on ? "Open sign-up is on" : "Open sign-up is off",
                "success");
        } else {
            signupToggle.checked = !on;
        }
    });

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const username = form.elements.username.value.trim();
        const password = form.elements.password.value;
        const response = await request("/api/users", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ username, password }),
        }, reportPeople);
        if (response && response.ok) {
            form.reset();
            await loadPeople();
            showToast(`${username} is added`, "success");
        }
    });

    // The typed-confirmation delete: one round trip, one prompt. Both
    // fetches ride the same request() helper as everything else in the
    // card, so a dropped connection reports "Could not reach the
    // server." like every other action.
    list.addEventListener("click", async (event) => {
        const target = event.target.closest("button[data-action]");
        const row = target?.closest("li[data-id]");
        if (!row) return;
        const id = Number(row.dataset.id);
        const response = await request("/api/users", { method: "GET" },
            reportPeople);
        if (!response || !response.ok) return;
        const users = await response.json();
        const person = users.find((item) => item.id === id);
        if (!person) return;
        const typed = await showPrompt({
            title: `Delete ${person.username}?`,
            message: `Type ${person.username} to delete this person and ALL their portfolios, transactions, and watchlist. This cannot be undone.`,
            placeholder: person.username, confirmLabel: "Delete",
            danger: true });
        if (typed === null) return;
        if (typed !== person.username) {
            reportPeople("The typed username does not match.");
            return;
        }
        const response2 = await request(`/api/users/${id}`, {
            method: "DELETE",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ username: person.username }),
        }, reportPeople);
        if (response2 && response2.status === 204) {
            await loadPeople();
            showToast(`${person.username} is deleted`, "success");
        } else if (response2 && response2.status !== 401) {
            const payload = await response2.json().catch(() => null);
            reportPeople(payload?.error
                || `Could not delete ${person.username}.`);
        }
    });

    loadPeople();
})();

// ---------------------------------------------------------------------------
// OWN PASSWORD — every signed-in account changes its OWN password here.
// This runs independently of the People card, so a regular account keeps
// the password flow (and its error line) without the owner-only People
// markup or requests.
// ---------------------------------------------------------------------------
(function manageOwnPassword() {
    const form = document.getElementById("password-change");
    const errorEl = document.getElementById("password-error");
    if (!form || !errorEl) return;

    function reportPassword(message) {
        errorEl.textContent = message;
        errorEl.hidden = !message;
    }

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const current = form.elements.current_password.value;
        const next = form.elements.new_password.value;
        const confirm = form.elements.confirm_password.value;
        if (next !== confirm) {
            reportPassword("The two new passwords do not match.");
            return;
        }
        try {
            const response = await fetch("/api/auth/password", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ current_password: current,
                                       new_password: next }),
            });
            if (response.status === 204) {
                form.reset();
                reportPassword("");
                showToast("Password changed", "success");
                window.dispatchEvent(
                    new CustomEvent("portfoliarr:widgets-reload"));
                return;
            }
            if (response.status !== 401) {
                const payload = await response.json().catch(() => null);
                reportPassword(payload?.error
                    || `Could not change password (HTTP ${response.status})`);
            }
        } catch {
            reportPassword("Could not reach the server.");
        }
    });
})();

// ---------------------------------------------------------------------------
// PHONE WIDGETS — the read-only tokens the Android home-screen widget uses
// (#51). The PHONE creates a token when the user connects a widget; this
// card only lists them and offers Revoke. The plaintext token is never
// present here: the server returns it once, to the phone, and stores only
// a hash. Revoking makes the widget show its connect state on the next
// refresh. Same shapes as the cards above: one fetch helper, one error
// line, a toast on success.
// ---------------------------------------------------------------------------
(function manageWidgetTokens() {
    const list = document.getElementById("widget-list");
    const errorEl = document.getElementById("widget-error");
    if (!list) return;

    function report(message) {
        errorEl.textContent = message;
        errorEl.hidden = !message;
    }

    function day(iso) {
        if (!iso) return "";
        const date = new Date(iso);
        if (Number.isNaN(date.getTime())) return "";
        const month = String(date.getMonth() + 1).padStart(2, "0");
        const dayOfMonth = String(date.getDate()).padStart(2, "0");
        return `${date.getFullYear()}-${month}-${dayOfMonth}`;
    }

    let firstLoad = true;
    let loadSequence = 0;

    function render(tokens) {
        const safeTokens = Array.isArray(tokens) ? tokens : [];
        list.replaceChildren();
        if (!safeTokens.length) {
            const empty = document.createElement("li");
            empty.textContent = "No widgets connected yet...";
            list.append(empty);
            return;
        }
        for (const token of safeTokens) {
            const row = document.createElement("li");
            row.dataset.id = token.id;
            // A watchlist token names no portfolio (#59); label it plainly.
            // A portfolio token whose portfolio row is gone (only via a
            // manual DB edit) still deserves a label.
            const displayName = token.scope === "watchlist"
                ? "Watchlist" : (token.portfolio_name ?? "Portfolio");
            const name = document.createElement("span");
            name.textContent = displayName;
            // Dates arrive as ISO UTC from the server; show the local day.
            const meta = document.createElement("small");
            const used = token.last_used_at
                ? `last used ${day(token.last_used_at)}` : "never used";
            meta.textContent = `created ${day(token.created_at)} · ${used}`;
            const revoke = document.createElement("button");
            revoke.type = "button";
            revoke.dataset.action = "revoke";
            revoke.textContent = "Revoke";
            revoke.setAttribute(
                "aria-label", `Revoke widget access to ${displayName}`);
            row.append(name, meta, revoke);
            list.append(row);
        }
    }

    async function load() {
        const sequence = ++loadSequence;
        report("");
        if (firstLoad) {
            list.replaceChildren();
            const loading = document.createElement("li");
            loading.textContent = "Loading widgets...";
            list.append(loading);
        }
        try {
            const response = await fetch("/api/widget/tokens");
            if (sequence !== loadSequence) return;
            if (!response.ok) {
                list.replaceChildren();
                report(`Could not load widgets (HTTP ${response.status})`);
                return;
            }
            const tokens = await response.json();
            if (sequence !== loadSequence) return;
            firstLoad = false;
            render(Array.isArray(tokens) ? tokens : []);
        } catch {
            if (sequence !== loadSequence) return;
            list.replaceChildren();
            report("Could not reach the server.");
        }
    }

    list.addEventListener("click", async (event) => {
        const target = event.target.closest("button[data-action='revoke']");
        const row = target?.closest("li[data-id]");
        if (!target || !row || target.disabled) return;
        const confirmed = await showConfirm({
            title: "Revoke this widget?",
            message: "The widget stops updating until you connect it again.",
            confirmLabel: "Revoke", danger: true,
        });
        if (!confirmed) return;
        if (target.disabled) return;
        target.disabled = true;
        report("");
        try {
            const response = await fetch(
                `/api/widget/tokens/${encodeURIComponent(row.dataset.id)}`,
                { method: "DELETE" });
            if (response.status === 204) {
                showToast("Widget access revoked", "success");
                await load();
            } else {
                report(`Could not revoke the widget (HTTP ${response.status})`);
            }
        } catch {
            report("Could not reach the server.");
        } finally {
            target.disabled = false;
        }
    });

    window.addEventListener("portfoliarr:widgets-reload", () => { load(); });

    load();
})();

// ---------------------------------------------------------------------------
// PERFORMANCE — the Performance card reads /api/perf once and on demand.
// Metric keys are bounded (endpoints, cache outcomes, pages), so this is a
// handful of lists, never per-ticker data.
// ---------------------------------------------------------------------------
(function managePerformance() {
    const card = document.getElementById("perf-card");
    if (!card) return;
    const readout = document.getElementById("perf-readout");
    const errorEl = document.getElementById("perf-error");
    const refresh = document.getElementById("perf-reload");
    const toggle = document.getElementById("telemetry-enabled");
    const weekly = document.getElementById("telemetry-report");
    const weeklyStatus = document.getElementById("telemetry-report-status");
    const results = document.getElementById("telemetry-results");
    const status = document.getElementById("telemetry-status");
    const toggleError = document.getElementById("telemetry-error");
    let enabled = null;
    let revision = 0;
    let saving = false;

    function report(message) {
        errorEl.textContent = message;
        errorEl.hidden = !message;
    }

    function row(label, value) {
        const el = document.createElement("div");
        el.className = "pref-row";
        const name = document.createElement("span");
        name.className = "pref-label";
        name.textContent = label;
        const number = document.createElement("span");
        number.textContent = value;
        el.append(name, number);
        return el;
    }

    function heading(text) {
        const el = document.createElement("p");
        el.className = "perf-heading";
        el.textContent = text;
        return el;
    }

    function byP95(a, b) { return b.p95_ms - a.p95_ms; }
    function ms(value) { return `${Math.round(value)} ms`; }
    function plural(count, word) {
        return `${count} ${word}${count === 1 ? "" : "s"}`;
    }

    function renderWeekly(data) {
        results.replaceChildren();
        if (data.first_event_minute === null) {
            weeklyStatus.textContent = "No measurements yet. Open Dashboard or Ledger to collect timings.";
            return;
        }
        weeklyStatus.textContent = "These counts cover measurements this server received.";
        for (const [key, label] of [
            ["dashboard_chart", "Dashboard chart"], ["dashboard_summary", "Dashboard summary"],
            ["ledger_rows", "Ledger rows"],
        ]) {
            const count = data.sections[key];
            const ready = count.ready ? `${count.slow} of ${count.ready} took over 2 seconds` : "No completed loads";
            const detail = [`${count.failed} failed`, `${count.unfinished} unfinished`];
            if (key !== "dashboard_summary") detail.unshift(`${count.empty} without data`);
            results.append(row(label, `${ready}. ${detail.join(", ")}.`));
        }
        if (data.recent_slow_chart.length) {
            results.append(heading("Latest slow chart loads"));
            for (const event of data.recent_slow_chart) {
                const time = new Date(event.minute * 60000).toLocaleString(undefined,
                    { dateStyle: "short", timeStyle: "short" });
                results.append(row(time, `${(event.duration_ms / 1000).toFixed(2)} s, ${event.viewport} screen`));
            }
        }
        results.append(heading("Saves and paste imports"));
        const reasons = { validation: "invalid input", not_found: "not found",
            unquotable: "quote unavailable", rejected: "request rejected", internal: "server error",
            format: "input format", write: "could not write", no_eligible_rows: "no eligible rows" };
        const outcomes = { success: "succeeded", partial: "partly succeeded", failed: "failed" };
        for (const [key, label] of [
            ["save_create", "Add trade"], ["save_edit", "Edit trade"],
            ["import_preview", "Preview paste"], ["import_commit", "Import paste"],
        ]) {
            const action = data.actions[key];
            const counts = [];
            for (const outcome of Object.keys(outcomes)) {
                for (const [reason, count] of Object.entries(action.outcomes[outcome] || {})) {
                    counts.push(`${count} ${outcomes[outcome]}${reasons[reason] ? ` (${reasons[reason]})` : ""}`);
                }
            }
            results.append(row(label, counts.join(", ") || "No requests"));
        }
    }

    async function telemetryRequest(path, options) {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 5000);
        try {
            const response = await fetch(`/api/telemetry/${path}`,
                { ...options, signal: controller.signal });
            if (!response.ok) throw new Error("Telemetry request failed");
            return await response.json();
        } finally {
            clearTimeout(timeout);
        }
    }

    function showToggleError(message) {
        toggleError.textContent = message;
        toggleError.hidden = !message;
    }

    function renderSetting(value) {
        enabled = value;
        toggle.checked = value === true;
        toggle.disabled = value === null;
        weekly.hidden = value !== true;
        if (weekly.hidden) {
            weeklyStatus.textContent = "";
            results.replaceChildren();
        }
    }

    async function loadWeekly(ticket) {
        if (!enabled) return;
        weeklyStatus.textContent = "Loading the weekly report.";
        try {
            const data = await telemetryRequest("report");
            if (ticket === revision) renderWeekly(data);
        } catch {
            if (ticket !== revision) return;
            results.replaceChildren();
            weeklyStatus.textContent = "The weekly report is unavailable. Try Refresh.";
        }
    }

    async function loadSetting(ticket) {
        try {
            const data = await telemetryRequest("settings");
            if (ticket !== revision) return false;
            renderSetting(data.enabled);
            return true;
        } catch {
            if (ticket === revision) {
                renderSetting(null);
                showToggleError("Could not check whether collection is on. Try Refresh.");
            }
            return false;
        }
    }

    function reloadTelemetry() {
        if (!toggle || saving) return;
        const ticket = ++revision;
        showToggleError("");
        status.textContent = "";
        loadSetting(ticket).then((ok) => { if (ok && ticket === revision) loadWeekly(ticket); });
    }

    toggle?.addEventListener("click", (event) => { if (saving) event.preventDefault(); });
    toggle?.addEventListener("change", async () => {
        if (saving || enabled === null) return;
        const desired = toggle.checked;
        const ticket = ++revision;
        saving = true;
        toggle.setAttribute("aria-disabled", "true");
        refresh.setAttribute("aria-disabled", "true");
        showToggleError("");
        status.textContent = "Saving…";
        try {
            const data = await telemetryRequest("settings", { method: "PUT",
                headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: desired }) });
            renderSetting(data.enabled);
            status.textContent = data.enabled ? "Collection is on. Open Dashboard or Ledger to begin."
                : "Collection is off.";
        } catch {
            status.textContent = "";
            if (await loadSetting(ticket)) showToggleError("Could not confirm the change. Check the switch and try again.");
        } finally {
            saving = false;
            toggle.removeAttribute("aria-disabled");
            refresh.removeAttribute("aria-disabled");
        }
        loadWeekly(ticket);
    });

    function uptime(seconds) {
        if (!Number.isFinite(seconds)) return "—";
        const minutes = Math.floor(seconds / 60);
        if (minutes < 60) return `${minutes} min`;
        const hours = Math.floor(minutes / 60);
        return `${hours} h ${minutes % 60} min`;
    }

    function render(payload) {
        readout.replaceChildren();
        readout.append(
            row("Uptime", uptime(payload.uptime_s)),
            row("Requests", String(payload.requests_total ?? "—")),
        );
        const metrics = Array.isArray(payload.metrics) ? payload.metrics : [];

        const pageLoads = metrics
            .filter((item) => item.name === "client.page_load")
            .sort(byP95);
        if (pageLoads.length) {
            readout.append(heading("Page loads"));
            for (const item of pageLoads) {
                readout.append(row(
                    item.tags.page,
                    `${plural(item.count, "load")} · avg ${ms(item.avg_ms)} · ` +
                    `p95 ${ms(item.p95_ms)}`));
            }
        }

        const byEndpoint = new Map();
        for (const item of metrics) {
            if (!item.name.startsWith("http.") || item.count === 0) continue;
            const name = item.name.slice("http.".length);
            const existing = byEndpoint.get(name);
            if (!existing) {
                byEndpoint.set(name, {
                    name, count: item.count, p95_ms: item.p95_ms,
                });
            } else {
                existing.count += item.count;
                existing.p95_ms = Math.max(existing.p95_ms, item.p95_ms);
            }
        }
        const endpoints = [...byEndpoint.values()].sort(byP95).slice(0, 5);
        if (endpoints.length) {
            readout.append(heading("Slowest endpoints"));
            for (const item of endpoints) {
                readout.append(row(
                    item.name,
                    `p95 ${ms(item.p95_ms)} · ${plural(item.count, "call")}`));
            }
        }

        const cacheNames = [
            "market.get_quote", "market.get_history", "market.get_name",
            "market.get_profile", "market.get_financials",
            "market.get_events", "market.get_volume_leaders",
        ];
        const cacheLines = [];
        for (const name of cacheNames) {
            const rows = metrics.filter((item) => item.name === name);
            if (!rows.length) continue;
            let hit = 0;
            let miss = 0;
            let wait = 0;
            let stale = 0;
            let missP95 = 0;
            for (const item of rows) {
                const outcome = item.tags.cache;
                if (outcome === "hit") {
                    hit += item.count;
                } else if (outcome === "miss") {
                    miss += item.count;
                    missP95 = Math.max(missP95, item.p95_ms);
                } else if (outcome === "wait") {
                    wait += item.count;
                } else if (outcome === "stale") {
                    stale += item.count;
                }
            }
            const calls = hit + miss + wait + stale;
            const rate = calls ? Math.round(((hit + stale) / calls) * 100) : 0;
            const staleNote = stale > 0 ? ` · stale ${stale}` : "";
            cacheLines.push(row(name.replace("market.", ""),
                `${rate}% cached${staleNote} · miss p95 ${ms(missP95)}`));
        }
        if (cacheLines.length) {
            readout.append(heading("Market data cache"));
            readout.append(...cacheLines);
        }
    }

    async function load() {
        report("");
        try {
            const response = await fetch("/api/perf");
            if (!response.ok) {
                report(`Could not load performance data ` +
                    `(HTTP ${response.status})`);
                return;
            }
            render(await response.json());
            perfMark("preferences:perf-card");
        } catch {
            report("Could not reach the server.");
        }
    }

    refresh.addEventListener("click", () => {
        if (saving) return;
        reloadTelemetry();
        load();
    });
    reloadTelemetry();
    load();
})();
