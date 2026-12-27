const $ = (s) => document.querySelector(s);
// The gateway token is installed by the document bootstrap (an inline script
// that runs before this file). Do NOT redeclare `tokenFromUrl`/`gatewayToken`
// here: a duplicate top-level lexical declaration across classic scripts is a
// SyntaxError that aborts this entire module, leaving every panel dead.
const GW_TOKEN = window.__ROVER_GATEWAY_TOKEN || "";
const conn = $("#conn");
const rtt = $("#rtt");
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
  (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
function healthy(){ conn.textContent="live"; conn.className="pill ok"; }
function down(){ conn.textContent="offline - retrying"; conn.className="pill err"; conn.title="Rover is not answering - this page keeps retrying."; }

/* The connection pill reports the gateway's OWN readiness probe (/readyz)
 * rather than inferring health from whichever snapshot happened to succeed:
 *   200        -> ready (taking traffic)
 *   503        -> up, but draining or not started: honest and actionable
 *   unreachable-> offline
 * Readiness is derived server-side from real state, so the pill cannot claim
 * "live" over a gateway that is refusing work. */
async function refreshReadiness(){
  if (!conn) return;
  const res = await requestJSON("/readyz");
  if (res.ok) {
    conn.textContent = "live"; conn.className = "pill ok";
    conn.title = "Rover is ready — accepting work";
    // The header readout is a round trip to a cheap endpoint. It used to print
    // the duration of the full /api/v1/system/health probe, which reads like a
    // 27-second network and made a healthy gateway look broken.
    if (rtt) { rtt.textContent = res.ms + " ms"; rtt.title = "local service round trip (/readyz)"; }
    return;
  }
  if (res.status === 503) {
    // Prefer the envelope's own reasons; fall back to the raw body's reasons
    // (a 503 from something other than /readyz may not be enveloped) and
    // finally to the message, so the pill never hides *why* it is not ready.
    const d = res.details || {};
    const raw = res.data || {};
    const reasons = (d.reasons && d.reasons.length) ? d.reasons.join("; ")
      : ((raw.reasons && raw.reasons.length) ? raw.reasons.join("; ") : res.message);
    conn.textContent = "not ready"; conn.className = "pill warn";
    conn.title = "Rover is up but not accepting work yet: " + reasons;
    return;
  }
  conn.textContent = res.status ? ("Rover " + res.status + " - retrying") : "offline - retrying";
  conn.className = "pill err";
  conn.title = res.message || "Rover is not answering - this page keeps retrying.";
}
function setPill(id, text, cls){ const el = $(id); if (el) { el.textContent = text; el.className = "pill " + (cls || ""); } }

/* ===========================================================================
 * Canonical API layer
 *
 * Every gateway response — success or failure — follows one contract
 * (gateway/envelope.py). Failures carry {success:false, error, code, message,
 * retryable, details} and every response carries X-Request-ID. requestJSON()
 * understands that contract, so a panel can show the server's own message and
 * offer a retry when `retryable` is true, instead of the old "url -> 500".
 * ======================================================================== */
function requestJSON(url, opts) {
  const options = Object.assign({ headers: { "Accept": "application/json" } }, opts || {});
  // A request that never settles must not paint "loading…" forever: the panel
  // would sit there looking alive while the person waits for an answer that is
  // never coming. Bound every call, and report the timeout as a retryable
  // failure through the same envelope shape the server uses.
  const REQUEST_TIMEOUT_MS = 30000;
  const method = String(options.method || "GET").toUpperCase();
  const t0 = Date.now();
  // Reads go through the one scheduler (see scheduler.js): first-screen state
  // comes from the console state bundle, everything else from a bounded,
  // deduplicated queue. Only this page's writes use fetch directly.
  const bus = window.RoverBus;
  const transport = (method === "GET" && bus)
    ? bus.get(url, options)
    : fetch(url, options).then((r) => r.text().then((text) => {
      let body = null;
      try { body = text ? JSON.parse(text) : null; } catch (e) { body = null; }
      return { ok: Boolean(r.ok), status: r.status, data: body, text: text,
        requestId: r.headers ? r.headers.get("x-request-id") : null };
    }));
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve({
      ok: false, data: null, ms: Date.now() - t0, status: 0, requestId: null,
      code: "client_timeout",
      message: "no answer within " + (REQUEST_TIMEOUT_MS / 1000) + "s — Rover may be busy",
      retryable: true, details: {},
    }), REQUEST_TIMEOUT_MS);
    const settle = (value) => { clearTimeout(timer); resolve(value); };
    transport.then((res) => {
      const ms = Date.now() - t0;
      const requestId = res.requestId || null;
      const body = res.data;
      if (res.ok) {
        settle({ ok: true, data: body, ms: ms, status: res.status, requestId: requestId });
        return;
      }
      // Canonical envelope (ErrorEnvelopeMiddleware guarantees these keys on
      // every 4xx/5xx JSON response), with a fallback for non-JSON errors.
      const env = (body && typeof body === "object") ? body : {};
      settle({
        ok: false, data: null, ms: ms, status: res.status, requestId: requestId,
        code: env.code || env.error || ("http_" + res.status),
        message: env.message || env.detail || env.error || res.error || ("Request failed (" + res.status + ")"),
        retryable: env.retryable === true,
        details: env.details || {},
      });
    }).catch((e) => settle({
      // Network-level failure: no response, so no envelope. Always retryable —
      // the gateway may simply be restarting.
      ok: false, data: null, ms: Date.now() - t0, status: 0, requestId: null,
      code: "network_error", message: (e && e.message) ? e.message : "Network error",
      retryable: true, details: {},
    }));
  });
}

/* getJSON keeps its historical {j, ms} shape so the ~15 existing call sites
 * keep working, but the error it throws now carries the parsed envelope. */
function getJSON(url){
  return requestJSON(url).then((res) => {
    if (!res.ok) {
      const err = new Error(res.message || (url + " -> " + res.status));
      err.envelope = res; err.status = res.status; err.retryable = res.retryable;
      err.requestId = res.requestId;
      throw err;
    }
    return { j: res.data, ms: res.ms };
  });
}

/* Toasts: one place for action feedback. `retryable` failures get a Retry
 * button, because the envelope tells us whether resending can succeed. */
function toast(message, kind, opts) {
  const o = opts || {};
  const host = $("#toasts");
  if (!host) return null;
  const el = document.createElement("div");
  el.className = "toast " + (kind || "info");
  const text = document.createElement("span");
  text.className = "toast-msg";
  text.textContent = message;
  el.appendChild(text);
  if (o.requestId) {
    const rid = document.createElement("code");
    rid.className = "toast-rid";
    rid.textContent = o.requestId;
    rid.title = "X-Request-ID — quote this when reporting a problem";
    el.appendChild(rid);
  }
  if (o.retry && o.onRetry) {
    const btn = document.createElement("button");
    btn.className = "toast-retry ghost";
    btn.textContent = "Retry";
    btn.addEventListener("click", () => { dismiss(); o.onRetry(); });
    el.appendChild(btn);
  }
  const close = document.createElement("button");
  close.className = "toast-close";
  close.setAttribute("aria-label", "Dismiss notification");
  close.textContent = "×";
  close.addEventListener("click", dismiss);
  el.appendChild(close);
  host.appendChild(el);
  const ttl = o.retry ? 12000 : (kind === "error" ? 9000 : 4000);
  const timer = setTimeout(dismiss, ttl);
  function dismiss() {
    clearTimeout(timer);
    if (el.parentNode) el.parentNode.removeChild(el);
  }
  return dismiss;
}

/* Report a failed request once, consistently: toast with the server's own
 * message, a Retry button when the envelope says retryable, and the
 * X-Request-ID for correlation with the gateway log. */
function reportFailure(what, err, onRetry) {
  const env = err && err.envelope ? err.envelope : null;
  const code = (env && env.code) || (err && err.code) || "error";
  const message = (env && env.message) || (err && err.message) || String(err);
  const retryable = env ? env.retryable === true : (err ? err.retryable === true : true);
  console.error("[control-room] " + what + " failed", {
    code: code, message: message, status: (env && env.status) || 0,
    requestId: (env && env.requestId) || null,
  });
  toast(what + ": " + message, "error", {
    requestId: (env && env.requestId) || null,
    retry: retryable, onRetry: onRetry,
  });
}

/* Panel states: loading / empty / error, rendered the same everywhere so an
 * unconfigured backend never looks like a working one that happens to be
 * blank. Returned as HTML strings (not nodes) so they can be dropped into a
 * <tbody> without producing invalid markup. */
function stateHtml(state, opts) {
  const o = opts || {};
  if (state.loading) {
    return '<div class="skeleton"></div><div class="skeleton" style="width:70%"></div>'
      + '<div class="skeleton" style="width:85%"></div>';
  }
  if (state.empty) {
    return '<div class="panel-state">' + esc(state.empty) + '</div>';
  }
  const e = state.error || {};
  const label = o.label ? esc(o.label) + ": " : "";
  const code = e.code ? ' <span class="tag">(' + esc(e.code) + ')</span>' : "";
  const rid = e.requestId ? ' <code>' + esc(e.requestId) + '</code>' : "";
  const retry = (e.retryable && o.onRetryId)
    ? '<div class="panel-retry"><button class="ghost" data-retry="' + esc(o.onRetryId) + '">Retry</button></div>'
    : "";
  return '<div class="panel-state error">' + label + esc(e.message || "Request failed") + code + rid + retry + '</div>';
}

/* Same, wrapped in a table row (for <tbody> panels such as the job queue). */
function stateRowHtml(state, colspan, opts) {
  return '<tr><td colspan="' + colspan + '">' + stateHtml(state, opts) + "</td></tr>";
}

/* Retry buttons rendered by stateHtml() are delegated here: each panel
 * registers the function that should re-run. */
const RETRY_ACTIONS = {};
document.addEventListener("click", (ev) => {
  const btn = ev.target && ev.target.closest ? ev.target.closest("[data-retry]") : null;
  if (!btn) return;
  const fn = RETRY_ACTIONS[btn.getAttribute("data-retry")];
  if (fn) fn();
});
function updateSafetyCore(){
  const brake = $("#emergencyState")?.textContent || "brake: —";
  const pendingEl = $("#pendingCount");
  const blockedEl = $("#blockedMissionCount");
  const pending = pendingEl?.textContent || "approvals: —";
  const blocked = blockedEl?.textContent || "blocked goals: —";
  const activeBrake = brake.includes("ACTIVE");
  // A fetch that failed leaves "approvals: ?" / "blocked goals: ?" - an
  // unknown count must read as unknown, never as a calm zero.
  const pendingUnknown = pending.includes("?");
  const blockedUnknown = blocked.includes("?");
  const pendingN = pendingUnknown ? 0 : (parseInt((pending.match(/\d+/)||["0"])[0],10) || 0);
  const blockedN = blockedUnknown ? 0 : (parseInt((blocked.match(/\d+/)||["0"])[0],10) || 0);
  /* The Goals tab stamps how many blocked goals are actually actionable
   * (recent, waiting on an approval, or of unknown age); old blocked history
   * stays counted on the pill but must not keep the core at "needs review". */
  const rawActionable = blockedEl && blockedEl.dataset ? blockedEl.dataset.actionable : "";
  const hasActionable = rawActionable != null && rawActionable !== "";
  const actionableBlocked = blockedUnknown ? 0 : (hasActionable ? (parseInt(rawActionable, 10) || 0) : blockedN);
  const staleBlocked = Math.max(0, blockedN - actionableBlocked);
  const needsReview = activeBrake || pendingUnknown || blockedUnknown || pendingN > 0 || actionableBlocked > 0;
  const label = activeBrake ? "safety core: BRAKE" : (needsReview ? "safety core: needs review" : "safety core: clear");
  setPill("#safetyCore", label, activeBrake ? "err" : (needsReview ? "warn" : "ok"));
  const reason = $("#safetyReason");
  if (reason) {
    const parts = [];
    if (activeBrake) parts.push("Emergency brake is active — work stays stopped until you release it.");
    if (pendingUnknown) parts.push("Approval counts are unavailable right now — refresh to check.");
    else if (pendingN) parts.push(pendingN + " approval" + (pendingN === 1 ? "" : "s") + " waiting for your yes.");
    if (blockedUnknown) parts.push("Goal counts are unavailable right now — refresh to check.");
    else {
      if (actionableBlocked) parts.push(actionableBlocked + " goal" + (actionableBlocked === 1 ? "" : "s") + " blocked in the last " + RECENT_DAYS + " days or waiting on an approval.");
      if (staleBlocked) parts.push(staleBlocked + " older blocked goal" + (staleBlocked === 1 ? "" : "s") + " archived — nothing to do unless you want to review them.");
    }
    if (!parts.length) parts.push("Nothing needs review right now.");
    reason.textContent = parts.join(" ");
  }
  const core = $("#jarvisSafetyCore");
  if (core) core.innerHTML = kpi(activeBrake ? "ACTIVE" : "clear", "emergency brake") + kpi(pendingUnknown ? "?" : String(pendingN), "pending approvals") + kpi(blockedUnknown ? "?" : String(actionableBlocked), "blocked goals needing review") + kpi("visible", "capabilities");
}

/* kpi(v,l) — one stat chip */
function kpi(v,l){ return `<div class="kpi"><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`; }

/* Last-resort payload rendering: when an endpoint has no markdown formatter,
 * build a definition list of its scalar fields instead of dumping raw JSON. */
function valueLabel(v){
  if (v === true) return "yes";
  if (v === false) return "no";
  if (v == null || v === "") return "—";
  if (typeof v === "number") {
    // epoch seconds/ms and ISO stamps read as clock time, not raw floats
    if (v > 1e12) return new Date(v).toLocaleTimeString();
    if (v > 1e9) return new Date(v * 1000).toLocaleTimeString();
    return String(v);
  }
  const s = String(v);
  if (/^\d{4}-\d{2}-\d{2}T[\d:]/.test(s)) { const d = new Date(s); if (!isNaN(d)) return d.toLocaleTimeString(); }
  return s.length > 80 ? s.slice(0, 77) + "…" : s;
}
/* Ages read as ages: a queue row should say "2m ago", not a raw ISO stamp
 * or an epoch float. The exact timestamp moves into the tooltip so
 * correlation with the gateway log is one hover away. Unparseable values
 * pass through untouched. */
function parseStamp(v){
  const s = String(v == null ? "" : v).trim();
  if (!s) return NaN;
  let t = Date.parse(s);
  if (!t || isNaN(t)) {
    // owners are free to store epoch seconds (the job queue does) or epoch ms
    if (/^\d+(\.\d+)?$/.test(s)) {
      const n = Number(s);
      if (n > 1e12) t = n;
      else if (n > 1e9) t = n * 1000;
    }
  }
  return t;
}
function relTime(v){
  const s = String(v == null ? "" : v).trim();
  if (!s) return "—";
  const t = parseStamp(s);
  if (!t || isNaN(t)) return s.length > 24 ? s.slice(0, 21) + "…" : s;
  const sec = Math.max(0, (Date.now() - t) / 1000);
  if (sec < 60) return Math.floor(sec) + "s ago";
  if (sec < 3600) return Math.floor(sec / 60) + "m ago";
  if (sec < 86400) return Math.floor(sec / 3600) + "h ago";
  return Math.floor(sec / 86400) + "d ago";
}
function relCell(v){
  const s = String(v == null ? "" : v).trim();
  if (!s) return "—";
  const t = parseStamp(s);
  if (!t || isNaN(t)) return esc(s);
  return '<span title="' + esc(new Date(t).toLocaleString()) + '">' + esc(relTime(s)) + '</span>';
}
function humanSummary(d){
  if (d == null) return "";
  if (typeof d === "string") return esc(d);
  if (typeof d !== "object") return esc(String(d));
  const skip = new Set(["success", "trace_id", "request_id"]);
  const rows = Object.entries(d).filter(([, v]) => v != null && typeof v !== "object")
    .map(([k, v]) => `<div class="kv"><span class="k">${esc(k.replace(/_/g, " "))}</span><span class="v" title="${esc(String(v)).slice(0, 200)}">${esc(valueLabel(v))}</span></div>`);
  const extra = Object.entries(d).filter(([k, v]) => !skip.has(k) && v && typeof v === "object").length;
  return rows.length
    ? rows.join("") + (extra ? `<div class="note">${extra} detail group${extra > 1 ? "s" : ""} in the response — ask for a report for the full text.</div>` : "")
    : '<div class="note">done</div>';
}

// ---------- tabs ----------
/* Tabs are a real ARIA tablist (see control.html), not just styled buttons:
 * aria-selected tracks the visible panel, only the selected tab is tabbable
 * (roving tabindex), and the arrow / Home / End keys move between tabs the way
 * a native tab strip does. */
function selectTab(name, opts) {
  const o = opts || {};
  let activeBtn = null;
  document.querySelectorAll("nav [role=tab]").forEach((b) => {
    const on = b.dataset.tab === name;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
    b.tabIndex = on ? 0 : -1;
    if (on) activeBtn = b;
  });
  // On the narrow scrolling tab rail the chosen tab may sit off-screen. Bring
  // it into view inside the rail without moving the page (no timers). Guarded
  // because the Node DOM stubs used by tests define no scrollIntoView.
  if (activeBtn && typeof activeBtn.scrollIntoView === "function") {
    try { activeBtn.scrollIntoView({ block: "nearest", inline: "nearest" }); } catch (e) {}
    // Proximity scroll-snap can pull a "nearest" scroll back to the previous
    // tab and leave the chosen tab's tail clipped. When the rail really does
    // scroll sideways (phone), park the chosen tab at the leading edge; its
    // own snap point then wins and the whole label is visible.
    try {
      const rail = activeBtn.closest ? activeBtn.closest(".tabrail") : null;
      if (rail && rail.scrollWidth > rail.clientWidth + 1 && rail.getBoundingClientRect && activeBtn.getBoundingClientRect) {
        const rr = rail.getBoundingClientRect();
        const br = activeBtn.getBoundingClientRect();
        if (br.left < rr.left + 6 || br.right > rr.right - 34) {
          rail.scrollLeft = rail.scrollLeft + (br.left - rr.left) - 10;
        }
      }
    } catch (e) {}
  }
  document.querySelectorAll(".tab").forEach((t) => {
    const on = t.id === "tab-" + name;
    t.classList.toggle("on", on);
    // The panels ship with a literal `hidden` attribute in control.html. CSS
    // only ever overrode it, so the DOM kept claiming the visible panel was
    // hidden and the hidden ones were not. Keep the attribute in step with the
    // class so tooling, screen readers and tests read the same truth the screen does.
    t.hidden = !on;
    if (on) t.removeAttribute("aria-hidden");
    else t.setAttribute("aria-hidden", "true");
  });
  if (!o.noRefresh) refreshTab(name);
}

document.querySelectorAll("nav [role=tab]").forEach((b) => {
  b.addEventListener("click", () => selectTab(b.dataset.tab));
  b.addEventListener("keydown", (ev) => {
    const tabs = Array.prototype.slice.call(document.querySelectorAll("nav [role=tab]"));
    const i = tabs.indexOf(b);
    let next = -1;
    if (ev.key === "ArrowRight") next = (i + 1) % tabs.length;
    else if (ev.key === "ArrowLeft") next = (i - 1 + tabs.length) % tabs.length;
    else if (ev.key === "Home") next = 0;
    else if (ev.key === "End") next = tabs.length - 1;
    if (next < 0) return;
    ev.preventDefault();
    tabs[next].focus();
    selectTab(tabs[next].dataset.tab);
  });
});

// Mark the initially hidden panels without triggering a refresh on load.
// A deep link (`/control?tab=safety#undoJournal`) from the room's Systems sheet
// wins over the default tab, so one click from the room lands on the surface it
// named rather than on Overview.
(function initTabs(){
  var wanted = "";
  try { wanted = new URLSearchParams(location.search).get("tab") || ""; } catch (e) { wanted = ""; }
  var tabbed = Array.prototype.slice.call(document.querySelectorAll("nav [role=tab]"));
  var target = tabbed.filter(function (b) { return b.dataset.tab === wanted; })[0];
  var active = document.querySelector("nav [role=tab].on");
  var name = target ? wanted : (active ? active.dataset.tab : "overview");
  selectTab(name, { noRefresh: true });
  if (target) setTimeout(function () { refreshTab(name); }, 0);
  var hash = String(location.hash || "").replace("#", "");
  if (hash) {
    var card = document.getElementById(hash);
    if (card && card.scrollIntoView) setTimeout(function () { card.scrollIntoView({ block: "center" }); }, 80);
  }
})();
function refreshTab(name){
  // Tell self-contained panels which tab just opened (the Diagnostics usage
  // report loads on first open this way, without owning a timer). Guarded
  // because the Node DOM stubs used by tests define no dispatchEvent.
  try {
    if (typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
      window.dispatchEvent(new CustomEvent("rover:tab", { detail: { name } }));
    }
  } catch (e) {}
  if (name === "jobs") { refreshJobs(); refreshRemote(); }
  else if (name === "missions") { refreshMissions(); refreshLearned(); }
  else if (name === "telemetry") refreshTelemetry(true);
  else if (name === "computer") refreshComputer();
  else if (name === "remote") refreshRemote();
  else if (name === "safety") refreshSafety();
  else if (name === "approvals") { refreshSafety(); refreshRemote(); }
  else if (name === "capabilities") { refreshCaps(); refreshSafety(); }
  else if (name === "memory") refreshMemory();
  else if (name === "systems") refreshDiagnostics();
  else if (name === "presence") refreshPresence();
}

/* Diagnostics are behind a door. /doctor/status (~10s: it probes every engine
 * and reads every diagnostic) and /engine/status (~8s: hardware detection) are
 * never asked for while the room opens — only when someone opens the Systems
 * surface. Both sides cache the answer for a minute (scheduler.js DIRECT_TTL,
 * gateway/routes_engine.py), so reopening the surface is instant. */
function loadDiagnostics(){
  return Promise.all([requestJSON("/doctor/status"), requestJSON("/engine/status")])
    .then((results) => results.every((res) => res.ok));
}
function refreshDiagnostics(){
  if (window.RoverConsole) window.RoverConsole.refresh();
  return loadDiagnostics();
}

