/* Diagnostics: "How you use Rover this week" (feedback design, Slice 2).
 *
 * Read-only view of /api/v1/usage/report: turns per day, model + cost,
 * ratings, top tools, pending approvals, error clusters and storage sizes.
 * Fetched on the first open of the Diagnostics tab and on a Refresh click only
 * - this file owns no timer of any kind. Every value is written with
 * textContent through the helpers below, so an error string or tool name can
 * never become markup. The report carries no message text and no notes.
 */
(() => {
  "use strict";

  const REPORT_URL = "/api/v1/usage/report?days=7";
  const PREVIEW_URL = "/api/v1/usage/export/preview";
  const EXPORT_URL = "/api/v1/usage/export";
  const SETTINGS_URL = "/api/v1/usage/settings";
  const DAYS = 7;
  const TAG_WORDS = {
    wrong: "Wrong",
    too_long: "Too long",
    didnt_do_it: "Didn't do it",
    slow: "Slow",
    unsafe: "Unsafe",
    confusing: "Confusing",
  };

  let loading = false;
  let loaded = false;
  let sequence = 0;
  let bound = null;

  /* ------------------------------------------------------------- transport */
  function gatewayToken() {
    try {
      return window.__ROVER_GATEWAY_TOKEN || window.localStorage.getItem("rover_gateway_token") || "";
    } catch (err) {
      return window.__ROVER_GATEWAY_TOKEN || "";
    }
  }

  function headers(extra) {
    const out = Object.assign({ Accept: "application/json" }, extra || {});
    const token = gatewayToken();
    if (token) out["X-Rover-Token"] = token;
    return out;
  }

  async function getReport() {
    // The control room's shared client adds X-Rover-Token and throws the
    // server's own message on failure. The fetch fallback covers a page that
    // somehow loaded this script without nexus.js.
    if (window.RoverNexus && typeof window.RoverNexus.api === "function") {
      return window.RoverNexus.api(REPORT_URL);
    }
    const res = await fetch(REPORT_URL, { headers: headers() });
    const raw = await res.text();
    let data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
    if (!res.ok) {
      const detail = data && (data.message || data.detail || data.error);
      throw new Error(detail ? String(detail) : "HTTP " + res.status);
    }
    return data && typeof data === "object" ? data : {};
  }

  async function request(url, options) {
    // Writes (and fallback reads) go through the same shared client when it is
    // present; it adds X-Rover-Token and JSON Content-Type and throws the
    // server's own message on failure. The fetch fallback keeps the page usable
    // if nexus.js did not load.
    const opts = options || {};
    if (window.RoverNexus && typeof window.RoverNexus.api === "function") {
      return window.RoverNexus.api(url, opts);
    }
    const extra = opts.body ? { "Content-Type": "application/json", Accept: "application/json" } : {};
    const res = await fetch(url, Object.assign({}, opts, { headers: headers(extra) }));
    const raw = await res.text();
    let data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch (err) { data = null; }
    if (!res.ok) {
      const detail = data && (data.message || data.detail || data.error);
      throw new Error(detail ? String(detail) : "HTTP " + res.status);
    }
    return data && typeof data === "object" ? data : {};
  }

  /* --------------------------------------------------------------- helpers */
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function num(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n.toLocaleString("en-IN") : "0";
  }

  function plural(count, one, many) {
    return Number(count) === 1 ? one : (many || one + "s");
  }

  function seconds(ms) {
    const value = Number(ms);
    if (!Number.isFinite(value) || value < 0) return "";
    if (value < 1000) return Math.round(value) + " ms";
    return (value / 1000).toFixed(1) + " s";
  }

  function dayLabel(iso) {
    const parts = String(iso || "").split("-");
    if (parts.length !== 3) return String(iso || "");
    const date = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
    if (isNaN(date.getTime())) return String(iso);
    return date.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
  }

  function ageLabel(hours) {
    const value = Number(hours);
    if (!Number.isFinite(value)) return "";
    if (value < 1) return "less than an hour";
    if (value < 24) return value.toFixed(1) + " " + plural(value, "hour");
    return (value / 24).toFixed(1) + " " + plural(value / 24, "day");
  }

  function humanBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return "";
    if (value >= 1e9) return (value / 1e9).toFixed(1) + " GB";
    if (value >= 1e6) return (value / 1e6).toFixed(1) + " MB";
    return Math.max(1, Math.round(value / 1e3)) + " KB";
  }

  /* One quiet sentence at the top so the page answers before anything is
     opened. It reads the same numbers the blocks below show. */
  function glanceText(report) {
    const bits = [];
    const turns = report.turns || {};
    const total = Number(turns.total) || 0;
    bits.push(total
      ? num(total) + " " + plural(total, "turn") + " in " + DAYS + " days"
      : "No turns yet in the last " + DAYS + " days");
    const approvals = report.approvals || {};
    const pending = Number(approvals.pending) || 0;
    if (pending) bits.push(num(pending) + " " + plural(pending, "approval request") + " waiting for you");
    const errors = Array.isArray(report.errors) ? report.errors.length : 0;
    if (errors) bits.push(num(errors) + " " + plural(errors, "error") + " recorded");
    const storage = Array.isArray(report.storage) ? report.storage : [];
    const used = storage.reduce((sum, item) => sum + (item && item.present ? Number(item.bytes) || 0 : 0), 0);
    const size = humanBytes(used);
    if (size) bits.push(size + " stored on this PC");
    return bits.join(" · ") + ".";
  }

  function block(title, nodes) {
    const wrap = el("div", "usage-block");
    wrap.appendChild(el("h3", "", title));
    (nodes || []).forEach((node) => { if (node) wrap.appendChild(node); });
    return wrap;
  }

  function table(headersRow, rows, numericCols) {
    const numeric = numericCols || [];
    const node = el("table", "usage-table");
    const head = el("thead");
    const headRow = el("tr");
    headersRow.forEach((label, index) => {
      headRow.appendChild(el("th", numeric.indexOf(index) >= 0 ? "num" : "", label));
    });
    head.appendChild(headRow);
    node.appendChild(head);
    const body = el("tbody");
    rows.forEach((row) => {
      const tr = el("tr", row.className || "");
      row.cells.forEach((cell, index) => {
        tr.appendChild(el("td", numeric.indexOf(index) >= 0 ? "num" : "", cell));
      });
      body.appendChild(tr);
    });
    node.appendChild(body);
    // A sideways scroller on narrow screens so the report never widens the page.
    const wrap = el("div", "table-wrap");
    wrap.appendChild(node);
    return wrap;
  }

  /* ---------------------------------------------------------------- blocks */
  function turnsBlock(report) {
    const turns = report.turns || {};
    const total = Number(turns.total) || 0;
    const perDay = Array.isArray(turns.per_day) ? turns.per_day : [];
    const nodes = [];
    if (!total) {
      nodes.push(el("p", "usage-quiet", "No turns yet in the last " + DAYS + " days."));
      return block("Turns", nodes);
    }
    const bits = [num(turns.succeeded) + " succeeded", num(turns.failed) + " failed"];
    if (Number(turns.cancelled)) bits.push(num(turns.cancelled) + " cancelled");
    if (Number(turns.unfinished)) bits.push(num(turns.unfinished) + " still open");
    let line = num(total) + " " + plural(total, "turn") + ": " + bits.join(", ");
    if (turns.median_duration_ms !== null && turns.median_duration_ms !== undefined) {
      line += ", median " + seconds(turns.median_duration_ms);
    }
    nodes.push(el("p", "usage-line", line + "."));
    if (perDay.length) {
      nodes.push(table(["Day", "Turns", "Failed"], perDay.map((day) => ({
        className: Number(day.turns) ? "" : "usage-day-empty",
        cells: [dayLabel(day.day), num(day.turns), num(day.failed)],
      })), [1, 2]));
    }
    if (turns.busiest && turns.busiest.label) {
      nodes.push(el("p", "usage-sub", "You talk to Rover most between " + String(turns.busiest.label).replace(" to ", " and ") + "."));
    }
    return block("Turns per day", nodes);
  }

  function modelsBlock(report) {
    const models = Array.isArray(report.models) ? report.models : [];
    const capture = report.capture || {};
    const nodes = [];
    if (!models.length) {
      nodes.push(el("p", "usage-quiet", "No model usage recorded yet."));
      return block("Models and cost", nodes);
    }
    nodes.push(table(["Model", "Turns", "Tokens", "Cost"], models.map((model) => ({
      cells: [model.model || "unknown model", num(model.turns), num(model.total_tokens), model.cost_label || ""],
    })), [1, 2]));
    if (capture.label) nodes.push(el("p", "usage-sub", capture.label + ". Token capture is partial: only turns that reported usage appear here."));
    return block("Models and cost", nodes);
  }

  function ratingsBlock(report) {
    const ratings = report.ratings || {};
    const up = Number(ratings.up) || 0;
    const down = Number(ratings.down) || 0;
    const nodes = [];
    if (!up && !down) {
      nodes.push(el("p", "usage-quiet", "No ratings yet. Use Helpful or Not helpful on a Room reply."));
      return block("Your ratings", nodes);
    }
    nodes.push(el("p", "usage-line", "Helpful " + num(up) + ", not helpful " + num(down) + "."));
    const tags = Object.keys(ratings.by_tag || {});
    if (tags.length) {
      const words = tags.map((tag) => (TAG_WORDS[tag] || tag.replace(/_/g, " ")) + " x" + num(ratings.by_tag[tag]));
      nodes.push(el("p", "usage-sub", "What was wrong: " + words.join(", ") + "."));
    }
    return block("Your ratings", nodes);
  }

  function toolsBlock(report) {
    const tools = Array.isArray(report.top_tools) ? report.top_tools : [];
    const nodes = [];
    if (!tools.length) {
      nodes.push(el("p", "usage-quiet", "No tool decisions recorded yet."));
      return block("Tools you reach for", nodes);
    }
    nodes.push(table(["Tool", "Uses", "Ask", "Allow", "Deny"], tools.map((tool) => ({
      cells: [tool.tool || "", num(tool.count), num(tool.ask), num(tool.allow), num(tool.deny)],
    })), [1, 2, 3, 4]));
    return block("Tools you reach for", nodes);
  }

  function approvalsBlock(report) {
    const approvals = report.approvals || {};
    const pending = Number(approvals.pending) || 0;
    const expired = Number(approvals.expired) || 0;
    const total = Number(approvals.total) || 0;
    const nodes = [];
    if (!total) {
      nodes.push(el("p", "usage-quiet", "No approval requests recorded yet."));
      return block("Waiting for you", nodes);
    }
    if (pending) {
      let line = num(pending) + " " + plural(pending, "request") + " waiting";
      const age = ageLabel(approvals.oldest_age_hours);
      if (age) line += ", oldest " + age + (approvals.oldest_created_at ? " (" + dayLabel(String(approvals.oldest_created_at).slice(0, 10)) + ")" : "");
      nodes.push(el("p", "usage-line", line + "."));
    } else {
      nodes.push(el("p", "usage-line", "Nothing waiting."));
    }
    if (expired) nodes.push(el("p", "usage-sub", num(expired) + " expired " + plural(expired, "request") + " can no longer be approved."));
    nodes.push(el("p", "usage-sub", "So far: " + num(approvals.approved) + " approved, " + num(approvals.denied) + " denied."));
    return block("Waiting for you", nodes);
  }

  function errorsBlock(report) {
    const errors = Array.isArray(report.errors) ? report.errors : [];
    const nodes = [];
    if (!errors.length) {
      nodes.push(el("p", "usage-quiet", "No errors recorded in this window."));
      return block("What broke", nodes);
    }
    const list = el("ul", "usage-list");
    errors.forEach((cluster) => {
      list.appendChild(el("li", "", "x" + num(cluster.count) + " - \"" + String(cluster.text || "") + "\""));
    });
    nodes.push(list);
    return block("What broke", nodes);
  }

  function storageBlock(report) {
    const storage = Array.isArray(report.storage) ? report.storage : [];
    const nodes = [];
    const present = storage.filter((item) => item && item.present);
    if (!present.length) {
      nodes.push(el("p", "usage-quiet", "No data yet. Rover has not written any storage folders here."));
      return block("Storage on this PC", nodes);
    }
    nodes.push(table(["Folder", "Size", "Files"], storage.map((item) => ({
      className: item.present ? "" : "usage-day-empty",
      cells: [
        item.name || "",
        item.present ? (item.human || "0 B") : "not created yet",
        item.present ? num(item.files) : "-",
      ],
    })), [2]));
    return block("Storage on this PC", nodes);
  }

  /* Export: preview first, then an explicit local save. The rendered text is
     redacted on the server; this view only shows it as plain text and never
     uploads or copies anything. The toggle is the server-side opt-out for
     timing marks; ratings and answers the owner sends stay local. */
  function listBlock(title, items) {
    const wrap = el("div", "usage-export-list");
    wrap.appendChild(el("h4", "", title));
    const list = el("ul", "usage-list");
    (items || []).forEach((item) => { list.appendChild(el("li", "", String(item))); });
    wrap.appendChild(list);
    return wrap;
  }

  function exportBlock() {
    const wrap = el("div", "usage-block usage-export");
    wrap.appendChild(el("h3", "", "Export"));
    wrap.appendChild(el("p", "usage-sub", "Preview a local summary you can paste into a chat. Keys, home paths and e-mails are scrubbed before you see it."));

    const controls = el("div", "usage-export-controls");
    const formatLabel = el("label", "usage-export-label", "Format");
    formatLabel.setAttribute("for", "usageExportFormat");
    const select = el("select", "usage-export-format");
    select.id = "usageExportFormat";
    [["md", "Markdown"], ["json", "JSON"]].forEach((pair) => {
      const option = el("option", "", pair[1]);
      option.value = pair[0];
      select.appendChild(option);
    });
    const previewBtn = el("button", "btn ghost usage-export-preview", "Preview export");
    previewBtn.type = "button";
    const saveBtn = el("button", "btn ghost usage-export-save", "Save export");
    saveBtn.type = "button";
    controls.appendChild(formatLabel);
    controls.appendChild(select);
    controls.appendChild(previewBtn);
    controls.appendChild(saveBtn);
    wrap.appendChild(controls);

    const status = el("p", "usage-quiet usage-export-status");
    status.setAttribute("role", "status");
    wrap.appendChild(status);

    const lists = el("div", "usage-export-lists");
    const pre = el("pre", "usage-export-pre");
    pre.hidden = true;
    pre.setAttribute("tabindex", "0");
    pre.setAttribute("aria-label", "Export preview");
    wrap.appendChild(lists);
    wrap.appendChild(pre);

    function say(text, bad) {
      status.textContent = text;
      if (bad) status.classList.add("usage-error");
      else status.classList.remove("usage-error");
    }

    function currentFormat() {
      return select.value === "json" ? "json" : "md";
    }

    function paintLists(data) {
      lists.textContent = "";
      lists.appendChild(listBlock("Included", data.includes));
      lists.appendChild(listBlock("Excluded", data.excluded));
    }

    async function preview() {
      previewBtn.disabled = true;
      say("Building the preview...", false);
      try {
        const data = await request(PREVIEW_URL + "?days=" + DAYS + "&format=" + encodeURIComponent(currentFormat()));
        const text = String(data.text || "");
        paintLists(data);
        pre.textContent = text;
        pre.hidden = false;
        say("Preview ready: " + num(data.bytes || text.length) + " bytes. Nothing was saved or uploaded.", false);
      } catch (err) {
        say("Could not build the preview: " + String((err && err.message) || "Rover is not answering"), true);
      } finally {
        previewBtn.disabled = false;
      }
    }

    async function save() {
      saveBtn.disabled = true;
      say("Saving the export...", false);
      try {
        const data = await request(EXPORT_URL, {
          method: "POST",
          body: JSON.stringify({ days: DAYS, format: currentFormat() }),
        });
        say("Saved to " + String(data.path || "") + " (" + num(data.bytes || 0) + " bytes).", false);
      } catch (err) {
        say("Not saved: " + String((err && err.message) || "could not reach Rover"), true);
      } finally {
        saveBtn.disabled = false;
      }
    }

    previewBtn.addEventListener("click", preview);
    saveBtn.addEventListener("click", save);

    // Opt-out for the timing marks Rover captures without a click.
    const setting = el("div", "usage-export-setting");
    const toggle = el("button", "btn ghost usage-export-toggle");
    toggle.type = "button";
    toggle.setAttribute("aria-pressed", "true");
    toggle.textContent = "Save timing marks: on";
    toggle.disabled = true;
    const toggleNote = el("p", "usage-sub", "When on, Rover records how long each reply takes to start, with no text. When off, no timing mark is saved. Ratings and survey answers you send are always kept on this PC, and the report and export still read old data.");
    setting.appendChild(toggle);
    setting.appendChild(toggleNote);
    wrap.appendChild(setting);

    let timingOn = true;
    function paintToggle() {
      toggle.disabled = false;
      toggle.setAttribute("aria-pressed", timingOn ? "true" : "false");
      toggle.textContent = timingOn ? "Save timing marks: on" : "Save timing marks: off";
    }

    request(SETTINGS_URL).then((data) => {
      timingOn = !(data && data.enabled === false);
      paintToggle();
    }).catch(() => { paintToggle(); });

    toggle.addEventListener("click", async () => {
      const next = !timingOn;
      toggle.disabled = true;
      try {
        const data = await request(SETTINGS_URL, {
          method: "POST",
          body: JSON.stringify({ enabled: next }),
        });
        timingOn = !(data && data.enabled === false);
        paintToggle();
        say(timingOn ? "Timing marks are on again." : "Timing marks are off. Nothing new is recorded until you turn them back on.", false);
      } catch (err) {
        toggle.disabled = false;
        say("Not saved: " + String((err && err.message) || "could not reach Rover"), true);
      }
    });

    return wrap;
  }

  function renderReport(report, host) {
    host.textContent = "";
    const nothing = !!(report && report.empty && report.empty.all);
    /* Overview first: one plain sentence, then the full report behind one
       disclosure. Every block is still built on load, just folded. */
    if (!nothing) host.appendChild(el("p", "usage-line usage-glance", glanceText(report)));
    const more = el("details", "usage-more");
    more.appendChild(el("summary", "", "Full weekly report"));
    const body = el("div", "usage-more-body");
    if (nothing) {
      body.appendChild(el("p", "usage-quiet", "No data yet. Rover has not recorded any turns, usage or feedback in the last " + DAYS + " days."));
      body.appendChild(exportBlock());
    } else {
      body.appendChild(turnsBlock(report));
      body.appendChild(modelsBlock(report));
      body.appendChild(ratingsBlock(report));
      body.appendChild(toolsBlock(report));
      body.appendChild(approvalsBlock(report));
      body.appendChild(errorsBlock(report));
      body.appendChild(storageBlock(report));
      body.appendChild(exportBlock());
    }
    more.appendChild(body);
    host.appendChild(more);
  }

  /* ------------------------------------------------------------------ flow */
  function panelParts() {
    const host = document.getElementById("usageReportBody");
    const button = document.getElementById("usageReportRefresh");
    return { host, button };
  }

  async function loadReport(force) {
    const parts = panelParts();
    if (!parts.host) return;
    if (loading) return;
    if (loaded && !force) return;
    loading = true;
    const mine = ++sequence;
    if (parts.button) parts.button.disabled = true;
    if (!loaded) parts.host.textContent = "";
    if (!loaded) parts.host.appendChild(el("p", "usage-quiet", "Loading your week..."));
    try {
      const report = await getReport();
      if (mine !== sequence || !parts.host.isConnected) return;
      renderReport(report || {}, parts.host);
      loaded = true;
    } catch (err) {
      if (mine !== sequence) return;
      parts.host.textContent = "";
      parts.host.appendChild(el("p", "usage-quiet usage-error", "Could not load the report: " + String((err && err.message) || "Rover is not answering")));
    } finally {
      loading = false;
      if (parts.button) parts.button.disabled = false;
    }
  }

  function refresh() {
    return loadReport(true);
  }

  function init() {
    const parts = panelParts();
    if (!parts.host || bound === parts.host) return;
    bound = parts.host;
    if (parts.button) parts.button.addEventListener("click", refresh);
    window.addEventListener("rover:tab", (ev) => {
      const name = ev && ev.detail && ev.detail.name;
      if (name === "systems") loadReport(false);
    });
    // Deep link / reload with Diagnostics already open: load once on start.
    const panel = document.getElementById("tab-systems");
    if (panel && panel.classList.contains("on")) loadReport(false);
  }

  window.RoverUsageReport = { refresh, loadReport };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
