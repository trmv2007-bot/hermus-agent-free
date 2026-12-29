/* Room live rail: what Rover is doing right now, what waits for you, goals,
   recent activity and its browser - updated live from the dashboard WS
   (/dashboard/events) plus coalesced read-only refreshes after events. The
   browser frame itself lives in the embedded /browse?embed=1 iframe, which
   drives itself over the same socket. No setInterval: the only timer is the
   reconnect delay after the socket closes. */
(function () {
  "use strict";

  var token = "";
  try {
    token = new URLSearchParams(location.search).get("token") || localStorage.getItem("rover_gateway_token") || "";
  } catch (e) { /* private mode */ }

  var MAX_FEED = 30;
  var data = {
    jobs: [], queue: null, pending: [], goals: null, computer: null, browser: null, presence: null,
    feed: [], seen: {}, seenCount: 0, turn: { active: false, doing: "", goal: "" }
  };
  var refreshing = false;
  var dirty = false;
  var linked = false;
  var everLinked = false;
  var nowListener = null;

  function $(id) { return document.getElementById(id); }
  function nowIso() { return new Date().toISOString(); }
  function clip(value, n) {
    return String(value == null ? "" : value).replace(/\s+/g, " ").trim().slice(0, n || 80);
  }
  function headers(extra) {
    var h = {};
    var k;
    if (extra) for (k in extra) if (Object.prototype.hasOwnProperty.call(extra, k)) h[k] = extra[k];
    if (token) h["X-Rover-Token"] = token;
    return h;
  }
  function getJSON(url) {
    return fetch(url, { headers: headers(), cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }
  function clear(node) { while (node && node.firstChild) node.removeChild(node.firstChild); }
  function span(cls, text) {
    var el = document.createElement("span");
    el.className = cls;
    el.textContent = String(text == null ? "" : text);
    return el;
  }
  function timeOf(ts) {
    var d = ts ? new Date(ts) : new Date();
    if (isNaN(d.getTime())) return "";
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  /* ------------------------------------------------------------- reading */

  function activeJobs() {
    return (data.jobs || []).filter(function (j) {
      return j && (j.status === "running" || j.status === "queued" || j.status === "pending");
    });
  }
  function livePending() {
    return (data.pending || []).filter(function (p) {
      return p && p.status === "pending" && !p.expired;
    });
  }
  function computerBusy() {
    var comp = data.computer || {};
    var task = comp.current_task;
    if (!comp.active || !task) return null;
    var st = String(task.status || task.task_state || "").toLowerCase();
    if (st === "success" || st === "failed" || st === "cancelled" || st === "completed" || st === "error") return null;
    return task;
  }

  /* Plain words for a job kind: the rail says what is being worked on, never
     an internal job name like "runtime.turn". */
  var KIND_WORDS = {
    "runtime.turn": "your request", "agent.chat": "a chat reply", "voice.reply": "a voice reply",
    "channel.reply": "a reply", "agent.computer": "a computer task", "mission.start": "a mission",
    "swe.develop": "a coding task", "research.deep": "research", "subagent.delegate": "a sub-agent",
    "memory.sweep": "memory cleanup", "web.crawl": "a web crawl", "agent.autonomous": "a task",
    "agent.general": "a task", "pc.monitor": "PC monitoring"
  };
  function jobWords(job) {
    var kind = String((job && job.kind) || "");
    return Object.prototype.hasOwnProperty.call(KIND_WORDS, kind) ? KIND_WORDS[kind] : "a task";
  }
  function jobText(job) {
    var p = job && job.payload;
    if (!p || typeof p !== "object") return "";
    var keys = ["text", "prompt", "task", "objective", "goal", "title", "question", "query", "message"];
    for (var i = 0; i < keys.length; i++) {
      var v = p[keys[i]];
      if (typeof v === "string" && v.trim()) return clip(v, 70);
    }
    return "";
  }
  /* The durable presence (GET /presence) outlives one tab's turn stream, so it
     still knows the goal and current step after a reload, in another tab, or
     for turns started elsewhere. Only its busy states count as work. */
  var PRESENCE_BUSY = { thinking: 1, working: 1, verifying: 1, learning: 1, waiting_approval: 1 };
  function presenceNow() {
    var body = data.presence && typeof data.presence === "object" ? data.presence.presence : null;
    if (!body || typeof body !== "object") return null;
    var state = String(body.state || "").toLowerCase();
    if (!PRESENCE_BUSY[state]) return null;
    return {
      state: state,
      goal: clip(body.active_goal || body.last_goal || "", 60),
      detail: clip(body.detail || "", 60)
    };
  }
  function stepText(detail) {
    var d = clip(detail, 60);
    if (!d) return "";
    if (d === "thinking" || d === "listening" || d === "busy" || d === "ready" || d.indexOf("focusing on ") === 0) return "";
    /* agent.py writes "working \u00b7 <tool>" (middle dot); older/other writers
       may use a hyphen or dash. A bare step marker names no tool, so it is skipped. */
    var m = /^working\s+[-\u2014\u2013\u00b7]\s+(.+)$/.exec(d);
    if (m) {
      var what = clip(m[1], 40);
      if (what === "step started" || what === "tools expanded") return "";
      return "using " + what;
    }
    return d;
  }

  /* ------------------------------------------------------------ painting */

  function paintNow() {
    var pill = $("liveState");
    var doing = $("liveDoing");
    var facts = $("liveFacts");
    if (!pill || !doing || !facts) return;
    var jobs = activeJobs();
    var waiting = livePending().length;
    var comp = data.computer || {};
    var task = computerBusy();
    var br = data.browser || {};
    var turn = data.turn || { active: false, doing: "", goal: "" };
    var pres = presenceNow();
    var mon = comp.monitor && comp.monitor.active ? comp.monitor : null;
    var monText = mon && mon.last_observation && mon.last_observation.text ? String(mon.last_observation.text) : "";
    var running = jobs.filter(function (j) { return j.status === "running"; })[0] || null;
    var job = running || jobs[0] || null;
    /* The task in the person's own words: this tab's turn, else the running
       job's payload, else what durable presence remembers. */
    var goalText = clip((turn.active && turn.goal) || (running && jobText(running)) || (pres && pres.goal) || "", 64);
    var step = pres ? stepText(pres.detail) : "";
    var presenceOnly = !!(pres && pres.state !== "waiting_approval" && (pres.goal || step));

    var line = "";
    if (turn.active && turn.doing) line = goalText ? "working on " + goalText + " - " + turn.doing : turn.doing;
    else if (job) line = running
      ? "working on " + (goalText || jobWords(running)) + (step ? " - " + step : "")
      : "queued: " + (goalText || jobWords(job));
    else if (task) line = "using the computer: " + clip(task.task || "a task", 70);
    else if (br.open && br.busy) line = "browsing: " + clip(br.title || br.url || "a page", 70);
    else if (br.open) line = "browser open: " + clip(br.title || br.url || "a page", 70);
    else if (waiting) line = "waiting for your approval";
    else if (presenceOnly) line = "working on " + (pres.goal || "your request") + (step ? " - " + step : "");
    else if (mon) line = "watching your PC" + (monText ? ": " + clip(monText, 70) : "");
    else line = "Nothing running. Ask below and it shows up here.";

    var busy = (turn.active && !!turn.doing) || jobs.length > 0 || !!task || (!!br.open && !!br.busy) || presenceOnly;
    var state = busy ? "working" : (waiting ? "waiting" : (mon ? "watching" : "idle"));
    pill.setAttribute("data-state", state);
    pill.textContent = state;
    doing.textContent = line;

    var list = [];
    if (jobs.length) {
      var words = [];
      jobs.forEach(function (j) {
        var w = jobText(j) || jobWords(j);
        if (words.indexOf(w) < 0) words.push(w);
      });
      list.push(jobs.length + " active job" + (jobs.length === 1 ? "" : "s") + " - " + words.slice(0, 2).join("; "));
    }
    if (step && (running || presenceOnly)) list.push("Step: " + step);
    if (task) list.push("Computer: " + clip(task.task || "a task", 50) + " (" + Math.round(Number(task.progress || 0)) + "%)");
    else if (comp.halted) list.push("Computer: halted");
    if (br.open) list.push("Browser: " + clip(br.title || br.url || "a page", 60) + (br.busy ? " (working)" : ""));
    if (waiting) list.push(waiting + " approval" + (waiting === 1 ? "" : "s") + " waiting for you");
    if (mon) list.push("Monitoring: " + (monText ? clip(monText, 60) : "watching your PC"));
    if (!list.length) list.push("Queue idle - computer free - browser closed");
    clear(facts);
    list.forEach(function (text) {
      var li = document.createElement("li");
      li.textContent = text;
      facts.appendChild(li);
    });

    /* The Room chat (companion.js) mirrors the line and the background
       facts inside the thread. Optional listener; a failure there never
       touches the rail. */
    if (nowListener) {
      try {
        nowListener({
          state: state, line: line, busy: busy, waiting: waiting, jobs: jobs.length, goal: goalText,
          task: !!task, browser: { open: !!br.open, busy: !!br.busy }, monitor: !!mon,
          turn: { active: !!turn.active, doing: String(turn.doing || "") }
        });
      } catch (e) { /* a chat listener never breaks the rail */ }
    }
  }

  function approvalRow(p) {
    var args = p.args_redacted && typeof p.args_redacted === "object" ? p.args_redacted : {};
    var bits = [];
    Object.keys(args).slice(0, 3).forEach(function (k) {
      var v = args[k];
      if (v === null || v === "" || typeof v === "object") return;
      bits.push(k + ": " + clip(v, 40));
    });
    return {
      main: String(p.title || ("Approve " + (p.tool || "an action"))),
      sub: clip(p.summary || bits.join(" - ") || String(p.tool || ""), 110)
    };
  }

  /* One click from the rail: the same bounded 30-minute, one-use approval the
     inline card sends, so the person never has to go to the Control room just
     to answer a waiting request. */
  function resolveApproval(id, decision, onDone) {
    var payload = {
      id: id, decision: decision,
      ttl_minutes: decision === "approve" ? 30 : null,
      max_uses: decision === "approve" ? 1 : null,
      retry: decision === "approve"
    };
    return fetch("/permissions/pending/resolve", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(function (body) {
      onDone(body || {});
      return body;
    }).catch(function (err) {
      onDone({ success: false, error: (err && err.message) || "request failed" });
    });
  }

  function paintWait() {
    var card = $("liveWait");
    var count = $("liveWaitCount");
    var listEl = $("liveWaitList");
    if (!card || !count || !listEl) return;
    var pending = livePending();
    card.hidden = pending.length === 0;
    count.textContent = String(pending.length);
    clear(listEl);
    pending.slice(0, 4).forEach(function (p) {
      var row = approvalRow(p);
      var li = document.createElement("li");
      li.className = "live-row live-wait-row";
      li.appendChild(span("live-row-main", row.main));
      if (row.sub) li.appendChild(span("live-row-sub", row.sub));
      var acts = document.createElement("div");
      acts.className = "live-wait-actions";
      var yes = document.createElement("button");
      yes.type = "button";
      yes.className = "live-btn live-btn-approve";
      yes.textContent = "Approve";
      yes.setAttribute("aria-label", "Approve once: " + row.main);
      var no = document.createElement("button");
      no.type = "button";
      no.className = "live-btn";
      no.textContent = "Deny";
      no.setAttribute("aria-label", "Deny: " + row.main);
      var note = document.createElement("span");
      note.className = "live-row-sub live-wait-note";
      function send(decision, label) {
        yes.disabled = true;
        no.disabled = true;
        note.textContent = decision === "approve" ? "approving..." : "denying...";
        resolveApproval(String(p.id), decision, function (body) {
          if (body && body.success === false) {
            note.textContent = clip(body.error || (decision + " failed"), 120);
            yes.disabled = false;
            no.disabled = false;
            return;
          }
          var retryBad = decision === "approve" && body && body.retry && body.retry.success === false;
          note.textContent = retryBad ? (label + " - the action did not run") : label;
          refresh();
        });
      }
      yes.addEventListener("click", function () { send("approve", "approved once"); });
      no.addEventListener("click", function () { send("deny", "denied"); });
      acts.appendChild(yes);
      acts.appendChild(no);
      li.appendChild(acts);
      li.appendChild(note);
      listEl.appendChild(li);
    });
  }

  /* "On your PC": what the desktop agent is doing right now, read from the
     same /computer/status the Computer tab uses. Plain text only - the rail
     adds no extra tab stop. */
  function paintPc() {
    var pill = $("livePcState");
    var line = $("livePcLine");
    var facts = $("livePcFacts");
    if (!pill || !line || !facts) return;
    var comp = data.computer;
    if (!comp || typeof comp !== "object") {
      pill.setAttribute("data-state", "idle");
      pill.textContent = "checking";
      line.textContent = "Checking what is on the PC.";
      clear(facts);
      facts.hidden = true;
      return;
    }
    var task = comp.current_task;
    var busy = computerBusy();
    var stats = comp.task_stats || comp.stats || {};
    var mon = comp.monitor && comp.monitor.active ? comp.monitor : null;
    var state = comp.halted ? "stopped" : (busy ? "working" : (mon ? "watching" : (comp.active ? "ready" : "idle")));
    pill.setAttribute("data-state", state);
    pill.textContent = comp.halted ? "halted" : state;
    if (comp.halted) {
      line.textContent = "Stopped" + (comp.halt_reason ? ": " + clip(comp.halt_reason, 80) : " - nothing runs on the PC until you release it.");
    } else if (task) {
      var progress = Math.round(Number(task.progress || 0));
      line.textContent = (busy ? "Using the computer: " : "Last task: ") + clip(task.task || "a task", 70) + " (" + progress + "%)";
    } else if (comp.active === false) {
      line.textContent = "The computer is not available right now.";
    } else {
      line.textContent = "The PC is free. Nothing is running on it.";
    }
    var rows = [];
    if (Number(stats.running)) rows.push(Number(stats.running) + " running");
    if (Number(stats.total)) rows.push(Number(stats.total) + " task" + (Number(stats.total) === 1 ? "" : "s") + " recorded");
    else rows.push("No tasks recorded yet");
    if (Number(stats.failed)) rows.push(Number(stats.failed) + " failed");
    if (mon) {
      var mons = mon.last_observation && mon.last_observation.text;
      rows.push("Monitoring: " + (mons ? clip(mons, 60) : "watching your PC"));
    }
    clear(facts);
    rows.forEach(function (text) {
      var li = document.createElement("li");
      li.textContent = text;
      facts.appendChild(li);
    });
    facts.hidden = rows.length === 0;
  }

  function paintGoals() {
    var count = $("liveGoalCount");
    var listEl = $("liveGoalList");
    var empty = $("liveGoalEmpty");
    if (!count || !listEl || !empty) return;
    var goals = data.goals || {};
    var missions = Array.isArray(goals.missions) ? goals.missions : [];
    var open = Number(goals.active || 0);
    count.textContent = open > 0 ? open + " open" : (missions.length ? "none open" : "0");
    clear(listEl);
    missions.slice(0, 4).forEach(function (m) {
      var li = document.createElement("li");
      li.className = "live-row";
      var state = String(m.state || "");
      li.appendChild(span("live-row-main", clip(m.goal || m.mission_id || "mission", 80)));
      var sub = state + (Number(m.progress_pct) ? " - " + Math.round(Number(m.progress_pct)) + "%" : "");
      if (m.blocker_reason) sub += " - " + clip(m.blocker_reason, 50);
      li.appendChild(span("live-row-sub", sub));
      li.setAttribute("data-state", state);
      listEl.appendChild(li);
    });
    empty.hidden = missions.length > 0;
  }

  function feedKey(item, index) {
    return String(item && (item._k || item.id || ("i:" + index + ":" + (item.ts || "") + ":" + (item.label || "") + ":" + (item.text || ""))));
  }
  function feedRow(item, key) {
    var li = document.createElement("li");
    li.className = "live-feed-row";
    li.setAttribute("data-feed-key", key);
    li.appendChild(span("live-feed-time", timeOf(item.ts)));
    li.appendChild(span("live-feed-tag", item.label || "event"));
    li.appendChild(span("live-feed-text", item.text || ""));
    return li;
  }
  /* Incremental feed paint: rows are keyed by event id (or a local sequence
     for client notes), so an incoming event prepends ONE row and trims the
     tail instead of rebuilding every row on every frame (which reset text
     selection and forced the whole list to lay out again). A DOM without
     insertBefore/nextSibling falls back to a clean rebuild. */
  function paintFeed() {
    var listEl = $("liveFeed");
    var empty = $("liveFeedEmpty");
    if (!listEl || !empty) return;
    var items = data.feed.slice(0, MAX_FEED);
    var canPatch = typeof listEl.insertBefore === "function";
    if (!canPatch) {
      clear(listEl);
      items.forEach(function (item, index) {
        listEl.appendChild(feedRow(item, feedKey(item, index)));
      });
      empty.hidden = data.feed.length > 0;
      return;
    }
    var existing = {};
    var current = [];
    for (var c = listEl.firstChild; c; c = c.nextSibling) {
      var ck = c.getAttribute ? c.getAttribute("data-feed-key") : null;
      if (ck) { existing[ck] = c; current.push(c); }
    }
    var wanted = {};
    var i;
    for (i = 0; i < items.length; i += 1) wanted[feedKey(items[i], i)] = 1;
    for (i = 0; i < current.length; i += 1) {
      var oldKey = current[i].getAttribute ? current[i].getAttribute("data-feed-key") : null;
      if (!oldKey || !wanted[oldKey]) listEl.removeChild(current[i]);
    }
    // Walk oldest to newest, hanging each unseen row in front of its successor
    // so the visible order stays newest-first without touching existing rows.
    var anchor = null;
    for (i = items.length - 1; i >= 0; i -= 1) {
      var key = feedKey(items[i], i);
      var row = existing[key];
      if (row) {
        anchor = row;
      } else {
        var fresh = feedRow(items[i], key);
        if (anchor) listEl.insertBefore(fresh, anchor);
        else listEl.appendChild(fresh);
        anchor = fresh;
      }
    }
    empty.hidden = data.feed.length > 0;
  }

  function paintBrowser() {
    var pill = $("liveBrowserState");
    var line = $("liveBrowserLine");
    if (!pill || !line) return;
    var br = data.browser || {};
    var state = br.open ? (br.busy ? "working" : "open") : "closed";
    pill.setAttribute("data-state", state);
    pill.textContent = state;
    if (br.open) {
      var title = clip(br.title || "", 60);
      var url = clip(br.url || "", 60);
      line.textContent = title && url && title !== url ? title + " - " + url : (title || url || "A page is open");
    } else {
      line.textContent = br.available === false ? "Playwright is not installed on this machine." : "Rover has not opened a page.";
    }
  }

  function paintLink() {
    var pill = $("liveLink");
    if (!pill) return;
    pill.setAttribute("data-state", linked ? "linked" : "offline");
    /* One honest phrase for the one connection: connecting before the first
       open, live once the socket is open, offline - retrying after a drop. */
    pill.textContent = linked ? "live" : (everLinked ? "offline - retrying" : "connecting");
  }

  function paint() {
    paintNow();
    paintWait();
    paintPc();
    paintGoals();
    paintBrowser();
    paintLink();
  }

  /* ------------------------------------------------------------ activity */

  function describeEvent(ev) {
    var d = ev.data || {};
    var t = String(ev.type || "");
    if (t === "harness.call_prepared") {
      return { label: "model", text: clip(d.model || "call", 40) + (d.session_id ? " - " + clip(d.session_id, 30) : "") };
    }
    if (t === "session_started") return { label: "turn", text: "started" + (d.session_id ? " - " + clip(d.session_id, 30) : "") };
    if (t === "agent_response") return { label: "answer", text: clip(d.text || d.response || "", 90) || "ready" };
    if (t === "session_finished") return { label: "turn", text: "finished" };
    if (t === "session_failed") return { label: "turn", text: "failed" + (d.error ? ": " + clip(d.error, 70) : "") };
    if (t === "speech_ready") return { label: "voice", text: "reply ready" };
    if (t === "user_transcript") return { label: "you", text: clip(d.text || "", 90) };
    if (t === "browser_navigated") return { label: "browser", text: "opened " + clip(d.url || d.title || "", 90) };
    if (t === "browser_action") return { label: "browser", text: clip((d.action || "action") + " " + (d.detail || ""), 90) };
    if (t === "browser_frame" || t === "browser_state") return null;
    if (t === "presence.changed") return null;
    if (t.indexOf("avatar_") === 0) return null;
    if (t.indexOf("permission.approval.") === 0) {
      var pwhat = d.tool || (d.request && d.request.tool) || "an action";
      if (t === "permission.approval.requested") return { label: "approval", text: "needs you: " + clip(pwhat, 60) };
      if (t === "permission.approval.resolved") return { label: "approval", text: clip(pwhat, 40) + " " + clip(d.decision || "resolved", 20) };
      return { label: "approval", text: clip(pwhat + " " + (d.status || ""), 80) };
    }
    if (t === "pc_monitor") {
      if (d.event === "observation") return { label: "monitor", text: clip(d.window ? d.window + ": " + d.text : d.text, 90) };
      if (d.event === "alert") return { label: "monitor", text: clip(d.message || "alert", 90) };
      if (d.event === "suggestion") return { label: "monitor", text: "idea: " + clip(d.text || "", 80) };
      if (d.event === "started") return { label: "monitor", text: "watching your PC" };
      if (d.event === "stopped") return { label: "monitor", text: "stopped watching" };
      return { label: "monitor", text: clip(d.text || d.event || "update", 80) };
    }
    if (t === "rover_notice") return { label: "ROVER", text: clip((d.title ? d.title + " - " : "") + (d.text || ""), 90) };
    if (t.indexOf("job.") === 0) {
      var jstate = String(d.status || t.slice(4)).replace(/_/g, " ");
      return { label: "job", text: clip([jstate, d.kind || "", d.error || ""].filter(Boolean).join(" - "), 80) };
    }
    if (t.indexOf("task_") === 0) {
      var twhat = d.task_id ? clip(d.task_id, 40) : "task";
      var thow = clip(d.state || d.reason || d.error || t.slice(5).replace(/_/g, " "), 50);
      return { label: "PC", text: clip(twhat + " " + thow, 80) };
    }
    if (t === "emergency_stop" || t === "emergency_stop_released") {
      if (t === "emergency_stop_released" || d.active === false || d.halted === false) return { label: "PC", text: "stop released" };
      return { label: "PC", text: "stopped" + (d.reason ? ": " + clip(d.reason, 60) : "") };
    }
    var first = "";
    for (var k in d) {
      if (typeof d[k] === "string" && d[k]) { first = d[k]; break; }
    }
    var head = t.indexOf("_") > 0 ? t.split("_")[0] : t;
    return { label: clip(head, 12), text: clip(first, 80) || clip(t, 60) };
  }

  function pruneSeen() {
    var keep = {};
    var n = 0;
    data.feed.forEach(function (item) {
      if (item && item.id) { keep[item.id] = 1; n += 1; }
    });
    data.seen = keep;
    data.seenCount = n;
  }

  var feedSeq = 0;
  function pushFeed(item) {
    if (!item) return;
    if (!item._k) item._k = item.id ? "e:" + item.id : "l:" + (++feedSeq);
    data.feed.unshift(item);
    if (data.feed.length > MAX_FEED) data.feed.length = MAX_FEED;
  }

  function handleBrowserEvent(ev) {
    var d = ev.data || {};
    if (ev.type === "browser_state" && d && typeof d === "object" && !Array.isArray(d)) {
      data.browser = Object.assign({}, data.browser || {}, d);
      paintBrowser();
    } else if (ev.type === "browser_frame") {
      if (d.closed) {
        data.browser = Object.assign({}, data.browser || {}, { open: false, url: "", title: "", busy: false, can_back: false, can_forward: false });
        paintBrowser();
      } else if (d.url) {
        var prev = data.browser || {};
        data.browser = Object.assign({}, prev, { open: true, url: d.url, title: typeof d.title === "string" ? d.title : prev.title });
        paintBrowser();
      }
    } else if (ev.type === "browser_navigated") {
      if (d.url) {
        data.browser = Object.assign({}, data.browser || {}, { open: true, url: d.url, title: d.title || "" });
        paintBrowser();
      }
    }
  }

  function addEvent(ev) {
    if (!ev || !ev.type) return;
    var type = String(ev.type);
    var id = String(ev.id || "");
    if (id) {
      if (data.seen[id]) return;
      data.seen[id] = 1;
      data.seenCount += 1;
      if (data.seenCount > 500) pruneSeen();
    }
    if (type.indexOf("browser_") === 0) handleBrowserEvent(ev);
    if (type === "presence.changed" && ev.data && typeof ev.data === "object") {
      /* Durable presence changed: paint at once, the trailing refresh confirms. */
      data.presence = { presence: ev.data };
      paintNow();
    }
    var item = describeEvent(ev);
    if (item) {
      item.ts = ev.ts || "";
      item.id = id;
      pushFeed(item);
      paintFeed();
    }
    if (type.indexOf("browser_") !== 0 && type.indexOf("avatar_") !== 0 && type !== "speech_ready") {
      refresh();
    } else if (type === "browser_state" || type === "browser_frame") {
      /* the NOW card mentions the browser too, but the event already updated it */
      paintNow();
    }
  }

  /* ------------------------------------------------------------- refresh */

  function refresh() {
    if (refreshing) { dirty = true; return; }
    refreshing = true;
    Promise.all([
      getJSON("/jobs"),
      getJSON("/permissions/pending"),
      getJSON("/missions/summary?limit=4"),
      getJSON("/computer/status"),
      getJSON("/browser/status"),
      getJSON("/presence")
    ]).then(function (res) {
      var jobs = res[0], pending = res[1], goals = res[2], computer = res[3], browser = res[4], presence = res[5];
      if (jobs && Array.isArray(jobs.jobs)) { data.jobs = jobs.jobs; data.queue = jobs.queue || data.queue; }
      if (pending && Array.isArray(pending.pending)) data.pending = pending.pending;
      if (goals && Array.isArray(goals.missions)) data.goals = goals;
      if (computer && typeof computer === "object" && !Array.isArray(computer)) data.computer = computer;
      if (browser && typeof browser === "object" && !Array.isArray(browser)) data.browser = Object.assign({}, data.browser || {}, browser);
      if (presence && typeof presence === "object" && presence.presence && typeof presence.presence === "object") data.presence = presence;
      paint();
    }).then(function () {
      refreshing = false;
      if (dirty) { dirty = false; refresh(); }
    });
  }

  function loadActivity() {
    return getJSON("/events/recent?limit=40").then(function (body) {
      var events = body && Array.isArray(body.events) ? body.events : [];
      events.slice().reverse().forEach(addEvent);
    });
  }

  /* ---------------------------------------------------------------- notes */

  /* Called by companion.js for things that happen inside a turn (the stream
     there is the Room's own, not the dashboard bus). Guarded by the caller. */
  function note(type, text) {
    var value = clip(text, 90);
    var kind = String(type || "note");
    if (kind === "turn_start") {
      data.turn = { active: true, doing: "thinking", goal: value };
      pushFeed({ ts: nowIso(), label: "you", text: value });
      paintFeed();
    } else if (kind === "tool") {
      data.turn.active = true;
      data.turn.doing = "using " + (value || "a tool");
      pushFeed({ ts: nowIso(), label: "tool", text: value || "a tool" });
      paintFeed();
    } else if (kind === "plan") {
      data.turn.active = true;
      data.turn.doing = "planning - " + (value || "a plan");
      pushFeed({ ts: nowIso(), label: "plan", text: value || "a plan" });
      paintFeed();
    } else if (kind === "step") {
      data.turn.active = true;
      data.turn.doing = "step " + value;
    } else if (kind === "approval") {
      data.turn = { active: false, doing: "", goal: "" };
      pushFeed({ ts: nowIso(), label: "approval", text: value || "waiting for you" });
      paintFeed();
      refresh();
    } else if (kind === "answer") {
      data.turn.active = true;
      data.turn.doing = "writing the answer";
    } else if (kind === "turn_end") {
      data.turn = { active: false, doing: "", goal: "" };
      pushFeed({ ts: nowIso(), label: "turn", text: value || "finished" });
      paintFeed();
      refresh();
    } else if (value) {
      pushFeed({ ts: nowIso(), label: clip(kind, 12), text: value });
      paintFeed();
    }
    paintNow();
  }

  /* ----------------------------------------------------------------- WS */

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
    }, 2500);
  }
  function connect() {
    if (!("WebSocket" in window)) return;
    var target = wsTarget();
    if (ws && (ws.readyState === 0 || ws.readyState === 1) && wsUrl === target) return;
    try { ws = new WebSocket(target); } catch (e) { scheduleReconnect(); return; }
    wsUrl = target;
    ws.onopen = function () {
      linked = true;
      everLinked = true;
      paintLink();
      refresh();
    };
    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (!msg || typeof msg !== "object") return;
      if (msg.kind === "snapshot" && Array.isArray(msg.events)) {
        msg.events.slice().reverse().forEach(addEvent);
        return;
      }
      if (msg.kind === "ping") return;
      if (msg.type) addEvent(msg);
    };
    ws.onclose = function () {
      ws = null;
      linked = false;
      paintLink();
      scheduleReconnect();
    };
    ws.onerror = function () { /* onclose follows */ };
  }

  /* --------------------------------------------- embedded browser height */

  function wireFrame() {
    window.addEventListener("message", function (e) {
      if (e.origin !== location.origin) return;
      var d = e.data;
      if (!d || d.type !== "rover-browse-height") return;
      var frame = $("liveBrowseFrame");
      if (!frame) return;
      var h = Number(d.height) || 0;
      if (h > 0) frame.style.height = Math.max(96, Math.min(560, Math.ceil(h))) + "px";
    });
  }

  function boot() {
    if (!$("liveRail")) return;
    wireFrame();
    paint();
    paintFeed();
    refresh();
    loadActivity();
    connect();
  }

  /* Called once by the Room chat to hear what the rail heard: the same
     information, for the line inside the thread. */
  function onNow(fn) {
    nowListener = typeof fn === "function" ? fn : null;
  }

  window.RoverLive = { note: note, refresh: refresh };
  window.RoverLive.onNow = onNow;
  window.RoverLive.resolve = resolveApproval;

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