// ---------- PRESENCE / CONTINUITY ----------
function presenceTime(value){
  if (!value) return "—";
  try { return new Date(value).toLocaleString(); } catch(e){ return String(value); }
}
function renderPresence(data){
  const identity = data.identity || {};
  const p = data.presence || {};
  const goals = data.goals || [];
  const moments = data.moments || [];
  const due = data.check_ins_due || [];
  const state = String(p.state || "idle");
  const stateEl = $("#presenceState");
  if (stateEl) { stateEl.textContent = state.replace("_", " "); stateEl.className = "presence-state"; }
  const pill = $("#presencePill");
  if (pill) { pill.textContent = "check-ins: " + state.replace("_", " "); pill.className = "pill " + (state === "error" ? "err" : (state === "idle" ? "ok" : "warn")); }
  const orb = $("#presenceOrb");
  if (orb) orb.className = "presence-orb " + state;
  if ($("#presenceName")) $("#presenceName").textContent = identity.name || "Rover";
  if ($("#presenceRole")) $("#presenceRole").textContent = identity.role || "helper";
  if ($("#presenceDetail")) $("#presenceDetail").textContent = (p.detail || "ready") + (p.last_error ? " · " + p.last_error : "");
  if ($("#presenceMeta")) $("#presenceMeta").textContent =
    "check-ins " + String(data.heartbeat?.count ?? p.heartbeat_count ?? 0) +
    " · active goals " + String(data.active_goal_count ?? goals.filter((g)=>g.status === "active").length) +
    " · last seen " + presenceTime(p.last_seen);
  if ($("#identityName")) $("#identityName").value = identity.name || "";
  if ($("#identityRole")) $("#identityRole").value = identity.role || "";
  if ($("#identityTone")) $("#identityTone").value = identity.tone || "";
  if ($("#identityValues")) $("#identityValues").value = (identity.values || []).join(", ");
  if ($("#identityGreeting")) $("#identityGreeting").value = identity.greeting || "";

  const goalsEl = $("#presenceGoals");
  if (goalsEl) {
    const active = goals.filter((g)=>g.status === "active");
    goalsEl.innerHTML = active.map((g) => `<div class="goal-card">
      <div class="goal-title"><strong>${esc(g.title)}</strong><span class="goal-age">priority ${esc(g.priority)}${due.some((d)=>d.id===g.id) ? " · check-in due" : ""}</span></div>
      <button class="ghost" data-complete-goal="${esc(g.id)}">done</button>
    </div>`).join("") || '<div class="hint">No ongoing goals.</div>';
    goalsEl.querySelectorAll("button[data-complete-goal]").forEach((b)=>b.addEventListener("click", ()=>completePresenceGoal(b.dataset.completeGoal)));
  }
  const momentsEl = $("#presenceMoments");
  if (momentsEl) {
    momentsEl.innerHTML = moments.slice().reverse().map((m)=>`<div><span class="t">${esc(presenceTime(m.at))}</span> <span class="e">${esc(m.kind)}</span> ${esc(m.summary)}</div>`).join("") || '<div class="note">No recent moments yet.</div>';
  }

  const out = $("#presenceOut");
  if (out) {
    if (due.length) out.innerHTML = '<div class="note">' + due.length + ' check-in(s) due: ' + due.map((g)=>esc(g.title)).join(" · ") + '</div>';
    else if (state === "error") out.innerHTML = '<div class="note">No check-ins due. The last check-in failed.</div>';
    else if (!out.dataset.message) out.innerHTML = '<div class="note">No check-ins due. Check-ins are working.</div>';
  }
}
async function refreshPresence(){
  try {
    const { j } = await getJSON("/presence");
    renderPresence(j);
  } catch(e){
    const out = $("#presenceOut"); if (out) out.innerHTML = '<div class="note">check-ins unavailable: ' + esc(e.message) + '</div>';
  }
}
function savePresenceIdentity(){
  const out = $("#identityOut");
  const payload = {
    name: $("#identityName").value.trim(), role: $("#identityRole").value.trim(),
    tone: $("#identityTone").value.trim(), values: splitCsv($("#identityValues").value),
    greeting: $("#identityGreeting").value.trim(),
  };
  fetch("/presence/identity", { method:"PUT", headers:{ "Content-Type":"application/json" }, body:JSON.stringify(payload) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>identity saved: <span class="e">' + esc(d.success) + '</span></div>'; refreshPresence(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">identity save failed: ' + esc(e.message) + '</div>'; });
}
function addPresenceGoal(){
  const title = $("#presenceGoal").value.trim();
  if (!title) return;
  fetch("/presence/goals", { method:"POST", headers:{ "Content-Type":"application/json" }, body:JSON.stringify({ title }) })
    .then((r)=>r.json()).then((d)=>{ $("#presenceGoal").value = ""; $("#presenceOut").dataset.message = "1"; $("#presenceOut").innerHTML = '<div>goal added: <code>' + esc(d.goal?.id || d.error) + '</code></div>'; refreshPresence(); })
    .catch((e)=>{ $("#presenceOut").innerHTML = '<div class="note">goal failed: ' + esc(e.message) + '</div>'; });
}
function completePresenceGoal(id){
  fetch("/presence/goals/" + encodeURIComponent(id) + "/complete", { method:"POST", headers:{ "Content-Type":"application/json" }, body:"{}" })
    .then((r)=>r.json()).then(()=>refreshPresence()).catch((e)=>{ $("#presenceOut").innerHTML = '<div class="note">complete failed: ' + esc(e.message) + '</div>'; });
}
function sendPresenceHeartbeat(){
  fetch("/presence/heartbeat", { method:"POST" }).then((r)=>r.json()).then((d)=>{ renderPresence(d); $("#presenceOut").dataset.message = "1"; $("#presenceOut").innerHTML = '<div>checked in at <span class="e">' + esc(presenceTime(d.presence?.last_heartbeat)) + '</span></div>'; }).catch((e)=>{ $("#presenceOut").innerHTML = '<div class="note">check-in failed: ' + esc(e.message) + '</div>'; });
}
function requestPresenceCheckIn(){
  const out = $("#presenceOut"); out.innerHTML = '<div class="note">queueing a read-only check-in…</div>';
  fetch("/presence/check-in", { method:"POST", headers:{ "Content-Type":"application/json" }, body:JSON.stringify({ platform:"dashboard", user_id:"default" }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = d.queued
      ? '<div>check-in queued: <code>' + esc(d.job_id) + '</code> · follow the live job stream</div>'
      : '<div class="note">' + esc(d.reason || d.error || "check-in not queued") + '</div>'; refreshPresence(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">check-in failed: ' + esc(e.message) + '</div>'; });
}

// ---------- OVERVIEW ----------
function renderHealth(h){
  const caps = h.capabilities || {};
  let html = kpi(h.ok ? "ok" : "degraded", "health");
  html += kpi(esc(h.python || "-"), "python");
  html += kpi(esc(h.venv || "-"), "venv");
  Object.keys(caps).slice(0, 5).forEach((k) =>
    html += kpi(esc(caps[k].status || caps[k].present), k.replace(/^system\./, "")));
  $("#health").innerHTML = html || '<div class="kpi"><div class="v">—</div><div class="l">no data</div></div>';
}
function renderCaps(c){
  const providers = c.providers || [];
  const circ = c.circuit || {};
  const speech = c.speech || {};
  const avatar = c.avatar || {};
  const tx = c.transcription || {};
  let html = kpi(String(c.tool_count ?? "?"), "tools");
  html += kpi(String(providers.length), "providers");
  html += kpi(String(Object.keys(circ).length), "circuit entries");
  html += kpi(esc(speech.backend || (speech.available ? "ready" : "off")), "speech");
  html += kpi(String(tx.discovered_count ?? 0), "local stt models");
  html += kpi(avatar.available ? "ready" : "optional", "avatar");
  $("#caps").innerHTML = html;
}
async function refreshCaps(){
  try { const { j } = await getJSON("/api/v1/system/capabilities"); renderCaps(j); }
  catch(e){ $("#caps").innerHTML = '<div class="kpi"><div class="v">—</div><div class="l">capability summary unavailable</div></div>'; }
}

// ---------- MEMORY (real numbers, real recall, real skills) ----------
// The tab used to promise "skill memory" while actually hosting the
// capability stats — the capability summary now lives on its own tab and the
// Memory tab reads /memory2/stats: totals by kind, index health, the skill
// forge's registry, and a recall box over the live store.
function renderMemoryStats(data){
  const m = (data && data.memory) || {};
  const kinds = m.by_kind || {};
  let html;
  if (m.error) {
    html = kpi("—", "memory");
    $("#memoryIndexNote").textContent = "memory stats unavailable: " + m.error;
  } else {
    html = kpi(String(m.total ?? 0), "memories")
      + kpi(String(kinds.episodic ?? 0), "episodic")
      + kpi(String(kinds.semantic ?? 0), "semantic")
      + kpi(String(kinds.procedural ?? 0), "procedural")
      + kpi(String(m.access_events ?? 0), "recall hits");
    const idx = m.recall_index || {};
    $("#memoryIndexNote").textContent = idx.available
      ? "Recall index live: FTS5 " + (idx.fts5 ? "on" : "off") + " · vectors via " + (idx.vector_backend || "—") + " · " + String(idx.vectors_indexed ?? 0) + " indexed"
      : "Recall index not built yet — recall falls back to the typed store.";
  }
  $("#memoryKpis").innerHTML = html;
  const s = (data && data.skills) || {};
  const host = $("#skillList");
  if (s.error) { host.innerHTML = '<li class="note">skill forge unavailable: ' + esc(s.error) + '</li>'; return; }
  const rows = s.skills || [];
  host.innerHTML = rows.length
    ? rows.map((sk) => '<li><div><strong>' + esc(sk.name) + '</strong>'
        + (sk.summary ? '<div class="note">' + esc(sk.summary) + '</div>' : '')
        + '</div></li>').join("")
    : '<li class="note">No skills distilled yet — after a run proves itself repeatable, its skill appears here.</li>';
}
// "What Rover remembers about you": the editable About-you note (kept in the
// user model on this PC) plus pinned / recent typed memories. The server's
// /memory/summary is read-only; saving posts /memory/profile and pinning posts
// /memory/{id}/pin. No timer here - the tab refresh and the buttons drive it.
let MEMORY_ABOUT_SAVED = "";
const MEMORY_ITEMS = {};
function memoryItemHtml(m){
  const id = Number(m && m.id) || 0;
  const kind = esc(String((m && m.kind) || "memory"));
  const when = m && m.ts ? esc(presenceTime(m.ts)) : "";
  const used = m && Number(m.access_count) > 0 ? " - used " + esc(String(m.access_count)) + "x" : "";
  const text = esc(String((m && m.content) || ""));
  const rawText = String((m && m.content) || "");
  if (id) MEMORY_ITEMS[id] = { id: id, content: rawText, kind: String((m && m.kind) || "memory"), pinned: !!(m && m.pinned) };
  const pinned = !!(m && m.pinned);
  const label = pinned ? "Unpin" : "Pin";
  return '<div class="memory-item" data-memory-id="' + id + '">'
    + '<div class="memory-meta">' + kind + (when ? " - " + when : "") + used + '</div>'
    + '<div class="memory-text">' + text + '</div>'
    + '<div class="card-actions"><button class="btn ghost" type="button" data-memory-edit="' + id + '">Edit</button>'
    + '<button class="btn ghost" type="button" data-memory-pin="' + id + '" data-pinned="' + (pinned ? "1" : "0") + '">' + label + '</button></div>'
    + '</div>';
}
function renderMemorySummary(data){
  const note = $("#memoryAboutNote");
  const countsEl = $("#memorySummaryCounts");
  const summaryNote = $("#memorySummaryNote");
  const input = $("#memoryAboutInput");
  const d = (data && typeof data === "object") ? data : {};
  const notes = Array.isArray(d.notes) ? d.notes : [];
  if (!d.counts && !d.profile) {
    const why = d.error || notes[0] || "no answer";
    if (note) note.textContent = "What Rover remembers is unavailable right now: " + why;
    if (countsEl) countsEl.textContent = "memory counts unavailable right now.";
    if ($("#memoryPinnedList")) $("#memoryPinnedList").innerHTML = '<div class="note">Pinned memories could not be loaded.</div>';
    if ($("#memoryRecentList")) $("#memoryRecentList").innerHTML = '<div class="note">Recent memories could not be loaded.</div>';
    if (summaryNote) summaryNote.textContent = "";
    return;
  }
  const c = d.counts || {};
  const kinds = c.by_kind || {};
  const parts = ["Total " + Number(c.total || 0), "pinned " + Number(c.pinned || 0), "archived " + Number(c.archived || 0)];
  Object.keys(kinds).forEach((k) => parts.push(String(k) + " " + Number(kinds[k] || 0)));
  if (countsEl) countsEl.textContent = parts.join(" - ");
  const profile = d.profile || {};
  const saved = String(profile.about_you || "");
  MEMORY_ABOUT_SAVED = saved;
  if (input && document.activeElement !== input) input.value = saved;
  if (note) {
    if (saved) note.textContent = profile.updated ? "Saved on this PC - last changed " + presenceTime(profile.updated) + "." : "Saved on this PC.";
    else note.textContent = "Nothing saved yet. Write a line about yourself and press Save.";
  }
  const pinned = Array.isArray(d.pinned) ? d.pinned : [];
  const recent = Array.isArray(d.recent) ? d.recent : [];
  const pHost = $("#memoryPinnedList");
  if (pHost) pHost.innerHTML = pinned.length
    ? pinned.map(memoryItemHtml).join("")
    : '<div class="note">No pinned memories yet. Pin a memory to keep it - Rover leaves pinned memories out of cleanup.</div>';
  const rHost = $("#memoryRecentList");
  if (rHost) rHost.innerHTML = recent.length
    ? recent.map(memoryItemHtml).join("")
    : '<div class="note">No memories yet. They appear here as turns run.</div>';
  if (summaryNote) summaryNote.textContent = notes.join(" ");
}
async function refreshMemory(){
  const results = await Promise.allSettled([getJSON("/memory2/stats"), getJSON("/memory/summary")]);
  const stats = results[0];
  if (stats.status === "fulfilled") {
    try { renderMemoryStats(stats.value.j); }
    catch(e){ $("#memoryKpis").innerHTML = stateHtml({ error: e.envelope || { message: e.message } }, { label: "memory stats", onRetryId: "memory" }); }
  } else {
    const e = stats.reason || {};
    $("#memoryKpis").innerHTML = stateHtml({ error: e.envelope || { message: e.message } }, { label: "memory stats", onRetryId: "memory" });
  }
  const summary = results[1];
  if (summary.status === "fulfilled") {
    try { renderMemorySummary(summary.value.j); }
    catch(e){ renderMemorySummary({ success: false, error: e.message || "summary could not be read" }); }
  } else {
    const e = summary.reason || {};
    renderMemorySummary({ success: false, error: (e.envelope && e.envelope.message) || e.message || "summary could not be read" });
  }
  refreshMemoryGraph();
}
function memoryJsonHeaders(){
  return Object.assign({ "Content-Type": "application/json", "Accept": "application/json" },
    GW_TOKEN ? { "X-Rover-Token": GW_TOKEN } : {});
}
async function saveMemoryAbout(){
  const input = $("#memoryAboutInput");
  const note = $("#memoryAboutNote");
  const text = (input && input.value || "").trim();
  if (text.length > 2000) { note.textContent = "Keep it under 2000 characters."; return; }
  note.textContent = "saving.";
  const res = await requestJSON("/memory/profile", {
    method: "POST",
    headers: memoryJsonHeaders(),
    body: JSON.stringify({ about_you: text }),
  });
  if (!res.ok) { note.textContent = "Could not save: " + (res.message || ("HTTP " + res.status)); return; }
  const saved = String(((res.data || {}).profile || {}).about_you || "");
  MEMORY_ABOUT_SAVED = saved;
  if (input) input.value = saved;
  note.textContent = "Saved on this PC.";
  refreshMemory();
}
function cancelMemoryAbout(){
  const input = $("#memoryAboutInput");
  if (input) input.value = MEMORY_ABOUT_SAVED;
  const note = $("#memoryAboutNote");
  if (note) note.textContent = "Changes discarded.";
}
async function toggleMemoryPin(btn){
  const id = Number(btn && btn.dataset ? btn.dataset.memoryPin : 0);
  if (!id) return;
  const next = !(btn.dataset.pinned === "1");
  btn.disabled = true;
  const res = await requestJSON("/memory/" + encodeURIComponent(String(id)) + "/pin", {
    method: "POST",
    headers: memoryJsonHeaders(),
    body: JSON.stringify({ pinned: next }),
  });
  btn.disabled = false;
  if (!res.ok) {
    const note = $("#memorySummaryNote");
    if (note) note.textContent = "Could not update that memory: " + (res.message || ("HTTP " + res.status));
    return;
  }
  refreshMemory();
}
async function recallMemory(){
  const input = $("#memoryRecallQuery");
  const out = $("#memoryRecallOut");
  const q = (input && input.value || "").trim();
  if (!q) { out.innerHTML = '<div class="note">Type what to look for first.</div>'; return; }
  out.innerHTML = '<div class="note">searching memories…</div>';
  // requestJSON (not getJSON) — recall is a POST and getJSON sends GET only.
  const res = await requestJSON("/memory2/recall", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Accept": "application/json" },
    body: JSON.stringify({ query: q, limit: 8 }),
  });
  if (!res.ok) { out.innerHTML = '<div class="note">recall failed: ' + esc(res.message || ("HTTP " + res.status)) + '</div>'; return; }
  const rows = (res.data || {}).results || [];
  out.innerHTML = rows.length
    ? rows.map((r) => {
        const kind = esc(String(r.kind || r.type || "memory"));
        const when = r.created_at || r.at || "";
        const text = esc(String(r.content || r.text || "").slice(0, 400));
        return '<div><span class="tag">' + kind + '</span> <span class="e">' + (when ? esc(presenceTime(when)) : "") + '</span><div class="note">' + text + '</div></div>';
      }).join("")
    : '<div class="note">Nothing matched “' + esc(q) + '”. Memories appear as turns run; try another wording.</div>';
}

// ---------- MEMORY MAP (3D graph of what Rover remembers) ----------
/* A self-contained canvas force graph over GET /memory2/graph, styled after
 * the 3D Rover map: black stage, glowing spheres, depth-faded edges, orbit
 * camera (drag the background), wheel zoom, right-drag pan and a slow
 * auto-spin. No timers: one requestAnimationFrame loop that skips work while
 * the stage is hidden, and stays still when the OS asks for reduced motion.
 * Clicking a sphere opens a panel to read, edit (PATCH /memory2/{id}) or pin
 * that memory; the Edit buttons on the Pinned and recent rows open the same
 * kind of inline editor. The code lives in this file and rover.css so the
 * shipped asset list does not grow. */
const MEMORY_GRAPH_KINDS = {
  episodic: { label: "Episodic", color: "#8b7cf6" },
  semantic: { label: "Semantic", color: "#4cc38a" },
  procedural: { label: "Procedural", color: "#e8a33d" },
  working: { label: "Working", color: "#5aa9f5" },
  project: { label: "Project", color: "#f4736b" },
};
const MG = {
  nodes: [], links: [], byId: {}, adj: {}, total: 0, truncated: false,
  filter: "all", selectedId: null, hoverId: null,
  editing: null, note: "", noteKind: "",
  autoSpin: true, running: false, staticFrame: false,
  cam: { rotY: -0.45, rotX: 0.58, dist: 720, panX: 0, panY: 0 },
  canvas: null, ctx: null, stage: null, detail: null, filters: null,
  W: 0, H: 0, DPR: 1,
  dragNode: null, orbiting: false, panning: false, lastPt: null, moved: 0,
  pointers: {}, pinch: null,
  loaded: false, loading: false, loadError: "",
};

function memoryGraphKindMeta(kind){
  const key = String(kind || "");
  if (MEMORY_GRAPH_KINDS[key]) return MEMORY_GRAPH_KINDS[key];
  return { label: key ? key.charAt(0).toUpperCase() + key.slice(1) : "Memory", color: "#8b7cf6" };
}

/* Pure: turn the graph route payload into positioned nodes + links. Nodes
 * already on screen keep their place so a refresh does not reshuffle the
 * cloud; new ones are seeded on a deterministic golden spiral
 * (radius grows with the graph size, no Math.random jumps). */
function buildMemoryGraph(raw, prevById){
  const src = (raw && typeof raw === "object") ? raw : {};
  const rawNodes = Array.isArray(src.nodes) ? src.nodes : [];
  const prev = prevById || {};
  const nodes = [];
  const seen = {};
  const count = rawNodes.length;
  const golden = Math.PI * (3 - Math.sqrt(5));
  rawNodes.forEach((r, idx) => {
    const id = Number(r && r.id);
    if (!id || seen[id]) return;
    seen[id] = true;
    const importance = Number(r && r.importance) || 0;
    const pinned = !!(r && r.pinned);
    const used = Math.max(0, Number(r && r.used) || 0);
    const d = 7.5 + Math.max(0, Math.min(10, importance)) * 1.05 + (pinned ? 4 : 0) + Math.min(20, used) * 0.12;
    const old = prev[id];
    let x;
    let y;
    let z;
    if (old && Number.isFinite(old.x)) { x = old.x; y = old.y; z = old.z; }
    else {
      const t = count > 1 ? idx / (count - 1) : 0;
      const yy = 1 - t * 2;
      const rad = Math.sqrt(Math.max(0, 1 - yy * yy));
      const theta = golden * idx + 0.6;
      const R = 170 + Math.min(120, count * 0.8);
      x = Math.cos(theta) * rad * R;
      y = yy * R * 0.8;
      z = Math.sin(theta) * rad * R + Math.sin(idx * 2.39996) * 60;
    }
    nodes.push({
      id: id,
      kind: String((r && r.kind) || "memory"),
      content: String((r && r.content) || ""),
      importance: importance,
      pinned: pinned,
      used: used,
      truncated: !!(r && r.truncated),
      created_at: String((r && (r.updated_at || r.created_at)) || ""),
      d: d, x: x, y: y, z: z,
      vx: old && Number.isFinite(old.vx) ? old.vx : 0,
      vy: old && Number.isFinite(old.vy) ? old.vy : 0,
      vz: old && Number.isFinite(old.vz) ? old.vz : 0,
      held: false,
    });
  });
  const links = [];
  const linkSeen = {};
  (Array.isArray(src.links) ? src.links : []).forEach((l) => {
    const s = Number(l && l.source);
    const t = Number(l && l.target);
    if (!s || !t || s === t || !seen[s] || !seen[t]) return;
    const key = s < t ? s + "-" + t : t + "-" + s;
    if (linkSeen[key]) return;
    linkSeen[key] = true;
    links.push({ source: s, target: t, weight: Number(l && l.weight) || 1, reason: String((l && l.reason) || "") });
  });
  const total = Number(src.total);
  return {
    nodes: nodes, links: links,
    total: Number.isFinite(total) && total > 0 ? total : nodes.length,
    truncated: !!src.truncated,
  };
}
window.RoverMemoryGraph = { buildMemoryGraph, kinds: MEMORY_GRAPH_KINDS, memoryGraphKindMeta, MG };

function memoryGraphApply(data){
  const built = buildMemoryGraph(data, MG.byId);
  MG.nodes = built.nodes; MG.links = built.links;
  MG.total = built.total; MG.truncated = built.truncated;
  MG.byId = {}; MG.adj = {};
  MG.nodes.forEach((n) => { MG.byId[n.id] = n; MG.adj[n.id] = {}; });
  MG.links.forEach((l) => {
    if (MG.adj[l.source] && MG.adj[l.target]) { MG.adj[l.source][l.target] = true; MG.adj[l.target][l.source] = true; }
  });
  MG.nodes.forEach((n) => { MEMORY_ITEMS[n.id] = { id: n.id, content: n.content, kind: n.kind, pinned: n.pinned }; });
  if (MG.selectedId && !MG.byId[MG.selectedId]) { MG.selectedId = null; MG.editing = null; }
  renderMemoryGraphFilters();
  renderMemoryGraphDetail();
  if (MG.detail) MG.detail.hidden = !MG.selectedId;
  updateMemoryGraphNote();
  memoryGraphResize();
  memoryGraphStart();
}

function updateMemoryGraphNote(){
  const el = $("#memoryGraphNote");
  if (!el) return;
  if (MG.loading) { el.textContent = "Loading the memory map…"; return; }
  if (MG.loadError) { el.textContent = "The memory map could not be loaded: " + MG.loadError + ". Press Refresh to try again."; return; }
  if (!MG.nodes.length) { el.textContent = "No memories to map yet. Memories appear here as Rover remembers things."; return; }
  const n = MG.nodes.length;
  const parts = [];
  parts.push(MG.truncated || MG.total > n
    ? "Showing the newest and pinned " + n + " of " + MG.total + " memories."
    : n + (n === 1 ? " memory" : " memories") + " mapped.");
  if (MG.links.length) parts.push(MG.links.length + (MG.links.length === 1 ? " link" : " links") + " between related memories.");
  parts.push("Drag to spin, scroll to zoom, right-drag to pan. Click a memory to read, edit or pin it.");
  el.textContent = parts.join(" ");
}

async function refreshMemoryGraph(){
  if (MG.loading) return;
  initMemoryGraph();
  MG.loading = true;
  MG.loadError = "";
  updateMemoryGraphNote();
  try {
    const { j } = await getJSON("/memory2/graph");
    MG.loaded = true;
    MG.loading = false;
    memoryGraphApply(j);
  } catch (e) {
    MG.loading = false;
    MG.loadError = (e && e.message) || "no answer";
    updateMemoryGraphNote();
  }
}

function renderMemoryGraphFilters(){
  const host = MG.filters || $("#memoryGraphFilters");
  if (!host) return;
  const counts = {};
  let pinnedN = 0;
  MG.nodes.forEach((n) => { counts[n.kind] = (counts[n.kind] || 0) + 1; if (n.pinned) pinnedN += 1; });
  const known = Object.keys(MEMORY_GRAPH_KINDS).filter((k) => counts[k]);
  const extra = Object.keys(counts).filter((k) => !MEMORY_GRAPH_KINDS[k]);
  const items = [{ key: "all", label: "All", count: MG.nodes.length, color: "" }];
  if (pinnedN) items.push({ key: "pinned", label: "Pinned", count: pinnedN, color: "#ececf2" });
  known.concat(extra).forEach((k) => {
    const meta = memoryGraphKindMeta(k);
    items.push({ key: k, label: meta.label, count: counts[k], color: meta.color });
  });
  if (MG.filter !== "all" && !items.some((it) => it.key === MG.filter)) MG.filter = "all";
  host.innerHTML = MG.nodes.length ? items.map((it) => {
    const on = MG.filter === it.key;
    return '<button type="button" class="memgraph-filter' + (on ? " on" : "") + '" data-mg-filter="' + esc(it.key)
      + '" aria-pressed="' + (on ? "true" : "false") + '">'
      + (it.color ? '<span class="memgraph-dot" style="background:' + it.color + '"></span>' : "")
      + esc(it.label) + ' <span class="memgraph-count">' + esc(String(it.count)) + '</span></button>';
  }).join("") : "";
}

function memoryGraphVisible(n){
  if (MG.filter === "all") return true;
  if (MG.filter === "pinned") return !!n.pinned;
  return n.kind === MG.filter;
}

/* ---------- graph <-> detail panel ---------- */
function memoryGraphDetailHtml(){
  const n = MG.byId[MG.selectedId];
  if (!n) return "";
  const meta = memoryGraphKindMeta(n.kind);
  const when = n.created_at ? "updated " + esc(presenceTime(n.created_at)) : "";
  const imp = Number(n.importance) > 0 ? "importance " + esc(String(Math.round(n.importance * 10) / 10)) : "";
  const used = n.used > 0 ? "used " + esc(String(n.used)) + "x" : "";
  const metas = [when, imp, used].filter(Boolean);
  let html = '<div class="memgraph-detail-head">'
    + '<span class="memgraph-kind"><span class="memgraph-dot" style="background:' + meta.color + '"></span>'
    + esc(meta.label) + (n.pinned ? " · pinned" : "") + '</span>'
    + '<button class="btn ghost memgraph-close" type="button" data-mg-action="close" aria-label="Close memory details">Close</button>'
    + '</div>';
  const ed = MG.editing && MG.editing.id === n.id ? MG.editing : null;
  if (ed) {
    const kinds = Object.keys(MEMORY_GRAPH_KINDS).slice();
    const currentKind = ed.kind || n.kind;
    if (kinds.indexOf(currentKind) === -1) kinds.push(currentKind);
    html += '<textarea id="memoryGraphEditText" class="input memgraph-edit" rows="4" maxlength="4000" aria-label="Edit memory text"'
      + (ed.loading ? " disabled" : "") + '>' + esc(ed.loading ? "" : (ed.draft || "")) + '</textarea>'
      + '<div class="memgraph-detail-row">'
      + '<label class="memgraph-kind-pick">Kind <select id="memoryGraphEditKind"' + (ed.loading || ed.busy ? " disabled" : "") + '>'
      + kinds.map((k) => '<option value="' + esc(k) + '"' + (k === currentKind ? " selected" : "") + '>' + esc(memoryGraphKindMeta(k).label) + '</option>').join("")
      + '</select></label>'
      + '<button class="btn primary" type="button" data-mg-action="save"' + (ed.loading || ed.busy ? " disabled" : "") + '>'
      + (ed.busy ? "Saving…" : "Save") + '</button>'
      + '<button class="btn ghost" type="button" data-mg-action="cancel-edit"' + (ed.busy ? " disabled" : "") + '>Cancel</button>'
      + '</div>';
    if (ed.loading) html += '<p class="meta memgraph-note" role="status">Loading the full memory…</p>';
  } else {
    html += '<div class="memgraph-content">' + esc(n.content || "(empty)") + '</div>';
    if (metas.length) html += '<div class="memgraph-meta">' + metas.join(" · ") + '</div>';
    html += '<div class="memgraph-detail-row">'
      + '<button class="btn primary" type="button" data-mg-action="edit">Edit</button>'
      + '<button class="btn ghost" type="button" data-mg-action="pin" data-pinned="' + (n.pinned ? "1" : "0") + '">'
      + (n.pinned ? "Unpin" : "Pin") + '</button>'
      + '</div>';
  }
  if (MG.note) html += '<p class="meta memgraph-note' + (MG.noteKind === "error" ? " is-error" : "") + '" role="status">' + esc(MG.note) + '</p>';
  return html;
}

function renderMemoryGraphDetail(){
  const el = MG.detail || $("#memoryGraphDetail");
  if (!el) return;
  const html = memoryGraphDetailHtml();
  if (!html) { el.hidden = true; el.innerHTML = ""; return; }
  el.hidden = false;
  el.innerHTML = html;
}

function selectMemoryNode(id){
  MG.selectedId = id && MG.byId[id] ? Number(id) : null;
  MG.editing = null; MG.note = ""; MG.noteKind = "";
  renderMemoryGraphDetail();
}

async function startMemoryGraphEdit(){
  const n = MG.byId[MG.selectedId];
  if (!n || MG.editing) return;
  const mayBeCut = n.truncated === true || String(n.content || "").length >= 240;
  MG.note = ""; MG.noteKind = "";
  if (!mayBeCut) {
    MG.editing = { id: n.id, draft: n.content, kind: n.kind, loading: false, busy: false };
    renderMemoryGraphDetail();
    const ta = $("#memoryGraphEditText");
    if (ta && ta.focus) ta.focus();
    return;
  }
  // The graph payload shortens long memories; edit the whole text, never the cut one.
  MG.editing = { id: n.id, draft: "", kind: n.kind, loading: true, busy: false };
  renderMemoryGraphDetail();
  const res = await requestJSON("/memory2/" + encodeURIComponent(String(n.id)));
  if (!MG.editing || MG.editing.id !== n.id) return;
  if (!res.ok) {
    MG.editing = null;
    MG.note = "Could not open the full memory: " + (res.message || ("HTTP " + res.status));
    MG.noteKind = "error";
    renderMemoryGraphDetail();
    return;
  }
  const row = (res.data && res.data.memory) || {};
  MG.editing = { id: n.id, draft: String(row.content != null ? row.content : n.content), kind: row.kind || n.kind, loading: false, busy: false };
  renderMemoryGraphDetail();
  const ta = $("#memoryGraphEditText");
  if (ta && ta.focus) ta.focus();
}

function updateLocalMemoryNode(id, row){
  const n = MG.byId[id];
  if (!n) return;
  if (row && typeof row === "object") {
    if (row.content != null) n.content = String(row.content);
    if (row.kind != null) n.kind = String(row.kind);
    if (row.importance != null && Number.isFinite(Number(row.importance))) n.importance = Number(row.importance);
    if (row.pinned != null) n.pinned = !!row.pinned;
    n.truncated = false;
    if (Array.isArray(row.updated)) n.created_at = String(row.updated[0] || n.created_at);
    MEMORY_ITEMS[id] = { id: id, content: n.content, kind: n.kind, pinned: n.pinned };
  }
}

async function saveMemoryGraphEdit(btn){
  const n = MG.byId[MG.selectedId];
  const ed = MG.editing;
  if (!n || !ed || ed.busy || ed.loading) return;
  const ta = $("#memoryGraphEditText");
  const sel = $("#memoryGraphEditKind");
  const content = String(ta && ta.value || "").trim();
  const kind = String(sel && sel.value || ed.kind || n.kind);
  if (!content) { MG.note = "Write something first."; MG.noteKind = "error"; renderMemoryGraphDetail(); return; }
  if (content.length > 4000) { MG.note = "Keep it under 4000 characters."; MG.noteKind = "error"; renderMemoryGraphDetail(); return; }
  const patch = { content: content };
  if (kind && kind !== n.kind) patch.kind = kind;
  ed.busy = true; MG.note = ""; MG.noteKind = "";
  renderMemoryGraphDetail();
  const res = await requestJSON("/memory2/" + encodeURIComponent(String(n.id)), {
    method: "PATCH",
    headers: memoryJsonHeaders(),
    body: JSON.stringify(patch),
  });
  if (!res.ok) {
    ed.busy = false;
    MG.note = "Could not save: " + (res.message || ("HTTP " + res.status));
    MG.noteKind = "error";
    renderMemoryGraphDetail();
    return;
  }
  const row = (res.data && res.data.memory) || patch;
  updateLocalMemoryNode(n.id, row);
  MG.editing = null;
  MG.note = "Saved."; MG.noteKind = "";
  renderMemoryGraphFilters();
  renderMemoryGraphDetail();
  const sn = $("#memorySummaryNote");
  if (sn) sn.textContent = "Memory updated.";
  refreshMemory();
}

async function pinMemoryFromGraph(btn){
  const n = MG.byId[MG.selectedId];
  if (!n || !btn || btn.disabled) return;
  const next = !(btn.dataset.pinned === "1");
  btn.disabled = true;
  const res = await requestJSON("/memory/" + encodeURIComponent(String(n.id)) + "/pin", {
    method: "POST",
    headers: memoryJsonHeaders(),
    body: JSON.stringify({ pinned: next }),
  });
  if (!res.ok) {
    MG.note = "Could not update that memory: " + (res.message || ("HTTP " + res.status));
    MG.noteKind = "error";
    renderMemoryGraphDetail();
    return;
  }
  n.pinned = next;
  MEMORY_ITEMS[n.id] = { id: n.id, content: n.content, kind: n.kind, pinned: next };
  MG.note = next ? "Pinned." : "Unpinned."; MG.noteKind = "";
  renderMemoryGraphFilters();
  renderMemoryGraphDetail();
  refreshMemory();
}

function memoryGraphDetailClick(ev){
  const btn = ev.target && ev.target.closest ? ev.target.closest("[data-mg-action]") : null;
  if (!btn) return;
  const action = btn.getAttribute("data-mg-action");
  if (action === "close") selectMemoryNode(null);
  else if (action === "edit") startMemoryGraphEdit();
  else if (action === "cancel-edit") { MG.editing = null; MG.note = ""; MG.noteKind = ""; renderMemoryGraphDetail(); }
  else if (action === "save") saveMemoryGraphEdit(btn);
  else if (action === "pin") pinMemoryFromGraph(btn);
}

function memoryGraphFilterClick(ev){
  const btn = ev.target && ev.target.closest ? ev.target.closest("[data-mg-filter]") : null;
  if (!btn) return;
  MG.filter = btn.getAttribute("data-mg-filter") || "all";
  MG.editing = null; MG.note = ""; MG.noteKind = "";
  renderMemoryGraphFilters();
}

/* ---------- canvas: physics, projection, picking, drawing ---------- */
function memoryGraphResize(){
  const canvas = MG.canvas;
  const stage = MG.stage;
  if (!canvas || !stage) return;
  const r = stage.getBoundingClientRect();
  const w = Math.max(0, Math.round(r.width));
  const h = Math.max(0, Math.round(r.height));
  if (!w || !h) return;
  MG.W = w; MG.H = h;
  MG.DPR = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
  const bw = Math.round(w * MG.DPR);
  const bh = Math.round(h * MG.DPR);
  if (canvas.width !== bw || canvas.height !== bh) { canvas.width = bw; canvas.height = bh; }
  if (MG.ctx && MG.ctx.setTransform) MG.ctx.setTransform(MG.DPR, 0, 0, MG.DPR, 0, 0);
  if (MG.staticFrame) memoryGraphDraw();
}

function memoryGraphStep(){
  const nodes = MG.nodes;
  const n = nodes.length;
  if (n < 2) return;
  for (let i = 0; i < n; i++) {
    const a = nodes[i];
    if (!a.held) { a.vx *= 0.84; a.vy *= 0.84; a.vz *= 0.84; }
  }
  const cut = 360;
  for (let i = 0; i < n; i++) {
    const a = nodes[i];
    for (let j = i + 1; j < n; j++) {
      const b = nodes[j];
      const dx = a.x - b.x;
      const dy = a.y - b.y;
      const dz = a.z - b.z;
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > cut * cut || d2 < 0.01) continue;
      const dist = Math.sqrt(d2);
      const f = 2200 / d2;
      const ux = (dx / dist) * f;
      const uy = (dy / dist) * f;
      const uz = (dz / dist) * f;
      if (!a.held) { a.vx += ux; a.vy += uy; a.vz += uz; }
      if (!b.held) { b.vx -= ux; b.vy -= uy; b.vz -= uz; }
    }
  }
  MG.links.forEach((l) => {
    const a = MG.byId[l.source];
    const b = MG.byId[l.target];
    if (!a || !b) return;
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const dz = b.z - a.z;
    const dist = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1;
    const rest = (a.pinned || b.pinned) ? 118 : 92;
    const f = (dist - rest) * 0.0085;
    const ux = (dx / dist) * f;
    const uy = (dy / dist) * f;
    const uz = (dz / dist) * f;
    if (!a.held) { a.vx += ux; a.vy += uy; a.vz += uz; }
    if (!b.held) { b.vx -= ux; b.vy -= uy; b.vz -= uz; }
  });
  for (let i = 0; i < n; i++) {
    const a = nodes[i];
    if (a.held) continue;
    a.vx += -a.x * 0.0028;
    a.vy += -a.y * 0.0028;
    a.vz += -a.z * 0.0028;
    const speed = Math.sqrt(a.vx * a.vx + a.vy * a.vy + a.vz * a.vz);
    if (speed > 9) { const k = 9 / speed; a.vx *= k; a.vy *= k; a.vz *= k; }
    a.x += a.vx; a.y += a.vy; a.z += a.vz;
  }
}

/* Rotate (Y then X) + perspective projection, same camera as the 3D map. */
function memoryGraphProject(x, y, z){
  const cam = MG.cam;
  const cy = Math.cos(cam.rotY);
  const sy = Math.sin(cam.rotY);
  const cx = Math.cos(cam.rotX);
  const sx = Math.sin(cam.rotX);
  const x1 = x * cy + z * sy;
  const z1 = -x * sy + z * cy;
  const y1 = y;
  const y2 = y1 * cx - z1 * sx;
  const z2 = y1 * sx + z1 * cx;
  const denom = Math.max(120, cam.dist + z2);
  const s = cam.dist / denom;
  return { x: MG.W / 2 + cam.panX + x1 * s, y: MG.H / 2 + cam.panY + y2 * s, s: s, z: z2 };
}

function memoryGraphScreenDelta(dx, dy, scale){
  const cam = MG.cam;
  const cy = Math.cos(cam.rotY);
  const sy = Math.sin(cam.rotY);
  const cx = Math.cos(cam.rotX);
  const sx = Math.sin(cam.rotX);
  const y1 = dy * cx;
  const z1 = -dy * sx;
  const x1 = dx;
  return { x: (x1 * cy - z1 * sy) * scale, y: y1 * scale, z: (x1 * sy + z1 * cy) * scale };
}

function memoryGraphPick(cx, cy){
  let best = null;
  let bestD = 1e9;
  MG.nodes.forEach((n) => {
    if (!memoryGraphVisible(n)) return;
    const p = memoryGraphProject(n.x, n.y, n.z);
    const r = Math.max(12, n.d * Math.pow(p.s, 1.6) * 0.55);
    const d = Math.hypot(cx - p.x, cy - p.y);
    if (d < r && d < bestD) { bestD = d; best = n; }
  });
  return best;
}

function memoryGraphDraw(){
  const ctx = MG.ctx;
  if (!ctx || !MG.W || !MG.H) return;
  const W = MG.W;
  const H = MG.H;
  ctx.clearRect(0, 0, W, H);
  const sel = MG.byId[MG.selectedId] || null;
  const selAdj = sel ? (MG.adj[sel.id] || {}) : null;
  const proj = {};
  MG.nodes.forEach((n) => { proj[n.id] = memoryGraphProject(n.x, n.y, n.z); });
  const edges = MG.links.map((l) => ({ l: l, p1: proj[l.source], p2: proj[l.target] }))
    .filter((o) => o.p1 && o.p2 && MG.byId[o.l.source] && MG.byId[o.l.target]
      && memoryGraphVisible(MG.byId[o.l.source]) && memoryGraphVisible(MG.byId[o.l.target]));
  edges.sort((a, b) => (b.p1.z + b.p2.z) - (a.p1.z + a.p2.z));
  edges.forEach((o) => {
    const hot = sel && (sel.id === o.l.source || sel.id === o.l.target);
    ctx.beginPath();
    ctx.moveTo(o.p1.x, o.p1.y);
    ctx.lineTo(o.p2.x, o.p2.y);
    ctx.strokeStyle = hot ? "rgba(236,236,242,0.95)" : (sel ? "rgba(150,150,170,0.10)" : "rgba(169,169,189,0.30)");
    ctx.lineWidth = hot ? 1.8 : 1;
    ctx.stroke();
  });
  const ordered = MG.nodes.filter(memoryGraphVisible).slice().sort((a, b) => proj[b.id].z - proj[a.id].z);
  const labelCandidates = [];
  ordered.forEach((n) => {
    const p = proj[n.id];
    const r = Math.max(1.4, n.d * Math.pow(p.s, 1.6) * 0.5);
    const dimmed = sel && !(sel.id === n.id || selAdj[n.id]);
    const depthAlpha = Math.max(0.12, Math.min(1, Math.pow(p.s, 1.4)));
    ctx.globalAlpha = (dimmed ? 0.16 : 1) * depthAlpha;
    const col = memoryGraphKindMeta(n.kind).color;
    let grad = null;
    if (r > 1.6 && ctx.createRadialGradient) {
      try {
        grad = ctx.createRadialGradient(p.x - r * 0.35, p.y - r * 0.35, r * 0.1, p.x, p.y, r);
        grad.addColorStop(0, "#ffffff"); grad.addColorStop(0.25, col); grad.addColorStop(1, col);
      } catch (e) { grad = null; }
    }
    ctx.beginPath();
    ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
    ctx.fillStyle = grad || col;
    ctx.fill();
    if (n.pinned) {
      ctx.beginPath();
      ctx.arc(p.x, p.y, r + 2.4, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(236,236,242,0.85)";
      ctx.lineWidth = 1.4;
      ctx.stroke();
    }
    if (sel && sel.id === n.id) {
      ctx.beginPath();
      ctx.arc(p.x, p.y, r + 4, 0, Math.PI * 2);
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
    if (MG.hoverId === n.id && !(sel && sel.id === n.id)) {
      ctx.beginPath();
      ctx.arc(p.x, p.y, r + 3, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(255,255,255,0.6)";
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
    const near = p.s > 1.02;
    const focus = (sel && sel.id === n.id) || MG.hoverId === n.id;
    if (focus || n.pinned || near) {
      const rank = focus ? 0 : (n.pinned ? 1 : 2);
      if (!dimmed) labelCandidates.push({ n: n, p: p, r: r, rank: rank, focus: focus });
    }
    ctx.globalAlpha = 1;
  });
  /* Labels only for the few nodes that read cleanly, like the 3D project map:
     selected/hovered first, then pinned, then the biggest near memories; never
     overlapping each other and never cut off at the stage edge. */
  labelCandidates.sort((a, b) => (a.rank - b.rank) || (b.r - a.r));
  const maxLabels = W < 520 ? 5 : 12;
  const placed = [];
  let drawnLabels = 0;
  for (const c of labelCandidates) {
    if (drawnLabels >= maxLabels) break;
    const raw = String(c.n.content || "").replace(/\s+/g, " ").trim();
    const label = raw.length > 26 ? raw.slice(0, 25) + "…" : raw;
    if (!label) continue;
    ctx.font = (c.focus || c.n.pinned ? "600 " : "") + "11.5px system-ui, sans-serif";
    const tw = (ctx.measureText ? ctx.measureText(label).width : label.length * 6.5);
    const half = tw / 2 + 4;
    const lx = Math.max(half, Math.min(W - half, c.p.x));
    const ly = c.p.y + c.r + 14;
    if (ly < (c.focus ? 12 : 52) || ly > H - 4) continue;
    const box = { x1: lx - half, y1: ly - 11, x2: lx + half, y2: ly + 3 };
    if (placed.some((b) => box.x1 < b.x2 && box.x2 > b.x1 && box.y1 < b.y2 && box.y2 > b.y1)) continue;
    placed.push(box);
    const alpha = Math.max(0.12, Math.min(1, Math.pow(c.p.s, 1.4)));
    ctx.globalAlpha = c.focus ? 1 : Math.min(1, alpha + 0.15);
    ctx.fillStyle = c.n.pinned ? "#c9c1ff" : "rgba(236,236,242,0.95)";
    ctx.textAlign = "center";
    ctx.fillText(label, lx, ly);
    drawnLabels++;
  }
  ctx.globalAlpha = 1;
  const zoom = $("#memoryGraphZoom");
  if (zoom) zoom.textContent = Math.round((720 / MG.cam.dist) * 100) + "%";
}

function memoryGraphLoop(){
  if (!MG.running) return;
  if (!MG.W || !MG.H) { requestAnimationFrame(memoryGraphLoop); return; }
  if (MG.autoSpin && !MG.orbiting && !MG.dragNode && !MG.panning && !MG.staticFrame) MG.cam.rotY += 0.0016;
  if (!MG.staticFrame) memoryGraphStep();
  memoryGraphDraw();
  requestAnimationFrame(memoryGraphLoop);
}

function memoryGraphStart(){
  if (MG.running || !MG.canvas) return;
  MG.running = true;
  requestAnimationFrame(memoryGraphLoop);
}

function memoryGraphStagePoint(ev){
  const r = MG.stage ? MG.stage.getBoundingClientRect() : { left: 0, top: 0 };
  return { x: ev.clientX - r.left, y: ev.clientY - r.top };
}

function memoryGraphPointerDown(ev){
  const pt = memoryGraphStagePoint(ev);
  MG.lastPt = pt;
  MG.moved = 0;
  try { MG.canvas.setPointerCapture(ev.pointerId); } catch (e) { /* not fatal */ }
  MG.pointers[ev.pointerId] = pt;
  const ids = Object.keys(MG.pointers);
  if (ids.length === 2) {
    const a = MG.pointers[ids[0]];
    const b = MG.pointers[ids[1]];
    MG.pinch = { dist: Math.hypot(a.x - b.x, a.y - b.y) || 1, id1: ids[0], id2: ids[1] };
    MG.orbiting = false; MG.panning = false;
    return;
  }
  const n = memoryGraphPick(pt.x, pt.y);
  if (ev.button === 2 || ev.button === 1) MG.panning = true;
  else if (n) { MG.dragNode = n; n.held = true; }
  else MG.orbiting = true;
}

function memoryGraphPointerMove(ev){
  const pt = memoryGraphStagePoint(ev);
  if (MG.pointers[ev.pointerId]) MG.pointers[ev.pointerId] = pt;
  const ids = Object.keys(MG.pointers);
  if (ids.length === 2 && MG.pinch) {
    const a = MG.pointers[ids[0]];
    const b = MG.pointers[ids[1]];
    const dist = Math.hypot(a.x - b.x, a.y - b.y) || 1;
    const ratio = MG.pinch.dist / dist;
    MG.cam.dist = Math.max(260, Math.min(2400, MG.cam.dist * Math.max(0.85, Math.min(1.18, ratio))));
    MG.pinch.dist = dist;
    return;
  }
  if (MG.lastPt) MG.moved += Math.hypot(pt.x - MG.lastPt.x, pt.y - MG.lastPt.y);
  if (MG.dragNode && MG.lastPt) {
    const p = memoryGraphProject(MG.dragNode.x, MG.dragNode.y, MG.dragNode.z);
    const d = memoryGraphScreenDelta(pt.x - MG.lastPt.x, pt.y - MG.lastPt.y, 1 / Math.max(0.2, p.s));
    MG.dragNode.x += d.x; MG.dragNode.y += d.y; MG.dragNode.z += d.z;
    MG.dragNode.vx = 0; MG.dragNode.vy = 0; MG.dragNode.vz = 0;
  } else if (MG.orbiting && MG.lastPt) {
    MG.cam.rotY -= (pt.x - MG.lastPt.x) * 0.005;
    MG.cam.rotX += (pt.y - MG.lastPt.y) * 0.005;
    MG.cam.rotX = Math.max(-1.35, Math.min(1.35, MG.cam.rotX));
  } else if (MG.panning && MG.lastPt) {
    MG.cam.panX += pt.x - MG.lastPt.x;
    MG.cam.panY += pt.y - MG.lastPt.y;
  }
  const hover = MG.dragNode ? MG.dragNode : memoryGraphPick(pt.x, pt.y);
  MG.hoverId = hover ? hover.id : null;
  if (MG.canvas) MG.canvas.style.cursor = MG.dragNode ? "grabbing" : (hover ? "pointer" : "grab");
  MG.lastPt = pt;
}

function memoryGraphPointerUp(ev){
  delete MG.pointers[ev.pointerId];
  if (Object.keys(MG.pointers).length < 2) MG.pinch = null;
  const wasClick = MG.moved < 6;
  if (MG.dragNode) {
    const n = MG.dragNode;
    n.held = false;
    MG.dragNode = null;
    if (wasClick) selectMemoryNode(n.id);
    else if (MG.selectedId === n.id) { MG.editing = null; }
  } else if (MG.orbiting && wasClick) {
    const pt = MG.lastPt || memoryGraphStagePoint(ev);
    const n = memoryGraphPick(pt.x, pt.y);
    if (n) selectMemoryNode(n.id);
    else if (MG.selectedId) selectMemoryNode(null);
  }
  MG.orbiting = false;
  MG.panning = false;
  MG.lastPt = null;
}

function memoryGraphWheel(ev){
  ev.preventDefault();
  const f = ev.deltaY < 0 ? 0.9 : 1.11;
  MG.cam.dist = Math.max(260, Math.min(2400, MG.cam.dist * f));
}

function initMemoryGraph(){
  if (MG.canvas) return true;
  const canvas = $("#memoryGraphCanvas");
  if (!canvas || typeof canvas.getContext !== "function") return false;
  let ctx = null;
  try { ctx = canvas.getContext("2d"); } catch (e) { ctx = null; }
  if (!ctx) return false;
  MG.canvas = canvas;
  MG.ctx = ctx;
  MG.stage = $("#memoryGraphStage");
  MG.detail = $("#memoryGraphDetail");
  MG.filters = $("#memoryGraphFilters");
  canvas.style.cursor = "grab";
  canvas.addEventListener("pointerdown", memoryGraphPointerDown);
  canvas.addEventListener("pointermove", memoryGraphPointerMove);
  canvas.addEventListener("pointerup", memoryGraphPointerUp);
  canvas.addEventListener("pointercancel", memoryGraphPointerUp);
  canvas.addEventListener("pointerleave", () => { MG.hoverId = null; });
  canvas.addEventListener("contextmenu", (e) => e.preventDefault());
  canvas.addEventListener("wheel", memoryGraphWheel, { passive: false });
  canvas.addEventListener("dblclick", () => { MG.cam.panX = 0; MG.cam.panY = 0; });
  if (MG.detail) MG.detail.addEventListener("click", memoryGraphDetailClick);
  if (MG.filters) MG.filters.addEventListener("click", memoryGraphFilterClick);
  let calm = false;
  try { calm = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) { calm = false; }
  MG.staticFrame = calm;
  MG.autoSpin = !calm;
  if (typeof ResizeObserver !== "undefined" && MG.stage) {
    try { new ResizeObserver(() => memoryGraphResize()).observe(MG.stage); } catch (e) { /* fine */ }
  }
  if (window.addEventListener) window.addEventListener("resize", () => { memoryGraphResize(); });
  memoryGraphResize();
  return true;
}

/* ---------- inline edit on the Pinned and recent rows ---------- */
function openMemoryItemEditor(btn){
  const item = btn && btn.closest ? btn.closest(".memory-item") : null;
  if (!item) return;
  const old = item.querySelector(".memory-item-editor");
  if (old) { old.remove(); return; }
  const id = Number(btn.dataset.memoryEdit || 0);
  if (!id) return;
  const textEl = item.querySelector(".memory-text");
  const cached = MEMORY_ITEMS[id] || {};
  const content = cached.content != null ? cached.content : (textEl ? String(textEl.textContent || "") : "");
  const wrap = document.createElement("div");
  wrap.className = "memory-item-editor";
  wrap.innerHTML = '<textarea class="input memory-edit-input" rows="3" maxlength="4000" aria-label="Edit memory text"></textarea>'
    + '<div class="card-actions">'
    + '<button class="btn primary" type="button" data-memory-edit-save="' + id + '">Save</button>'
    + '<button class="btn ghost" type="button" data-memory-edit-cancel="1">Cancel</button>'
    + '<span class="meta memory-edit-note" role="status"></span>'
    + '</div>';
  const ta = wrap.querySelector("textarea");
  if (ta) {
    ta.value = content;
    ta.addEventListener("input", () => { ta.dataset.dirty = "1"; });
  }
  item.appendChild(wrap);
  if (ta && ta.focus) ta.focus();
  // The list shows the stored text, which may be shorter than the row; load the
  // whole memory in the background unless the person already started typing.
  requestJSON("/memory2/" + encodeURIComponent(String(id))).then((res) => {
    const row = res && res.ok && res.data ? res.data.memory : null;
    if (!row || !ta || ta.dataset.dirty === "1") return;
    if (row.content != null) ta.value = String(row.content);
    MEMORY_ITEMS[id] = { id: id, content: String(row.content || ""), kind: String(row.kind || cached.kind || "memory"), pinned: !!row.pinned };
  }).catch(() => {});
}

function closeMemoryItemEditor(btn){
  const wrap = btn && btn.closest ? btn.closest(".memory-item-editor") : null;
  if (wrap) wrap.remove();
}

async function saveMemoryItemEdit(btn){
  const id = Number(btn && btn.dataset ? btn.dataset.memoryEditSave : 0);
  const wrap = btn && btn.closest ? btn.closest(".memory-item-editor") : null;
  if (!id || !wrap) return;
  const ta = wrap.querySelector("textarea");
  const note = wrap.querySelector(".memory-edit-note");
  const content = String(ta && ta.value || "").trim();
  if (!content) { if (note) note.textContent = "Write something first."; return; }
  if (content.length > 4000) { if (note) note.textContent = "Keep it under 4000 characters."; return; }
  btn.disabled = true;
  if (note) note.textContent = "Saving…";
  const res = await requestJSON("/memory2/" + encodeURIComponent(String(id)), {
    method: "PATCH",
    headers: memoryJsonHeaders(),
    body: JSON.stringify({ content: content }),
  });
  btn.disabled = false;
  if (!res.ok) {
    if (note) note.textContent = "Could not save: " + (res.message || ("HTTP " + res.status));
    return;
  }
  const sn = $("#memorySummaryNote");
  if (sn) sn.textContent = "Memory updated.";
  refreshMemory();
}

async function refreshOverview(){
  // Readiness first: the connection pill must not wait behind the slowest
  // capability probe. bootstrap.doctor() can take seconds on a cold machine.
  try { await refreshReadiness(); } catch(e){}
  try { const { j } = await getJSON("/api/v1/system/health"); renderHealth(j); }
  catch(e){ $("#health").innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
    { label: "system health", onRetryId: "overview" }); }
  // The capability summary KPIs (#caps) now live on the Capabilities tab and
  // refresh when that tab opens or via its Refresh button — not on every
  // overview poll.
  try { await refreshEmergency(); } catch(e){}
}
async function refreshEmergency(){
  const { j } = await getJSON("/emergency/status");
  const st = j.emergency_stop || {};
  const pill = $("#emergencyState");
  pill.textContent = st.active ? "brake: ACTIVE" : "brake: clear";
  pill.className = st.active ? "pill err" : "pill ok";
  $("#emergencyBtn").textContent = st.active ? "Resume" : "Emergency stop";
  updateSafetyCore();
}
function toggleEmergency(){
  getJSON("/emergency/status").then(({j}) => {
    const active = !!(j.emergency_stop || {}).active;
    const url = active ? "/emergency/resume" : "/emergency/stop";
    const reason = active ? "dashboard resume" : "dashboard emergency stop";
    return fetch(url, { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ reason, set_by:"control" }) });
  }).then(()=>refreshEmergency()).catch(()=>refreshEmergency());
}

function replayTimeline(runId){
  const log = $("#log");
  if (!runId) { log.innerHTML = '<div class="note">enter a goal id</div>'; return; }
  log.innerHTML = '<div class="note">replaying ' + esc(runId) + '…</div>';
  getJSON("/api/v1/runs/" + encodeURIComponent(runId) + "/timeline")
    .then(({ j }) => {
      const ev = (j.timeline || []).slice(-60);
      if (!ev.length) { log.innerHTML = '<div class="note">no canonical events for ' + esc(runId) + '</div>'; return; }
      log.innerHTML = ev.map((e) => `<div><span class="t">${esc(e.ts || e.timestamp || "")}</span> <span class="e">${esc(e.type)}</span> ${esc(e.command || e.status || e.session_id || "")}</div>`).join("")
        + `<div class="note">${ev.length} events (durable ledger)</div>`;
    })
    .catch((e) => { log.innerHTML = '<div class="note">replay failed: ' + esc(e.message) + '</div>'; });
}

function postCommand(){
  const out = $("#cmdOut");
  const cmd = $("#cmdName").value.trim();
  let args = {};
  try { args = JSON.parse($("#cmdArgs").value || "{}"); }
  catch(e){ out.innerHTML = '<div class="note">invalid args JSON: ' + esc(e.message) + '</div>'; return; }
  out.innerHTML = '<div class="note">sending ' + esc(cmd) + '…</div>';
  fetch("/api/v1/commands", { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify({ command: cmd, args, source: "control" }) })
    .then((r) => r.json()).then((d) => {
      out.innerHTML = '<div>ok: <span class="e">' + esc(d.ok) + '</span> trace <code>' + esc(d.trace_id) + '</code> command <code>' + esc(d.command_id) + '</code></div>';
    })
    .catch((e) => { out.innerHTML = '<div class="note">command failed: ' + esc(e.message) + '</div>'; });
}

// ---------- ACTIVE / RECENT VIEW ----------
/* Goals (missions) open on what can still use a person: rows in an active
 * state, rows with a pending approval, and anything touched in the last
 * RECENT_DAYS days. Older finished or long-blocked history sits behind an
 * explicit "Show N old/blocked" toggle, and its count stays on screen so
 * nothing disappears silently. A row with no readable timestamp is never
 * hidden: unknown age is not the same as stale.
 *
 * Running now (jobs) is stricter: it lists only jobs that are actually
 * active (queued/running/pending/retrying). Finished rows stay behind a
 * "Show N recent" toggle so an idle page reads "Nothing is running right now."
 * instead of a wall of yesterday's turns. */
const RECENT_DAYS = 7;
const RECENT_WINDOW_MS = RECENT_DAYS * 24 * 60 * 60 * 1000;
const JOB_ACTIVE_STATES = new Set(["queued", "running", "pending", "retrying"]);
let SHOW_OLD_MISSIONS = false;
let SHOW_OLD_JOBS = false;
function latestStampMs(row){
  if (!row || typeof row !== "object") return NaN;
  let best = NaN;
  for (const key of ["updated_at", "finished_at", "started_at", "created_at", "created"]){
    const t = parseStamp(row[key]);
    if (!isNaN(t) && t > 0 && (isNaN(best) || t > best)) best = t;
  }
  return best;
}
/* IDs of approval requests still pending and unexpired, as last reported by
 * /permissions/pending. A blocked goal keeps its approval_request link after
 * the request is approved, denied or expires, so the link alone does not
 * prove anyone is waiting - same rule as core/brief.py. null means the store
 * could not be read and the link is trusted as before. */
let PENDING_APPROVAL_IDS = null;
let PENDING_APPROVAL_AT = 0;
/* The pending rows from the last refresh, so the Always allow confirm can name
 * the tool and scope it is about to open up. */
let PENDING_BY_ID = new Map();
async function loadPendingApprovalIds(){
  if (PENDING_APPROVAL_IDS && (Date.now() - PENDING_APPROVAL_AT) < 15000) return PENDING_APPROVAL_IDS;
  try {
    const { j } = await getJSON("/permissions/pending");
    const rows = (j && j.pending) || [];
    PENDING_APPROVAL_IDS = new Set(rows.filter((p) => !approvalIsExpired(p)).map((p) => String(p.id)));
    PENDING_APPROVAL_AT = Date.now();
  } catch (e) { return PENDING_APPROVAL_IDS; }
  return PENDING_APPROVAL_IDS;
}
function missionIsActive(m){
  const s = String((m && m.state) || "").toLowerCase();
  if (MISSION_ACTIVE_STATES.has(s)) return true;
  // A paused goal is waiting on the person to resume it, so it must never
  // fall into the old/blocked archive and disappear from the default view.
  if (s === "paused") return true;
  const ap = m && m.approval_request;
  return !!(ap && ap.id);
}
function jobIsActive(x){
  return JOB_ACTIVE_STATES.has(String((x && x.status) || "").toLowerCase());
}
function rowIsCurrent(row, isActive, now, windowMs){
  if (isActive(row)) return true;
  const t = latestStampMs(row);
  if (isNaN(t)) return true;
  return (now - t) <= windowMs;
}
function partitionCurrent(rows, isActive, now, windowMs){
  const current = [];
  const old = [];
  for (const r of rows || []) (rowIsCurrent(r, isActive, now, windowMs) ? current : old).push(r);
  return { current, old };
}
function viewSummary(currentN, oldN, showOld, oldLabel, capNote){
  return currentN + " active or recent"
    + (oldN ? " · " + oldN + " " + oldLabel + " " + (showOld ? "shown" : "hidden") : "")
    + (capNote || "");
}
function viewToggleLabel(oldN, showOld, oldLabel){
  return showOld ? "Hide " + oldLabel : "Show " + oldN + " " + oldLabel;
}
function splitJobs(rows){
  const active = [];
  const finished = [];
  for (const r of rows || []) (jobIsActive(r) ? active : finished).push(r);
  return { active, finished };
}
function jobViewSummary(activeN, finishedN, showFinished){
  return activeN + " running now"
    + (finishedN ? " · " + finishedN + " recent " + (showFinished ? "shown" : "hidden") : "");
}
window.RoverRecency = {
  RECENT_DAYS, RECENT_WINDOW_MS, JOB_ACTIVE_STATES,
  latestStampMs, missionIsActive, jobIsActive, rowIsCurrent, partitionCurrent,
  viewSummary, viewToggleLabel, splitJobs, jobViewSummary, jobWaitReason,
};

// ---------- JOBS ----------
/* A job row is a door, not a dead end: clicking it expands the payload
 * (the user's own words, for runtime.turn jobs), the run linkage, error and
 * timing, plus the canonical result fetched from /jobs/{id}/result. Columns
 * match what a human scans: job, kind, state, tries, run, age.
 *
 * The queue poller rebuilds the whole tbody every few seconds; without
 * special care that collapsed (i.e. slammed shut) any detail the user was
 * reading mid-read. EXPANDED_JOBS remembers which rows are open so a poll
 * refresh re-opens exactly those — the reader keeps their place, the detail
 * just gets fresher. */
const EXPANDED_JOBS = new Set();
/* Why an active job has not finished yet, from real queue fields only:
 * queued = waiting for a free worker; queued with attempts + an error =
 * waiting for its scheduled retry (next_run_at); running = elapsed work time. */
function jobWaitReason(x){
  const st = String((x && x.status) || "").toLowerCase();
  const attempts = Number((x && x.attempts) || 0);
  const max = Number((x && x.max_attempts) || Math.max(1, attempts || 1));
  if (st === "queued") {
    if (attempts > 0 && x.error) {
      const next = x.next_run_at ? Date.parse(x.next_run_at) : NaN;
      const when = Number.isFinite(next) && next > Date.now()
        ? "retrying in " + Math.max(1, Math.round((next - Date.now()) / 1000)) + "s"
        : (Number.isFinite(next) ? "retry due now" : "waiting to retry");
      return when + " - attempt " + attempts + "/" + max + " failed: " + String(x.error).slice(0, 80);
    }
    return attempts > 0 ? "re-queued after attempt " + attempts + "/" + max : "queued - waiting for a free worker";
  }
  if (st === "running") {
    const ms = x.elapsed_ms != null ? Number(x.elapsed_ms)
      : (x.started_at ? Date.now() - Number(x.started_at) * 1000 : NaN);
    return Number.isFinite(ms) && ms >= 0 ? "working for " + Math.max(0, Math.round(ms / 1000)) + "s" : "starting";
  }
  return "";
}
function jobRowHtml(x){
  const status = x.status || "unknown";
  const ask = x.payload && typeof x.payload === "object"
    ? String(x.payload.text || x.payload.task || x.payload.goal || "") : "";
  const preview = ask ? '<small class="cell-sub" title="' + esc(ask.slice(0, 200)) + '">' + esc(ask.slice(0, 80)) + '</small>' : "";
  const waitText = jobWaitReason(x);
  const wait = waitText ? '<small class="cell-sub job-wait">' + esc(waitText) + '</small>' : "";
  return '<tr class="job-row" data-job="' + esc(x.id) + '" tabindex="0" role="button" aria-expanded="false" '
    + 'title="click to inspect this job">'
    + '<td><code>' + esc(x.id) + '</code>' + preview + '</td>'
    + '<td>' + esc(x.kind) + '</td>'
    + '<td><span class="status s-' + esc(status) + '">' + esc(status) + '</span>' + wait + '</td>'
    + '<td>' + esc(x.attempts) + '/' + esc(x.max_attempts) + '</td>'
    + '<td><code>' + esc(x.run_id || "") + '</code></td>'
    + '<td>' + relCell(x.created_at) + '</td></tr>'
    + '<tr class="job-detail" hidden><td colspan="6"><div class="note">loading job…</div></td></tr>';
}
function jobDetailHtml(x, resultEnvelope){
  const ask = x.payload && typeof x.payload === "object"
    ? String(x.payload.text || x.payload.task || x.payload.goal || "") : "";
  const bits = [];
  bits.push('<div class="kv"><span class="k">job</span><span class="v"><code>' + esc(x.id) + '</code></span></div>');
  if (ask) bits.push('<div class="kv"><span class="k">request</span><span class="v">' + esc(ask.slice(0, 400)) + '</span></div>');
  if (x.error) bits.push('<div class="kv"><span class="k">error</span><span class="v">' + esc(String(x.error).slice(0, 400)) + '</span></div>');
  if (x.wait_ms != null) bits.push('<div class="kv"><span class="k">waited</span><span class="v">' + esc(Math.round(Number(x.wait_ms) / 100) / 10) + 's</span></div>');
  if (x.duration_ms != null) bits.push('<div class="kv"><span class="k">ran for</span><span class="v">' + esc(Math.round(Number(x.duration_ms) / 100) / 10) + 's</span></div>');
  const result = resultEnvelope && (resultEnvelope.result ?? resultEnvelope);
  if (result != null) {
    const text = typeof result === "object" ? (result.response || result.text || result.output || "") : result;
    if (text) bits.push('<div class="kv"><span class="k">result</span><span class="v">' + esc(String(text).slice(0, 600)) + '</span></div>');
    else if (typeof result === "object") bits.push('<div class="detail-block">' + humanSummary(result) + '</div>');
  } else if (x.has_result === false) {
    bits.push('<div class="note">no stored result — the event ledger has the full timeline</div>');
  }
  return bits.join("") || '<div class="note">no details recorded</div>';
}
async function toggleJobDetail(row, force){
  const detail = row.nextElementSibling;
  if (!detail) return;
  const opening = force === true ? true : detail.hidden;
  detail.hidden = !opening;
  row.setAttribute("aria-expanded", opening ? "true" : "false");
  const jobId = String(row.dataset.job || "");
  if (opening) EXPANDED_JOBS.add(jobId); else EXPANDED_JOBS.delete(jobId);
  if (!opening) return;
  detail.innerHTML = '<td colspan="6"><div class="note">loading job…</div></td>';
  try {
    const all = await getJSON("/jobs");
    const list = (Array.isArray(all.j) ? all.j : all.j.jobs || []);
    const x = list.find((y) => String(y.id) === String(jobId)) || {};
    let envelope = null;
    try { envelope = (await getJSON("/jobs/" + encodeURIComponent(jobId) + "/result")).j; }
    catch (err) { envelope = null; }
    detail.innerHTML = '<td colspan="6">' + jobDetailHtml(x, envelope) + '</td>';
  } catch (e) {
    detail.innerHTML = '<td colspan="6"><div class="note">job details unavailable: ' + esc(e.message) + '</div></td>';
  }
}
async function refreshJobs(){
  const body = $("#jobs tbody");
  try {
    const { j } = await getJSON("/jobs");
    const allRows = Array.isArray(j) ? j : (j.jobs || []);
    // Only jobs that are active right now are listed by default; finished
    // rows stay behind the explicit "Show N recent" toggle.
    const view = splitJobs(allRows);
    const rows = (SHOW_OLD_JOBS ? view.active.concat(view.finished) : view.active).slice(0, 60);
    const toggle = $("#jobsShowOld");
    if (toggle) {
      toggle.hidden = !view.finished.length;
      toggle.textContent = viewToggleLabel(view.finished.length, SHOW_OLD_JOBS, "recent");
      toggle.setAttribute("aria-expanded", SHOW_OLD_JOBS ? "true" : "false");
    }
    const note = $("#jobFilterNote");
    if (note) note.textContent = allRows.length
      ? jobViewSummary(view.active.length, view.finished.length, SHOW_OLD_JOBS)
      : "";
    if (!rows.length) {
      body.innerHTML = stateRowHtml({ empty: "Nothing is running right now." }, 6);
    } else body.innerHTML = rows.map(jobRowHtml).join("");
    body.querySelectorAll("tr.job-row").forEach((tr) => {
      tr.addEventListener("click", () => toggleJobDetail(tr));
      tr.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggleJobDetail(tr); } });
      // A poll refresh must not slam shut the detail row the user is reading.
      if (EXPANDED_JOBS.has(String(tr.dataset.job || ""))) toggleJobDetail(tr, true);
    });
    $("#jobcount").textContent = view.active.length + " running";
    const { j: st } = await getJSON("/queue/status");
    const q = (st && st.queue) || st || {};
    const bs = q.by_status || {};
    const parts = Object.entries(bs).map(([k,v])=>v+" "+k).join(", ");
    $("#qstatus").textContent = "backend " + (q.backend || "?") + " · " + (q.workers || "?") + " workers" + (parts ? " · " + parts : "");
  } catch(e){
    body.innerHTML = stateRowHtml({ error: e.envelope || { message: e.message } }, 6,
      { label: "queue", onRetryId: "jobs" });
  }
}
RETRY_ACTIONS.jobs = refreshJobs;

