/* ROVER — transcript voice + readiness label. Cosmetic layer only.
 *
 * Two small jobs, both additive — nexus.js still owns every real interaction:
 *   1. Transcript skin — the assistant's rows speak as ROVER. An approval
 *      card is left alone: its label is "Needs your approval", not a name.
 *      The greeting is a transient bubble: never persisted to localStorage.
 *   2. Readiness label — one honest question, "is this gateway ready?",
 *      answered by /readyz and shown in the top bar. No scripted checks.
 *
 * No timer of its own: the room's scheduler (scheduler.js) owns every
 * cadence. window.RoverHUD stays exported for older callers, as no-ops.
 */
(function () {
  "use strict";

  function $(sel) { return document.querySelector(sel); }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  /* ------------------------------------------------------------------ *
   * 1. Transcript skin - the assistant speaks as ROVER. */
  function skinRow(row) {
    if (!row || row.dataset.roverSkinned) return;
    row.dataset.roverSkinned = "1";
    if (row.classList.contains("approval-card")) return;
    if (row.classList.contains("rover")) {
      var who = row.querySelector(".msg-who");
      if (who) who.textContent = "ROVER";
    }
  }

  function greet() {
    var body = $("#transcriptBody");
    if (!body) return;
    if (body.querySelector(".msg")) return; // history exists - stay quiet
    var row = el("div", "msg rover");
    row.dataset.roverSkinned = "1";
    row.innerHTML =
      '<div class="msg-who">ROVER</div>' +
      '<div class="msg-text">Rover online. Tell me what you need.</div>';
    body.innerHTML = "";
    body.appendChild(row);
  }

  function watchTranscript() {
    var body = $("#transcriptBody");
    if (!body || !window.MutationObserver) return;
    [].forEach.call(body.querySelectorAll(".msg"), skinRow);
    var obs = new MutationObserver(function (mutations) {
      mutations.forEach(function (m) {
        [].forEach.call(m.addedNodes, function (node) {
          if (node.nodeType !== 1 || !node.classList) return;
          skinRow(node);
        });
      });
    });
    obs.observe(body, { childList: true });
  }

  /* ------------------------------------------------------------------ *
   * 2. Readiness label - whatever /readyz said, printed as it came back. */
  function checkReady() {
    return fetch("/readyz", { cache: "no-store", headers: { Accept: "application/json" } })
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (body) {
        return !!(body && body.status === "ready");
      })
      .catch(function () { return false; });
  }

  function watchReadiness() {
    var label = $("#stateLabel");
    if (!label) return;
    checkReady().then(function (ok) {
      if (!ok) label.textContent = "NOT READY";
    });
  }

  /* ------------------------------------------------------------------ */
  function start() {
    greet();
    watchTranscript();
    watchReadiness();
  }

  function noop() {}

  window.RoverHUD = {
    version: "2.0",
    quip: noop,
    setMood: noop,
    tickerPush: noop,
    boot: noop,
    __test: {
      tickerItems: function () { return []; },
      mood: function () { return "idle"; }
    }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
