/* ROVER browser page (/browse and the Room's ?embed=1 panel).
   The backend is one shared headless page (core/browser_session.py). Commands go
   over fetch with the gateway token header; updates arrive on the dashboard WS
   (/dashboard/events) and the JPEG frame is fetched separately as a blob, so no
   <img src> ever has to carry a token. No setInterval: the only timer is the
   reconnect delay after the socket closes. */
(function () {
  "use strict";

  var token = "";
  try {
    token = new URLSearchParams(location.search).get("token") || localStorage.getItem("rover_gateway_token") || "";
    if (token) localStorage.setItem("rover_gateway_token", token);
  } catch (e) { /* private mode */ }
  var embed = false;
  try { embed = new URLSearchParams(location.search).get("embed") === "1"; } catch (e) { /* ignore */ }
  if (embed && document.body) document.body.setAttribute("data-embed", "1");

  function $(sel) { return document.querySelector(sel); }
  function headers(extra) {
    var h = {};
    var k;
    if (extra) for (k in extra) if (Object.prototype.hasOwnProperty.call(extra, k)) h[k] = extra[k];
    if (token) h["X-Rover-Token"] = token;
    return h;
  }
  function request(url, opts) {
    return fetch(url, opts).then(function (r) {
      return r.text().then(function (txt) {
        var body = {};
        try { body = txt ? JSON.parse(txt) : {}; } catch (e) { body = {}; }
        if (!r.ok) {
          var err = new Error((body && body.error) || ("The gateway answered " + r.status));
          err.status = r.status;
          err.body = body;
          throw err;
        }
        return body;
      });
    });
  }
  function getJSON(url) { return request(url, { headers: headers(), cache: "no-store" }); }
  function postJSON(url, data) {
    return request(url, {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(data || {})
    });
  }

  var els = {
    status: $("#bxStatus"), msg: $("#bxMsg"),
    addr: $("#bxAddr"), url: $("#bxUrl"), go: $("#bxGo"),
    back: $("#bxBack"), fwd: $("#bxFwd"), reload: $("#bxReload"),
    start: $("#bxStart"), view: $("#bxView"), frame: $("#bxFrame"),
    read: $("#bxRead"), readTitle: $("#bxReadTitle"), readBody: $("#bxReadBody"), readClose: $("#bxReadClose"),
    tools: $("#bxTools"), typeForm: $("#bxType"), typing: $("#bxTyping"), typeBtn: $("#bxTypeBtn"),
    scrollUp: $("#bxScrollUp"), scrollDown: $("#bxScrollDown"), readBtn: $("#bxReadBtn"), close: $("#bxClose")
  };

  var state = { open: false, url: "", title: "", busy: false, error: "", can_back: false, can_forward: false };
  var busyLocal = false;
  var notice = "";
  var lastAction = "";
  var shownSeq = 0;
  var frameUrl = "";
  var fetchingFrame = false;
  var frameAgain = false;

  /* Embedded in the Room rail: tell the parent how tall the content is, so the
     iframe fits the page instead of carrying its own scrollbar. */
  function reportHeight() {
    if (!embed || window.parent === window) return;
    try {
      var doc = document.documentElement;
      var body = document.body;
      var h = Math.max(doc ? doc.scrollHeight : 0, body ? body.scrollHeight : 0);
      if (h > 0) window.parent.postMessage({ type: "rover-browse-height", height: Math.ceil(h) }, location.origin);
    } catch (e) { /* not embedded after all */ }
  }

  function paint() {
    var working = busyLocal || !!state.busy;
    var line;
    if (working) line = "Working";
    else if (state.open) line = state.title || state.url || "Open";
    else line = "No page open yet";
    if (lastAction && state.open && !working) line += " - " + lastAction;
    if (els.status) els.status.textContent = line;
    var message = notice || state.error || "";
    if (els.msg) {
      els.msg.textContent = message;
      els.msg.hidden = !message;
    }
    if (els.back) els.back.disabled = !state.open || !state.can_back || working;
    if (els.fwd) els.fwd.disabled = !state.open || !state.can_forward || working;
    if (els.reload) els.reload.disabled = !state.open || working;
    if (els.readBtn) els.readBtn.disabled = !state.open || working;
    if (els.close) els.close.disabled = !state.open || working;
    if (els.scrollUp) els.scrollUp.disabled = !state.open || working;
    if (els.scrollDown) els.scrollDown.disabled = !state.open || working;
    if (els.typing) els.typing.disabled = !state.open || working;
    if (els.typeBtn) els.typeBtn.disabled = !state.open || working;
    if (els.start) els.start.hidden = !!state.open;
    if (els.view) els.view.hidden = !state.open;
    if (els.url && document.activeElement !== els.url) {
      var want = state.url || "";
      if (els.url.value !== want) els.url.value = want;
    }
    reportHeight();
  }

  function applyState(next) {
    if (!next || typeof next !== "object" || Array.isArray(next)) return;
    var wasOpen = state.open;
    var patch = {};
    for (var k in state) {
      if (Object.prototype.hasOwnProperty.call(state, k) && Object.prototype.hasOwnProperty.call(next, k)) {
        patch[k] = next[k];
      }
    }
    state = Object.assign({}, state, patch);
    if (!state.open && wasOpen) {
      if (els.read) els.read.hidden = true;
    }
    paint();
  }

  function requestFrame() {
    if (!state.open) return;
    if (fetchingFrame) { frameAgain = true; return; }
    fetchingFrame = true;
    fetch("/browser/frame", { headers: headers(), cache: "no-store" })
      .then(function (r) {
        if (r.status === 204 || !r.ok) return null;
        var seq = Number(r.headers.get("X-Browser-Seq") || 0);
        if (seq && seq === shownSeq) return null;
        return r.blob().then(function (blob) { return { blob: blob, seq: seq }; });
      })
      .then(function (got) {
        if (!got || !els.frame) return;
        var old = frameUrl;
        frameUrl = URL.createObjectURL(got.blob);
        shownSeq = got.seq || shownSeq;
        els.frame.src = frameUrl;
        if (old) URL.revokeObjectURL(old);
      })
      .catch(function () { /* next event retries */ })
      .then(function () {
        fetchingFrame = false;
        if (frameAgain) { frameAgain = false; requestFrame(); }
      });
  }

  function showRead(text, title) {
    if (!els.read || !els.readBody) return;
    els.readBody.textContent = String(text || "").slice(0, 20000) || "No readable text on this page.";
    if (els.readTitle) els.readTitle.textContent = title ? ("Page text - " + title) : "Page text";
    els.read.hidden = false;
  }

  function fail(err, fallback) {
    notice = (err && err.message) || fallback || "That did not work.";
    paint();
  }

  /* An HTTP reply means that call has finished, so it is never still "busy":
     the session snapshot inside the reply was taken while the call was in
     flight, and the bus's browser_state events (which arrive before the
     reply) are the authority for later busy changes. Without this a reply
     painted the controls disabled until the next event. */
  function settled(res) {
    return res && typeof res === "object" && !Array.isArray(res) ? Object.assign({}, res, { busy: false }) : res;
  }

  function act(payload) {
    notice = "";
    return postJSON("/browser/action", payload).then(function (res) {
      lastAction = "";
      applyState(settled(res));
      if (res && typeof res.text === "string") showRead(res.text, res.title || state.title);
      requestFrame();
      return res;
    }).catch(function (err) { fail(err); });
  }

  function openUrl(raw) {
    var value = String(raw == null ? "" : raw).trim();
    if (!value) { notice = "Type an address or a search first."; paint(); return; }
    notice = "";
    busyLocal = true;
    paint();
    postJSON("/browser/open", { url: value }).then(function (res) {
      busyLocal = false;
      lastAction = "";
      applyState(settled(res));
      requestFrame();
    }).catch(function (err) {
      busyLocal = false;
      fail(err, "Could not open that.");
    });
  }

  function refresh() {
    return getJSON("/browser/status").then(function (s) {
      if (s && typeof s === "object" && !Array.isArray(s)) {
        applyState(s);
        if (s.open) requestFrame();
      }
    }).catch(function () { /* gateway unreachable; the WS reconnect retries */ });
  }

  function handleEvent(ev) {
    if (!ev || !ev.type) return;
    var d = ev.data || {};
    if (ev.type === "browser_state") {
      if (d.open) lastAction = "";
      applyState(d);
      if (state.open) requestFrame();
      return;
    }
    if (ev.type === "browser_frame") {
      if (d.closed) {
        state.open = false;
        state.url = "";
        state.title = "";
        paint();
      } else if (d.url) {
        state.url = d.url;
        if (typeof d.title === "string") state.title = d.title;
        paint();
        requestFrame();
      }
      return;
    }
    if (ev.type === "browser_navigated") {
      lastAction = "";
      if (d.url) state.url = d.url;
      if (typeof d.title === "string") state.title = d.title;
      paint();
      return;
    }
    if (ev.type === "browser_action") {
      var detail = String(d.detail || "").slice(0, 60);
      lastAction = (detail ? (d.action || "") + " " + detail : (d.action || "")).trim();
      paint();
    }
  }

  var ws = null;
  var wsUrl = "";
  var wsRetry = null;
  function wsTarget() {
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + "/dashboard/events" + (token ? "?token=" + encodeURIComponent(token) : "");
  }
  function scheduleReconnect() {
    if (wsRetry) return;
    wsRetry = setTimeout(function () {
      wsRetry = null;
      connect();
      refresh();
    }, 2500);
  }
  function connect() {
    if (!("WebSocket" in window)) return;
    var target = wsTarget();
    if (ws && (ws.readyState === 0 || ws.readyState === 1) && wsUrl === target) return;
    try { ws = new WebSocket(target); } catch (e) { scheduleReconnect(); return; }
    wsUrl = target;
    ws.onopen = function () { refresh(); };
    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (!msg || typeof msg !== "object") return;
      if (msg.kind === "snapshot" && Array.isArray(msg.events)) {
        /* newest first: replay oldest first so the newest state wins */
        msg.events.slice().reverse().forEach(handleEvent);
        return;
      }
      if (msg.kind === "ping") return;
      if (msg.type) handleEvent(msg);
    };
    ws.onclose = function () { ws = null; scheduleReconnect(); };
    ws.onerror = function () { /* onclose follows */ };
  }

  function wire() {
    if (els.addr) {
      els.addr.addEventListener("submit", function (e) {
        e.preventDefault();
        openUrl(els.url ? els.url.value : "");
        if (els.url && document.activeElement === els.url) els.url.blur();
      });
    }
    if (els.back) els.back.addEventListener("click", function () { act({ action: "back" }); });
    if (els.fwd) els.fwd.addEventListener("click", function () { act({ action: "forward" }); });
    if (els.reload) els.reload.addEventListener("click", function () {
      if (!state.open) { refresh(); return; }
      act({ action: "reload" });
    });
    window.addEventListener("resize", reportHeight);
    if (els.frame) els.frame.addEventListener("load", reportHeight);
    if (els.frame) els.frame.addEventListener("click", function (e) {
      if (!state.open || busyLocal) return;
      var rect = els.frame.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      var x = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      var y = Math.min(1, Math.max(0, (e.clientY - rect.top) / rect.height));
      act({ action: "click", x: Math.round(x * 1000) / 1000, y: Math.round(y * 1000) / 1000 });
    });
    if (els.typeForm) els.typeForm.addEventListener("submit", function (e) {
      e.preventDefault();
      var text = els.typing ? els.typing.value : "";
      if (!text) return;
      els.typing.value = "";
      act({ action: "type", text: text, enter: true });
    });
    if (els.scrollUp) els.scrollUp.addEventListener("click", function () { act({ action: "scroll", dy: -600 }); });
    if (els.scrollDown) els.scrollDown.addEventListener("click", function () { act({ action: "scroll", dy: 600 }); });
    if (els.readBtn) els.readBtn.addEventListener("click", function () { act({ action: "text" }); });
    if (els.readClose) els.readClose.addEventListener("click", function () { els.read.hidden = true; });
    if (els.close) els.close.addEventListener("click", function () {
      notice = "";
      busyLocal = true;
      paint();
      postJSON("/browser/close", {}).then(function () {
        busyLocal = false;
        state.busy = false;
        state.open = false;
        state.url = "";
        state.title = "";
        state.can_back = false;
        state.can_forward = false;
        lastAction = "";
        if (els.read) els.read.hidden = true;
        paint();
      }).catch(function (err) { busyLocal = false; fail(err, "Could not close the browser."); });
    });
  }

  function boot() {
    if (!els.status) return; /* not the browser page */
    wire();
    paint();
    refresh();
    connect();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