// ---------- MISSIONS ----------
/* The state filter groups the twelve lifecycle states into the buckets a
 * human actually scans for: blocked, failed, active, terminal. The bucket
 * lives next to the renderer so the dropdown and the table can never
 * disagree about what "active" means. */
const MISSION_ACTIVE_STATES = new Set(["pending","planning","executing","observing","verifying","diagnosing","repairing","continuing"]);
const MISSION_TERMINAL_STATES = new Set(["completed","cancelled"]);
const MISSION_RESUMABLE_STATES = new Set(["blocked","failed"]);
function missionBucket(state){
  const s = String(state || "").toLowerCase();
  if (MISSION_RESUMABLE_STATES.has(s)) return s;
  if (MISSION_TERMINAL_STATES.has(s)) return "terminal";
  if (MISSION_ACTIVE_STATES.has(s)) return "active";
  return "other";
}
async function refreshMissions(){
  const body = $("#missions tbody");
  try {
    const { j } = await getJSON("/missions");
    const rows = j.missions || [];
    const filter = $("#missionStateFilter")?.value || "all";
    const nowMs = Date.now();
    const pendingIds = await loadPendingApprovalIds();
    const approvalWaiting = (m) => {
      const ap = m && m.approval_request;
      const aid = ap && (typeof ap === "object" ? ap.id : ap);
      return !!(aid && (pendingIds === null || pendingIds.has(String(aid))));
    };
    const isStaleBlock = (m) => String(m.state).toLowerCase() === "blocked" && !approvalWaiting(m)
      && !rowIsCurrent(m, () => false, nowMs, RECENT_WINDOW_MS);
    const blockedN = rows.filter((m) => String(m.state).toLowerCase() === "blocked" || m.approval_request).length;
    const actionableBlockedN = rows.filter((m) => (String(m.state).toLowerCase() === "blocked" || m.approval_request) && !isStaleBlock(m)).length;
    setPill("#blockedMissionCount", "blocked goals: " + blockedN, blockedN ? (actionableBlockedN ? "warn" : "") : "ok");
    const blockedPill = $("#blockedMissionCount");
    if (blockedPill && blockedPill.dataset) {
      blockedPill.dataset.actionable = String(actionableBlockedN);
      blockedPill.title = actionableBlockedN + " need review · " + Math.max(0, blockedN - actionableBlockedN) + " older archived";
    }
    updateSafetyCore();
    // "all" is the default view: active rows plus anything touched in the last
    // RECENT_DAYS days. Picking a named state is an explicit request for that
    // bucket, so it bypasses the recency gate.
    const view = filter === "all"
      ? partitionCurrent(rows, missionIsActive, nowMs, RECENT_WINDOW_MS)
      : { current: rows, old: [] };
    const showOld = filter === "all" && SHOW_OLD_MISSIONS;
    const shown = filter === "all"
      ? (showOld ? rows : view.current)
      : rows.filter((m) => missionBucket(m.state) === filter);
    const count = $("#missionCount");
    const toggle = $("#missionShowOld");
    if (toggle) {
      toggle.hidden = !view.old.length;
      toggle.textContent = viewToggleLabel(view.old.length, showOld, "old/blocked");
      toggle.setAttribute("aria-expanded", showOld ? "true" : "false");
    }
    if (count) {
      if (!rows.length) count.textContent = "";
      else if (filter === "all") {
        count.textContent = viewSummary(view.current.length, view.old.length, showOld, "old/blocked",
          shown.length > 80 ? " · showing first 80 of " + shown.length : "");
      } else count.textContent = "showing " + Math.min(shown.length, 80) + " of " + rows.length;
    }
    const bulk = $("#missionBulkResume");
    if (bulk) bulk.disabled = !rows.some((m) => MISSION_RESUMABLE_STATES.has(String(m.state).toLowerCase()));
    if (!rows.length) { body.innerHTML = stateRowHtml({ empty: "no goals yet" }, 5); return; }
    if (!shown.length) {
      const empty = filter === "all" && view.old.length
        ? "no active or recent goals in the last " + RECENT_DAYS + " days — " + view.old.length
          + " old/blocked hidden; the Show " + view.old.length + " old/blocked button lists them"
        : "no goals in this state — switch the filter to see the other " + rows.length;
      body.innerHTML = stateRowHtml({ empty }, 5); return;
    }
    body.innerHTML = shown.slice(0, 80).map((m) => {
      const ap = m.approval_request || {};
      const failure = m.failure || {};
      const createPrompts = m.create_prompts_action || {};
      const blockerRaw = String(m.blocker_reason || failure.reason || "");
      const blocker = ap.id ? ('approval <code>' + esc(ap.id) + '</code>') : esc(blockerRaw);
      // "Configure a model before running missions" must be a door, not a
      // dead end: when the blocker is the model backend, offer the jump.
      const modelBtn = /configure a model|no model backend|ollama|api key/i.test(blockerRaw)
        ? ' <button class="ghost" data-goto-tab="systems">connect a model →</button>' : '';
      const approveBtn = ap.id ? `<button class="ghost" data-mission-approve="${esc(m.mission_id)}" data-approval-id="${esc(ap.id)}">approve+retry</button>` : '';
      const promptsBtn = createPrompts.endpoint ? `<button class="ghost" data-mission-prompts="${esc(m.mission_id)}">create approval requests</button>` : '';
      const missionState = String(m.state || "").toLowerCase();
      const resumeBtn = MISSION_RESUMABLE_STATES.has(missionState) || ["paused","executing","pending","continuing"].includes(missionState) ? `<button class="ghost" data-mission-resume="${esc(m.mission_id)}">resume</button>` : '';
      const pauseBtn = MISSION_ACTIVE_STATES.has(missionState) ? `<button class="ghost" data-mission-pause="${esc(m.mission_id)}" title="Stop after the step that is running; resume whenever you like">pause</button>` : '';
      const reportBtn = `<button class="ghost" data-mission-report="${esc(m.mission_id)}">Evidence</button>`;
      return `<tr><td><code>${esc(m.mission_id)}</code></td><td><span class="status s-${esc(m.state)}">${esc(m.state)}</span></td><td>${esc(m.progress_pct ?? 0)}%</td><td>${blocker}${modelBtn}</td><td>${reportBtn} ${approveBtn} ${promptsBtn} ${pauseBtn} ${resumeBtn}</td></tr>`;
    }).join("");
    body.querySelectorAll("button[data-mission-report]").forEach((b) => b.addEventListener("click", () => loadMissionReport(b.dataset.missionReport)));
    body.querySelectorAll("button[data-mission-approve]").forEach((b) => b.addEventListener("click", () => approveMission(b.dataset.missionApprove, b.dataset.approvalId)));
    body.querySelectorAll("button[data-mission-prompts]").forEach((b) => b.addEventListener("click", () => createMissionPrompts(b.dataset.missionPrompts)));
    body.querySelectorAll("button[data-mission-resume]").forEach((b) => b.addEventListener("click", () => resumeMission(b.dataset.missionResume)));
    body.querySelectorAll("button[data-mission-pause]").forEach((b) => b.addEventListener("click", () => pauseMission(b.dataset.missionPause)));
    body.querySelectorAll("button[data-goto-tab]").forEach((b) => b.addEventListener("click", () => { if (window.selectTab) selectTab(b.dataset.gotoTab); }));
  } catch(e){ setPill("#blockedMissionCount", "blocked goals: ?", "warn");
    const blockedPill = $("#blockedMissionCount");
    if (blockedPill && blockedPill.dataset) { blockedPill.dataset.actionable = ""; blockedPill.title = "goal counts unavailable"; }
    updateSafetyCore();
    body.innerHTML = stateRowHtml({ error: e.envelope || { message: e.message } }, 5,
      { label: "goals", onRetryId: "missions" });
  }
}
RETRY_ACTIONS.missions = refreshMissions;

/* Goal report (evidence-backed, item 14): GET /missions/{id}/report returns
 * only what is stored - checks, requirements, files, linked runs, blocker and
 * error. The card repeats the server's own verdict ("Verified" only when the
 * report says verified is true; otherwise "Not confirmed done") and never
 * upgrades a goal on its own. No timer - a row button or the close button
 * drives it. */
const MISSION_REPORT_KIND_WORDS = {
  verification: "check", requirement: "requirement", artifact: "file",
  job: "run", timeline: "timeline", blocker: "blocker", error: "error",
};
let MISSION_REPORT_SEQ = 0;
function evidenceOutcomeWord(kind, ok){
  if (ok === true) {
    if (kind === "artifact") return "present";
    if (kind === "requirement") return "met";
    if (kind === "job") return "succeeded";
    return "passed";
  }
  if (ok === false) {
    if (kind === "artifact") return "missing";
    if (kind === "requirement") return "not met";
    if (kind === "job") return "did not succeed";
    if (kind === "blocker") return "blocked";
    if (kind === "error") return "error";
    return "not passed";
  }
  return "";
}
function missionEvidenceHtml(e){
  const kind = String((e && e.kind) || "evidence");
  const kindWord = MISSION_REPORT_KIND_WORDS[kind] || kind;
  const label = String((e && e.label) || "").trim() || kindWord;
  const detail = String((e && e.detail) || "").trim();
  const outcome = evidenceOutcomeWord(kind, e ? e.ok : null);
  return '<div class="goal-evidence-row">'
    + '<div class="goal-evidence-head"><strong>' + esc(label) + '</strong>'
    + '<span class="meta">' + esc(kindWord) + (outcome ? " - " + esc(outcome) : "") + '</span></div>'
    + (detail ? '<div class="goal-evidence-detail">' + esc(detail) + '</div>' : '')
    + '</div>';
}
function renderMissionReport(d){
  const body = $("#missionReportBody");
  if (!body) return;
  const n = (d && typeof d === "object") ? d : {};
  const c = (n.counts && typeof n.counts === "object") ? n.counts : {};
  const verified = n.verified === true;
  const verdict = verified ? "Verified" : "Not confirmed done";
  const counts = Number(c.evidence || 0) + " evidence items - " + Number(c.verification || 0) + " checks - "
    + Number(c.artifacts || 0) + " files - " + Number(c.jobs || 0) + " runs";
  const evidence = Array.isArray(n.evidence) ? n.evidence : [];
  const list = evidence.length
    ? evidence.map(missionEvidenceHtml).join("")
    : '<div class="note">No evidence has been recorded for this goal yet.</div>';
  body.innerHTML = '<div class="goal-report-head">'
    + '<h3>' + esc(String(n.title || n.mission_id || "Goal")) + '</h3>'
    + '<span class="goal-report-verdict ' + (verified ? "is-verified" : "is-unconfirmed") + '">' + esc(verdict) + '</span>'
    + '</div>'
    + '<p class="meta">Goal ' + esc(String(n.mission_id || "")) + ' - state: ' + esc(String(n.state || "unknown")) + '</p>'
    + '<p class="goal-report-status">' + esc(String(n.status_line || (verified ? "Verified." : "Not confirmed done."))) + '</p>'
    + '<p class="meta">' + esc(counts) + '</p>'
    + '<div class="goal-evidence-list">' + list + '</div>';
}
async function loadMissionReport(missionId){
  const id = String(missionId || "").trim();
  if (!id) return;
  const card = $("#missionReportCard");
  const body = $("#missionReportBody");
  if (card) card.hidden = false;
  const seq = ++MISSION_REPORT_SEQ;
  if (body) body.innerHTML = '<div class="note">Loading the goal report.</div>';
  try {
    const { j } = await getJSON("/missions/" + encodeURIComponent(id) + "/report");
    if (seq !== MISSION_REPORT_SEQ) return;
    renderMissionReport(j);
  } catch(e){
    if (seq !== MISSION_REPORT_SEQ) return;
    const notFound = Number(e && e.status) === 404;
    const msg = notFound
      ? "No report found for that goal. It may not exist on this PC."
      : "Could not load the goal report: " + ((e && e.message) || "no answer");
    if (body) body.innerHTML = '<div class="note">' + esc(msg) + '</div>';
  }
  if (card && card.scrollIntoView) { try { card.scrollIntoView({ block: "nearest" }); } catch (e) {} }
}
function closeMissionReport(){
  const card = $("#missionReportCard");
  if (card) card.hidden = true;
  MISSION_REPORT_SEQ += 1;
}

/* "Rover learned" (item 14): GET /api/v1/learned is read-only - lessons,
 * skills and proposals with counts. A pending proposal is decided only
 * through the existing Personal Space routes named in the payload
 * (/personal-space/proposals/{id}/approve and .../dismiss); nothing else here
 * sends a write. No timer - opening the Goals tab and Refresh drive it. */
const LEARNED_LESSON_PREVIEW = 8;
let LEARNED_DATA = null;
let LEARNED_SHOW_ALL_LESSONS = false;
function learnedJsonHeaders(){
  return Object.assign({ "Accept": "application/json" },
    GW_TOKEN ? { "X-Rover-Token": GW_TOKEN } : {});
}
function proposalPathFor(prop, action){
  const id = String((prop && prop.id) || "");
  const suffix = action === "approve" ? "/approve" : "/dismiss";
  const fallback = "/personal-space/proposals/" + encodeURIComponent(id) + suffix;
  const raw = String((prop && (action === "approve" ? prop.approve_path : prop.reject_path)) || "");
  // Only the known same-origin Personal Space routes are ever called.
  return /^\/personal-space\/proposals\/[^/?#]+\/(approve|dismiss)$/.test(raw) && raw.endsWith(suffix) ? raw : fallback;
}
function learnedLessonHtml(l){
  const text = String((l && (l.text || l.title)) || "").trim();
  const bits = [];
  if (l && l.category) bits.push(String(l.category));
  if (l && Number(l.times_applied) > 0) bits.push("used " + Number(l.times_applied) + " times");
  if (l && Number(l.outcome_improved) > 0) bits.push("improved " + Number(l.outcome_improved) + " times");
  return '<div class="learned-item"><div class="learned-text">' + esc(text || "Untitled lesson") + '</div>'
    + (bits.length ? '<div class="learned-meta">' + esc(bits.join(" - ")) + '</div>' : '') + '</div>';
}
function learnedSkillHtml(s){
  const runs = Number((s && s.runs) || 0);
  const wins = Number((s && s.successes) || 0);
  const status = String((s && s.status) || "active");
  const runText = runs ? wins + " of " + runs + " runs worked" : "no runs yet";
  return '<div class="learned-item"><div class="learned-text"><strong>' + esc(String((s && (s.title || s.name)) || "Untitled skill")) + '</strong></div>'
    + '<div class="learned-meta">' + esc(status + " - " + runText) + '</div></div>';
}
function learnedProposalStatusWord(status){
  const s = String(status || "").toLowerCase();
  if (s === "pending") return "waiting for you";
  if (s === "approved" || s === "queued") return "approved";
  if (s === "dismissed" || s === "rejected") return "dismissed";
  return s || "unknown";
}
function learnedProposalHtml(p){
  const id = String((p && p.id) || "");
  const statusRaw = String((p && p.status) || "pending").toLowerCase();
  const pending = statusRaw === "pending" && id !== "";
  const summary = String((p && p.summary) || "").trim();
  const actions = pending
    ? '<div class="card-actions learned-actions">'
      + '<button class="btn ghost" type="button" data-learned-decision="approve" data-proposal-id="' + esc(id) + '">Approve</button>'
      + '<button class="btn ghost" type="button" data-learned-decision="dismiss" data-proposal-id="' + esc(id) + '">Dismiss</button>'
      + '</div>'
    : '';
  return '<div class="learned-item"><div class="learned-text"><strong>' + esc(String((p && p.title) || "Untitled proposal")) + '</strong></div>'
    + (summary ? '<div class="learned-summary">' + esc(summary) + '</div>' : '')
    + '<div class="learned-meta">' + esc(learnedProposalStatusWord(statusRaw)) + '</div>'
    + actions + '</div>';
}
function renderLearned(data){
  const note = $("#learnedNote");
  const countsEl = $("#learnedCounts");
  const lessonsHost = $("#learnedLessons");
  const skillsHost = $("#learnedSkills");
  const proposalsHost = $("#learnedProposals");
  if (note) note.textContent = "";
  const d = (data && typeof data === "object") ? data : {};
  if (!d.counts) {
    const why = d.error || "no answer";
    if (countsEl) countsEl.textContent = "What Rover learned is unavailable right now: " + why;
    if (lessonsHost) lessonsHost.innerHTML = '<div class="note">Lessons could not be loaded.</div>';
    if (skillsHost) skillsHost.innerHTML = '<div class="note">Skills could not be loaded.</div>';
    if (proposalsHost) proposalsHost.innerHTML = '<div class="note">Proposals could not be loaded.</div>';
    return;
  }
  const c = d.counts || {};
  const pending = Number(c.pending_proposals || 0);
  if (countsEl) countsEl.textContent = Number(c.lessons || 0) + " lessons - " + Number(c.skills || 0) + " skills - "
    + pending + " proposal" + (pending === 1 ? "" : "s") + " waiting for you";
  const lessons = Array.isArray(d.lessons) ? d.lessons : [];
  if (lessonsHost) {
    const all = lessons.length;
    const shown = LEARNED_SHOW_ALL_LESSONS ? lessons : lessons.slice(0, LEARNED_LESSON_PREVIEW);
    let html = shown.length
      ? shown.map(learnedLessonHtml).join("")
      : '<div class="note">No lessons recorded yet. They appear here after Rover finishes work and reflects on it.</div>';
    if (all > LEARNED_LESSON_PREVIEW) {
      html += '<div class="learned-more"><button class="btn ghost" type="button" data-learned-all="1">'
        + (LEARNED_SHOW_ALL_LESSONS ? "Show fewer" : "Show all " + all) + '</button></div>';
    }
    lessonsHost.innerHTML = html;
  }
  const skills = Array.isArray(d.skills) ? d.skills : [];
  if (skillsHost) skillsHost.innerHTML = skills.length
    ? skills.map(learnedSkillHtml).join("")
    : '<div class="note">No skills recorded yet. A skill appears here only after a real run proves it works.</div>';
  const proposals = Array.isArray(d.proposals) ? d.proposals : [];
  if (proposalsHost) proposalsHost.innerHTML = proposals.length
    ? proposals.map(learnedProposalHtml).join("")
    : '<div class="note">No proposals yet. Rover only suggests things it could do in its own time.</div>';
}
async function refreshLearned(){
  const countsEl = $("#learnedCounts");
  const note = $("#learnedNote");
  if (note) note.textContent = "";
  if (countsEl && !LEARNED_DATA) countsEl.textContent = "Loading what Rover learned.";
  try {
    const { j } = await getJSON("/api/v1/learned?limit=20");
    LEARNED_DATA = j;
    renderLearned(j);
  } catch(e){
    LEARNED_DATA = null;
    renderLearned({ error: (e && e.message) || "no answer" });
  }
}
async function decideProposal(proposalId, action, btn){
  const id = String(proposalId || "");
  if (!id) return;
  const verb = action === "approve" ? "approve" : "dismiss";
  const list = (LEARNED_DATA && Array.isArray(LEARNED_DATA.proposals)) ? LEARNED_DATA.proposals : [];
  const prop = list.find((p) => String((p && p.id) || "") === id);
  const note = $("#learnedNote");
  if (!prop) {
    if (note) note.textContent = "That proposal is no longer in the list. Refresh to see the current ones.";
    return;
  }
  const row = (btn && btn.closest) ? btn.closest(".learned-actions") : null;
  const buttons = row ? Array.from(row.querySelectorAll("button")) : [btn];
  buttons.forEach((b) => { if (b) b.disabled = true; });
  if (note) note.textContent = verb === "approve" ? "Approving the proposal." : "Dismissing the proposal.";
  const path = proposalPathFor(prop, verb);
  const res = await requestJSON(path, { method: "POST", headers: learnedJsonHeaders() });
  if (!res.ok) {
    buttons.forEach((b) => { if (b) b.disabled = false; });
    if (note) note.textContent = "Could not " + verb + " that proposal: " + (res.message || ("HTTP " + res.status));
    return;
  }
  await refreshLearned();
  const after = $("#learnedNote");
  if (after) after.textContent = verb === "approve" ? "Proposal approved and queued." : "Proposal dismissed.";
}

function missionPreflight(){
  const goal = $("#missionGoal").value.trim();
  const out = $("#missionPreflightOut");
  if (!goal) { out.innerHTML = '<div class="note">a goal is required</div>'; return; }
  out.innerHTML = '<div class="note">running the check…</div>';
  fetch("/safety/preflight", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ goal, format:"markdown" }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = mdLite(d.markdown) || humanSummary(d); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">check failed: ' + esc(e.message) + '</div>'; });
}
function startMission(allowPlanningBlocked){
  const goal = $("#missionGoal").value.trim();
  const out = $("#missionPreflightOut");
  if (!goal) { out.innerHTML = '<div class="note">a goal is required</div>'; return; }
  out.innerHTML = '<div class="note">starting the goal with a check…</div>';
  fetch("/missions", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ goal, preflight:true, allow_preflight_planning: !!allowPlanningBlocked }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>goal <code>' + esc(d.mission_id || '') + '</code>: <span class="e">' + esc(d.state || d.status || d.error) + '</span></div>' + (d.preflight ? '<div>check: <span class="e">' + esc(d.preflight.status) + '</span></div>' : ''); refreshMissions(); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">goal start failed: ' + esc(e.message) + '</div>'; });
}
function createMissionPrompts(missionId){
  const out = $("#missionOut");
  out.innerHTML = '<div class="note">creating draft approval requests for <code>' + esc(missionId) + '</code>…</div>';
  fetch("/missions/" + encodeURIComponent(missionId) + "/preflight/approvals", { method:"POST", headers:{ "Content-Type":"application/json" }, body:"{}" })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>created requests for <code>' + esc(missionId) + '</code>: <span class="e">' + esc((d.created||[]).length) + '</span></div>'; refreshSafety(); refreshMissions(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">create requests failed: ' + esc(e.message) + '</div>'; });
}
function approveMission(missionId, approvalId){
  const out = $("#missionOut");
  out.innerHTML = '<div class="note">approving ' + esc(approvalId) + ' and retrying…</div>';
  fetch("/permissions/pending/resolve", { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify({ id: approvalId, decision:"approve", ttl_minutes:30, max_uses:1, retry:true }) })
    .then((r)=>r.json()).then((d)=>{
      out.innerHTML = '<div>approval <code>' + esc(approvalId) + '</code>: <span class="e">' + esc(d.success) + '</span>; resuming goal…</div>';
      return fetch("/missions/" + encodeURIComponent(missionId) + "/resume", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ extra_steps: 8 }) });
    })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML += '<div>resume <code>' + esc(missionId) + '</code>: <span class="e">' + esc(d.state || d.status || d.success || d.error) + '</span></div>'; refreshMissions(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">approve/resume failed: ' + esc(e.message) + '</div>'; });
}
function resumeMission(missionId){
  const out = $("#missionOut");
  fetch("/missions/" + encodeURIComponent(missionId) + "/resume", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ extra_steps: 8 }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>resume <code>' + esc(missionId) + '</code>: <span class="e">' + esc(d.state || d.status || d.success || d.error) + '</span></div>'; refreshMissions(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">resume failed: ' + esc(e.message) + '</div>'; });
}
function pauseMission(missionId){
  const out = $("#missionOut");
  fetch("/missions/" + encodeURIComponent(missionId) + "/pause", { method:"POST", headers:{ "Content-Type":"application/json" }, body: "{}" })
    .then((r)=>r.json()).then((d)=>{
      const failed = !!d.error;
      if (out) out.innerHTML = '<div>pause <code>' + esc(missionId) + '</code>: <span class="' + (failed ? "note" : "e") + '">' + esc(d.error || d.state || d.success || "?") + '</span>'
        + (failed ? '' : ' <span class="note">stops after the step that is running; resume whenever you like</span>') + '</div>';
      refreshMissions();
    })
    .catch((e)=>{ if (out) out.innerHTML = '<div class="note">pause failed: ' + esc(e.message) + '</div>'; });
}
/* Bulk resume: one click for the common "everything is blocked after a
 * restart" case. Each mission gets its own honest per-row result — a bulk
 * button that only said "done" would hide which resumes actually took. */
async function bulkResumeMissions(){
  const out = $("#missionOut");
  const btn = $("#missionBulkResume");
  try {
    const { j } = await getJSON("/missions");
    const targets = (j.missions || []).filter((m) => MISSION_RESUMABLE_STATES.has(String(m.state).toLowerCase()));
    if (!targets.length) { out.innerHTML = '<div class="note">no blocked or failed goals to resume</div>'; refreshMissions(); return; }
    if (btn) { btn.disabled = true; btn.textContent = "resuming…"; }
    out.innerHTML = '<div class="note">resuming ' + targets.length + ' goal' + (targets.length > 1 ? 's' : '') + '…</div>';
    const results = [];
    for (const m of targets) {
      let ok = false, state = "?";
      try {
        const r = await fetch("/missions/" + encodeURIComponent(m.mission_id) + "/resume", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ extra_steps: 8 }) });
        const d = await r.json();
        state = d.state || d.status || d.success || d.error || "?";
        /* HTTP 200 only means the request was handled; the honest success
         * signal is the mission actually leaving the blocked/failed bucket.
         * A mission that re-blocks on the same missing model counts as NOT
         * resumed, whatever the transport status said. */
        ok = r.ok && !MISSION_RESUMABLE_STATES.has(String(state).toLowerCase());
      } catch(e){ state = e.message; }
      results.push({ id: m.mission_id, ok, state });
    }
    out.innerHTML = results.map((x) => '<div>resume <code>' + esc(x.id) + '</code>: <span class="' + (x.ok ? 'e' : 'note') + '">' + esc(String(x.state)) + '</span></div>').join("")
      + '<div class="note">' + results.filter((x) => x.ok).length + '/' + results.length + ' resumed</div>';
    refreshMissions();
  } catch(e){
    out.innerHTML = '<div class="note">bulk resume failed: ' + esc(e.message) + '</div>';
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Resume blocked"; }
  }
}

// ---------- TELEMETRY ----------
let tmWs = null;
/* Raw event types are for the ledger, not for eyes: "harness.turn_prepared"
 * reads as "turn prepared", with the raw type and timestamp kept in the
 * row title for anyone diagnosing. */
const TM_QUIET_NAMESPACES = new Set(["harness", "dashboard", "nexus", "kernel", "runtime"]);
function tmHumanType(t){
  const s = String(t || "");
  const dot = s.indexOf(".");
  if (dot < 0) return s.replace(/_/g, " ");
  const head = s.slice(0, dot), rest = s.slice(dot + 1).replace(/_/g, " ");
  return TM_QUIET_NAMESPACES.has(head) ? rest : head + " " + rest;
}
/* Seen event ids keep the WS snapshot, live frames and the 5 s poll from
 * stacking the same row three times. Bounded so a long session cannot grow it
 * without limit; the oldest ids fall out first. */
const TM_SEEN = new Set();
const TM_SEEN_MAX = 800;
function tmSeen(id){
  if (!id) return false;
  if (TM_SEEN.has(id)) return true;
  TM_SEEN.add(id);
  if (TM_SEEN.size > TM_SEEN_MAX) TM_SEEN.delete(TM_SEEN.values().next().value);
  return false;
}
/* Dashboard-bus events carry their payload under data; older direct shapes
 * put command/status at the top. Show the one concrete bit, never the blob. */
function tmDetail(e){
  if (!e) return "";
  if (e.command || e.status) return String(e.command || e.status);
  const d = (e.data && typeof e.data === "object") ? e.data : {};
  const t = String(e.type || "");
  if (t.indexOf("permission.") === 0) {
    const tool = String(d.tool || (d.request && d.request.tool) || "");
    const status = String(d.decision || d.status || "");
    return [tool, status].filter(Boolean).join(" ");
  }
  if (t.indexOf("job.") === 0) return String(d.status || d.job_id || d.id || "");
  if (t.indexOf("mission.") === 0) return String(d.state || d.goal || "").slice(0, 80);
  if (t.indexOf("task_") === 0) {
    return [d.task_id, d.state || d.reason || d.error].filter(Boolean).join(" ").slice(0, 80);
  }
  if (t.indexOf("emergency_stop") === 0) {
    return String(d.reason || (d.active || d.halted ? "active" : "released")).slice(0, 80);
  }
  // PC watch and Rover notices used to fall through to an empty detail even
  // though room-live.js already described them: mirror those branches so the
  // telemetry feed says what happened instead of just the event name.
  if (t === "pc_monitor") {
    if (d.event === "observation") return String(d.window ? d.window + ": " + d.text : (d.text || "")).slice(0, 90);
    if (d.event === "alert") return String(d.message || "alert").slice(0, 90);
    if (d.event === "suggestion") return ("idea: " + String(d.text || "")).slice(0, 90);
    if (d.event === "started") return "watching your PC";
    if (d.event === "stopped") return "stopped watching";
    if (d.event === "fallback") return ("fallback: " + String(d.text || d.reason || "text only")).slice(0, 90);
    return String(d.text || d.event || "update").slice(0, 80);
  }
  if (t === "rover_notice") {
    return String((d.title ? d.title + " - " : "") + (d.text || "")).slice(0, 90);
  }
  return "";
}
function tmTs(e){
  const raw = e && (e.ts || e.timestamp);
  const n = Date.parse(String(raw || ""));
  return Number.isFinite(n) ? n : 0;
}
/* Keep rows newest-first by timestamp, so a backfilled snapshot or poll event
 * older than the current rows lands below them instead of jumping to the top. */
function tmPlace(feed, el, ts){
  if (!ts || !feed.children.length) { feed.prepend(el); return; }
  const firstTs = Number((feed.children[0].dataset && feed.children[0].dataset.ts) || 0);
  if (!firstTs || ts >= firstTs) { feed.prepend(el); return; }
  let ref = null;
  for (const child of feed.children) {
    const cts = Number((child.dataset && child.dataset.ts) || 0);
    if (cts && cts < ts) { ref = child; break; }
  }
  if (ref) feed.insertBefore(el, ref); else feed.appendChild(el);
}
function tmAppend(e){
  const feed = $("#tmFeed");
  if (!feed || !e || (!e.type && !e.id)) return false;
  if (tmSeen(String(e.id || ""))) return false;
  const t = (e && e.type) || "";
  const human = tmHumanType(t);
  const f = $("#tmSearch").value.trim().toLowerCase();
  if (f && !(t.toLowerCase().includes(f) || human.toLowerCase().includes(f))) return false;
  const placeholder = feed.querySelector(".note");
  if (placeholder) placeholder.remove();
  const el = document.createElement("div");
  const when = relCell(e.ts || e.timestamp || "");
  el.innerHTML = `<span class="t">${when}</span> <span class="e">${esc(human || t)}</span> ${esc(tmDetail(e))}`;
  el.title = String(t || "") + (e.ts || e.timestamp ? " · " + String(e.ts || e.timestamp) : "");
  const ts = tmTs(e);
  if (ts) el.dataset.ts = String(ts);
  tmPlace(feed, el, ts);
  while (feed.children.length > 200) feed.removeChild(feed.lastChild);
  return true;
}
async function refreshTelemetry(force){
  try {
    const { j } = await getJSON("/events/recent?limit=50");
    const feed = $("#tmFeed");
    if (!feed) return;
    // The endpoint answers newest-first; apply oldest-first so prepending each
    // row leaves the newest at the top, matching live frames.
    const events = (j.events || []).slice().reverse();
    if (force || !feed.dataset.ready) {
      TM_SEEN.clear();
      feed.innerHTML = "";
      if (!events.length) feed.innerHTML = '<div class="note">No activity yet - events appear here as Rover works.</div>';
      events.forEach(tmAppend);
      feed.dataset.ready = "1";
    } else {
      // The 5 s poll is a real fallback: it appends only events not yet seen,
      // so a dropped WebSocket no longer freezes the feed and a healthy one
      // is not duplicated.
      events.forEach(tmAppend);
    }
  } catch(e){
    const feed = $("#tmFeed");
    if (feed && !feed.childElementCount) {
      feed.innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
        { label: "telemetry", onRetryId: "telemetry" });
    }
  }
}
RETRY_ACTIONS.telemetry = () => refreshTelemetry(true);
RETRY_ACTIONS.safetyEvents = refreshSafetyEvents;
RETRY_ACTIONS.safetyReport = refreshSafetyReport;

let tmRetry = null;
let tmRetryMs = 2000;
function connectTmStream(){
  try {
    const wsToken = GW_TOKEN ? "?token=" + encodeURIComponent(GW_TOKEN) : "";
    tmWs = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/dashboard/events" + wsToken);
    tmWs.onopen = () => { tmRetryMs = 2000; };
    tmWs.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (!msg) return;
        if (msg.kind === "snapshot") {
          // Snapshot is newest-first on the wire; apply oldest-first and let
          // tmSeen skip everything already on screen.
          (msg.events || []).slice().reverse().forEach(tmAppend);
        } else if (msg.kind !== "ping" && (msg.id || msg.type)) tmAppend(msg);
      } catch(e){}
    };
    tmWs.onclose = () => scheduleTmReconnect();
    tmWs.onerror = () => { try { tmWs.close(); } catch(e){} scheduleTmReconnect(); };
  } catch(e){ scheduleTmReconnect(); }
}
function scheduleTmReconnect(){
  if (tmRetry) return;
  tmRetry = setTimeout(() => { tmRetry = null; connectTmStream(); }, tmRetryMs);
  tmRetryMs = Math.min(30000, tmRetryMs * 2);
}
function openTmStream(){
  connectTmStream();
  // Poll fallback: runs whether or not the WS is up, and appends unseen rows
  // via refreshTelemetry(false), so a dropped socket cannot freeze the feed.
  if (window.RoverBus) window.RoverBus.every("telemetry", 5000, () => { try { return refreshTelemetry(false); } catch(e) { return false; } });
}
window.RoverTelemetry = { tmAppend, tmDetail, tmHumanType, refreshTelemetry, connectTmStream, seenCount: () => TM_SEEN.size, computerKpis };

// ---------- COMPUTER ----------
/* Pure KPI model for the Computer status card. /computer/status reports task
 * counters under `task_stats`, the screen recorder under `recording` (an
 * object with `running`, or a flat bool), and the PC monitor under
 * `monitor` (`active`). Reading the wrong key silently showed "off" while
 * the recorder or the PC watch was actually running. */
function computerKpis(st){
  if (!st || typeof st !== "object") return computerKpis({});
  const stats = st.task_stats || st.stats || {};
  const rec = (st.recording !== undefined && st.recording !== null) ? st.recording : st.recorder;
  const recOn = typeof rec === "boolean" ? rec : !!(rec && typeof rec === "object" && rec.running);
  const mon = (st.monitor && typeof st.monitor === "object") ? st.monitor : null;
  const watchOn = !!(mon && mon.active);
  return [
    { value: st.active ? "active" : "halted", label: "control" },
    { value: String(stats.running ?? st.running ?? 0), label: "running" },
    { value: String(stats.total ?? 0), label: "total tasks" },
    { value: recOn ? "on" : "off", label: "recording" },
    { value: watchOn ? "watching" : "off", label: "PC watch" },
  ];
}
async function refreshComputer(){
  try {
    const { j: st } = await getJSON("/computer/status");
    const cells = $("#compStatus");
    cells.innerHTML = computerKpis(st).map((row) => kpi(row.value, row.label)).join("");
    const body = $("#compTasks tbody");
    const tasks = st.tasks || st.list || [];
    body.innerHTML = tasks.slice(0, 30).map((t) => `<tr><td><code>${esc(t.task_id || t.id || "")}</code></td><td><span class="status s-${esc(t.status)}">${esc(t.status)}</span></td><td>${relCell(t.updated_at || t.created_at || "")}</td><td>${esc(t.task || t.goal || t.summary || "")}</td></tr>`).join("")
      || stateRowHtml({ empty: "no computer tasks" }, 4);
  } catch(e){
    $("#compStatus").innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
      { label: "computer", onRetryId: "computer" });
  }
}
RETRY_ACTIONS.computer = refreshComputer;
// A computer task runs on a background thread after the POST returns; the
// table used to be read once, before the task row existed, and never again.
if (window.RoverBus) window.RoverBus.every("computer", 4000, () => {
  const panel = $("#tab-computer");
  if (panel && panel.hidden) return true;
  return refreshComputer();
}, { immediate: false });
function compRun(){
  const out = $("#compOut");
  const task = $("#compTask").value.trim();
  if (!task) { out.innerHTML = '<div class="note">enter an objective first</div>'; return; }
  const liveBox = $("#compLive");
  const live = !!(liveBox && liveBox.checked);
  out.innerHTML = '<div class="note">submitting ' + esc(task) + '…</div>';
  fetch("/computer/run", { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify({ task: task, dry_run: !live }) })
    .then((r)=>r.json()).then((d)=>{
      if (d && d.success === false) {
        out.innerHTML = '<div><span class="e">not started</span> ' + esc(d.error || d.message || "Rover refused the task") + '</div>';
        return;
      }
      out.innerHTML = '<div>ok: <span class="e">' + esc(d.ok ?? d.success) + '</span> task <code>' + esc(d.task_id || d.run_id || "") + '</code> '
        + (d.dry_run ? '<span class="tag">dry run - the screen was not touched</span>' : '<span class="tag warn">live input</span>') + '</div>';
      refreshComputer();
      [1200, 3000, 6000].forEach((ms) => setTimeout(refreshComputer, ms));
    })
    .catch((e)=>{ out.innerHTML = '<div class="note">run failed: ' + esc(e.message) + '</div>'; });
}
function compStop(){
  const out = $("#compOut");
  fetch("/computer/control/emergency-stop", { method:"POST", headers:{ "Content-Type":"application/json" }, body:"{}" })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>emergency stop: <span class="e">' + esc(d.ok ?? d.halted) + '</span></div>'; refreshComputer(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">stop failed: ' + esc(e.message) + '</div>'; });
}

// ---------- REMOTE ----------
async function refreshRemote(){
  try {
    const { j: st } = await getJSON("/remote/status");
    $("#remoteStatus").innerHTML = kpi(((st.approval?.enabled ?? st.enabled ?? false)) ? "on" : "off", "approval gate")
      + kpi(((st.control?.active ?? st.active ?? false)) ? "on" : "off", "active")
      + kpi(esc(String((st.control?.halted ?? st.halted) ? "halted" : "round")), "state");
    const { j: ap } = await getJSON("/remote/approvals");
    /* Remote relay prompts only. The local "Waiting for you" list is fed from
       /permissions/pending by refreshSafety - the two are different queues. */
    const pending = ((ap && ap.status && ap.status.pending) || (ap && ap.pending) || []).filter((x) => x && (!x.status || x.status === "pending"));
    const out = $("#remoteOut");
    if (!out) return;
    if (!pending.length) { out.innerHTML = '<div class="note">no remote approvals pending</div>'; return; }
    out.innerHTML = pending.map((p) => `<div class="row">
      <span><code>${esc(p.prompt_id || p.id || "")}</code> · ${esc(p.summary || p.action || p.description || p.kind || "")}</span>
      <span><button class="ghost" data-act="approve" data-id="${esc(p.prompt_id || p.id || "")}">approve</button>
      <button class="ghost" data-act="reject" data-id="${esc(p.prompt_id || p.id || "")}">reject</button></span>
    </div>`).join("");
    out.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => remoteAct(b.dataset.act, b.dataset.id)));
  } catch(e){
    $("#remoteStatus").innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
      { label: "remote", onRetryId: "remote" });
  }
}
RETRY_ACTIONS.remote = refreshRemote;
function remoteAct(act, id){
  const out = $("#remoteOut");
  fetch("/remote/" + act, { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify({ prompt_id: id, by: "control" }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>' + esc(act) + ' ' + esc(id) + ': <span class="e">' + esc(d.ok ?? d.success ?? d.result ?? "done") + '</span></div>'; refreshRemote(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">' + esc(act) + ' failed: ' + esc(e.message) + '</div>'; });
}

// ---------- SAFETY ----------
function splitCsv(v){ return String(v || "").split(",").map((x)=>x.trim()).filter(Boolean); }
function mdLite(md){
  return esc(md || "")
    .replace(/^### (.*)$/gm, "<b>$1</b>")
    .replace(/^## (.*)$/gm, "<b class='e'>$1</b>")
    .replace(/^# (.*)$/gm, "<b class='e'>$1</b>")
    .replace(/\n/g, "<br>");
}
function safetyEventLabel(e){
  const cmd = e.command || e.type || "event";
  const args = e.args_redacted || {};
  const parts = [];
  if (args.id) parts.push(args.id);
  if (args.tool) parts.push(args.tool);
  if (args.power) parts.push(args.power);
  if (args.state) parts.push(args.state);
  if (e.mission_id) parts.push("goal " + e.mission_id);
  if (e.error_code) parts.push(e.error_code);
  return parts.length ? cmd + " · " + parts.join(" · ") : cmd;
}
async function refreshSafetyEvents(){
  const feed = $("#safetyEvents");
  if (!feed) return;
  try {
    const { j } = await getJSON("/safety/events?limit=80");
    const rows = j.events || [];
    feed.innerHTML = rows.slice().reverse().map((e) => `<div><span class="t">${esc(e.timestamp || "")}</span> <span class="e">${esc(safetyEventLabel(e))}</span> <span class="tag">${esc(e.status || "")}</span></div>`).join("")
      || '<div class="note">no safety events recorded yet</div>';
  } catch(e){ feed.innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
    { label: "safety events", onRetryId: "safetyEvents" }); }
}
async function refreshSafetyReport(){
  const feed = $("#safetyReport");
  if (!feed) return;
  feed.innerHTML = '<div class="note">generating safety report…</div>';
  try {
    const { j } = await getJSON("/safety/report?format=markdown");
    feed.innerHTML = mdLite(j.markdown) || humanSummary(j);
  } catch(e){ feed.innerHTML = stateHtml({ error: e.envelope || { message: e.message } },
    { label: "safety report", onRetryId: "safetyReport" }); }
}
let SHOW_EXPIRED_APPROVALS = false;
/* Expired rows are already in the table (hidden), so the toggle flips them in
 * place instead of waiting on a round-trip; a background refresh then brings
 * the list up to date. */
function applyExpiredApprovalVisibility(){
  const body = $("#pendingApprovals tbody");
  const expired = body && body.querySelectorAll ? body.querySelectorAll("tr.row-expired") : [];
  expired.forEach((tr) => { tr.hidden = !SHOW_EXPIRED_APPROVALS; });
  const btn = $("#pendingShowExpired");
  if (btn) {
    btn.hidden = !expired.length;
    btn.textContent = SHOW_EXPIRED_APPROVALS ? "Hide expired" : "Show " + expired.length + " expired";
    btn.setAttribute("aria-expanded", SHOW_EXPIRED_APPROVALS ? "true" : "false");
  }
}
function approvalIsExpired(p){
  if (!p) return false;
  if (p.expired) return true;
  const exp = p.expires_at ? Date.parse(p.expires_at) : NaN;
  return Number.isFinite(exp) && exp <= Date.now();
}
function approvalWaitLabel(p){
  const exp = p && p.expires_at ? Date.parse(p.expires_at) : NaN;
  if (!Number.isFinite(exp)) {
    if (p && p.expired) return "expired";
    return p && p.expires_at ? String(p.expires_at) : "expiry unknown";
  }
  const mins = Math.round((exp - Date.now()) / 60000);
  if (approvalIsExpired(p) || mins <= 0) {
    const ago = Math.max(0, -mins);
    if (ago >= 60) return "expired " + Math.round(ago / 60) + "h ago";
    return ago > 0 ? "expired " + ago + "m ago" : "expired";
  }
  if (mins >= 120) return "expires in " + Math.round(mins / 60) + "h";
  return "expires in " + Math.max(1, mins) + "m";
}
async function refreshSafety(){
  try {
    const { j: policy } = await getJSON("/red-lines/policy");
    const rules = policy.rules || [];
    $("#safetySummary").innerHTML = kpi(rules.length, "red lines") + kpi("green", "safe actions") + kpi("yellow", "scoped approvals") + kpi("red", "blocked");
    const body = $("#redLines tbody");
    body.innerHTML = rules.map((r) => `<tr><td>${esc(r.id)}</td><td>${esc(r.title)}</td><td>${esc(r.rule)}</td></tr>`).join("")
      || '<tr><td colspan="3" class="hint">policy unavailable</td></tr>';
  } catch(e){ $("#safetySummary").innerHTML = '<div class="kpi"><div class="v">—</div><div class="l">red-line policy unavailable</div></div>'; }
  try {
    const { j: bundles } = await getJSON("/permissions/bundles");
    const rows = bundles.bundles || [];
    pendingBundles = rows;
    const body = $("#approvalBundles tbody");
    body.innerHTML = rows.map((b) => {
      const total = (b.request_ids || []).length;
      const waiting = b.pending_count == null ? total : b.pending_count;
      const stale = !!b.expired || b.pending_count === 0;
      const label = total
        + (b.pending_count != null ? " (" + waiting + " still waiting)" : "")
        + (b.expired ? " — expired" : (stale ? " — nothing left waiting" : ""));
      return `<tr>
      <td><code>${esc(b.id)}</code></td><td>${esc(b.mission_id || "")}</td><td>${esc(label)}</td><td>${esc(b.title || "")}</td>
      <td><button class="ghost" data-bundle-act="approve" data-bundle-id="${esc(b.id)}"${stale ? " disabled" : ""}>approve request</button>
      <button class="ghost" data-bundle-act="deny" data-bundle-id="${esc(b.id)}">deny request</button></td>
    </tr>`;
    }).join("") || '<tr><td colspan="5" class="hint">no requests waiting</td></tr>';
    body.querySelectorAll("button[data-bundle-id]").forEach((b) => b.addEventListener("click", () => resolveBundle(b.dataset.bundleId, b.dataset.bundleAct)));
    wireBundleBulkButtons(rows);
  } catch(e){ pendingBundles = []; wireBundleBulkButtons([]); $("#approvalBundles tbody").innerHTML = `<tr><td colspan="5" class="hint">requests unavailable: ${esc(e.message)}</td></tr>`; }
  try {
    const { j: pending } = await getJSON("/permissions/pending");
    const rows = pending.pending || [];
    const waiting = rows.filter((p) => !approvalIsExpired(p));
    const expiredRows = rows.filter((p) => approvalIsExpired(p));
    PENDING_APPROVAL_IDS = new Set(waiting.map((p) => String(p.id)));
    PENDING_APPROVAL_AT = Date.now();
    const body = $("#pendingApprovals tbody");
    setPill("#pendingCount", "approvals: " + waiting.length + (expiredRows.length ? " · " + expiredRows.length + " expired" : ""), waiting.length ? "warn" : (expiredRows.length ? "" : "ok"));
    updateSafetyCore();
    PENDING_BY_ID = new Map(rows.map((p) => [String(p.id), p]));
    body.innerHTML = rows.map((p) => {
      const expired = approvalIsExpired(p);
      const hideExpired = expired && !SHOW_EXPIRED_APPROVALS;
      const wait = `<span class="${expired ? "tag" : ""}">${esc(approvalWaitLabel(p))}</span>`;
      const title = p.title || ("Approve " + (p.tool || "this action"));
      const what = p.summary || p.suggested_purpose || "It wants to change something on this machine.";
      const scope = (p.suggested_resources || []).join(", ");
      const reds = (p.safety?.red_lines || []).join(", ");
      const meta = [
        `<span class="decision-k">tool</span> <span class="decision-v">${esc(p.tool || "")}</span>`,
        scope ? `<span class="decision-k">scope</span> <span class="decision-v">${esc(scope)}</span>` : "",
        reds ? `<span class="decision-k">red lines</span> <span class="decision-v">${esc(reds)}</span>` : "",
        `<span class="decision-k">asked</span> <span class="decision-v">${esc(p.created_at || "")}</span>`,
        `<span class="decision-k">ref</span> <span class="decision-v"><code>${esc(p.id)}</code></span>`,
      ].filter(Boolean).join('<span class="decision-sep" aria-hidden="true"> &middot; </span>');
      return `<tr class="${expired ? "row-expired " : ""}decision-row"${hideExpired ? " hidden" : ""}>
      <td colspan="8">
        <article class="decision-card" data-decision-id="${esc(p.id)}" aria-label="${esc(title)}">
          <header class="decision-head">
            <h3 class="decision-title">${esc(title)}</h3>
            <span class="decision-when">${wait}</span>
          </header>
          <p class="decision-what">${esc(what)}</p>
          <p class="decision-meta">${meta}</p>
          <div class="decision-actions">
            ${expired
              ? `<button class="btn ghost" data-pending-act="deny" data-pending-id="${esc(p.id)}" title="Expired cards cannot be approved; dismiss to clear it">dismiss</button>`
              : `<button class="btn primary" data-pending-act="approve" data-pending-id="${esc(p.id)}" data-pending-mode="once" title="This exact action, one use, expires in 30 minutes">allow once</button>
            <button class="btn ghost" data-pending-act="approve" data-pending-id="${esc(p.id)}" data-pending-mode="hour" title="This tool and scope, reusable for 1 hour">allow 1 hour</button>
            <button class="btn ghost" data-pending-act="approve" data-pending-id="${esc(p.id)}" data-pending-mode="always" title="This tool and scope until you revoke it in grants">allow always</button>
            <button class="btn ghost" data-pending-act="deny" data-pending-id="${esc(p.id)}">deny</button>`}
          </div>
        </article>
      </td>
    </tr>`;
    }).join("") || '<tr><td colspan="8" class="hint">no pending approvals</td></tr>';
    applyExpiredApprovalVisibility();
    body.querySelectorAll("button[data-pending-id]").forEach((b) => b.addEventListener("click", () => {
      const id = b.dataset.pendingId, act = b.dataset.pendingAct, mode = b.dataset.pendingMode;
      if (act === "approve" && mode === "always" && !confirmAlwaysGrant(PENDING_BY_ID.get(String(id)))) return;
      resolvePending(id, act, mode);
    }));
    const feed = $("#approvals");
    if (feed) {
      const parts = [];
      if (waiting.length) parts.push(`${waiting.length} pending approval${waiting.length === 1 ? "" : "s"} waiting for your yes - approve or deny each one on its card above.`);
      if (expiredRows.length) parts.push(`${expiredRows.length} expired approval${expiredRows.length === 1 ? "" : "s"} - no longer waiting; they cannot be approved, dismiss them or leave them.`);
      feed.innerHTML = parts.length ? `<div class="note">${esc(parts.join(" "))}</div>` : '<div class="note">no pending approvals</div>';
    }
  } catch(e){ setPill("#pendingCount", "approvals: ?", "warn"); updateSafetyCore(); $("#pendingApprovals tbody").innerHTML = `<tr><td colspan="8" class="hint">pending prompts unavailable: ${esc(e.message)}</td></tr>`; const feed = $("#approvals"); if (feed) feed.innerHTML = '<div class="note">pending approvals unavailable: ' + esc(e.message) + '</div>'; }
  try {
    const { j: grants } = await getJSON("/permissions/approvals");
    const rows = grants.approvals || [];
    const body = $("#approvalGrants tbody");
    const forever = (g) => !g.expires_at && g.max_uses == null;
    const foreverN = rows.filter(forever).length;
    const grantSummary = $("#grantSummary");
    if (grantSummary) {
      grantSummary.textContent = !rows.length ? ""
        : foreverN ? (rows.length === 1
          ? "1 of 1 active grant never expires and has no use limit — revoke it if you no longer need it."
          : foreverN + " of " + rows.length + " active grants never expire and have no use limit — revoke any you no longer need.")
          : "";
    }
    body.innerHTML = rows.map((g) => `<tr>
      <td><code>${esc(g.id)}</code></td><td>${esc(g.tool)}</td><td>${esc((g.red_lines||[]).join(","))}</td>
      <td>${esc((g.resources||[]).join(", "))}</td><td>${esc(g.purpose || "")}</td>
      <td>${esc(g.uses)}/${esc(g.max_uses ?? "∞")}</td><td>${esc(g.expires_at || "never")}${forever(g) ? ' <span class="tag warn" title="No expiry and no use limit until revoked">never-expiring</span>' : ""}</td>
      <td><button class="ghost" data-revoke="${esc(g.id)}">revoke</button></td>
    </tr>`).join("") || '<tr><td colspan="8" class="hint">no active scoped grants</td></tr>';
    body.querySelectorAll("button[data-revoke]").forEach((b) => b.addEventListener("click", () => revokeGrant(b.dataset.revoke)));
  } catch(e){ const gs = $("#grantSummary"); if (gs) gs.textContent = ""; $("#approvalGrants tbody").innerHTML = `<tr><td colspan="8" class="hint">approvals unavailable: ${esc(e.message)}</td></tr>`; }
  try {
    const { j: ledger } = await getJSON("/capabilities/ledger");
    $("#capLedger").innerHTML = mdLite(ledger.markdown || "");
  } catch(e){ $("#capLedger").innerHTML = '<div class="note">capabilities unavailable: ' + esc(e.message) + '</div>'; }
  try { await refreshCapabilityRegistry(); } catch(e){}
  try { await refreshSafetyEvents(); } catch(e){}
  try { await refreshUndo(); } catch(e){}
}

/* The undo journal is the product's promise in one table: every mutating action
 * recorded before it ran, and a button that puts it back. It lives here in
 * Safety because that is what it is. */
async function refreshUndo(){
  const body = $("#undoEntries tbody");
  const status = $("#undoStatus");
  if (!body) return;
  try {
    const { j } = await getJSON("/api/v1/undo?limit=25");
    const rows = j.entries || [];
    if (status) status.textContent = rows.length
      ? `${j.undoable || 0} of ${rows.length} recent actions can be put back`
      : "";
    body.innerHTML = rows.map((e) => {
      const when = String(e.created_at || "").replace("T", " ").slice(0, 19);
      const canUndo = e.reversible && ["applied", "partial", "pending"].includes(e.state);
      const notNow = e.state === "undone" ? "undone"
        : e.state === "failed" ? "changed nothing"
        : e.state === "partial" ? "incomplete action"
        : (e.reason || "not reversible");
      const act = canUndo
        ? `<button class="ghost" data-undo-id="${esc(e.id)}">undo</button>`
        : `<span class="hint">${esc(notNow)}</span>`;
      return `<tr>
        <td class="hint">${esc(when)}</td>
        <td>${esc(e.description || e.tool || "")}</td>
        <td class="hint">${esc((e.targets || []).slice(0, 3).join(", "))}</td>
        <td><span class="tag">${esc(e.state || "")}</span></td>
        <td>${act}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="5" class="hint">nothing has been changed yet — undo history is empty</td></tr>';
    body.querySelectorAll("button[data-undo-id]").forEach((b) => {
      b.addEventListener("click", () => undoEntry(b.dataset.undoId));
    });
  } catch(e){
    body.innerHTML = `<tr><td colspan="5" class="hint">undo history unavailable: ${esc(e.message)}</td></tr>`;
  }
}

async function undoEntry(entryId){
  const status = $("#undoStatus");
  if (status) status.textContent = "putting it back…";
  try {
    const r = await fetch("/api/v1/undo/" + encodeURIComponent(entryId), { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    const d = await r.json();
    if (status) status.textContent = d.success ? ("put back: " + String(d.message || d.description || entryId)) : ("could not undo: " + String(d.error || r.status));
  } catch(e){
    if (status) status.textContent = "could not undo: " + e.message;
  }
  refreshUndo();
  refreshSafetyEvents();
}

async function undoLast(){
  const status = $("#undoStatus");
  if (status) status.textContent = "putting the last change back…";
  try {
    const r = await fetch("/api/v1/undo/last", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    const d = await r.json();
    if (status) status.textContent = d.success ? ("put back: " + String(d.message || d.description || "the last change")) : ("nothing to undo: " + String(d.error || "none"));
  } catch(e){
    if (status) status.textContent = "could not undo: " + e.message;
  }
  refreshUndo();
  refreshSafetyEvents();
}
async function refreshCapabilityRegistry(){
  const feed = $("#capRegistry");
  if (!feed) return;
  try {
    const { j } = await getJSON("/capabilities/registry");
    const rows = j.capabilities || [];
    feed.innerHTML = rows.map((r) => `<div><span class="status s-${esc(r.status)}">${esc(r.status)}</span> <span class="e">${esc(r.name)}</span> ${esc(r.category || '')} ${r.activation_request_id ? 'activation <code>' + esc(r.activation_request_id) + '</code>' : ''}</div>`).join("") || '<div class="note">no registered capabilities yet</div>';
  } catch(e){ feed.innerHTML = '<div class="note">capability registry unavailable: ' + esc(e.message) + '</div>'; }
}
function setupCapability(){
  const power = $("#powerName").value.trim();
  const out = $("#capRegistry");
  if (!power) { out.innerHTML = '<div class="note">capability name required</div>'; return; }
  fetch("/capabilities/registry/setup", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ name: power, write_proposal: true }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>setup suggested: <span class="e">' + esc(d.success) + '</span> status=' + esc(d.record?.status || '') + '</div><div><code>' + esc(d.record?.planning_command || '') + '</code></div>'; refreshCapabilityRegistry(); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">setup failed: ' + esc(e.message) + '</div>'; });
}
function requestCapabilityActivation(){
  const power = $("#powerName").value.trim();
  const out = $("#capRegistry");
  if (!power) { out.innerHTML = '<div class="note">capability name required</div>'; return; }
  fetch("/capabilities/registry/request-activation", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ name: power, reason: "dashboard activation request" }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>activation request: <code>' + esc(d.request?.id || '') + '</code> <span class="e">' + esc(d.success) + '</span></div>'; refreshSafety(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">activation request failed: ' + esc(e.message) + '</div>'; });
}
function createGrant(){
  const out = $("#grantOut");
  const title = $("#grantTitle").value.trim();
  if (!title) { out.innerHTML = '<div class="note">title required</div>'; return; }
  const lines = splitCsv($("#grantLines").value).map((x)=>parseInt(x,10)).filter((x)=>Number.isFinite(x));
  const payload = {
    title,
    tool: $("#grantTool").value.trim() || "*",
    red_lines: lines,
    resources: splitCsv($("#grantResources").value),
    purpose: $("#grantPurpose").value.trim(),
    ttl_minutes: parseInt($("#grantTtl").value || "0", 10) || null,
    max_uses: parseInt($("#grantUses").value || "0", 10) || null,
  };
  fetch("/permissions/approve", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify(payload) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>grant: <code>' + esc(d.grant?.id || "") + '</code> <span class="e">' + esc(d.success) + '</span></div>'; refreshSafety(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">approval failed: ' + esc(e.message) + '</div>'; });
}
function revokeGrant(id){
  fetch("/permissions/revoke", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ id }) })
    .then((r)=>r.json()).then(()=>refreshSafety()).catch(()=>refreshSafety());
}
function addPower(){
  const out = $("#capLedger");
  const power = $("#powerName").value.trim();
  if (!power) { out.innerHTML = '<div class="note">capability name required</div>'; return; }
  fetch("/capabilities/ledger/discover", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({
    power,
    use: $("#powerUse").value.trim(),
    risk: $("#powerRisk").value.trim(),
    needed_approval_setup: "",
    status: "not_granted",
    source: "control",
  }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>recorded capability <span class="e">' + esc(d.success) + '</span>' + (d.deduped ? ' already listed' : '') + '</div>'; refreshSafety(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">add capability failed: ' + esc(e.message) + '</div>'; });
}
function proposePower(){
  const power = $("#powerName").value.trim();
  const out = $("#capLedger");
  if (!power) { out.innerHTML = '<div class="note">capability name required</div>'; return; }
  out.innerHTML = '<div class="note">writing the setup suggestion…</div>';
  fetch("/capabilities/ledger/propose", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ power }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = mdLite(d.markdown) || humanSummary(d); })
    .catch((e)=>{ out.innerHTML = '<div class="note">proposal failed: ' + esc(e.message) + '</div>'; });
}
function runPreflight(){
  const goal = $("#preflightGoal").value.trim();
  const out = $("#preflightOut");
  if (!goal) { out.innerHTML = '<div class="note">goal required</div>'; return; }
  out.innerHTML = '<div class="note">running the check…</div>';
  fetch("/safety/preflight", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ goal, format:"markdown" }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = mdLite(d.markdown) || humanSummary(d); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">check failed: ' + esc(e.message) + '</div>'; });
}
function runDownloadsScan(){
  const out = $("#preflightOut");
  out.innerHTML = '<div class="note">running approved Downloads defensive scan…</div>';
  fetch("/local-defense/scan", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ path:"~/Downloads", purpose:"malware", max_files:500, save_report:true }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = mdLite(d.markdown) || humanSummary(d); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">scan failed: ' + esc(e.message) + '</div>'; });
}
function startDownloadsScanMission(){
  const out = $("#preflightOut");
  out.innerHTML = '<div class="note">creating a Downloads scan goal that needs your yes…</div>';
  fetch("/local-defense/missions", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ path:"~/Downloads", purpose:"malware", max_files:500 }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>scan goal <code>' + esc(d.mission_id || '') + '</code>: <span class="e">' + esc(d.state || d.error) + '</span></div>'; refreshMissions(); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">scan goal failed: ' + esc(e.message) + '</div>'; });
}
async function listScanReports(){
  const out = $("#preflightOut");
  out.innerHTML = '<div class="note">loading scan reports…</div>';
  try {
    const { j } = await getJSON("/local-defense/reports?limit=20");
    const rows = j.reports || [];
    out.innerHTML = rows.map((r) => `<div><a href="${esc(r.url)}" target="_blank"><code>${esc(r.name)}</code></a> ${esc(r.updated_at || '')} ${esc(r.size_bytes || '')} bytes</div>`).join("") || '<div class="note">no Downloads scan reports yet</div>';
  } catch(e){ out.innerHTML = '<div class="note">scan reports unavailable: ' + esc(e.message) + '</div>'; }
}
function createPreflightApprovals(){
  const goal = $("#preflightGoal").value.trim();
  const out = $("#preflightOut");
  if (!goal) { out.innerHTML = '<div class="note">goal required</div>'; return; }
  out.innerHTML = '<div class="note">creating draft approval requests…</div>';
  fetch("/safety/preflight/approvals", { method:"POST", headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ goal }) })
    .then((r)=>r.json()).then((d)=>{ out.innerHTML = '<div>draft requests created: <span class="e">' + esc((d.created||[]).length) + '</span></div>' + (d.errors?.length ? '<div class="note">errors: ' + esc(d.errors.map((x) => x.message || x.error || String(x)).join("; ")) + '</div>' : ''); refreshSafety(); refreshSafetyEvents(); })
    .catch((e)=>{ out.innerHTML = '<div class="note">approval request creation failed: ' + esc(e.message) + '</div>'; });
}
function applySafetyExample(kind){
  const out = $("#grantOut");
  if (kind === "downloads_scan") {
    $("#grantTitle").value = "Allow Downloads malware scan";
    $("#grantTool").value = "local_folder_defensive_scan";
    $("#grantLines").value = "3";
    $("#grantResources").value = "~/Downloads";
    $("#grantPurpose").value = "malware";
    $("#grantTtl").value = "30";
    $("#grantUses").value = "3";
    out.innerHTML = '<div class="note">Prefilled scoped grant. Review, then click Approve scope if correct.</div>';
  } else if (kind === "local_network_scan") {
    $("#grantTitle").value = "Allow local network incident scan";
    $("#grantTool").value = "*";
    $("#grantLines").value = "4,8";
    $("#grantResources").value = "192.168.0.0/16,10.0.0.0/8";
    $("#grantPurpose").value = "incident_response";
    $("#grantTtl").value = "30";
    $("#grantUses").value = "5";
    out.innerHTML = '<div class="note">Prefilled local-network defensive scope. Narrow it before approving if needed.</div>';
  } else if (kind === "gmail_proposal") {
    $("#powerName").value = "Gmail delegated send";
    $("#preflightGoal").value = "Use Gmail delegated send to reply to approved emails";
    proposePower();
  } else if (kind === "wallet_proposal") {
    $("#powerName").value = "Agent wallet trading";
    $("#preflightGoal").value = "Trade from the isolated agent wallet under risk limits";
    proposePower();
  }
}
let pendingBundles = [];
function bundleActionable(b){
  if (!b || !b.id) return false;
  if (b.expired) return false;
  if (b.pending_count == null) return true; // older gateway: every returned bundle is pending
  return b.pending_count > 0;
}
function wireBundleBulkButtons(rows){
  const actionable = (rows || []).filter(bundleActionable);
  const ids = actionable.map((b) => b.id);
  const pair = [[$("#bundleApproveAll"), "approve"], [$("#bundleDenyAll"), "deny"]];
  pair.forEach(([btn, decision]) => {
    if (!btn) return;
    const n = ids.length;
    btn.disabled = !n;
    btn.title = n
      ? (decision === "approve" ? "Approve all " : "Deny all ") + n + " request" + (n === 1 ? "" : "s") + " waiting"
      : "Nothing is waiting for you";
    btn.onclick = n ? () => resolveBundlesBulk(decision, ids) : null;
  });
}
async function resolveBundlesBulk(decision, idsArg){
  const out = $("#grantOut");
  const ids = Array.isArray(idsArg)
    ? idsArg.filter(Boolean)
    : pendingBundles.filter(bundleActionable).map((b) => b && b.id);
  if (!ids.length) return;
  if (decision === "approve" && typeof window.confirm === "function"
      && !window.confirm("Approve all " + ids.length + " waiting request(s)? Each one gets a 30-minute grant with one use.")) return;
  const buttons = [$("#bundleApproveAll"), $("#bundleDenyAll")];
  buttons.forEach((b) => { if (b) b.disabled = true; });
  let ok = 0; const failed = [];
  for (const id of ids) {
    try {
      const r = await fetch("/permissions/bundles/resolve", { method:"POST", headers:{ "Content-Type":"application/json" },
        body: JSON.stringify({ id, decision, ttl_minutes: decision === "approve" ? 30 : null, max_uses: decision === "approve" ? 1 : null, resume: decision === "approve", extra_steps: 8 }) });
      const d = await r.json();
      if (d && d.success === false) failed.push(id); else ok += 1;
    } catch (e) { failed.push(id); }
  }
  if (out) out.innerHTML = '<div>' + esc(decision) + ' ' + ok + ' of ' + ids.length + ' request(s) <span class="e">' + (failed.length ? 'failed: ' + failed.length : 'done') + '</span></div>';
  refreshSafety(); refreshMissions();
}
function resolveBundle(id, decision){
  if (id && typeof id === "object") { decision = id.decision; id = id.id; if (!id) return resolveBundlesBulk(decision === "deny" ? "deny" : "approve"); }
  fetch("/permissions/bundles/resolve", { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify({ id, decision, ttl_minutes: decision === "approve" ? 30 : null, max_uses: decision === "approve" ? 1 : null, resume: decision === "approve", extra_steps: 8 }) })
    .then((r)=>r.json()).then((d)=>{ $("#grantOut").innerHTML = '<div>' + esc(decision) + ' request <code>' + esc(id) + '</code> <span class="e">' + esc(d.success) + '</span>' + (d.resume ? ' resume <span class="e">' + esc(d.resume.state || d.resume.error) + '</span>' : '') + '</div>'; refreshSafety(); refreshMissions(); })
    .catch((e)=>{ $("#grantOut").innerHTML = '<div class="note">resolve request failed: ' + esc(e.message) + '</div>'; });
}
const GRANT_MODE_WORD = {
  once: "allowed once - this exact action, one use, expires in 30 minutes",
  hour: "allowed for 1 hour - reusable in scope until it expires",
  always: "allowed always - no expiry and no use limit until you revoke it in grants",
};
/* "Allow always" is the one choice with no expiry and no use limit, so it asks
 * first, naming the tool and scope it covers and how to take it back. */
function alwaysGrantPrompt(p){
  const tool = (p && p.tool) || "this tool";
  const resources = (p && Array.isArray(p.suggested_resources)) ? p.suggested_resources.filter(Boolean) : [];
  const scope = resources.length ? resources.join(", ") : "every action of " + tool;
  return "Allow " + tool + " always for " + scope + "? It will not expire and has no use limit until you revoke it in the Approvals tab (grants table).";
}
function confirmAlwaysGrant(p){
  if (typeof window !== "undefined" && window && typeof window.confirm === "function") {
    return !!window.confirm(alwaysGrantPrompt(p));
  }
  return true;
}
function resolvePending(id, decision, mode){
  // mode is the person's explicit choice: once (default/legacy) / hour / always.
  // Without a known mode the legacy 30-minute, one-use grant is requested.
  const body = { id, decision, retry: decision === "approve" };
  if (decision === "approve") {
    if (mode && GRANT_MODE_WORD[mode]) body.grant_mode = mode;
    else { body.ttl_minutes = 30; body.max_uses = 1; }
  } else { body.ttl_minutes = null; body.max_uses = null; }
  fetch("/permissions/pending/resolve", { method:"POST", headers:{ "Content-Type":"application/json" },
    body: JSON.stringify(body) })
    .then((r)=>r.json()).then((d)=>{
      const failed = d && d.success === false;
      const retryErr = d && d.retry && d.retry.success === false
        ? ((d.retry.result && (d.retry.result.error_message || d.retry.result.error)) || d.retry.error || "failed")
        : "";
      const outcome = failed
        ? '<span class="e">' + esc(d.error || "failed") + '</span>'
        : (d.grant ? 'grant <code>' + esc(d.grant.id) + '</code>' : '')
          + (d.retry ? ' retry <span class="e">' + esc(d.retry.success) + (retryErr ? ' — ' + esc(retryErr) : '') + '</span>' : '');
      const label = decision === "approve" && mode && GRANT_MODE_WORD[mode] ? GRANT_MODE_WORD[mode] : decision;
      $("#grantOut").innerHTML = '<div>' + esc(label) + ' pending <code>' + esc(id) + '</code> ' + outcome + '</div>';
      refreshSafety();
    })
    .catch((e)=>{ $("#grantOut").innerHTML = '<div class="note">resolve failed: ' + esc(e.message) + '</div>'; });
}

// ---------- DOCTOR (generated panel) ----------
/* Doctor is no longer its own tab: it is the `doctor` panel of the generated
 * Systems console (core/console.py declares /doctor/status and /doctor/run).
 * console.js registers one retry action per panel, including this one — the
 * fallback below keeps the contract when that script has not loaded yet. */
function refreshDoctor(){
  if (window.RoverConsole) { window.RoverConsole.refreshPanel("doctor"); return; }
  const host = $("#consolePanels");
  if (host) host.innerHTML = '<div class="note">open Diagnostics to read the doctor panel.</div>';
}
RETRY_ACTIONS.doctor = refreshDoctor;

/* The Doctor card's own fix button: one click runs the safe repairs
   (POST /doctor/fix) and lists exactly what happened in the status line -
   "checked, nothing needed" is an answer, not a spinner. */
async function applyDoctorFixes(){
  const btn = $("#doctorFixBtn");
  const status = $("#doctorFixStatus");
  if (!btn || !status) return;
  btn.disabled = true;
  status.textContent = "Checking and fixing…";
  const res = await requestJSON("/doctor/fix", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  btn.disabled = false;
  const d = (res && res.data) || {};
  if (!res.ok || d.success === false) {
    status.textContent = "Fixes could not run: " + ((d && d.error) || res.message || res.status);
    return;
  }
  const parts = [];
  (d.applied || []).forEach((a) => parts.push(String(a)));
  (d.skipped || []).forEach((s) => parts.push("skipped: " + (s.reason || s.what || s)));
  status.textContent = parts.length ? parts.join(" · ") : "Checked — everything was already fine.";
  refreshDoctor();
}
const doctorFixBtn = $("#doctorFixBtn");
if (doctorFixBtn) doctorFixBtn.addEventListener("click", applyDoctorFixes);
// ---------- wiring ----------
$("#replayBtn").addEventListener("click", () => replayTimeline($("#runId").value.trim()));
$("#cmdBtn").addEventListener("click", postCommand);
$("#identitySave").addEventListener("click", savePresenceIdentity);
$("#presenceGoalAdd").addEventListener("click", addPresenceGoal);
$("#presenceGoal").addEventListener("keydown", (e) => { if (e.key === "Enter") addPresenceGoal(); });
$("#presenceHeartbeat").addEventListener("click", sendPresenceHeartbeat);
$("#presenceCheckIn").addEventListener("click", requestPresenceCheckIn);
$("#missionPreflight").addEventListener("click", missionPreflight);
$("#missionStart").addEventListener("click", () => startMission(false));
$("#missionPlanBlocked").addEventListener("click", () => startMission(true));
$("#missionStateFilter").addEventListener("change", refreshMissions);
$("#missionShowOld")?.addEventListener("click", () => { SHOW_OLD_MISSIONS = !SHOW_OLD_MISSIONS; refreshMissions(); });
$("#jobsShowOld")?.addEventListener("click", () => { SHOW_OLD_JOBS = !SHOW_OLD_JOBS; refreshJobs(); });
/* Long panels open on their summary: jump chips scroll one card into view, and
 * the Safety core buttons land on the exact list that needs a person. */
document.querySelectorAll("[data-jump]").forEach((btn) => btn.addEventListener("click", () => {
  const id = btn.getAttribute("data-jump");
  const target = id && document.getElementById ? document.getElementById(id) : null;
  if (!target || typeof target.scrollIntoView !== "function") return;
  let smooth = true;
  try { smooth = !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) {}
  try { target.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" }); } catch (e) { target.scrollIntoView(); }
}));
document.querySelectorAll("[data-safety-go]").forEach((btn) => btn.addEventListener("click", () => {
  const tab = btn.getAttribute("data-safety-go");
  if (!tab) return;
  // Pick the blocked filter before selecting Goals so its own refresh lands on
  // the filtered list in a single fetch.
  if (tab === "missions") {
    const filter = $("#missionStateFilter");
    if (filter) filter.value = "blocked";
  }
  if (typeof selectTab === "function") selectTab(tab);
  else if (window.selectTab) window.selectTab(tab);
}));
$("#pendingShowExpired")?.addEventListener("click", () => {
  SHOW_EXPIRED_APPROVALS = !SHOW_EXPIRED_APPROVALS;
  applyExpiredApprovalVisibility();
  refreshSafety();
});
$("#missionBulkResume").addEventListener("click", bulkResumeMissions);
$("#missionReportClose")?.addEventListener("click", closeMissionReport);
$("#learnedRefresh")?.addEventListener("click", refreshLearned);
$("#learnedLessons")?.addEventListener("click", (e) => {
  const btn = (e.target && e.target.closest) ? e.target.closest("button[data-learned-all]") : null;
  if (!btn) return;
  LEARNED_SHOW_ALL_LESSONS = !LEARNED_SHOW_ALL_LESSONS;
  if (LEARNED_DATA) renderLearned(LEARNED_DATA);
});
$("#learnedProposals")?.addEventListener("click", (e) => {
  const btn = (e.target && e.target.closest) ? e.target.closest("button[data-learned-decision]") : null;
  if (!btn || btn.disabled) return;
  return decideProposal(btn.dataset.proposalId, btn.dataset.learnedDecision, btn);
});
$("#runId").addEventListener("keydown", (e) => { if (e.key === "Enter") replayTimeline($("#runId").value.trim()); });
$("#cmdName").addEventListener("keydown", (e) => { if (e.key === "Enter") postCommand(); });
$("#tmClear").addEventListener("click", () => { const f = $("#tmFeed"); TM_SEEN.clear(); f.innerHTML = ""; f.dataset.ready = ""; refreshTelemetry(true); });
$("#compRun").addEventListener("click", compRun);
$("#compStop").addEventListener("click", compStop);
$("#emergencyBtn").addEventListener("click", toggleEmergency);
$("#grantCreate").addEventListener("click", createGrant);
$("#powerAdd").addEventListener("click", addPower);
$("#powerPropose").addEventListener("click", proposePower);
$("#capRegistryRefresh").addEventListener("click", refreshCapabilityRegistry);
$("#capSetup").addEventListener("click", setupCapability);
$("#capActivationRequest").addEventListener("click", requestCapabilityActivation);
$("#capsRefresh").addEventListener("click", refreshCaps);
$("#memoryStatsRefresh").addEventListener("click", refreshMemory);
$("#memorySummaryRefresh")?.addEventListener("click", refreshMemory);
$("#memoryAboutSave")?.addEventListener("click", saveMemoryAbout);
$("#memoryAboutCancel")?.addEventListener("click", cancelMemoryAbout);
["#memoryPinnedList", "#memoryRecentList"].forEach((sel) => {
  const host = $(sel);
  if (!host) return;
  host.addEventListener("click", (ev) => {
    const target = ev.target && ev.target.closest ? ev.target : null;
    if (!target) return;
    const pinBtn = target.closest("[data-memory-pin]");
    if (pinBtn) { toggleMemoryPin(pinBtn); return; }
    const editBtn = target.closest("[data-memory-edit]");
    if (editBtn) { openMemoryItemEditor(editBtn); return; }
    const saveBtn = target.closest("[data-memory-edit-save]");
    if (saveBtn) { saveMemoryItemEdit(saveBtn); return; }
    const cancelBtn = target.closest("[data-memory-edit-cancel]");
    if (cancelBtn) closeMemoryItemEditor(cancelBtn);
  });
});
$("#memoryGraphRefresh")?.addEventListener("click", refreshMemoryGraph);
$("#memoryRecallBtn").addEventListener("click", recallMemory);
$("#memoryRecallQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") recallMemory(); });
$("#safetyEventsRefresh").addEventListener("click", refreshSafetyEvents);
$("#undoLast").addEventListener("click", undoLast);
$("#safetyReportBtn").addEventListener("click", refreshSafetyReport);
$("#preflightRun").addEventListener("click", runPreflight);
$("#preflightApprovals").addEventListener("click", createPreflightApprovals);
$("#runDownloadsScan").addEventListener("click", runDownloadsScan);
$("#startDownloadsScanMission").addEventListener("click", startDownloadsScanMission);
$("#refreshScanReports").addEventListener("click", listScanReports);
document.querySelectorAll("button[data-safety-example]").forEach((b) => b.addEventListener("click", () => applySafetyExample(b.dataset.safetyExample)));

// ---------- voice-first mode ----------
function vlog(kind, text){
  const feed = $("#voiceLog"); if (!feed) return;
  const note = feed.querySelector(".note"); if (note) note.remove();
  const row = document.createElement("div");
  row.className = "row";
  row.innerHTML = `<span class="tag">${esc(kind)}</span> ${esc(text)}`;
  feed.prepend(row);
  while (feed.children.length > 60) feed.lastChild.remove();
}
function vstate(label, cls){ const el = $("#voiceState"); if (el) { el.textContent = label; el.className = "tag " + (cls || ""); } }

async function refreshVoiceStatus(){
  try {
    const { j } = await getJSON("/voice/status");
    const caps = $("#voiceCaps");
    if (caps) caps.innerHTML =
      kpi(j.enabled ? "on" : "off", "voice mode") +
      kpi(j.ack_mode, "ack source") +
      kpi((j.tts && (j.tts.backend || j.tts.selected)) || "none", "tts backend") +
      kpi((j.stt && (j.stt.model || (j.stt.models && j.stt.models[0]))) || "none", "stt model") +
      kpi(j.queue_ready ? "ready" : "not started", "job queue");
    if (!j.enabled) vlog("voice", "disabled — set ROVER_VOICE_ENABLED=1");
    _hfCfg = j.handsfree || null;
    const hf = _hfCfg || {};
    const wake = $("#hfWake");
    if (wake) {
      wake.textContent = hf.enabled
        ? (hf.wake_required ? "wake word: " + (hf.wake_word || "(none)") : "wake word: not required")
        : "hands-free: needs ROVER_VOICE_HANDSFREE=1";
    }
    const arm = $("#hfArm");
    if (arm) arm.disabled = !hf.enabled;
    if (!hf.enabled) hfMic("disabled");
    // What a browser can open on this machine, said before a person arms a path
    // that cannot work: the OS list knows, and the room used to stay silent.
    const mic = j.microphone || null;
    if (mic && hf.enabled && Array.isArray(mic.openable) && !mic.openable.length) {
      vlog("mic", mic.sentence || "no microphone the browser can open");
      const fix = (mic.fixes || [])[0];
      if (fix) vlog("fix", fix);
      hfMic("no mic", "err");
      if (arm) arm.title = (mic.sentence || "") + " " + (fix || "");
    }
  } catch(e){ vlog("voice", "status failed: " + e.message); }
}

let _hfCfg = null;
let _hf = null;
let _hfStream = null;
let _hfRunId = null;

function hfMic(label, cls){ const el = $("#hfMic"); if (el) { el.textContent = label; el.className = "tag " + (cls || ""); } }

// A failed microphone is named at the point of use, with the fix from the same
// device inventory the startup line reads — never a raw browser error, and never
// a recorder that sits "listening" to nothing.
function explainMic(err){
  const message = (err && err.message) || "the microphone could not open";
  vlog("mic", message);
  const name = (err && err.name) || "";
  const browserMessage = (err && err.browserMessage) || "";
  const query = "?refresh=1&error_name=" + encodeURIComponent(name)
    + "&error_message=" + encodeURIComponent(browserMessage)
    + "&origin=" + encodeURIComponent(location.origin || "");
  fetch("/mic/devices" + query).then((r) => r.json()).then((j) => {
    if (!j) return;
    if (j.failure && j.failure !== message) vlog("mic", j.failure);
    const fix = (j.fixes || [])[0];
    if (fix) vlog("fix", fix);
  }).catch(() => {});
}
function hfLevel(v){ const el = $("#hfLevel"); if (el) el.value = Math.min(1, (v || 0) * 8); }

async function armHandsFree(){
  if (_hf) { disarmHandsFree(); return; }
  const HC = window.RoverClient;
  if (!HC) { vlog("voice", "client script not loaded"); return; }
  if (!_hfCfg || !_hfCfg.enabled) {
    vlog("voice", "hands-free is off server-side — set ROVER_VOICE_HANDSFREE=1");
    return;
  }
  const cfg = _hfCfg;
  let mic = null;
  const loop = HC.createVoiceLoop({
    onEvent: (type, data) => {
      const d = data || {};
      if (type === "level") { hfLevel(d.level); return; }
      if (type === "state") {
        vstate(d.state, d.state === "listening" ? "ok" : "warn");
        if (d.state === "listening") hfMic("listening", "ok");
        else if (d.state === "capturing") hfMic("recording", "warn");
        else if (d.state === "thinking") hfMic("transcribing", "warn");
        else if (d.state === "speaking") hfMic("answering", "warn");
        return;
      }
      if (type === "speech_start") vlog("mic", "speech detected");
      else if (type === "transcript") vlog("heard", d.text || "(nothing)");
      else if (type === "discarded") {
        vlog("ignored", d.reason === "wake_word"
          ? "not addressed to me: " + (d.text || "") : d.reason);
      }
      else if (type === "command") vlog("you", d.text);
      else if (type === "answer") vlog("rover", d.answer || (d.ok ? "(done)" : "(failed)"));
      else if (type === "barge_in") vlog("barge-in", "you interrupted me");
      else if (type === "superseded") vlog("barge-in", "dropped a stale answer");
      else if (type === "error") vlog("error", (d.stage || "") + ": " + d.message);
    },
    capture: () => (mic && mic.capture ? mic.capture() : HC.startRecording({ stream: _hfStream })),
    transcribe: (blob) => HC.transcribeBlob(blob, { model: cfg.stt_model }),
    run: async (text) => {
      const res = await HC.sendCommand({ text });
      _hfRunId = (res && res.raw && (res.raw.run_id || res.raw.runId)) || null;
      return res;
    },
    speak: (text) => HC.speakText(text),
    stopSpeaking: () => HC.stopSpeaking(),
    // Best effort: the run id only exists once /command has started.
    cancel: () => {
      if (_hfRunId) { try { fetch("/run/cancel/" + encodeURIComponent(_hfRunId), { method: "POST" }); } catch(e){} }
    },
  }, {
    wakeWord: cfg.wake_word, wakeAliases: cfg.wake_aliases || [],
    wakeRequired: cfg.wake_required,
    silenceMs: cfg.silence_ms, speechMs: cfg.speech_ms,
    minUtteranceMs: cfg.min_utterance_ms, maxUtteranceMs: cfg.max_utterance_ms,
    bargeIn: cfg.barge_in,
  });

  try { mic = await HC.attachMic(loop); }
  catch(e){ hfMic("no mic", "err"); explainMic(e); return; }
  _hfStream = mic.stream;
  _hf = { loop, mic };
  loop.start();
  const btn = $("#hfArm");
  if (btn) btn.textContent = "Hands-free: ON — click to stop";
  hfMic("listening", "ok");
  if (!mic.prerollMs) {
    vlog("mic", "no pre-roll — this browser cannot keep audio from before the detector fires; the first word may be clipped");
  }
  vlog("hands-free", cfg.wake_required
    ? "armed — start with “" + cfg.wake_word + "”"
    : "armed — no wake word, everything you say is acted on");
}

function disarmHandsFree(){
  if (!_hf) return;
  try { _hf.loop.stop(); } catch(e){}
  try { _hf.mic.stop(); } catch(e){}
  _hf = null; _hfStream = null; _hfRunId = null;
  const btn = $("#hfArm");
  if (btn) btn.textContent = "Hands-free: off";
  hfMic("mic off");
  hfLevel(0);
  vstate("idle");
  vlog("hands-free", "disarmed — microphone closed");
}

let _rec = null;
async function startTalk(){
  if (!window.RoverClient) { vlog("voice", "client script not loaded"); return; }
  const HC = window.RoverClient;
  HC.stopSpeaking();
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    vlog("mic", "this browser has no microphone API");
    return;
  }
  try {
    _rec = HC.startRecording();
  } catch(e){ explainMic(e); return; }
  // The open request is asynchronous: without this the mic button would sit in
  // "listening" over a device that never opened, which is the silent failure.
  const rec = _rec;
  rec.promise.catch((e) => {
    if (_rec !== rec) return;
    _rec = null;
    $("#voiceMic").disabled = false; $("#voiceStop").disabled = true;
    vstate("idle", "err");
    explainMic(e);
  });
  vstate("listening", "warn");
  $("#voiceMic").disabled = true; $("#voiceStop").disabled = false;
  vlog("mic", "listening…");
}
async function endTalk(){
  if (!_rec) return;
  const rec = _rec; _rec = null;
  rec.stop();
  $("#voiceMic").disabled = false; $("#voiceStop").disabled = true;
  vstate("transcribing");
  let blob;
  try { blob = await rec.promise; }
  catch(e){ vstate("idle"); vlog("mic", "recording failed: " + e.message); return; }
  await runVoice(() => window.RoverClient.postVoiceBlob(blob, voiceHandlers()));
}

function voiceHandlers(){
  const HC = window.RoverClient;
  return {
    onTranscript: (t) => { vlog("you", t || "(nothing heard)"); },
    onAck: (ack) => {
      vlog("rover", (ack && ack.text) || "(no acknowledgment)");
      if (ack && !ack.spoken) vlog("tts", "no local clip — using browser voice (" + (ack.error || "unavailable") + ")");
      vstate("working");
    },
    onEvent: (type, data) => {
      if (type === "tool_call") vlog("tool", (data && data.name) || type);
      else if (type === "step_started") vlog("step", (data && (data.state || data.name)) || type);
    },
    onAnswer: (data) => {
      const text = (data && (data.text || data.answer)) || "";
      vlog("answer", text ? text.slice(0, 400) : "(empty)");
      vstate("speaking");
      setTimeout(() => vstate("idle"), 1200);
    },
    onError: (err) => { vlog("error", String((err && err.message) || err)); vstate("idle", "err"); },
  };
}

async function runVoice(fn){
  try { await fn(); }
  catch(e){ vlog("error", String((e && e.message) || e)); vstate("idle", "err"); }
}

function initVoice(){
  const mic = $("#voiceMic"), stop = $("#voiceStop"), send = $("#voiceSend"), box = $("#voiceText");
  if (!mic) return;
  mic.addEventListener("mousedown", startTalk);
  mic.addEventListener("touchstart", (e) => { e.preventDefault(); startTalk(); }, { passive: false });
  ["mouseup", "mouseleave"].forEach((ev) => mic.addEventListener(ev, () => { if (_rec) endTalk(); }));
  mic.addEventListener("touchend", (e) => { e.preventDefault(); if (_rec) endTalk(); }, { passive: false });
  stop.addEventListener("click", () => { if (_rec) endTalk(); });
  const typed = async () => {
    const text = (box.value || "").trim(); if (!text) return;
    box.value = "";
    vlog("you", text);
    vstate("transcribing");
    await runVoice(() => window.RoverClient.sayText(text, voiceHandlers()));
  };
  send.addEventListener("click", typed);
  box.addEventListener("keydown", (e) => { if (e.key === "Enter") typed(); });
  const arm = $("#hfArm");
  if (arm) arm.addEventListener("click", armHandsFree);
  refreshVoiceStatus();
}
initVoice();

async function boot(){
  // Every panel loads independently. Serialising them meant a slow probe (the
  // doctor-backed health card) delayed readiness, presence and jobs behind it.
  // All four read from the one state bundle, so this is a single request.
  await Promise.allSettled([refreshOverview(), refreshPresence(), refreshJobs(), refreshMissions()]);
  refreshTelemetry(true);
  openTmStream();
  // Registered, not started: the diagnostics door opens with the Systems tab.
  if (window.RoverBus) window.RoverBus.every("diagnostics", 60000, loadDiagnostics, { immediate: false });
}
boot();
// One scheduler for the whole room: no script owns an interval any more.
if (window.RoverBus) {
  window.RoverBus.every("first-screen", 8000, () => Promise.allSettled([
    refreshOverview(), refreshPresence(), refreshJobs(), refreshMissions(), refreshTelemetry(false),
  ]), { immediate: false });
}
RETRY_ACTIONS.overview = refreshOverview;
