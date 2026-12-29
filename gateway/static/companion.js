/* ROVER — the room's only client.
 *
 * One character, one line, one quiet door to the panels. It streams the
 * canonical run bus (POST /stream/command), so what appears is what the gateway
 * really produced — including the honest failure when nothing can answer, and
 * the stored answer when the stream itself dies (the job result outlives the
 * socket).
 *
 * There is deliberately no polling in this file: the room asks for one thing on
 * load and then only answers what the person types. */
(function () {
  "use strict";

  /* Every destination the product had before the room existed. The palette is
     built from this list, so a deep surface can never become unreachable. The
     first row is the control room itself - one pick, no tab detour. The
     Diagnostics panel deliberately does not list them: it answers what the
     room can do here, and hands developer telemetry to one disclosure. */
  var SECTIONS = [
    { href: "/control", name: "Control room", note: "every screen in one place" },
    { tab: "overview", name: "Home", note: "what it is doing right now" },
    { tab: "jobs", name: "Running now", note: "every run and its result" },
    { tab: "missions", name: "Goals", note: "goals it works through in steps" },
    { tab: "approvals", name: "Waiting for you", note: "requests waiting for your yes" },
    { tab: "safety", name: "Safety", note: "the stop, and what it will never do" },
    { tab: "safety", name: "Undo history", note: "put the last change back", anchor: "undoJournal" },
    { tab: "capabilities", name: "What it can do", note: "what it can and cannot do" },
    { tab: "memory", name: "Memory", note: "what it remembers" },
    { tab: "presence", name: "Who Rover is", note: "the companion on your desktop" },
    { tab: "computer", name: "Your computer", note: "what it can see and click" },
    { tab: "agents", name: "Helpers", note: "helpers working in parallel" },
    { tab: "systems", name: "Diagnostics", note: "the full checkup screen" }
  ];

  var name = "Rover";
  var modelInfo = {};
  var modelLabel = "";
  /* The footer says one thing: whether the turn stayed on this machine. The
     exact model and the full routing reason stay in the hover and in Systems. */
  var modelRef = "";
  var privacyFull = "";
  var busy = false;
  var jobId = "";
  var abort = null;
  var sessionId = "";
  var lastSaid = "";
  var paletteActive = 0;
  /* The first contact answer is built by the product, not asked of the model.
     It may only replace the model on the first turn of a session whose
     conversation the room has actually read, so a reload with history never
     turns a real question into a brochure. */
  var restored = false;
  var restoreSeq = 0;
  var hadTurns = false;

  /* The gateway token, when the person set one. Same convention as the Control
     Room, so the room keeps working on a locked gateway. */
  var token = "";
  try {
    token = new URLSearchParams(location.search).get("token") || localStorage.getItem("rover_gateway_token") || "";
    if (token) localStorage.setItem("rover_gateway_token", token);
    sessionId = localStorage.getItem("rover_room_session") || "";
    if (!sessionId) {
      sessionId = "room_" + Math.random().toString(36).slice(2, 12);
      localStorage.setItem("rover_room_session", sessionId);
    }
  } catch (e) { /* private mode: no continuity, the room still answers */ }

  function $(sel) { return document.querySelector(sel); }

  function headers(extra) {
    var h = extra || {};
    if (token) h["X-Rover-Token"] = token;
    return h;
  }

  /* The live rail (room-live.js) hears what happens inside a turn here: the
     room's own SSE stream is not on the dashboard event bus. Guarded, because
     the rail is an optional view (and is not loaded in the JS test sandboxes). */
  function live(type, text) {
    try {
      if (window.RoverLive && typeof window.RoverLive.note === "function") {
        window.RoverLive.note(type, String(text == null ? "" : text));
      }
    } catch (e) { /* a failure in the rail never touches the turn */ }
  }

  function mood(next) {
    var being = $("#being");
    if (being) being.setAttribute("data-mood", next);
  }

  /* A reasoning model streams its scratchpad as tokens. The room shows the
     answer, so anything inside a think block is dropped before it renders —
     including the zero-width markers some runtimes put in the tag. */
  function plain(text) {
    return String(text || "")
      .replace(/<\u200b?think[^>]*>/gi, "\u0000")
      .replace(/<\/\u200b?think>/gi, "\u0001")
      .split("\u0000").map(function (chunk, i) {
        if (i === 0) return chunk;
        var close = chunk.indexOf("\u0001");
        return close === -1 ? "" : chunk.slice(close + 1);
      }).join("")
      .replace(/\u0000|\u0001/g, "")
      .trim();
  }

  /* ---------------------------------------------------------------- the line */

  function setBusy(on) {
    busy = on;
    document.body.setAttribute("data-busy", on ? "true" : "false");
    var go = $("#go");
    go.dataset.mode = on ? "stop" : "send";
    go.textContent = on ? "Stop" : "Send";
    go.setAttribute("aria-label", on ? "Stop this turn" : "Send your message");
    mood(on ? "busy" : "idle");
    if (!on) { jobId = ""; abort = null; }
  }

  function under(text, tone) {
    var el = $("#under");
    if (!el) return;
    el.textContent = text || "";
    if (tone) el.setAttribute("data-tone", tone);
    else el.removeAttribute("data-tone");
  }

  function saidCount() {
    return document.querySelectorAll("#thread .exchange").length;
  }

  function markSaid() {
    document.body.setAttribute("data-said", saidCount() > 0 ? "true" : "false");
  }

  /* Whether the view follows new output. Scrolling up to read older messages
     turns it off, so streaming text, tool activity and an approval card never
     pull the thread back down; returning to the bottom (or sending a new
     line) turns it on again. */
  var follow = true;

  function nearBottom() {
    var stage = $("#stage");
    return stage.scrollHeight - stage.scrollTop - stage.clientHeight < 90;
  }

  function toBottom(wasPinned) {
    var stage = $("#stage");
    if (wasPinned) stage.scrollTop = stage.scrollHeight;
  }

  /* After every chunk of output: keep the newest line in view only while the
     person has not scrolled up. */
  function keepPinned() {
    toBottom(follow);
  }

  function exchange(saidText, runId) {
    var hello = $("#thread .hello");
    if (hello) hello.remove();
    var row = document.createElement("section");
    row.className = "exchange";
    var said = document.createElement("p");
    said.className = "said";
    said.textContent = saidText;
    var reply = document.createElement("div");
    reply.className = "reply";
    reply.dataset.streaming = "true";
    /* what Rover is doing on this turn, between your line and the answer:
       filled by doingBegin/doingEvent, hidden until the turn has something
       to show and folded away after a plain answer */
    var doing = document.createElement("div");
    doing.className = "doing";
    doing.hidden = true;
    row.appendChild(said);
    row.appendChild(doing);
    row.appendChild(reply);
    if (validRunId(runId)) {
      row.dataset.runId = runId;
      drawVerdict(row);
    }
    $("#thread").appendChild(row);
    markSaid();
    follow = true;
    toBottom(true);
    return { row: row, reply: reply };
  }

  /* ------------------------------------------------------ reply formatting */

  /* Models answer in Markdown. This renders the common shapes - headings,
     emphasis, lists, quotes, fenced code, inline code, links, rules - as real
     elements. Every piece of model text goes through textContent/createTextNode,
     so a reply can never inject markup or script into the room. Quiet and error
     lines are app-written plain sentences and keep their exact text. */
  var MD_HTTP = /^https?:\/\//i;
  var MD_ESCAPABLE = /[\\`*_{}\[\]()#+\-.!~|>]/;

  function mdInline(host, text) {
    var s = String(text || "");
    var i = 0;
    var buf = "";
    function flush() {
      if (buf) { host.appendChild(document.createTextNode(buf)); buf = ""; }
    }
    function wordChar(ch) { return /[A-Za-z0-9]/.test(ch || ""); }
    while (i < s.length) {
      var ch = s.charAt(i);
      if (ch === "\\" && i + 1 < s.length && MD_ESCAPABLE.test(s.charAt(i + 1))) {
        buf += s.charAt(i + 1); i += 2; continue;
      }
      if (ch === "`") {
        var endTick = s.indexOf("`", i + 1);
        if (endTick > i + 1) {
          flush();
          var code = document.createElement("code");
          code.className = "md-code";
          code.textContent = s.slice(i + 1, endTick);
          host.appendChild(code);
          i = endTick + 1; continue;
        }
      }
      if ((ch === "*" || ch === "_") && s.charAt(i + 1) === ch) {
        var mark = ch + ch;
        var closeMark = s.indexOf(mark, i + 2);
        if (closeMark > i + 2 && !/\s/.test(s.charAt(i + 2))) {
          flush();
          var strong = document.createElement("strong");
          mdInline(strong, s.slice(i + 2, closeMark));
          host.appendChild(strong);
          i = closeMark + 2; continue;
        }
      }
      if (ch === "~" && s.charAt(i + 1) === "~") {
        var closeDel = s.indexOf("~~", i + 2);
        if (closeDel > i + 2) {
          flush();
          var del = document.createElement("del");
          mdInline(del, s.slice(i + 2, closeDel));
          host.appendChild(del);
          i = closeDel + 2; continue;
        }
      }
      if (ch === "*" || ch === "_") {
        var prev = i > 0 ? s.charAt(i - 1) : "";
        var next = s.charAt(i + 1);
        var opener = next && !/\s/.test(next) && (ch === "*" || !wordChar(prev));
        if (opener) {
          var closeEm = -1;
          for (var j = i + 1; j < s.length; j++) {
            if (s.charAt(j) !== ch) continue;
            var after = s.charAt(j + 1);
            if (/\s/.test(s.charAt(j - 1))) continue;
            if (ch === "_" && wordChar(after)) continue;
            closeEm = j; break;
          }
          if (closeEm > i + 1) {
            flush();
            var em = document.createElement("em");
            mdInline(em, s.slice(i + 1, closeEm));
            host.appendChild(em);
            i = closeEm + 1; continue;
          }
        }
      }
      if (ch === "[") {
        var link = /^\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(s.slice(i));
        if (link && MD_HTTP.test(link[2])) {
          flush();
          var a = document.createElement("a");
          a.href = link[2];
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          mdInline(a, link[1]);
          host.appendChild(a);
          i += link[0].length; continue;
        }
      }
      if ((ch === "h" || ch === "H") && MD_HTTP.test(s.slice(i)) && !wordChar(i > 0 ? s.charAt(i - 1) : "")) {
        var urlMatch = /^https?:\/\/[^\s<>()]+/i.exec(s.slice(i));
        if (urlMatch) {
          var url = urlMatch[0].replace(/[.,;:!?]+$/, "");
          if (url.length > 8) {
            flush();
            var ua = document.createElement("a");
            ua.href = url;
            ua.target = "_blank";
            ua.rel = "noopener noreferrer";
            ua.textContent = url;
            host.appendChild(ua);
            i += url.length; continue;
          }
        }
      }
      buf += ch; i++;
    }
    flush();
  }

  /* GitHub-style pipe tables: a header row with |, a delimiter row whose
     cells are :?-+:?, then body rows. Cells split on unescaped | outside
     inline code; every cell's text still goes through mdInline/textContent. */
  function mdSplitRow(line) {
    var s = String(line || "").trim();
    if (s.charAt(0) === "|") s = s.slice(1);
    if (s.length && s.charAt(s.length - 1) === "|" && s.charAt(s.length - 2) !== "\\") s = s.slice(0, -1);
    var cells = [];
    var cur = "";
    var code = false;
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (ch === "\\" && s.charAt(i + 1) === "|") { cur += "|"; i++; continue; }
      if (ch === "`") { code = !code; cur += ch; continue; }
      if (ch === "|" && !code) { cells.push(cur.trim()); cur = ""; continue; }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  function mdTableAlign(line) {
    if (!line || line.indexOf("-") === -1 || line.indexOf("|") === -1) return null;
    if (!/^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*$/.test(line)) return null;
    return mdSplitRow(line).map(function (cell) {
      var left = cell.charAt(0) === ":";
      var right = cell.charAt(cell.length - 1) === ":";
      return left && right ? "center" : (right ? "right" : (left ? "left" : ""));
    });
  }

  function mdStartsTable(lines, at) {
    if (at + 1 >= lines.length || lines[at].indexOf("|") === -1) return null;
    var align = mdTableAlign(lines[at + 1]);
    if (!align) return null;
    return mdSplitRow(lines[at]).length === align.length ? align : null;
  }

  var MD_FENCE = /^\s*(```|~~~)/;
  var MD_HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  var MD_RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
  var MD_QUOTE = /^\s{0,3}>\s?/;
  var MD_ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
  function mdBlockStart(line) {
    return MD_FENCE.test(line) || MD_HEADING.test(line) || MD_RULE.test(line) ||
      MD_QUOTE.test(line) || MD_ITEM.test(line);
  }

  function mdTable(frag, lines, start, align) {
    var headers = mdSplitRow(lines[start]);
    var table = document.createElement("table");
    table.className = "md-table";
    var thead = document.createElement("thead");
    var htr = document.createElement("tr");
    for (var h = 0; h < headers.length; h++) {
      var th = document.createElement("th");
      if (align[h]) th.style.textAlign = align[h];
      mdInline(th, headers[h]);
      htr.appendChild(th);
    }
    thead.appendChild(htr);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    var i = start + 2;
    while (i < lines.length) {
      var row = lines[i];
      if (/^\s*$/.test(row) || row.indexOf("|") === -1) break;
      if (mdBlockStart(row)) break;
      var cells = mdSplitRow(row);
      var tr = document.createElement("tr");
      for (var c = 0; c < headers.length; c++) {
        var td = document.createElement("td");
        if (align[c]) td.style.textAlign = align[c];
        mdInline(td, cells[c] || "");
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
      i++;
    }
    table.appendChild(tbody);
    var wrap = document.createElement("div");
    wrap.className = "md-table-wrap";
    wrap.appendChild(table);
    frag.appendChild(wrap);
    return i;
  }

  function mdBlocks(text) {
    var frag = document.createDocumentFragment();
    var lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    var i = 0;
    var FENCE = MD_FENCE;
    var HEADING = MD_HEADING;
    var RULE = MD_RULE;
    var QUOTE = MD_QUOTE;
    var ITEM = MD_ITEM;
    function isBlockStart(line) {
      return mdBlockStart(line);
    }
    while (i < lines.length) {
      var line = lines[i];
      if (/^\s*$/.test(line)) { i++; continue; }
      var fence = FENCE.exec(line);
      if (fence) {
        var lang = line.replace(/^\s*(```|~~~)\s*/, "").trim().split(/\s+/)[0] || "";
        var closer = fence[1];
        i++;
        var codeLines = [];
        while (i < lines.length && lines[i].indexOf(closer) === -1) { codeLines.push(lines[i]); i++; }
        if (i < lines.length) i++;
        var pre = document.createElement("pre");
        var codeEl = document.createElement("code");
        if (lang) codeEl.setAttribute("data-lang", lang.slice(0, 24));
        codeEl.textContent = codeLines.join("\n");
        pre.appendChild(codeEl);
        frag.appendChild(pre);
        continue;
      }
      var heading = HEADING.exec(line);
      if (heading) {
        var level = heading[1].length;
        var hd = document.createElement("div");
        hd.className = "md-h md-h" + level;
        hd.setAttribute("role", "heading");
        hd.setAttribute("aria-level", String(Math.min(level + 2, 6)));
        mdInline(hd, heading[2]);
        frag.appendChild(hd);
        i++; continue;
      }
      if (RULE.test(line)) {
        frag.appendChild(document.createElement("hr"));
        i++; continue;
      }
      if (QUOTE.test(line)) {
        var quoted = [];
        while (i < lines.length && QUOTE.test(lines[i])) {
          quoted.push(lines[i].replace(QUOTE, "")); i++;
        }
        var bq = document.createElement("blockquote");
        bq.appendChild(mdBlocks(quoted.join("\n")));
        frag.appendChild(bq);
        continue;
      }
      var align = mdStartsTable(lines, i);
      if (align) {
        i = mdTable(frag, lines, i, align);
        continue;
      }
      var item = ITEM.exec(line);
      if (item) {
        var stack = [];
        while (i < lines.length) {
          var m = ITEM.exec(lines[i]);
          if (!m) break;
          var indent = m[1].replace(/\t/g, "    ").length;
          var ordered = /\d/.test(m[2]);
          var listTag = ordered ? "ol" : "ul";
          var top = stack.length ? stack[stack.length - 1] : null;
          if (!top) {
            var first = document.createElement(listTag);
            if (ordered) {
              var startsAt = parseInt(m[2], 10);
              if (startsAt > 1) first.setAttribute("start", String(startsAt));
            }
            frag.appendChild(first);
            stack.push({ indent: indent, el: first, tag: listTag });
          } else if (indent > top.indent) {
            var nested = document.createElement(listTag);
            if (top.last) top.last.appendChild(nested);
            stack.push({ indent: indent, el: nested, tag: listTag });
          } else {
            while (stack.length > 1 && indent < stack[stack.length - 1].indent) stack.pop();
            top = stack[stack.length - 1];
            if (top.tag !== listTag) {
              var switched = document.createElement(listTag);
              if (top.el.parentNode) top.el.parentNode.insertBefore(switched, top.el.nextSibling);
              else frag.appendChild(switched);
              stack[stack.length - 1] = { indent: indent, el: switched, tag: listTag };
            }
          }
          top = stack[stack.length - 1];
          var li = document.createElement("li");
          mdInline(li, m[3]);
          top.el.appendChild(li);
          top.last = li;
          i++;
          /* Indented continuation lines belong to the item they follow. */
          while (i < lines.length && /^\s+\S/.test(lines[i]) && !isBlockStart(lines[i])) {
            li.appendChild(document.createTextNode(" "));
            mdInline(li, lines[i].trim());
            i++;
          }
        }
        continue;
      }
      var para = [line];
      i++;
      while (i < lines.length && !/^\s*$/.test(lines[i]) && !isBlockStart(lines[i]) && !mdStartsTable(lines, i)) {
        para.push(lines[i]); i++;
      }
      var p = document.createElement("p");
      for (var k = 0; k < para.length; k++) {
        if (k) p.appendChild(document.createElement("br"));
        mdInline(p, para[k]);
      }
      frag.appendChild(p);
    }
    return frag;
  }

  function renderMarkdown(host, text) {
    host.textContent = "";
    var body = String(text || "");
    if (!body) return;
    host.appendChild(mdBlocks(body));
  }

  function answer(reply, text, tone) {
    var split = splitNote(text);
    reply.removeAttribute("data-ack");
    if (tone === "quiet" || tone === "error") {
      reply.textContent = split.body;
    } else {
      /* A fault in the markdown renderer must never hide the answer: it
         clears the host before drawing, so fall back to the plain text. */
      try {
        renderMarkdown(reply, split.body);
      } catch (err) {
        reply.textContent = split.body;
      }
    }
    reply.dataset.streaming = "false";
    if (split.note) reply.dataset.note = split.note;
    else reply.removeAttribute("data-note");
    if (tone) {
      reply.dataset.tone = tone;
      /* A quiet or error line is not an answer to rate. */
      if (tone === "quiet" || tone === "error") clearVerdict(reply.parentNode);
    } else {
      reply.removeAttribute("data-tone");
    }
    /* Copy and Ask again are drawn by script for real answers only. Guarded
       with typeof so the renderer slice used by the reply-format tests runs
       without the rest of the room. */
    if (!tone) {
      if (typeof replyTools === "function") replyTools(reply.parentNode);
    } else if (typeof dropReplyTools === "function") {
      dropReplyTools(reply.parentNode);
    }
  }

  /* The runtime appends its one evidence sentence to the answer text, so every
     channel that only has text still says what was proved. The room has the
     structured receipt as well, so it takes that sentence off the answer and
     draws it as the receipt line instead — one place, and not said twice. */
  function splitNote(text) {
    var body = String(text || "");
    var at = body.search(/\n\n(?:Not verified|Verified): /);
    if (at === -1) return { body: body, note: "" };
    return { body: body.slice(0, at), note: body.slice(at + 2) };
  }

  /* ----------------------------------------------------------- reply tools */

  /* Copy and "Ask again" for an answer: built by script so the page markup
     keeps its single input line, and only for real answers (quiet and error
     lines get none). The tool bar is revealed on hover/focus like the verdict
     row; "Ask again" only shows on the newest exchange (CSS hides it on older
     ones) so an old question is never re-sent by accident. */
  function copyText(text) {
    if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      try {
        var area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        var ok = document.execCommand("copy");
        area.remove();
        if (ok) resolve(); else reject(new Error("copy is not available"));
      } catch (err) { reject(err); }
    });
  }

  function replyTools(row) {
    if (!row || !row.querySelector || typeof row.querySelector !== "function") return;
    if (row.querySelector(".reply-tools")) return;
    var reply = row.querySelector(".reply");
    if (!reply) return;
    var tools = document.createElement("div");
    tools.className = "reply-tools";
    tools.setAttribute("role", "group");
    tools.setAttribute("aria-label", "Reply actions");
    var copy = document.createElement("button");
    copy.type = "button";
    copy.className = "reply-tool";
    copy.dataset.act = "copy";
    copy.textContent = "Copy";
    copy.addEventListener("click", function () {
      var text = String(reply.textContent || "").trim();
      if (!text) return;
      copyText(text).then(function () {
        copy.textContent = "Copied";
      }, function () {
        copy.textContent = "Copy failed";
      });
    });
    var again = document.createElement("button");
    again.type = "button";
    again.className = "reply-tool";
    again.dataset.act = "again";
    again.textContent = "Ask again";
    again.addEventListener("click", function () {
      if (busy) return;
      var said = row.querySelector(".said");
      var text = said ? String(said.textContent || "").trim() : "";
      if (!text) return;
      if (typeof captureKind === "function" && captureKind(text)) return;
      say(text);
    });
    tools.appendChild(copy);
    tools.appendChild(again);
    row.appendChild(tools);
  }

  function dropReplyTools(row) {
    if (!row || !row.querySelector) return;
    var tools = row.querySelector(".reply-tools");
    if (tools && typeof tools.remove === "function") tools.remove();
  }

  /* The whole conversation as Markdown, built from what the thread shows.
     Every line comes from textContent, never markup, so the export is plain
     text in a .md file. */
  function conversationMarkdown() {
    var rows = document.querySelectorAll("#thread .exchange");
    var out = ["# " + name + " conversation", ""];
    for (var i = 0; i < rows.length; i += 1) {
      var row = rows[i];
      var said = row.querySelector(".said");
      var reply = row.querySelector(".reply");
      var q = said ? String(said.textContent || "").trim() : "";
      var a = reply ? String(reply.textContent || "").trim() : "";
      if (q) { out.push("**You:**", "", q, ""); }
      if (a) { out.push("**" + name + ":**", "", a, ""); }
    }
    return out.join("\n").replace(/\n{4,}/g, "\n\n\n").trim() + "\n";
  }

  function exportConversation() {
    var text = conversationMarkdown();
    var day = new Date().toISOString().slice(0, 10);
    var filename = "rover-conversation-" + day + ".md";
    try {
      var blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(url);
      return filename;
    } catch (err) {
      return "";
    }
  }

  /* -------------------------------------------------------------- verdicts */

  /* Did this reply help? Two plain words, built by script so the page markup
     keeps its single input, and only for a turn that carries the gateway's
     own run id. A click appends one line to the local usage log; nothing
     here is read by the model, and a quiet or error line gets no controls. */
  var RUN_ID = /^(?:run|job)_[a-z0-9]{4,32}$/;

  function validRunId(id) {
    return typeof id === "string" && RUN_ID.test(id);
  }

  function clearVerdict(row) {
    if (!row) return;
    var box = row.querySelector(".verdict");
    if (box) box.remove();
  }

  function drawVerdict(row) {
    if (!row || !validRunId(row.dataset.runId) || row.querySelector(".verdict")) return;
    var box = document.createElement("div");
    box.className = "verdict";
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Was this reply helpful?");
    var yes = document.createElement("button");
    yes.type = "button";
    yes.textContent = "Helpful";
    yes.setAttribute("aria-pressed", "false");
    var no = document.createElement("button");
    no.type = "button";
    no.textContent = "Not helpful";
    no.setAttribute("aria-pressed", "false");
    box.appendChild(yes);
    box.appendChild(no);
    row.appendChild(box);

    function note(text, bad) {
      var line = document.createElement("p");
      line.className = "verdict-note";
      line.textContent = text;
      if (bad) line.setAttribute("data-tone", "bad");
      return line;
    }

    function send(rating) {
      var runId = row.dataset.runId || "";
      if (!validRunId(runId)) return;
      var old = box.querySelector(".verdict-note");
      if (old) old.remove();
      yes.disabled = true;
      no.disabled = true;
      yes.setAttribute("aria-pressed", rating === "up" ? "true" : "false");
      no.setAttribute("aria-pressed", rating === "down" ? "true" : "false");
      fetch("/api/v1/feedback", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ run_id: runId, surface: "room", rating: rating })
      }).then(function (resp) {
        return resp.json().catch(function () { return null; }).then(function (body) {
          if (!resp.ok || !body || body.saved !== true) {
            var why = body && (body.detail || body.message);
            throw new Error(typeof why === "string" && why ? why : "Rover did not save it (" + resp.status + ")");
          }
          return body;
        });
      }).then(function () {
        while (box.firstChild) box.removeChild(box.firstChild);
        box.dataset.settled = "true";
        box.appendChild(note("Thanks - kept on this PC.", false));
      }).catch(function (err) {
        yes.disabled = false;
        no.disabled = false;
        yes.setAttribute("aria-pressed", "false");
        no.setAttribute("aria-pressed", "false");
        var stale = box.querySelector(".verdict-note");
        if (stale) stale.remove();
        box.dataset.settled = "true";
        box.appendChild(note("Not saved: " + String((err && err.message) || "could not reach Rover"), true));
      });
    }

    /* "Not helpful" opens one inline row instead of posting straight away:
       up to three tag chips among the six the route accepts, one optional
       line the owner types, and Send. Nothing is stored until Send, and the
       textarea is created by script so the page markup keeps one input. */
    function openDetail() {
      yes.hidden = true;
      no.hidden = true;
      var tags = [];
      var detail = document.createElement("div");
      detail.className = "verdict-detail";
      var chips = document.createElement("div");
      chips.className = "verdict-tags";
      chips.setAttribute("role", "group");
      chips.setAttribute("aria-label", "What was wrong? Pick up to three");
      var choices = [
        ["wrong", "Wrong"],
        ["too_long", "Too long"],
        ["didnt_do_it", "Didn't do it"],
        ["slow", "Slow"],
        ["unsafe", "Unsafe"],
        ["confusing", "Confusing"]
      ];
      choices.forEach(function (pair) {
        var chip = document.createElement("button");
        chip.type = "button";
        chip.className = "verdict-tag";
        chip.textContent = pair[1];
        chip.setAttribute("aria-pressed", "false");
        chip.addEventListener("click", function () {
          var at = tags.indexOf(pair[0]);
          if (at >= 0) {
            tags.splice(at, 1);
            chip.setAttribute("aria-pressed", "false");
            return;
          }
          if (tags.length >= 3) return;
          tags.push(pair[0]);
          chip.setAttribute("aria-pressed", "true");
        });
        chips.appendChild(chip);
      });
      detail.appendChild(chips);
      var area = document.createElement("textarea");
      area.className = "verdict-text";
      area.rows = 1;
      area.maxLength = 280;
      area.placeholder = "What was wrong? (optional)";
      area.setAttribute("aria-label", "What was wrong? (optional)");
      detail.appendChild(area);
      var actionsRow = document.createElement("div");
      actionsRow.className = "verdict-actions";
      var sendBtn = document.createElement("button");
      sendBtn.type = "button";
      sendBtn.className = "verdict-send";
      sendBtn.textContent = "Send feedback";
      var cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "verdict-cancel";
      cancel.textContent = "Cancel";
      actionsRow.appendChild(sendBtn);
      actionsRow.appendChild(cancel);
      detail.appendChild(actionsRow);
      box.appendChild(detail);

      cancel.addEventListener("click", function () {
        detail.remove();
        yes.hidden = false;
        no.hidden = false;
      });

      sendBtn.addEventListener("click", function () {
        var runId = row.dataset.runId || "";
        if (!validRunId(runId)) return;
        sendBtn.disabled = true;
        cancel.disabled = true;
        var payload = { run_id: runId, surface: "room", rating: "down" };
        if (tags.length) payload.tags = tags.slice();
        var text = area.value.trim().slice(0, 280);
        if (text) payload.note = text;
        fetch("/api/v1/feedback", {
          method: "POST",
          headers: headers({ "Content-Type": "application/json" }),
          body: JSON.stringify(payload)
        }).then(function (resp) {
          return resp.json().catch(function () { return null; }).then(function (body) {
            if (!resp.ok || !body || body.saved !== true) {
              var why = body && (body.detail || body.message);
              throw new Error(typeof why === "string" && why ? why : "Rover did not save it (" + resp.status + ")");
            }
            return body;
          });
        }).then(function () {
          while (box.firstChild) box.removeChild(box.firstChild);
          box.dataset.settled = "true";
          box.appendChild(note("Thanks - kept on this PC.", false));
        }).catch(function (err) {
          sendBtn.disabled = false;
          cancel.disabled = false;
          var stale = box.querySelector(".verdict-note");
          if (stale) stale.remove();
          box.appendChild(note("Not saved: " + String((err && err.message) || "could not reach Rover"), true));
        });
      });
    }

    yes.addEventListener("click", function () { send("up"); });
    no.addEventListener("click", openDetail);
  }

  /* ------------------------------------------------- quick chips and slash */

  /* Two helpers above the input line, both built by script so the page keeps
     its single input. Chips are one-click starters for the things this room
     really does (ask, or start a quick capture), shown only before the first
     exchange and never while a turn is running. Slash commands are typed into
     the line itself and are answered locally: they never reach a model.
     Both stay out of the Tab walk (tabindex -1): the keyboard way to reach
     them is the input line itself. */
  var QUICK_CHIPS = [
    { label: "What can you help me with?", prefix: "" },
    { label: "What is on my task list?", prefix: "" },
    { label: "New task", prefix: "task: " },
    { label: "New note", prefix: "note: " }
  ];

  var slashOpen = false;
  var slashActive = 0;
  var slashMatches = [];
  var slashTyped = null;

  function slashExport() {
    var file = exportConversation();
    paintHint(file ? "Saved " + file + "." : "Could not save the transcript here.", file ? "" : "bad");
    var input = $("#say");
    if (input) input.focus();
  }

  /* /model: list what is available, list one provider, or switch the default
     model by name. It talks only to the local gateway's model endpoints
     (same ones the dashboard uses), so the switch applies to the next turn
     without a restart. A slash command is never sent to a model. */
  function slashModel(arg) {
    var raw = String(arg || "").trim();
    var made = exchange("/model" + (raw ? " " + raw : ""));
    function finish(text) {
      answer(made.reply, text, "quiet");
      paintHint(idleHint(), "");
      searchRefresh();
      var input = $("#say");
      if (input) input.focus();
    }
    function modelJSON(url, init) {
      return fetch(url, init || { headers: headers() }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          return { ok: !!r.ok, body: body && typeof body === "object" ? body : {} };
        });
      }).catch(function () { return { ok: false, body: {} }; });
    }
    function refOf(row) {
      return String(row.ref || ((row.provider || "provider") + "/" + (row.id || "model")));
    }
    function listRows(rows, title) {
      var shown = rows.slice(0, 20).map(function (row) {
        return refOf(row) + (row.reachable === false ? " (offline)" : "");
      });
      var more = rows.length > shown.length ? "\n...and " + (rows.length - shown.length) + " more - type a more specific name." : "";
      finish(title + "\n" + shown.join("\n") + more);
    }
    function currentFrom(selected) {
      var sel = (selected && selected.selections) || {};
      var eff = (selected && selected.effective) || {};
      var configured = (eff.configured && eff.configured.ref) || sel.default || "";
      var answering = (eff.answering && eff.answering.ref) || "";
      if (!configured) return "Auto" + (answering ? " (" + answering + ")" : "");
      if (answering && answering !== configured) return configured + " (backup answering: " + answering + ")";
      return configured;
    }
    function norm(value) {
      return String(value || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
    }
    function idOf(row) {
      return row.id || String(row.ref || "").split("/").slice(1).join("/");
    }
    function pick(rows, query) {
      var ql = query.toLowerCase();
      var qn = norm(query);
      var exact = rows.filter(function (r) { return String(r.ref || "").toLowerCase() === ql; });
      if (exact.length === 1) return { hit: exact[0] };
      if (!qn) return { matches: [] };
      var ranked = [];
      rows.forEach(function (r) {
        var rid = norm(idOf(r));
        var rbare = norm(String(r.ref || "").split("/").pop());
        var rref = norm(r.ref || "");
        var score = 0;
        if (rid === qn || rbare === qn || rref === qn) score = 4;
        else if (rid.indexOf(qn) === 0 || rbare.indexOf(qn) === 0 || rref.indexOf(qn) === 0) score = 3;
        else if (rid.indexOf(qn) !== -1 || rref.indexOf(qn) !== -1) score = 2;
        if (score) ranked.push({ row: r, score: score });
      });
      if (!ranked.length) return { matches: [] };
      ranked.sort(function (a, b) {
        return b.score - a.score || refOf(a.row).localeCompare(refOf(b.row));
      });
      var best = ranked[0].score;
      var top = ranked.filter(function (x) { return x.score === best; }).map(function (x) { return x.row; });
      return top.length === 1 ? { hit: top[0] } : { matches: top };
    }
    function switchTo(ref, label) {
      return modelJSON("/models/select", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ role: "default", model: ref })
      }).then(function (res) {
        var body = res.body || {};
        if (!res.ok || body.success === false) {
          finish("Could not switch to " + (label || ref) + ": " + (body.error || "the gateway refused the change") + ".");
          return;
        }
        finish("Switched to " + (label || ref) + ". The next turn uses it.");
        return modelJSON("/api/v1/onboarding/state").then(function (st) {
          if (st.ok && st.body && typeof st.body === "object" && !Array.isArray(st.body) && (st.body.resolved || st.body.answering)) {
            applyRoomState(st.body);
            return;
          }
          var eff = body.effective || {};
          if (eff.resolved || eff.answering) {
            var fallback = {
              name: name,
              resolved: eff.resolved,
              answering: eff.answering,
              brain: { kind: (eff.resolved && eff.resolved.kind) || "" },
              privacy: (eff.resolved && eff.resolved.privacy) || "",
              fix: eff.fix || "",
              degraded: eff.degraded || {}
            };
            applyRoomState(fallback);
          }
        });
      });
    }

    if (!raw || raw.toLowerCase() === "list") {
      answer(made.reply, "Checking available models...", "quiet");
      return Promise.all([
        modelJSON("/models/catalog?probe=true&refresh=true"),
        modelJSON("/models/selected")
      ]).then(function (res) {
        var cat = res[0].body || {};
        var rows = Array.isArray(cat.models) ? cat.models : [];
        if (!rows.length) {
          finish(res[0].ok
            ? "No models are available from the configured providers right now."
            : "Could not load the model list. Check that the gateway is running, then try /model again.");
          return;
        }
        var providers = {};
        rows.forEach(function (row) {
          var p = String(row.provider || "other");
          providers[p] = (providers[p] || 0) + 1;
        });
        var names = Object.keys(providers).sort();
        var byProvider = names.map(function (p) { return p + " (" + providers[p] + ")"; }).join(", ");
        finish(rows.length + " models from " + names.length + (names.length === 1 ? " provider" : " providers") +
          ". Now answering: " + currentFrom(res[1].body) + ".\n" +
          "Providers: " + byProvider + ".\n" +
          "Use /model <name> to switch, /model <provider> to list one provider, or /model auto for the best available model.");
      });
    }

    if (raw.toLowerCase() === "auto" || raw.toLowerCase() === "reset") {
      answer(made.reply, "Switching back to Auto...", "quiet");
      return switchTo("auto", "Auto (best available model)");
    }

    answer(made.reply, "Checking available models...", "quiet");
    return modelJSON("/models/catalog?probe=true&refresh=true").then(function (res) {
      var cat = res.body || {};
      var rows = Array.isArray(cat.models) ? cat.models : [];
      if (!rows.length) {
        finish(res.ok
          ? "No models are available from the configured providers right now."
          : "Could not load the model list. Check that the gateway is running, then try /model again.");
        return;
      }
      var qn = norm(raw);
      var providerNames = {};
      rows.forEach(function (row) {
        var p = String(row.provider || "other");
        if (!providerNames[p]) providerNames[p] = { key: p, name: String(row.provider_name || p) };
      });
      var provKeys = Object.keys(providerNames).filter(function (p) {
        return p.toLowerCase() === raw.toLowerCase() || norm(p) === qn || norm(providerNames[p].name) === qn;
      });
      if (provKeys.length === 1) {
        var own = rows.filter(function (row) { return String(row.provider || "other") === provKeys[0]; });
        if (own.length === 1) return switchTo(refOf(own[0]));
        listRows(own, provKeys[0] + " has " + own.length + " models:");
        return;
      }
      var found = pick(rows, raw);
      if (found.hit) return switchTo(refOf(found.hit));
      if (found.matches && found.matches.length) {
        var shown = found.matches.slice(0, 12).map(refOf);
        var extra = found.matches.length > shown.length ? "\n...and " + (found.matches.length - shown.length) + " more." : "";
        finish("Several models match \"" + raw + "\". Pick one with the full name:\n" + shown.join("\n") + extra);
        return;
      }
      finish("No available model matches \"" + raw + "\". Type /model to see what is available.");
    });
  }

  function slashHelp() {
    var made = exchange("/help");
    var lines = SLASH.map(function (c) { return c.name + " — " + c.note; });
    lines.push("task: and note: at the start of a line save without sending.");
    answer(made.reply, lines.join(" · "), "quiet");
    under("These commands run in the room, never as a model turn.", "");
    /* The command list is closed now: replace its "Enter runs /help ..."
       hint with the idle line, and keep an open find bar current. */
    paintHint(idleHint(), "");
    searchRefresh();
    var input = $("#say");
    if (input) input.focus();
  }

  function startFreshConversation() {
    if (busy) {
      paintHint("Stop the current turn before starting a new conversation.", "bad");
      return false;
    }
    /* The old conversation must let go of everything attached to it: an open
       find bar (its hits point at rows about to be removed), a voice still
       speaking or fetching speech, and a stored-conversation redraw that is
       still in flight. */
    closeSearch();
    interruptVoice();
    /* The microphone belongs to the old conversation too: drop the listen in
       progress (its late partial must not refill the cleared line) and let a
       live call open a fresh one on the new conversation below. */
    if (ear.state !== "off") ear.abort();
    speak.reset();
    closeSlashMenu();
    restoreSeq += 1;
    sessionId = "room_" + Math.random().toString(36).slice(2, 12);
    try { localStorage.setItem("rover_room_session", sessionId); } catch (err) {}
    hadTurns = false;
    restored = true;
    lastSaid = "";
    routingNow = null;
    degradedNow = null;
    telemetryNow = null;
    var thread = $("#thread");
    if (thread) { while (thread.firstChild) thread.removeChild(thread.firstChild); }
    clearPlan();
    markSaid();
    hello();
    /* The fresh conversation carries none of the old turn's facts: its
       footer line, its hover detail and its mood go back to rest. */
    if (modelInfo.kind === "stub") under("no model yet — Diagnostics explains what to install", "bad");
    else under("");
    var underEl = $("#under");
    if (underEl) underEl.title = privacyFull || "";
    mood("idle");
    paintHint(idleHint(), "");
    var input = $("#say");
    if (input) {
      input.value = "";
      input.focus();
    }
    if (liveCall.on) liveCall.schedule(250);
    return true;
  }

  var SLASH = [
    { name: "/new", note: "start a fresh conversation", run: startFreshConversation },
    { name: "/export", note: "save the transcript as Markdown", run: slashExport },
    { name: "/model", note: "list or switch models: /model <name>, /model auto", run: slashModel },
    { name: "/help", note: "list these commands", run: slashHelp }
  ];

  function slashQuery(value) {
    var t = String(value || "");
    if (t.charAt(0) !== "/") return null;
    if (/\s/.test(t)) return null;
    return t.slice(1).toLowerCase();
  }

  function slashMatchesFor(query) {
    var q = String(query || "").toLowerCase();
    return SLASH.filter(function (cmd) { return !q || cmd.name.slice(1).indexOf(q) === 0; });
  }

  function findSlash(name) {
    var key = String(name || "").toLowerCase();
    for (var i = 0; i < SLASH.length; i += 1) {
      if (SLASH[i].name === key) return SLASH[i];
    }
    return null;
  }

  function paintSlash() {
    var menu = document.querySelector(".slash-menu");
    if (!menu) return;
    while (menu.firstChild) menu.removeChild(menu.firstChild);
    if (!slashOpen || !slashMatches.length) {
      menu.hidden = true;
      return;
    }
    slashMatches.forEach(function (cmd, i) {
      var item = document.createElement("button");
      item.type = "button";
      item.className = "slash-item" + (i === slashActive ? " active" : "");
      item.tabIndex = -1;
      item.setAttribute("data-command", cmd.name);
      var name = document.createElement("b");
      name.textContent = cmd.name;
      var note = document.createElement("span");
      note.textContent = cmd.note;
      item.appendChild(name);
      item.appendChild(note);
      item.addEventListener("click", function () { runSlash(cmd.name); });
      menu.appendChild(item);
    });
    menu.hidden = false;
  }

  function syncSlash(value) {
    var q = slashQuery(value);
    if (q === null) {
      slashOpen = false;
      slashActive = 0;
      slashTyped = null;
      slashMatches = [];
      paintSlash();
      return "";
    }
    if (q !== slashTyped) {
      /* A new prefix is a new list: start on its first match, never on the
         row the last prefix happened to be highlighting. */
      slashActive = 0;
      slashTyped = q;
    }
    slashMatches = slashMatchesFor(q);
    if (slashActive >= slashMatches.length) slashActive = 0;
    slashOpen = slashMatches.length > 0;
    paintSlash();
    if (!slashMatches.length) return "No command starts with " + value + ". Try /help.";
    return "Enter runs " + slashMatches[slashActive].name + ". Tab completes, Esc closes the list.";
  }

  function closeSlashMenu() {
    slashOpen = false;
    slashActive = 0;
    slashTyped = null;
    slashMatches = [];
    paintSlash();
  }

  function runSlash(text) {
    var whole = String(text || "").trim();
    var parts = whole.split(/\s+/);
    var name = parts[0] || "";
    var arg = whole.slice(name.length).trim();
    var cmd = findSlash(name);
    var input = $("#say");
    closeSlashMenu();
    if (input) input.value = "";
    if (!cmd) {
      paintHint("Unknown command " + name + ". Try /help.", "bad");
      return false;
    }
    cmd.run(arg);
    return true;
  }

  function useChip(chip) {
    if (busy || !chip) return;
    var input = $("#say");
    if (!input) return;
    if (chip.prefix) {
      input.value = chip.prefix;
      syncCapture();
      input.focus();
      try { input.setSelectionRange(input.value.length, input.value.length); } catch (err) {}
      return;
    }
    input.value = "";
    /* A question chip sends straight away: drop any half-typed command list
       or capture hint left in the line first. */
    syncCapture();
    say(chip.label);
  }

  function installLineHelpers() {
    var dock = document.querySelector(".dock");
    if (!dock) return;
    var line = document.querySelector("#line");
    var chips = document.createElement("div");
    chips.className = "quick-chips";
    chips.setAttribute("role", "group");
    chips.setAttribute("aria-label", "Suggested prompts");
    QUICK_CHIPS.forEach(function (chip) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "quick-chip";
      btn.tabIndex = -1;
      btn.textContent = chip.label;
      btn.addEventListener("click", function () { useChip(chip); });
      chips.appendChild(btn);
    });
    var menu = document.createElement("div");
    menu.className = "slash-menu";
    menu.hidden = true;
    menu.setAttribute("role", "listbox");
    menu.setAttribute("aria-label", "Commands");
    if (line && typeof dock.insertBefore === "function") {
      dock.insertBefore(chips, line);
      dock.insertBefore(menu, line);
    } else {
      dock.appendChild(chips);
      dock.appendChild(menu);
    }
  }

  /* --------------------------------------------------------------- capture */

  /* Quick capture: a line that starts with "task:" or "note:" is saved to the
     Personal OS task list or the local notes file instead of being sent to the
     model. Nothing is added to the conversation and the prefix is the whole
     consent - a normal message never matches, and while a prefix is typed the
     Send button says what Enter will do. The hint line is built by script so
     the room markup keeps its single input. */
  var CAPTURE = {
    task: {
      prefix: "task:",
      route: "/api/v1/tasks",
      label: "Save task",
      nouns: "tasks",
      typing: "Press Enter to save this as a task.",
      empty: "Nothing to save yet - type the task after \"task:\"."
    },
    note: {
      prefix: "note:",
      route: "/api/v1/notes",
      label: "Save note",
      nouns: "notes",
      typing: "Press Enter to save this as a note.",
      empty: "Nothing to save yet - type the note after \"note:\"."
    }
  };
  var captureHint = null;
  var captureOpen = 0;
  var captureLatest = "";
  var captureBusy = false;
  var captureTouched = false;

  function captureKind(text) {
    var lower = String(text || "").trim().toLowerCase();
    if (lower.indexOf("task:") === 0) return "task";
    if (lower.indexOf("note:") === 0) return "note";
    return "";
  }

  function shortTitle(text) {
    var s = String(text || "");
    return s.length > 60 ? s.slice(0, 57) + "..." : s;
  }

  function idleHint() {
    var how = "Start with \"task:\" or \"note:\" to save it without sending.";
    if (captureOpen > 0 && captureLatest) {
      return captureOpen + (captureOpen === 1 ? " open task" : " open tasks") +
        " - latest: \"" + captureLatest + "\". Start with \"task:\" or \"note:\" to save another without sending.";
    }
    if (captureOpen > 0) {
      return captureOpen + (captureOpen === 1 ? " open task" : " open tasks") + ". " + how;
    }
    return how;
  }

  function paintHint(text, tone) {
    if (!captureHint) return;
    captureHint.textContent = text || "";
    if (tone) captureHint.setAttribute("data-tone", tone);
    else captureHint.removeAttribute("data-tone");
  }

  function paintGo(kind) {
    if (busy) return;
    var go = $("#go");
    if (kind && CAPTURE[kind]) {
      go.textContent = CAPTURE[kind].label;
      go.setAttribute("aria-label", CAPTURE[kind].label + " without sending");
    } else {
      go.textContent = "Send";
      go.setAttribute("aria-label", "Send your message");
    }
  }

  function syncCapture() {
    if (busy) return;
    var kind = captureKind($("#say").value);
    paintGo(kind);
    var slashNote = syncSlash($("#say").value);
    if (kind) paintHint(CAPTURE[kind].typing, "");
    else if (slashNote) paintHint(slashNote, slashMatches.length ? "" : "bad");
    else paintHint(idleHint(), "");
  }

  function saveCapture(kind, content) {
    var spec = CAPTURE[kind];
    var input = $("#say");
    captureBusy = true;
    captureTouched = true;
    input.value = "";
    paintGo("");
    paintHint("Saving to your " + spec.nouns + ".", "");
    fetch(spec.route, {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ text: content })
    }).then(function (resp) {
      return resp.json().catch(function () { return null; }).then(function (body) {
        if (!resp.ok || !body || body.ok !== true) {
          var why = body && (typeof body.detail === "string" ? body.detail : body.message);
          throw new Error(typeof why === "string" && why ? why : "Rover did not save it (HTTP " + resp.status + ")");
        }
        return body;
      });
    }).then(function (body) {
      captureBusy = false;
      if (kind === "task") {
        var open = typeof body.open_tasks === "number" ? body.open_tasks : 0;
        if (open > 0) captureOpen = open;
        captureLatest = shortTitle(content);
        paintHint(open > 0
          ? "Saved to your tasks. You have " + open + (open === 1 ? " open task." : " open tasks.")
          : "Saved to your tasks.", "");
      } else {
        var count = Number(body.count) || 0;
        paintHint(count > 0
          ? "Saved to your notes. You have " + count + (count === 1 ? " note." : " notes.")
          : "Saved to your notes.", "");
      }
    }).catch(function (err) {
      captureBusy = false;
      if (!input.value) {
        input.value = spec.prefix + " " + content;
        paintGo(kind);
      }
      paintHint("Not saved: " + String((err && err.message) || "could not reach Rover"), "bad");
    });
  }

  function loadRecentCaptures() {
    fetch("/api/v1/capture/recent?limit=3", { headers: headers() })
      .then(function (resp) { return resp.ok ? resp.json() : null; })
      .then(function (body) {
        if (!body || captureTouched || captureBusy || busy) return;
        captureOpen = Number(body.open_tasks) || 0;
        var tasks = body.tasks || [];
        captureLatest = tasks.length ? shortTitle(tasks[0].title) : "";
        var input = $("#say");
        if (!captureKind(input && input.value)) paintHint(idleHint(), "");
      })
      .catch(function () { /* the hint keeps its plain sentence */ });
  }

  function installCaptureHint() {
    var dock = document.querySelector(".dock");
    if (!dock) return;
    captureHint = document.createElement("p");
    captureHint.className = "capture-hint";
    captureHint.id = "captureHint";
    captureHint.setAttribute("role", "status");
    dock.appendChild(captureHint);
    paintHint(idleHint(), "");
  }

  /* ---------------------------------------------------------- the thinking */

  /* What the turn already knows and the room used to keep to itself: the plan
     it follows, the receipt that proves what changed, the tier it was routed
     to. Drawn from the run's own events, and from the server's record of the
     turn when the page is reloaded. A turn with none of it adds no markup. */

  var plan = { steps: [], nodes: [], live: false, open: true };
  var routingNow = null;
  var degradedNow = null;
  var telemetryNow = null;

  var STEP_WORDS = {
    planned: "planned",
    running: "in progress",
    verified: "verified",
    failed: "failed",
    skipped: "not reached"
  };

  function stepState(status) {
    if (status === "done") return "verified";
    if (status === "failed") return "failed";
    if (status === "skipped") return "skipped";
    return "planned";
  }

  function paintPlan() {
    /* While the turn runs, the first step still waiting is the one it is on:
       that is the one honest place a "running" state can come from. */
    var running = -1;
    if (plan.live) {
      for (var i = 0; i < plan.steps.length; i++) {
        if (stepState(plan.steps[i].status) === "planned") { running = i; break; }
      }
    }
    plan.steps.forEach(function (step, i) {
      var state = i === running ? "running" : stepState(step.status);
      var node = plan.nodes[i];
      if (!node) return;
      node.item.setAttribute("data-state", state);
      node.words.textContent = STEP_WORDS[state] || state;
    });
    $("#planSteps").hidden = !plan.open;
    $("#planHead").setAttribute("aria-expanded", plan.open ? "true" : "false");
  }

  function drawPlan(steps, live) {
    var host = $("#planSteps");
    plan.steps = (steps || []).map(function (step) {
      return { goal: String(step.goal || step.label || ""), status: String(step.status || "pending") };
    });
    plan.live = !!live;
    plan.nodes = [];
    while (host.firstChild) host.removeChild(host.firstChild);

    plan.steps.forEach(function (step) {
      var item = document.createElement("li");
      item.className = "plan-step";
      var dot = document.createElement("span");
      dot.className = "plan-dot";
      dot.setAttribute("aria-hidden", "true");
      var goal = document.createElement("span");
      goal.className = "plan-goal";
      goal.textContent = step.goal;
      goal.title = step.goal;
      var words = document.createElement("span");
      words.className = "sr-only";
      item.appendChild(dot);
      item.appendChild(goal);
      item.appendChild(words);
      host.appendChild(item);
      plan.nodes.push({ item: item, words: words });
    });

    paintPlan();
    $("#plan").hidden = !plan.steps.length;
  }

  function clearPlan() {
    plan.steps = [];
    plan.nodes = [];
    plan.live = false;
    var host = $("#planSteps");
    while (host.firstChild) host.removeChild(host.firstChild);
    $("#plan").hidden = true;
  }

  /* ------------------------------------------------------ what it is doing */

  /* Inside the newest exchange, between your line and the answer: one live
     line that says what Rover is on right now, and the short list of what it
     did this turn - the tools it used, the plan steps it finished, how long a
     call took, what waits for your approval. Plain text only, no controls,
     never a second exchange. A plain one-step answer with nothing to list
     folds the block away when the turn ends. */

  var doingCurrent = null;

  function clipWords(value, n) {
    var s = String(value == null ? "" : value).replace(/\s+/g, " ").trim();
    return s.length > n ? s.slice(0, Math.max(0, n - 3)) + "..." : s;
  }

  function doingBegin(row) {
    var work = { host: null, now: null, words: null, list: null, open: {}, rows: 0, plan: [], planGoals: [], waiting: null, writing: false };
    doingCurrent = work;
    if (!row) return work;
    var host = row.querySelector(".doing");
    if (!host) {
      host = document.createElement("div");
      host.className = "doing";
      host.hidden = true;
      var reply = row.querySelector(".reply");
      if (reply) row.insertBefore(host, reply); else row.appendChild(host);
    }
    while (host.firstChild) host.removeChild(host.firstChild);
    var nowLine = document.createElement("p");
    nowLine.className = "doing-now";
    nowLine.setAttribute("role", "status");
    nowLine.hidden = true;
    var dot = document.createElement("span");
    dot.className = "doing-dot";
    dot.setAttribute("aria-hidden", "true");
    var words = document.createElement("span");
    words.className = "doing-words";
    nowLine.appendChild(dot);
    nowLine.appendChild(words);
    var list = document.createElement("ul");
    list.className = "doing-list";
    host.appendChild(nowLine);
    host.appendChild(list);
    host.hidden = true;
    work.host = host;
    work.now = nowLine;
    work.words = words;
    work.list = list;
    return work;
  }

  /* The one live line: what is happening this second. Passing no text hides
     it (the turn is over, only the list stays). */
  function doingPhase(work, state, text) {
    if (!work || !work.now) return;
    var line = String(text || "");
    work.now.hidden = !line;
    if (!line) return;
    work.now.setAttribute("data-state", state || "working");
    work.words.textContent = line;
    work.host.hidden = false;
  }

  function doingPaint(item, state, text) {
    if (!item || !item.li) return;
    item.state = state || "working";
    item.text = String(text == null ? "" : text);
    item.li.setAttribute("data-state", item.state);
    item.li.textContent = item.text;
  }

  function doingAdd(work, state, text) {
    if (!work || !work.list) return null;
    var li = document.createElement("li");
    li.className = "doing-item";
    work.list.appendChild(li);
    work.rows += 1;
    work.host.hidden = false;
    var item = { li: li, state: state || "working", text: "" };
    doingPaint(item, state, text);
    return item;
  }

  function doingTime(ms) {
    var n = Number(ms);
    if (!isFinite(n) || n < 0) return "";
    if (n >= 1000) return (n / 1000).toFixed(1) + "s";
    return Math.round(n) + " ms";
  }

  function doingKey(step, tool) {
    return String(step == null ? 0 : step) + ":" + String(tool || "");
  }

  function doingArgHint(args) {
    if (args == null) return "";
    if (typeof args !== "object") return clipWords(args, 48);
    var keys = Object.keys(args);
    var bits = [];
    for (var i = 0; i < keys.length && bits.length < 2; i++) {
      var v = args[keys[i]];
      if (v === null || v === undefined || typeof v === "object") continue;
      var s = clipWords(v, 44);
      if (!s) continue;
      bits.push(keys[i] + ": " + s);
    }
    return bits.join(" - ");
  }

  /* Plan progress in the chat's own words. status is the plan's raw word
     (done, failed, skipped, active, or still waiting) and live says whether
     the plan is still running: a step still waiting on a finished plan was
     not reached. Never prints the raw status word. */
  var DOING_WORDS = {
    planned: "planned",
    working: "in progress",
    done: "verified",
    failed: "failed",
    skipped: "not reached",
    waiting: "waiting for you",
    info: ""
  };

  function doingStepState(status, live) {
    var s = String(status || "").toLowerCase();
    if (s === "done") return "done";
    if (s === "failed") return "failed";
    if (s === "skipped") return "skipped";
    if (s === "active" || s === "running" || s === "working") return live ? "working" : "skipped";
    return live ? "planned" : "skipped";
  }

  function doingStepText(goal, state) {
    var word = DOING_WORDS[state] || "";
    var head = clipWords(goal, 78);
    return word ? head + " - " + word : head;
  }

  function doingPlan(work, steps, live) {
    if (!work) return;
    work.plan = [];
    work.planGoals = [];
    var list = Array.isArray(steps) ? steps : [];
    for (var i = 0; i < list.length && i < 8; i++) {
      var step = list[i] || {};
      var goal = String(step.goal || step.label || step.action || ("step " + (i + 1)));
      var state = doingStepState(step.status, live);
      if (live && i === 0 && state === "planned") state = "working";
      var item = doingAdd(work, state, doingStepText(goal, state));
      work.plan.push({ item: item, goal: goal });
      work.planGoals.push(goal);
    }
  }

  function doingPlanStep(work, step, status, goal, live) {
    if (!work || !work.plan.length) return;
    var at = Number(step || 0) - 1;
    if (at < 0 || at >= work.plan.length) return;
    var slot = work.plan[at];
    if (goal) slot.goal = String(goal);
    var state = doingStepState(status, live);
    if (live && state === "planned") state = "working";
    doingPaint(slot.item, state, doingStepText(slot.goal, state));
  }

  function doingPlanNow(work) {
    if (!work || !work.plan.length) return;
    for (var i = 0; i < work.plan.length; i++) {
      var s = work.plan[i].item ? work.plan[i].item.state : "";
      if (s === "working" || s === "planned") {
        doingPhase(work, "working", "step " + (i + 1) + " of " + work.plan.length + " - " + clipWords(work.plan[i].goal, 60));
        return;
      }
    }
    doingPhase(work, "working", "checking the result");
  }

  /* Every event the turn streams passes here once. It only touches the
     activity block; the answer, plan and receipt keep their own handlers. */
  function doingEvent(work, ev, d) {
    if (!work || !work.host || !d) return;
    if (ev === "llm_delta" || ev === "agent_response") {
      if (d.text && !work.writing) {
        work.writing = true;
        doingPhase(work, "working", "writing the answer");
      }
      return;
    }
    if (ev === "tool_call") {
      var tool = String(d.tool || "a tool");
      var hint = doingArgHint(d.args);
      var head = "using " + tool + (hint ? " - " + hint : "");
      var call = doingAdd(work, "working", head);
      if (call) {
        call.head = head;
        work.open[doingKey(d.step, d.tool)] = call;
      }
      work.writing = false;
      doingPhase(work, "working", "using " + tool);
      return;
    }
    if (ev === "tools_expanded") {
      var added = Array.isArray(d.added) ? d.added.slice(0, 6).join(", ") : "";
      if (added) doingAdd(work, "info", "more tools: " + clipWords(added, 70));
      return;
    }
    if (ev === "tool_result") {
      var key = doingKey(d.step, d.tool);
      var done = work.open[key];
      if (!done) return;
      delete work.open[key];
      var tail = d.approved ? "approved" : (d.acknowledged ? "you said go ahead" : (d.error ? "failed" : "done"));
      var took = doingTime(d.ms);
      if (took && !d.approved && !d.acknowledged) tail += " - " + took;
      doingPaint(done, d.error ? "failed" : "done", (done.head || done.text) + " - " + tail);
      work.writing = false;
      if (work.waiting) return;
      if (work.plan.length) doingPlanNow(work);
      else doingPhase(work, "working", "thinking");
      return;
    }
    if (ev === "approval_required") {
      var ask = d.approval_request || d.request || {};
      work.waiting = doingAdd(work, "waiting", "needs your approval: " + clipWords(ask.title || d.tool || "an action", 70));
      work.writing = false;
      doingPhase(work, "waiting", "waiting for your approval");
      return;
    }
    if (ev === "approval_resolved") {
      var decided = String(d.decision || "").toLowerCase() === "approve";
      if (work.waiting) {
        doingPaint(work.waiting, decided ? "done" : "failed", (decided ? "you approved: " : "you denied: ") + String(d.tool || "the action"));
        work.waiting = null;
      }
      doingPhase(work, "working", "thinking");
      return;
    }
    if (ev === "acknowledgement_required") {
      var ack = d.acknowledgement || {};
      work.waiting = doingAdd(work, "waiting", "waiting for your go-ahead: " + clipWords(ack.title || d.tool || "an action", 70));
      work.writing = false;
      doingPhase(work, "waiting", "waiting for your go-ahead");
      return;
    }
    if (ev === "acknowledgement_resolved") {
      var agreed = String(d.decision || "").toLowerCase() === "approve";
      if (work.waiting) {
        doingPaint(work.waiting, agreed ? "done" : "failed", (agreed ? "you said go ahead: " : "you declined: ") + String(d.tool || "the action"));
        work.waiting = null;
      }
      doingPhase(work, "working", "thinking");
      return;
    }
    if (ev === "plan_ready") {
      doingPlan(work, d.steps || [], true);
      work.writing = false;
      doingPlanNow(work);
      return;
    }
    if (ev === "plan_step") {
      doingPlanStep(work, d.step, d.status, d.goal || d.action || "", true);
      work.writing = false;
      doingPlanNow(work);
      return;
    }
    if (ev === "plan_finished") {
      var finalSteps = Array.isArray(d.steps) && d.steps.length ? d.steps : work.plan.map(function (s) { return { goal: s.goal, status: s.item ? s.item.state : "" }; });
      for (var i = 0; i < work.plan.length && i < finalSteps.length; i++) {
        var f = finalSteps[i] || {};
        var fs = String(f.status || "").toLowerCase();
        var mapped = (fs === "verified" || fs === "planned") ? (fs === "verified" ? "done" : "planned") : fs;
        var st = doingStepState(mapped, false);
        if (f.goal) work.plan[i].goal = String(f.goal);
        doingPaint(work.plan[i].item, st, doingStepText(work.plan[i].goal, st));
      }
      return;
    }
    if (ev === "council_started") {
      var cMembers = Number(d.max_members || 0);
      var cRounds = Number(d.max_rounds || 0);
      var cHead = "council of " + (cMembers > 0 ? cMembers : "several") + " models" + (cRounds > 0 ? ", " + cRounds + " round" + (cRounds === 1 ? "" : "s") : "");
      doingAdd(work, "info", cHead);
      work.writing = false;
      doingPhase(work, "working", "council deliberating");
      return;
    }
    if (ev === "council_turn") {
      var cAgent = String(d.agent || "");
      if (cAgent === "system") return; // council notes (cancel, time budget) are not a speaker
      var cSpeaker = cAgent || "a member";
      if (d.round === 1) cSpeaker = "proposal from " + cSpeaker;
      else if (d.round === 99) cSpeaker = "vote from " + cSpeaker;
      else if (d.round === 98) cSpeaker = "plan from " + cSpeaker;
      else if (d.round === 97) cSpeaker = "executor";
      else if (d.round === 96) cSpeaker = "replan from " + cSpeaker;
      else if (d.round === 95) cSpeaker = "final answer";
      doingPhase(work, "working", "council: " + clipWords(cSpeaker, 60));
      return;
    }
    if (ev === "council_progress") {
      var cMsg = String(d.message || "").trim();
      if (cMsg) doingPhase(work, "working", "council: " + clipWords(cMsg, 60));
      return;
    }
    if (ev === "council_finished") {
      var cDone = "council finished";
      var cStepsDone = Number(d.steps_done || 0);
      var cStepsTotal = Number(d.steps_total || 0);
      if (cStepsTotal > 0) cDone += ": " + cStepsDone + " of " + cStepsTotal + " steps";
      if (d.cancelled) cDone += " (cancelled)";
      else if (d.timed_out) cDone += " (time budget spent)";
      else if (d.refused) cDone += " (no free model answered)";
      var cTook = doingTime(d.elapsed_ms);
      if (cTook) cDone += " - " + cTook;
      doingAdd(work, d.cancelled || d.timed_out ? "failed" : (d.refused ? "info" : "done"), cDone);
      return;
    }
    if (ev === "mission_runtime_started") {
      var goal = clipWords(d.goal || "", 70);
      if (goal) doingAdd(work, "info", "goal: " + goal);
      doingPhase(work, "working", "working on the goal");
      return;
    }
    if (ev === "mission_finished") {
      var ms = String(d.state || "").toLowerCase();
      if (ms === "completed" || ms === "done") doingPhase(work, "done", "goal finished");
      else if (ms === "failed" || ms === "blocked") doingPhase(work, "failed", "the goal did not finish");
      return;
    }
    if (ev === "run_error" && d.error) {
      doingPhase(work, "failed", "stopped: " + clipWords(d.error, 70));
      return;
    }
  }

  /* The turn is over (or stopped, or waiting on you): the live line goes,
     the list stays when there is one. A turn with nothing to list leaves no
     trace in the exchange. */
  function doingEnd(work, outcome) {
    if (!work || !work.host) return;
    var waiting = outcome === "waiting";
    if (!waiting) doingPhase(work, "", "");
    if (work.rows > 0) {
      work.host.hidden = false;
      work.host.setAttribute("data-state", waiting ? "waiting" : (outcome === "failed" ? "failed" : "done"));
    } else if (!waiting) {
      work.host.hidden = true;
    }
  }

  /* The thread-level line for work outside a chat turn: background jobs,
     the computer, the shared browser, an approval waiting for you. Fed by
     the live rail (room-live.js onNow); sits first in the thread in the DOM
     so the newest exchange stays last, and last on screen by CSS order. */
  function paintThreadNow(info) {
    var thread = document.querySelector("#thread");
    if (!thread || !info) return;
    var row = thread.querySelector(".thread-now");
    var turn = info.turn || {};
    var br = info.browser || {};
    var jobs = Number(info.jobs || 0);
    var waiting = Number(info.waiting || 0);
    var monitor = !!info.monitor;
    var text = "";
    if (!turn.active) {
      if (info.task && info.line) text = name + " is " + String(info.line);
      else if (jobs && info.line) text = name + " is " + String(info.line);
      else if (br.open && br.busy && info.line) text = name + " is " + String(info.line);
      else if (waiting) text = name + " is waiting for your approval";
      else if (monitor && info.line) text = name + " is " + String(info.line);
      else if (info.busy && info.line) text = name + " is " + String(info.line);
    }
    if (!text) {
      if (row) row.hidden = true;
      return;
    }
    if (!row) {
      row = document.createElement("p");
      row.className = "thread-now";
      row.setAttribute("role", "status");
      row.hidden = true;
      var dot = document.createElement("span");
      dot.className = "doing-dot";
      dot.setAttribute("aria-hidden", "true");
      var words = document.createElement("span");
      words.className = "thread-now-words";
      row.appendChild(dot);
      row.appendChild(words);
      thread.insertBefore(row, thread.firstChild);
    }
    var quiet = !jobs && !info.task && !(br.open && br.busy);
    row.setAttribute("data-state", waiting && quiet ? "waiting" : (monitor && quiet ? "watching" : "working"));
    row.lastChild.textContent = text;
    row.hidden = false;
  }

  function bindLiveNow() {
    try {
      if (window.RoverLive && typeof window.RoverLive.onNow === "function") {
        window.RoverLive.onNow(paintThreadNow);
      }
    } catch (e) { /* the rail is an optional view */ }
  }

  /* the receipt ------------------------------------------------------- */

  var CHARS_RE = /(\d+)\s*chars?\b/;

  function tailPath(value) {
    var parts = String(value || "").split(/[\\/]+/).filter(Boolean);
    if (!parts.length) return "";
    return parts.length <= 2 ? parts.join("/") : "…/" + parts.slice(-2).join("/");
  }

  function evidenceLine(item) {
    var data = item.data || {};
    var detail = String(item.detail || "").trim();
    if (item.kind === "file") {
      var where = tailPath(data.path);
      var hash = String(data.sha256 || "");
      var what = where && hash ? where + " · " + hash.slice(0, 8) : where;
      if (what) return { text: what, full: String(data.path || "") + (hash ? " sha256:" + hash : "") };
    }
    if (item.kind === "command") {
      var command = String(data.command || "").trim();
      var code = data.returncode;
      if (command) {
        var exit = code === 0 || code ? " · exit " + code : "";
        return { text: command + exit, full: detail || command };
      }
    }
    if (item.kind === "web") {
      var url = String(data.url || "").replace(/^https?:\/\//, "").replace(/\/$/, "");
      var found = CHARS_RE.exec(detail);
      if (url) return { text: url + (found ? " · " + found[1] + " characters came back" : ""), full: detail || url };
    }
    return detail ? { text: detail, full: detail } : null;
  }

  /* What the answer carries: one line per citable fact, and one honest line
     when there is none. A turn that changed nothing says nothing at all. */
  function receiptLines(receipt) {
    if (!receipt) return [];
    var citable = (receipt.evidence || []).filter(function (item) { return item && item.ok; });
    if (receipt.verified) {
      return citable.slice(0, 3).map(evidenceLine).filter(Boolean);
    }
    var problem = (receipt.problems || [])[0] || receipt.claim || "";
    var sentence = problem ? "Not verified — " + problem : "Not verified";
    return [{ text: sentence, full: sentence }];
  }

  function drawReceipt(row, lines, ok) {
    if (!row || !lines.length) return;
    Array.prototype.forEach.call(row.querySelectorAll(".receipt"), function (el) { el.remove(); });
    lines.forEach(function (line) {
      var p = document.createElement("p");
      p.className = "receipt";
      p.dataset.ok = ok ? "true" : "false";
      var dot = document.createElement("span");
      dot.className = "receipt-dot";
      dot.setAttribute("aria-hidden", "true");
      var text = document.createElement("span");
      text.className = "receipt-text";
      text.textContent = line.text;
      p.title = line.full || line.text;
      p.appendChild(dot);
      p.appendChild(text);
      row.appendChild(p);
    });
  }

  function settleReceipt(row, receipt) {
    if (!receipt) return;
    drawReceipt(row, receiptLines(receipt), !!receipt.verified);
  }

  /* When the structured record never arrived — a stored result older than the
     layer, a stream that dropped one event — the answer's own sentence is
     still the honest line, drawn the same way. */
  function settleNote(row) {
    if (!row) return;
    var reply = row.querySelector(".reply");
    var note = reply && reply.dataset.note;
    if (!note || row.querySelector(".receipt")) return;
    var ok = note.indexOf("Not verified") !== 0;
    drawReceipt(row, [{ text: note, full: note }], ok);
  }

  /* what the footer owes a person --------------------------------------- */

  function whereItAnswered(tier) {
    /* One fact, in the line a person reads after a turn: did the words stay
       here? The model ref, the tier word and the routing reason are all in
       Systems; repeating them here was three concepts in a status line. */
    return tier === "local" ? "answered on this machine" : "words leave this machine";
  }

  function routingLine() {
    if (!routingNow || !routingNow.model) return "";
    return whereItAnswered(routingNow.tier);
  }

  /* how this turn was answered: compact in the line, full in its tooltip */
  function telemetryLine(t) {
    if (!t || typeof t !== "object") return "";
    var bits = [];
    var ms = Number(t.elapsed_ms || 0);
    if (ms > 0) bits.push(ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms) + "ms");
    var tok = Number(t.total_tokens || 0);
    if (tok > 0) bits.push(tok >= 1000 ? (tok / 1000).toFixed(1) + "k tok" : tok + " tok");
    if (t.truncated) bits.push("cut short");
    return bits.join(" · ");
  }

  function telemetryTitle(t) {
    if (!t || typeof t !== "object") return "";
    var bits = [];
    if (t.model) bits.push(String(t.model));
    if (t.returned_model && t.returned_model !== t.model) bits.push("served by " + String(t.returned_model));
    if (t.tier) bits.push("tier " + String(t.tier));
    var ms = Number(t.elapsed_ms || 0);
    if (ms > 0) bits.push((ms / 1000).toFixed(1) + "s");
    if (Number(t.total_tokens || 0) > 0) {
      bits.push(Number(t.prompt_tokens || 0) + " in / " + Number(t.completion_tokens || 0) + " out");
    }
    if (Number(t.steps || 0) > 0) bits.push(t.steps + " step" + (Number(t.steps) === 1 ? "" : "s"));
    if (t.finish_reason && t.finish_reason !== "stop") bits.push("finish: " + String(t.finish_reason));
    return bits.join(" · ");
  }

  /* ------------------------------------------------------- the stored answer */

  /* The run stream is a live channel, not the record. When it ends without an
     answer — a dropped socket, a cancelled turn, a step that died mid-sentence —
     the gateway still holds the turn's result, so ask it instead of showing an
     empty thread. */
  function fetchStoredAnswer(id, reply, options) {
    if (!id) return Promise.resolve(false);
    var opts = options || {};
    return fetch("/jobs/" + encodeURIComponent(id) + "/result", { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (body) {
        var result = (body && body.result) || null;
        var text = result && (result.response || result.text || result.output || "");
        if (!text) return false;
        answer(reply, plain(text));
        if (result.telemetry && typeof result.telemetry === "object") telemetryNow = result.telemetry;
        /* The stored result carries the same plan and receipt the stream did,
           so a dead socket costs the person nothing but the live progress. */
        if (result.plan && result.plan.steps && result.plan.steps.length) drawPlan(result.plan.steps, false);
        if (result.receipt) settleReceipt(reply.parentNode, result.receipt);
        settleNote(reply.parentNode);
        mood("idle");
        return true;
      })
      .catch(function () { return false; })
      .then(function (ok) {
        if (!ok && opts.whenMissed) answer(reply, opts.whenMissed, opts.tone || "quiet");
        return ok;
      });
  }

  /* --------------------------------------------------------------- one turn */

  function say(text) {
    if (!text || busy) return;
    /* A typed turn takes the room: a microphone left open by the live call
       would otherwise hand its next transcript to close() while this turn is
       busy, cancelling it via stop() and submitting the overheard words. */
    if (ear.state !== "off") ear.abort();
    lastSaid = String(text);
    closeSlashMenu();
    var firstContact = restored && !hadTurns && saidCount() === 0 && looksLikeFirstContact(text);
    var made = exchange(text);
    var reply = made.reply;
    clearPlan();
    routingNow = null;
    degradedNow = null;
    telemetryNow = null;
    setBusy(true);
    live("turn_start", text);
    under("");
    player.reset();
    speak.spoken = 0;
    speak.source = "";
    speak.muted = false;
    speak.noise = false;

    /* "What can you help me with?" on first contact is answered from the
       product's own measured state, not from the model. The model used to
       answer it from the tool inventory: twenty lines of internals and a
       privacy claim it could not verify. The card below says four things, the
       resolver's own privacy sentence, and hides every other family behind
       one word. */
    if (firstContact) {
      firstLook(made.row, reply);
      live("turn_end", "answered from what is available here");
      searchRefresh();
      return;
    }

    /* The room heard you before the model did. Measured on this PC: the row
       is in the DOM 3 ms after Enter, the first model token often seconds
       later — an empty bubble for that long is the spinner this replaces.
       The first real token (or agent_response) overwrites it. */
    var work = doingBegin(made.row);
    doingPhase(work, "working", "thinking");
    reply.dataset.ack = "true";
    reply.textContent = "On it.";

    if (modelInfo.kind === "stub") {
      answer(reply, "I cannot answer — no model is reachable on this machine. " +
        (modelInfo.fix ? "Fix it with: " + modelInfo.fix : ""), "quiet");
      setBusy(false);
      mood("error");
      under("no model - nothing was sent", "bad");
      live("turn_end", "no model reachable");
      doingEnd(work, "failed");
      /* This turn also ends here: an open find bar must see its new row. */
      searchRefresh();
      if (liveCall.on) liveCall.stop(true, "live call ended \u2014 no model is reachable");
      $("#say").focus();
      return;
    }

    var controller = new AbortController();
    abort = controller;
    var seen = false;
    var sawApproval = false;
    var raw = "";
    var deltaBreak = false;
    var failed = "";

    fetch("/stream/command", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        text: text, platform: "web", user_id: "local", prefer: "chat", stream: true, session_id: sessionId
      }),
      signal: controller.signal
    }).then(function (resp) {
      if (resp.status === 401) throw new Error("this service needs its access token — add ?token=… to the address once");
      if (resp.status === 400) throw new Error("Rover rejected the message");
      jobId = resp.headers.get("X-Rover-Job") || "";
      if (validRunId(jobId)) {
        made.row.dataset.runId = jobId;
        drawVerdict(made.row);
      }
      if (!resp.body || !resp.body.getReader) throw new Error("this browser cannot stream responses");
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";

      function handle(block) {
        var ev = "message";
        var data = "";
        block.split("\n").forEach(function (line) {
          if (line.indexOf("event: ") === 0) ev = line.slice(7).trim();
          else if (line.indexOf("data: ") === 0) data += line.slice(6);
        });
        if (!data) return;
        var payload;
        try { payload = JSON.parse(data); } catch (e) { return; }
        var d = payload.data || payload;
        doingEvent(work, ev, d);
        /* Each model call in a tool turn is its own answer segment. Mark a
           paragraph boundary so the next streamed text is not glued onto the
           previous sentence ("...now.Fresh state is in..."). */
        if (ev === "step_started" || ev === "fast_turn_fallback" || ev === "tool_call" ||
            ev === "tool_result" || ev === "result_nudge" || ev === "steer_applied") {
          deltaBreak = true;
        }
        /* A turn that calls tools never speaks its deltas or step narration:
           only the final agent_response is worth saying out loud. */
        if (ev === "tool_call" || ev === "tool_result") speak.tool();

        if (ev === "approval_resolved") {
          /* Resolved while the turn was still streaming: the turn carries on,
             so it must not end labelled "waiting for your approval". */
          sawApproval = false;
          live("tool", String(d.tool || "the action") + " " + (String(d.decision || "").toLowerCase() === "approve" ? "approved" : "denied"));
          return;
        }
        if (ev === "llm_delta" && d.text) {
          seen = true;
          if (deltaBreak) {
            var kept = raw.replace(/\s+$/, "");
            if (kept) raw = kept + "\n\n";
            deltaBreak = false;
          }
          raw += d.text;
          answer(reply, plain(raw));
          keepPinned();
          return;
        }
        if (ev === "agent_response") {
          /* The runtime's own answer wins over the delta accumulation: deltas
             can be cut mid-sentence by a step boundary. */
          if (d.text) {
            seen = true;
            answer(reply, plain(d.text));
            speak.final(d.text);
            live("answer", String(d.text).slice(0, 80));
          }
          if (d.degraded && d.degraded.active) degradedNow = d.degraded;
          if (d.telemetry && typeof d.telemetry === "object") telemetryNow = d.telemetry;
          return;
        }
        if (ev === "approval_required") {
          sawApproval = true;
          reply.dataset.streaming = "false";
          var ask = d.approval_request || d.request || {};
          live("approval", ask.title || "waiting for you");
          approvalCard(reply, ask);
          return;
        }
        if (ev === "tool_call") {
          /* With a plan on screen the rail is the progress: a raw tool name in
             the one line under the input would be the second voice. */
          live("tool", String(d.tool || "using a tool"));
          under(plan.live && plan.steps.length ? "" : "working · " + String(d.tool || "using a tool"), "");
          return;
        }
        if (ev === "plan_ready") {
          live("plan", (d.steps || []).length + " steps");
          drawPlan(d.steps || [], true);
          return;
        }
        if (ev === "plan_step") {
          var at = Number(d.step || 0) - 1;
          live("step", String(d.step || "") + " " + String(d.status || ""));
          if (plan.steps.length && at >= 0 && at < plan.steps.length) {
            plan.steps[at].status = String(d.status || plan.steps[at].status);
            paintPlan();
          }
          return;
        }
        if (ev === "plan_finished") {
          drawPlan(d.steps && d.steps.length ? d.steps : plan.steps, false);
          return;
        }
        if (ev === "receipt") {
          live("receipt", String(d.verdict || d.status || "checked"));
          settleReceipt(reply.parentNode, d);
          return;
        }
        if (ev === "routing_decision") {
          routingNow = d;
          /* The first answer's sentence follows the route that really ran,
             the same rule the footer follows. A turn that lands somewhere
             other than the resolver planned must not leave the card above it
             claiming the old route. */
          var look = $("#thread .first-look");
          var privacy = look && look.querySelector(".first-look-privacy");
          if (privacy && d && d.tier) {
            var where = whereItAnswered(d.tier);
            privacy.textContent = where.charAt(0).toUpperCase() + where.slice(1) + ".";
            if (d.reason) privacy.title = String(d.reason);
          }
          return;
        }
        if (ev === "mission_finished" && d.state === "failed") {
          failed = (d.failure && (d.failure.reason || d.failure.message)) || "that did not finish";
          return;
        }
        if (ev === "run_error" && d.error) failed = String(d.error);
      }

      function pump() {
        return reader.read().then(function (r) {
          if (r.done) return;
          buf += decoder.decode(r.value, { stream: true });
          var blocks = buf.split("\n\n");
          buf = blocks.pop();
          blocks.forEach(function (b) { if (b.trim()) handle(b); });
          keepPinned();
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      if (err && err.name === "AbortError") {
        answer(reply, plain(raw) || "Stopped.", raw ? null : "quiet");
        searchRefresh();
        return;
      }
      failed = err && err.message ? err.message : "the stream failed";
      /* The socket is the thing that broke, not the turn: the stored result is
         still worth asking for before saying anything failed. */
      return fetchStoredAnswer(jobId, reply, {}).then(function (ok) {
        if (!ok && !reply.textContent) answer(reply, "", "quiet");
      });
    }).then(function () {
      if (controller.signal.aborted || sawApproval) return;
      if (!seen && (reply.dataset.ack === "true" || !reply.textContent)) {
        return fetchStoredAnswer(jobId, reply, {
          whenMissed: failed ? "That did not finish — " + failed : "Nothing came back. Rover did not finish this turn.",
          tone: "quiet"
        });
      }
      return null;
    }).then(function () {
      if (controller.signal.aborted) return;
      reply.dataset.streaming = "false";
      setBusy(false);
      live("turn_end", sawApproval ? "waiting for your approval" : (failed ? "stopped with an error" : "turn finished"));
      doingEnd(work, sawApproval ? "waiting" : (failed ? "failed" : "done"));
      if ((!reply.textContent || reply.dataset.ack === "true") && !sawApproval) {
        answer(reply, "Nothing came back.", "quiet");
      }
      if (!sawApproval) speak.flush();
      if (liveCall.on && !sawApproval) liveCall.schedule(250);
      if (reply.dataset.tone === "quiet") mood("error");
      settleNote(reply.parentNode);
      /* A turn that ended while the find bar was open: rebuild its marks and
         row filter from the final words, not from the streamed half-text. */
      searchRefresh();
      var routed = reply.dataset.tone === "quiet" ? ""
        : (degradedNow ? String(degradedNow.status_line || "") : (routingLine() || modelLabel));
      var tele = reply.dataset.tone === "quiet" ? "" : telemetryLine(telemetryNow);
      under([routed || modelLabel, tele].filter(Boolean).join(" · "));
      $("#under").title = degradedNow ? String(degradedNow.notice || "")
        : [modelRef, privacyFull || (routed ? String(routingNow.reason || "") : ""),
           telemetryTitle(telemetryNow)].filter(Boolean).join(" · ");
      /* A hands-free call cannot press an approval card. End it cleanly here
         instead of leaving the call on with no microphone and no turn. */
      if (liveCall.on && sawApproval) liveCall.stop(true, "live call ended \u2014 this action needs your approval");
      $("#say").focus();
      loadSurvey();
    }).catch(function () {
      setBusy(false);
      live("turn_end", "turn failed");
      doingEnd(work, "failed");
      searchRefresh();
      /* The terminal catch must not strand a live call: reschedule, or end it
         cleanly if the turn was waiting on an approval card. */
      if (liveCall.on) {
        if (sawApproval) liveCall.stop(true, "live call ended \u2014 this action needs your approval");
        else liveCall.schedule(250);
      }
    });
  }

  function stop() {
    if (!busy) return;
    if (abort) abort.abort();
    interruptVoice();
    /* A stopped turn is no longer working through a step: the rail keeps what
       was proved and stops claiming a step is in progress. */
    if (plan.live) {
      plan.live = false;
      paintPlan();
    }
    if (jobId) {
      fetch("/jobs/" + encodeURIComponent(jobId) + "/cancel", { method: "POST", headers: headers() })
        .catch(function () { /* the abort already ended the socket */ });
    }
    under("stopped");
    setBusy(false);
    live("turn_end", "stopped");
    doingEnd(doingCurrent, "stopped");
    if (liveCall.on) liveCall.schedule(300);
    $("#say").focus();
  }

  /* ------------------------------------------------------------------ voice */

  /* Speech is an enhancement, never a dependency: if any piece of it is missing
     the room says which piece in one sentence and the text path is untouched.

     Three moving parts:
       player  — one <audio> element and a queue of clips, cut off at once when
                 the person speaks or presses stop;
       speak   — asks the gateway for a clip per sentence as the answer streams,
                 so the first words play while the rest is still arriving;
       ear     — microphone capture, 16 kHz PCM16 straight from an AudioWorklet
                 or a ScriptProcessor, with live partial text on the way.
  */

  var voice = { enabled: true, stt: null, tts: null, bargeIn: false, rate: 165, reason: "", note: "" };

  /* Barge-in tuning: while Rover is audible the person must be clearly louder
     (0.045 RMS vs the 0.012 speech floor) for 320 ms before it counts. */
  var ECHO_LEVEL = 0.045;
  var ECHO_TAIL_MS = 600;
  var BARGE_CONFIRM_MS = 320;

  var player = (function () {
    var el = null;
    var queue = [];
    var generation = 0;
    var clipSeq = 0;
    var active = 0;          /* token of the clip the element is meant to play */
    var api = null;

    /* One failed clip must never wedge the queue: a play() rejection and the
       element's error event can both report the same broken clip, so only the
       clip that is still active may advance, and it advances exactly once. */
    function fail(token) {
      if (!token || token !== active) return;
      active = 0;
      api.next();
    }

    api = {
      element: function () {
        if (!el) {
          el = new Audio();
          el.preload = "auto";
          el.addEventListener("playing", function () {
            mood("speaking");
            notePlaying(true);
          });
          el.addEventListener("ended", function () {
            if (!active) return;
            active = 0;
            api.next();
          });
          el.addEventListener("error", function () {
            if (!active || !el.error) return;
            fail(active);
          });
          el.addEventListener("pause", function () { notePlaying(false); });
        }
        return el;
      },
      push: function (clip, gen) {
        if (gen < generation) return;              /* already interrupted */
        generation = gen;
        queue.push(clip);
        if (queue.length === 1) this.start();
        return queue.length;
      },
      start: function () {
        var clip = queue[0];
        if (!clip) return;
        var audio = this.element();
        clipSeq += 1;
        var token = clipSeq;
        active = token;
        audio.src = clip.audio_url;
        var played;
        try {
          played = audio.play();
        } catch (err) {
          fail(token);
          return;
        }
        if (played && played.catch) played.catch(function () { fail(token); });
      },
      next: function () {
        active = 0;
        queue.shift();
        if (!queue.length) liveCall.spokeAt = Date.now();
        if (!queue.length) { mood(busy ? "busy" : "idle"); liveCall.schedule(300); return; }
        this.start();
      },
      reset: function () {
        queue = [];
        active = 0;
        generation += 1;
        if (el) { el.pause(); el.removeAttribute("src"); el.load(); }
        mood(busy ? "busy" : "idle");
      },
      busy: function () { return queue.length > 0; }
    };
    return api;
  })();

  function notePlaying(playing) {
    if (!voice.tts || !voice.tts.available) return;
    fetch("/voice/live/playing", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ session_id: sessionId, playing: !!playing })
    }).catch(function () { /* the mood is cosmetic; never a failure */ });
  }

  /* Cut Rover's voice off now: stop the local queue and tell the gateway this
     session's output generation is stale, so clips still being synthesized
     never play after the person has started talking. */
  function interruptVoice() {
    player.reset();
    fetch("/voice/speak/stop", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ session_id: sessionId })
    }).catch(function () { /* the local queue is already silent */ });
  }

  var speak = {
    spoken: 0,       /* plain-text characters of the turn's brief speech already handed to the gateway */
    source: "",      /* brief speech already asked for this turn; also the once-per-turn guard */
    off: false,      /* set once when there is no local voice at all */
    muted: false,    /* a live call ended mid-answer: do not speak the rest of it */
    noise: false,    /* this turn used tools; only its final answer may be spoken */
    generation: 0,
    pending: 0,      /* clips still being fetched; a live call waits for these */

    /* What is worth saying out loud: plain prose, no markup, no code, no URLs
       and at most two sentences inside a short budget. Long answers stay on
       screen; the voice gives the headline, not the essay. */
    brief: function (raw) {
      var text = plain(raw || "");
      if (!text) return "";
      text = text
        .replace(/```[\s\S]*?(```|$)/g, " ")
        .replace(/`([^`]*)`/g, "$1")
        .replace(/!\[[^\]]*\]\([^)]*\)/g, " ")
        .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
        .replace(/\b(?:https?:\/\/|www\.)\S+?(?=[.,;:!?]*(?:\s|$))/gi, " ")
        .replace(/^\s{0,3}(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+)+/gm, " ")
        .replace(/[*_~`]+/g, "")
        .replace(/\|/g, " ")
        .replace(/\s+/g, " ")
        .replace(/\s+([.,;:!?])/g, "$1")
        .trim();
      if (!text) return "";
      var sentences = text.replace(/([.!?])\s+/g, "$1\u0002").split("\u0002");
      var limit = 200;
      var out = "";
      for (var i = 0; i < sentences.length && i < 2; i++) {
        var sentence = sentences[i].trim();
        if (!sentence) continue;
        var candidate = out ? out + " " + sentence : sentence;
        if (candidate.length <= limit) { out = candidate; continue; }
        if (!out) {
          var cut = sentence.slice(0, Math.max(1, limit - 3));
          var space = cut.lastIndexOf(" ");
          if (space > 0) cut = cut.slice(0, space);
          return cut.replace(/[,;:\-\s]+$/, "") + "...";
        }
        break;
      }
      return out;
    },

    /* A tool step marks the turn as noisy: deltas never reach speech, and the
       turn's final answer is the only thing worth saying. */
    tool: function () {
      this.noise = true;
    },

    /* The final answer (agent_response or the turn-end fallback). Speak one
       short brief per turn; a repeated call with the same turn is ignored. */
    final: function (text) {
      if (this.off || this.muted || !voice.tts || !voice.tts.available) return;
      if (this.source) return;
      var body = this.brief(text);
      if (!body && String(text || "").trim()) body = "The answer is on screen.";
      if (!body) return;
      this.source = body;
      this.spoken = body.length;
      this.ask(body);
    },

    /* Anything still unspoken when the turn ends. A turn that used tools only
       speaks through agent_response: the last visible text can be a step's
       narration ("let me check..."), which is not the answer. */
    flush: function () {
      if (this.off || this.muted || !voice.tts || !voice.tts.available) return;
      if (this.source || this.noise) return;
      var text = $("#thread .exchange:last-child .reply");
      if (text) this.final(text.textContent || "");
    },

    /* Ending a live call silences the rest of the answer: whatever is queued
       or still being fetched is dropped (the generation bump makes late
       /voice/speak responses stale) and stream/final/flush stay quiet
       until the next turn or a fresh conversation. */
    mute: function () {
      this.muted = true;
      this.spoken = 0;
      this.source = "";
      this.noise = false;
      this.pending = 0;
      this.generation += 1;
    },

    ask: function (text) {
      var self = this;
      var gen = player.generation;
      var sgen = this.generation;
      this.pending += 1;
      fetch("/voice/speak", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ text: text, session_id: sessionId })
      }).then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (body) {
          if (sgen !== self.generation) return;   /* a new conversation let this speech go */
          if (body && body.redacted) under("kept a secret out of speech", "");
          if (!body || !body.success) {
            var why = body && body.error ? "speech stays on screen — " + body.error : "";
            if (why && !self.off) {
              self.off = true;
              under(why, "bad");
            }
            self.pending = Math.max(0, self.pending - 1);
            /* Keep the reason on the footer: fail() would otherwise replace it
               with the generic "the voice stopped answering" sentence. */
            liveCall.fail(why);
            return;
          }
          (body.clips || []).forEach(function (clip) { player.push(clip, gen); });
          self.pending = Math.max(0, self.pending - 1);
          if (!self.pending && !player.busy()) liveCall.schedule(250);
        })
        .catch(function () {
          if (sgen !== self.generation) return;
          self.pending = Math.max(0, self.pending - 1);
          liveCall.fail();
        });
    },

    /* Drop everything this voice still believes about the old conversation:
       no more speech is asked for, late replies are ignored, and a live call
       is not left waiting on clips that will never arrive. */
    reset: function () {
      this.spoken = 0;
      this.source = "";
      this.pending = 0;
      this.muted = false;
      this.noise = false;
      this.generation += 1;
    }
  };

  /* the microphone ------------------------------------------------------- */

  var ear = {
    state: "off",
    listenId: "",
    failure: "",

    /* Tell the gateway a listen session is no longer wanted. Safe to call
       with an empty id: a listen that never opened has nothing to cancel. */
    cancelListen: function (id) {
      if (!id) return;
      fetch("/voice/live/cancel", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ id: id })
      }).catch(function () {});
    },
    ctx: null,
    node: null,
    sink: null,
    stream: null,
    source: null,
    rate: 16000,
    pending: [],
    pendingSamples: 0,
    sentSamples: 0,
    totalSamples: 0,
    inFlight: false,
    speechHeardAt: 0,
    lastVoiceAt: 0,
    startedAt: 0,
    latched: false,
    text: "",
    bargeAt: 0,      /* first loud frame of a possible barge-in over Rover's voice */
    openSeq: 0,      /* invalidates a microphone open/teardown that is still in flight */

    supported: function () {
      return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia &&
        (window.AudioContext || window.webkitAudioContext));
    },

    start: function (opts) {
      var passive = !!(opts && opts.passive);
      var self = this;
      if (this.state !== "off") return Promise.resolve();
      if (!voice.stt || !voice.stt.available) return Promise.reject(new Error(voice.reason || "no local speech-to-text"));
      /* Mark the open synchronously so two scheduled checks can never open two
         microphones at once while getUserMedia is still pending. */
      this.state = "opening";
      this.failure = "";
      this.openSeq += 1;
      var seq = this.openSeq;
      /* Pressing the microphone is an interruption: speak first, listen second.
         The live call's own passive re-open while an answer is playing must NOT
         cut that answer off, so only a person's press resets the player. */
      if (!passive) interruptVoice();

      return fetch("/voice/live/start", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        /* The browser already knows what language it is speaking; saying so
           spares the transcriber a detection pass on every partial. */
        body: JSON.stringify({ session_id: sessionId, language: (navigator.language || "") })
      }).then(function (r) { return r.json(); }).then(function (body) {
        if (seq !== self.openSeq) {
          /* The call ended while the server was opening this listen. Cancel the
             session we just learned about so an aborted press leaves nothing
             waiting on the gateway. */
          if (body && body.id) self.cancelListen(body.id);
          return null;
        }
        if (!body || !body.success) throw new Error(body && (body.error || body.fix) || "the microphone could not open");
        self.listenId = body.id;
        return navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
        });
      }).then(function (stream) {
        if (seq !== self.openSeq || !stream) {
          if (stream) { try { stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) {} }
          return false;
        }
        self.stream = stream;
        var Ctx = window.AudioContext || window.webkitAudioContext;
        var ctx;
        try { ctx = new Ctx({ sampleRate: 16000 }); } catch (e) { ctx = new Ctx(); }
        self.ctx = ctx;
        self.rate = ctx.sampleRate;
        self.source = ctx.createMediaStreamSource(stream);
        self.node = ctx.createScriptProcessor(2048, 1, 1);
        self.node.onaudioprocess = function (event) { self.frame(event.inputBuffer.getChannelData(0)); };
        /* A ScriptProcessor only runs while it reaches the destination, and the
           microphone must never reach the speakers — hence a silent sink. */
        self.sink = ctx.createGain();
        self.sink.gain.value = 0;
        self.source.connect(self.node);
        self.node.connect(self.sink);
        self.sink.connect(ctx.destination);
        self.pending = [];
        self.pendingSamples = 0;
        self.sentSamples = 0;
        self.totalSamples = 0;
        self.voicedSamples = 0;
        self.text = "";
        self.startedAt = Date.now();
        self.speechHeardAt = 0;
        self.lastVoiceAt = 0;
        self.bargeAt = 0;
        self.failure = "";
        self.state = "listening";
        micState("listening");
        mood("listening");
        if (!passive) {
          $("#say").value = "";
          under("listening — hold, or talk and pause", "");
        }
        return true;
      }).catch(function (err) {
        if (seq !== self.openSeq) return false;   /* stopped or aborted while opening */
        self.state = "off";
        /* The server already opened a listen session for this press: cancel it
           before teardown drops the id, or it sits waiting on the gateway. */
        var orphan = self.listenId;
        self.teardown();
        self.cancelListen(orphan);
        var name = err && err.name;
        var message = name === "NotAllowedError"
          ? "microphone permission was refused — allow it in the address bar to talk"
          : (name === "NotFoundError" || name === "DevicesNotFoundError")
            ? "no microphone was found — connect one, or type instead"
            : (name === "NotReadableError" || name === "TrackStartError")
              ? "the microphone is busy or could not be read — close any other app using it, or type instead"
              : name === "SecurityError"
                ? "the microphone is blocked on this page — open the room on localhost or https"
                : name === "TypeError"
                  ? "Rover did not answer — check the connection, then try again"
                  : (err && err.message) || "the microphone could not open";
        self.failure = message;
        under(message, "bad");
        micState("off");
        mood("idle");
        throw err;
      });
    },

    /* One 2048-sample block of real microphone audio. */
    frame: function (samples) {
      var now = Date.now();
      var level = 0;
      for (var i = 0; i < samples.length; i++) level += samples[i] * samples[i];
      level = Math.sqrt(level / samples.length);
      barLevel(level);
      /* Barge-in: while Rover may be audible (a clip queued/playing, or the
         tail of its own voice) the microphone stays open but only a louder,
         sustained voice counts as the person talking over it. Browser echo
         cancellation handles most of the speaker bleed; this second gate
         keeps Rover from interrupting itself when cancellation is weak. */
      var guarding = !!(liveCall && liveCall.on &&
        (player.busy() || (liveCall.spokeAt && now - liveCall.spokeAt < ECHO_TAIL_MS)));
      var loud = level > (guarding ? ECHO_LEVEL : 0.012);
      if (guarding) {
        if (loud) {
          if (!this.bargeAt) this.bargeAt = now;
          if (now - this.bargeAt < BARGE_CONFIRM_MS) loud = false;
        } else {
          this.bargeAt = 0;
        }
      } else {
        this.bargeAt = 0;
      }
      if (loud) {
        if (!this.speechHeardAt) this.speechHeardAt = now;
        this.lastVoiceAt = now;
      }
      var pcm = toPcm16(samples, this.rate, 16000);
      if (pcm.length) {
        this.pending.push(pcm);
        this.pendingSamples += pcm.length / 2;
        this.totalSamples += pcm.length / 2;
        if (loud) this.voicedSamples += pcm.length / 2;
      }
      /* Partial cadence: the first request leaves as soon as there is enough
         voiced audio to be words rather than a breath, the rest follow at a
         steady 500 ms. Waiting for a fixed chunk regardless of voice made the
         first partial cost 480 ms of someone else's silence. */
      var waited = ((this.totalSamples - this.sentSamples) / 16000) * 1000;
      var firstWords = this.sentSamples === 0 && this.voicedSamples >= 320 * 16;
      if (!this.inFlight && (firstWords || (this.sentSamples > 0 && waited >= 500))) this.send();
      if (this.speechHeardAt && now - this.lastVoiceAt > 900) this.finish();
      else if (now - this.startedAt > 30000) this.finish();
    },

    /* A chunk or partial that failed ends this listen. The server session is
       cancelled if it still exists, the footer says what happened unless an
       answer is playing, and the live call moves on instead of posting into a
       dead listen forever. */
    lost: function () {
      if (this.state === "off") return;
      this.abort();
      if (!(liveCall.on && (busy || player.busy() || speak.pending > 0))) under("the transcript did not come back", "bad");
      liveCall.miss(600);
    },

    send: function () {
      var self = this;
      if (!this.pending.length || this.inFlight) return;
      var seq = this.openSeq;
      var blob = concatBytes(this.pending);
      this.pending = [];
      this.sentSamples = this.totalSamples;
      this.inFlight = true;
      fetch("/voice/live/chunk", {
        method: "POST",
        headers: headers({ "X-Rover-Listen": this.listenId, "Content-Type": "application/octet-stream" }),
        body: blob
      }).then(function (r) {
        return r.json().catch(function () { return null; });
      }).then(function (body) {
        /* The listen was aborted or replaced while this chunk was in flight:
           its late partial must not touch the input line. */
        if (seq !== self.openSeq) return;
        self.inFlight = false;
        if (!body || body.success === false) { self.lost(); return; }
        if (body.text && body.text !== self.text) {
          self.text = body.text;
          $("#say").value = self.text;
        }
        if (self.state === "stopping") {
          /* finish() waits for the chunk in flight; send the tail one chunk at
             a time, then ask for the final transcript. */
          if (self.pending.length) self.send();
          else self.close();
        }
      }).catch(function () {
        if (seq !== self.openSeq) return;
        self.inFlight = false;
        self.lost();
      });
    },

    finish: function () {
      if (this.state !== "listening") return;
      this.state = "stopping";
      micState("transcribing");
      mood(busy ? "busy" : "idle");
      /* Never start a second chunk alongside the one in flight. Its completion
         sends any queued tail, then closes; if nothing is in flight, do that
         now. Closing while a chunk is in flight let its late partial overwrite
         the next utterance. */
      if (this.inFlight) return;
      if (this.pending.length) this.send();
      else this.close();
    },

    close: function () {
      var self = this;
      var id = this.listenId;
      this.state = "closed";
      this.teardown();
      var seq = this.openSeq;
      fetch("/voice/live/stop", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ id: id })
      }).then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (body) {
          /* The call ended (or another listen began) while stop was in flight:
             a late transcript must not start a turn or count as a miss. */
          if (seq !== self.openSeq || self.state !== "closed") return;
          self.state = "off";
          micState("off");
          /* A silent passive listen during a running turn or answer is not a
             missed turn: keep listening without flashing an error under the
             answer the person is listening to. */
          var waiting = liveCall.on && (busy || player.busy() || speak.pending > 0);
          if (!body || !body.success) {
            if (!waiting) under(body && body.error === "no speech detected" ? "heard nothing — try again" : (body && body.error) || "nothing was heard", "quiet");
            liveCall.miss(450);
            return;
          }
          var text = String(body.text || self.text || "").trim();
          $("#say").value = "";
          if (!text) { if (!waiting) under("heard nothing", "quiet"); liveCall.miss(450); return; }
          under("");
          /* Talking over an answer is an interruption: cut the voice first, then
             end the turn so the person's words become the next turn instead of
             being dropped. */
          if (busy) stop();
          else if (player.busy() || speak.pending > 0) interruptVoice();
          liveCall.markHeard();
          say(text);
          if (liveCall.on) liveCall.schedule(300);
        })
        .catch(function () {
          if (seq !== self.openSeq || self.state !== "closed") return;
          self.state = "off";
          micState("off");
          if (!(liveCall.on && (busy || player.busy() || speak.pending > 0))) under("the transcript did not come back", "bad");
          liveCall.miss(600);
        });
    },

    teardown: function () {
      this.openSeq += 1;
      if (this.node) { try { this.node.disconnect(); } catch (e) {} this.node.onaudioprocess = null; }
      if (this.source) { try { this.source.disconnect(); } catch (e) {} }
      if (this.sink) { try { this.sink.disconnect(); } catch (e) {} }
      if (this.stream) this.stream.getTracks().forEach(function (t) { t.stop(); });
      if (this.ctx) { try { this.ctx.close(); } catch (e) {} }
      this.node = this.source = this.sink = this.stream = this.ctx = null;
      this.inFlight = false;
      this.speechHeardAt = 0;
      this.bargeAt = 0;
      this.listenId = "";
      barLevel(0);
    },

    abort: function () {
      var id = this.listenId;
      this.state = "off";
      this.teardown();
      micState("off");
      mood(busy ? "busy" : "idle");
      this.cancelListen(id);
    }
  };

  /* the call button ------------------------------------------------------ */

  /* A live call is hands-free conversation: the microphone opens, the words
     go in as a turn like any other, the answer is spoken, and when the voice
     stops the microphone opens again. Pressing the button again ends it, and
     a microphone or voice that fails ends it too, with the reason already on
     the footer. No timer runs on its own: every wait is one scheduled check. */
  var liveCall = {
    on: false,
    timer: 0,
    emptyStreak: 0,
    spokeAt: 0,
    MAX_EMPTY: 5,

    /* A real transcript: the call is working, reset the noise counter and
       remember when Rover last spoke so the microphone ignores the tail. */
    markHeard: function () {
      this.emptyStreak = 0;
      this.spokeAt = Date.now();
    },

    /* An empty or lost transcript: five in a row ends the call instead of
       reopening the microphone forever. Returns true when the call ended. */
    markEmpty: function () {
      this.emptyStreak += 1;
      if (this.emptyStreak < this.MAX_EMPTY) return false;
      if (this.timer) { clearTimeout(this.timer); this.timer = 0; }
      this.on = false;
      this.emptyStreak = 0;
      this.refresh();
      /* opening, stopping and closed (a /voice/live/stop in flight) all own a
         pending result that must be invalidated when the call ends. */
      if (ear.state !== "off") ear.abort();
      under("live call ended \u2014 nothing was heard for a while", "quiet");
      return true;
    },

    /* No usable speech this listen: during an active turn or answer just keep
       listening (a silent 30 s window must not count toward ending the call);
       when the room is genuinely idle, five empty turns in a row end the call. */
    miss: function (delay) {
      if (this.on && (busy || player.busy() || speak.pending > 0)) { this.schedule(120); return; }
      if (!this.markEmpty()) this.schedule(delay || 450);
    },

    canTalk: function () {
      return !!(voice.enabled !== false && ear.supported() && voice.stt && voice.stt.available);
    },

    refresh: function () {
      var btn = $("#call");
      if (!btn) return;
      var ok = this.canTalk();
      btn.setAttribute("aria-disabled", ok ? "false" : "true");
      btn.setAttribute("data-state", this.on ? "on" : "off");
      btn.setAttribute("aria-pressed", this.on ? "true" : "false");
      btn.setAttribute("aria-label", this.on ? "End the live call" : "Start a live call");
      btn.title = ok
        ? (this.on ? "End the live call" : "Live call: talk hands-free")
        : "Live call needs " + (voice.reason || "a local microphone and speech recognizer");
      if (!ok && this.on) this.stop(false);
    },

    toggle: function () {
      if (this.on) { this.stop(true); return; }
      if (!this.canTalk()) {
        under("live call needs " + (voice.reason || "a local speech recognizer"), "bad");
        this.refresh();
        return;
      }
      if (busy || ear.state !== "off") {
        under(busy
          ? "live call can't start during a turn — press Stop or Esc, then press the phone"
          : "live call is still finishing the last thing it heard — press the phone again in a moment", "quiet");
        return;
      }
      this.on = true;
      this.emptyStreak = 0;
      this.spokeAt = 0;
      this.refresh();
      under("live call \u2014 talk, then pause; press the phone to end", "");
      this.listen();
    },

    listen: function () {
      if (!this.on || ear.state !== "off") return;
      /* Half-duplex fallback: unless barge-in is on, never listen over a
         running turn or a voice that is still being fetched or played. */
      if (!voice.bargeIn && (busy || player.busy() || speak.pending > 0)) return;
      var self = this;
      if (!this.canTalk()) { this.fail(); return; }
      ear.start({ passive: true }).catch(function () { self.fail(ear.failure); });
    },

    /* Wait for the answer to finish being fetched and spoken, then listen. */
    schedule: function (delay) {
      if (!this.on) return;
      var self = this;
      if (this.timer) clearTimeout(this.timer);
      this.timer = setTimeout(function () { self.timer = 0; self.resume(); }, delay || 0);
    },

    resume: function () {
      if (!this.on || ear.state !== "off") return;
      if (!this.canTalk()) { this.fail(); return; }
      if (!voice.bargeIn && (busy || player.busy() || speak.pending > 0)) { this.schedule(200); return; }
      this.listen();
    },

    stop: function (tell, message) {
      if (this.timer) { clearTimeout(this.timer); this.timer = 0; }
      var was = this.on;
      this.on = false;
      this.emptyStreak = 0;
      this.refresh();
      /* Abort every non-off state, including closed: a stop response still in
         flight must not be allowed to run say()/miss() after the call ended. */
      if (ear.state !== "off") ear.abort();
      if (message || (was && tell)) {
        /* Ending the call cuts the voice for good: the clip playing now, any
           clip still being synthesized, and the rest of an answer that is
           still streaming in after the microphone has been put down. */
        interruptVoice();
        speak.mute();
        under(message || "live call ended", "quiet");
      }
    },

    fail: function (reason) {
      if (this.timer) { clearTimeout(this.timer); this.timer = 0; }
      var was = this.on;
      this.on = false;
      this.emptyStreak = 0;
      /* A voice failure ends the call and must close an open or opening mic,
         not leave it listening behind an off button. */
      if (ear.state !== "off") ear.abort();
      this.refresh();
      /* A specific reason (a refused microphone, a missing recognizer) is more
         useful than the generic "stopped answering" sentence, so keep it. */
      var why = String(reason || ear.failure || "");
      ear.failure = "";
      if (was && why) under("live call ended \u2014 " + why, "bad");
      else if (was) under("live call ended \u2014 the voice stopped answering", "quiet");
    }
  };

  function wireCall() {
    var btn = $("#call");
    if (!btn) return;
    btn.addEventListener("click", function (e) {
      e.preventDefault();
      liveCall.toggle();
    });
  }

  function toPcm16(samples, fromRate, toRate) {
    var ratio = fromRate / toRate;
    var count = Math.floor(samples.length / ratio);
    var out = new DataView(new ArrayBuffer(count * 2));
    for (var i = 0; i < count; i++) {
      var pos = i * ratio;
      var low = Math.floor(pos);
      var frac = pos - low;
      var value = samples[low] * (1 - frac) + (samples[low + 1] !== undefined ? samples[low + 1] : samples[low]) * frac;
      value = Math.max(-1, Math.min(1, value));
      out.setInt16(i * 2, value < 0 ? value * 0x8000 : value * 0x7fff, true);
    }
    return new Uint8Array(out.buffer);
  }

  function concatBytes(list) {
    var size = 0;
    list.forEach(function (part) { size += part.length; });
    var out = new Uint8Array(size);
    var at = 0;
    list.forEach(function (part) { out.set(part, at); at += part.length; });
    return out;
  }

  function micState(state) {
    var mic = $("#mic");
    if (!mic) return;
    mic.setAttribute("data-state", state);
    mic.setAttribute("aria-label",
      state === "listening" ? "Stop listening" :
        state === "transcribing" ? "Transcribing" : "Hold to talk");
    if (voice.stt && voice.stt.available) mic.setAttribute("aria-disabled", "false");
  }

  function barLevel(level) {
    var bar = document.querySelector("#mic .mic-bar");
    if (!bar) return;
    var scale = 1 + Math.min(0.45, level * 3.2);
    bar.style.transform = "scale(" + scale.toFixed(3) + ")";
  }

  /* The control's whole contract: it is disabled *before* the click, with the
     one sentence that would enable it. */
  function voiceStatus() {
    return fetch("/voice/live/status", { headers: headers() })
      .then(function (r) { return r.json(); })
      .then(function (body) {
        /* The gateway's voice switch is the outer gate: a disabled install
           refuses both the microphone and the speaker, so neither control may
           look ready. */
        voice.enabled = !(body && body.enabled === false);
        voice.stt = (body && body.stt) || { available: false };
        voice.tts = (body && body.tts) || { available: false };
        /* Barge-in is only on when the gateway says so; anything else keeps
           the half-duplex open-mic-after-answer behaviour. */
        voice.bargeIn = !!(body && body.barge_in);
        /* Speaking speed in words per minute; the picker shows it as 1x = 165. */
        voice.rate = Number(body && body.rate) || voice.rate || 165;
        paintSpeedRow();
        if (!voice.enabled) voice.reason = "voice mode enabled (set ROVER_VOICE_ENABLED=1)";
        liveCall.refresh();
        var mic = $("#mic");
        if (!mic) return body;
        if (!ear.supported()) {
          mic.setAttribute("aria-disabled", "true");
          mic.title = "This browser cannot open a microphone";
          return body;
        }
        if (!voice.enabled) {
          mic.setAttribute("aria-disabled", "true");
          mic.title = "Voice is off: " + voice.reason;
          under("voice needs " + voice.reason, "");
          return body;
        }
        if (!voice.stt.available) {
          voice.reason = voice.stt.fix || voice.stt.reason || "local speech-to-text is not installed";
          mic.setAttribute("aria-disabled", "true");
          mic.title = "Voice is off: " + voice.reason;
          under("voice needs " + voice.reason, "");
          return body;
        }
        mic.setAttribute("aria-disabled", "false");
        mic.title = "Hold to talk";
        /* A PC with no openable capture device must say so before the first
           press, not after a failed getUserMedia. The inventory is the
           gateway's own list; when nothing in it is openable the button
           keeps its honest sentence instead of failing silently. */
        if (!voice.micChecked) {
          voice.micChecked = true;
          readJSON("/mic/devices").then(function (inv) {
            if (!inv) return;
            var openable = inv.openable || [];
            if (!openable.length) {
              mic.title = "No microphone found — connect one, or type instead";
              under("no microphone is openable on this PC yet — type to talk, or connect a mic", "");
            }
          }).catch(function () {});
        }
        if (voice.stt.first_use_download) {
          under(voice.stt.first_use_download, "");
        } else if (!voice.tts.available) {
          under("answers stay on screen — " + (voice.tts.fix || voice.tts.reason || "no local voice"), "");
        }
        return body;
      })
      .catch(function () {
        voice.enabled = false;
        liveCall.refresh();
        var mic = $("#mic");
        if (mic) { mic.setAttribute("aria-disabled", "true"); mic.title = "Voice is off: Rover did not answer"; }
        return null;
      });
  }

  /* Press and hold, or press once and talk. A quick tap latches the microphone
     open until the next press or the silence detector closes it. */
  function wireMic() {
    var mic = $("#mic");
    if (!mic) return;
    var pressedAt = 0;

    function begin(event) {
      if (event) event.preventDefault();
      if (mic.getAttribute("aria-disabled") === "true") {
        under("voice needs " + (voice.reason || "a local speech recognizer"), "bad");
        return;
      }
      if (ear.state === "listening") { ear.finish(); return; }
      if (ear.state === "transcribing") return;
      pressedAt = Date.now();
      ear.latched = false;
      ear.start().catch(function () {});
    }

    function end(event) {
      if (event) event.preventDefault();
      if (ear.state !== "listening") return;
      var held = Date.now() - pressedAt;
      if (held < 300) { ear.latched = true; return; }
      ear.finish();
    }

    mic.addEventListener("pointerdown", begin);
    mic.addEventListener("pointerup", end);
    mic.addEventListener("pointerleave", function () { if (!ear.latched) end(); });
    mic.addEventListener("click", function (e) {
      /* A latched press (quick tap) ends on the next click. */
      if (ear.latched && ear.state === "listening") { e.preventDefault(); ear.finish(); }
    });
    mic.addEventListener("keydown", function (e) {
      if (e.key === " " || e.key === "Enter") { e.preventDefault(); begin(e); }
    });
    mic.addEventListener("keyup", function (e) {
      if (e.key === " " || e.key === "Enter") end(e);
    });
  }

  /* ------------------------------------------------------------- approvals */

  /* A yellow action arrives as one card in the conversation. It is not a modal:
     the person can keep reading, and nothing steals the caret. */
  function approvalCard(reply, request) {
    /* Approving or denying is the signal here; a verdict row would be noise. */
    clearVerdict(reply.parentNode);
    if (!request || !request.id) {
      answer(reply, "This needs your approval, and the request arrived without a card to answer. Say it again to get one.", "quiet");
      return;
    }
    var card = document.createElement("div");
    card.className = "card-inline";
    card.dataset.approvalId = request.id;

    var title = document.createElement("h3");
    title.textContent = request.title || ("Approve " + (request.tool || "this action"));
    var what = document.createElement("p");
    what.textContent = request.summary || request.suggested_purpose || "It wants to change something on your machine.";
    card.appendChild(title);
    card.appendChild(what);

    var targets = (request.suggested_resources || []).join(" · ");
    if (targets) {
      var t = document.createElement("p");
      t.className = "targets";
      t.textContent = targets;
      card.appendChild(t);
    }

    /* Why it is asking and how long the ask stands, in plain sentences under
       the what/where lines rather than buried in a raw field dump. */
    var redLines = (request.safety && Array.isArray(request.safety.red_lines)) ? request.safety.red_lines : [];
    if (redLines.length) {
      var red = document.createElement("p");
      red.className = "card-note";
      red.textContent = "Touches red line" + (redLines.length === 1 ? " " : "s ") + redLines.join(", ")
        + " - it still asks first, and a grant never covers a red line.";
      card.appendChild(red);
    }
    if (request.expires_at) {
      var exp = document.createElement("p");
      exp.className = "card-note";
      exp.textContent = "This request expires at " + String(request.expires_at) + ".";
      card.appendChild(exp);
    }

    var act = document.createElement("div");
    act.className = "act";
    var yes = document.createElement("button");
    yes.type = "button";
    yes.className = "btn primary";
    yes.textContent = "Approve";
    /* The owner's own relief valve: this tool, in scope, until revoked in the
       Control room. Red lines and red-zone actions are still refused by the
       gateway - a grant can never approve those. */
    var always = document.createElement("button");
    always.type = "button";
    always.className = "btn ghost";
    always.textContent = "Always allow";
    always.title = "Approve this tool for any action in scope until you revoke it in the Control room";
    var no = document.createElement("button");
    no.type = "button";
    no.className = "btn ghost";
    no.textContent = "Deny";
    act.appendChild(yes);
    act.appendChild(always);
    act.appendChild(no);
    card.appendChild(act);
    reply.parentNode.appendChild(card);
    keepPinned();

    function settle(decision, label, alwaysOn) {
      yes.disabled = true;
      always.disabled = true;
      no.disabled = true;
      var payload = { id: request.id, decision: decision, ttl_minutes: decision === "approve" ? 30 : null, max_uses: decision === "approve" ? 1 : null, retry: decision === "approve" };
      if (decision === "approve" && alwaysOn) {
        payload.grant_mode = "always";
        payload.ttl_minutes = null;
        payload.max_uses = null;
      }
      return fetch("/permissions/pending/resolve", {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify(payload)
      }).then(function (r) { return r.json(); }).then(function (body) {
        if (body && body.success === false) {
          /* The gateway refused (expired, already resolved): the card stays
             answerable and says why instead of pretending it was approved. */
          var refused = document.createElement("p");
          refused.textContent = "Not recorded: " + String(body.error || "the gateway refused it");
          card.appendChild(refused);
          yes.disabled = false;
          always.disabled = false;
          no.disabled = false;
          return;
        }
        card.dataset.resolved = "true";
        var line = document.createElement("p");
        var retried = body && body.retry;
        if (decision === "approve") {
          var outcome = retried && (retried.result && (retried.result.output || retried.result.message))
            || (body && body.success ? "allowed" : (body && body.error) || "allowed");
          line.textContent = alwaysOn
            ? "Always allowed for " + String(request.tool || "this tool") + " until you revoke it in the Control room. " + String(outcome).slice(0, 360)
            : "Approved. " + String(outcome).slice(0, 400);
        } else {
          line.textContent = "Denied. Nothing was changed.";
        }
        card.appendChild(line);
        title.textContent = label;
        act.remove();
        /* The rail's WAITING FOR YOU list would otherwise keep showing this
           request until some unrelated event happened to refresh it. */
        if (window.RoverLive && typeof window.RoverLive.refresh === "function") window.RoverLive.refresh();
      }).catch(function (err) {
        var line = document.createElement("p");
        line.textContent = "Could not record that: " + err.message;
        card.appendChild(line);
        yes.disabled = false;
        always.disabled = false;
        no.disabled = false;
      });
    }

    yes.addEventListener("click", function () { settle("approve", "Approved", false); });
    always.addEventListener("click", function () {
      /* The one choice with no expiry and no use limit: ask first, naming the
         tool and scope it opens up and how to take it back. */
      var scope = (request.suggested_resources || []).join(", ")
        || ("every action of " + (request.tool || "this tool"));
      var question = "Allow " + (request.tool || "this tool") + " always for " + scope
        + "?\n\nIt will not expire and has no use limit until you revoke it in the Control room (Approvals tab, grants table).";
      if (typeof window.confirm === "function" && !window.confirm(question)) return;
      settle("approve", "Always allowed", true);
    });
    no.addEventListener("click", function () { settle("deny", "Denied", false); });
    if (document.body.getAttribute("data-busy") !== "true") yes.focus({ preventScroll: false });
  }

  /* ------------------------------------------------------------ the systems */

  /* The sheet answers one question — what can it do here — and nothing else.
     It runs its own checks the moment it opens, so a person never waits behind
     a button, and it shows plain sentences rather than probe states. The
     gateway's 58-panel grid is developer telemetry: it lives one deliberate
     disclosure below, closed by default. */

  var systems = { at: 0, data: null, busy: false };

  function readJSON(url) {
    return fetch(url, { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }

  function fillRow(id, state, sentence, fix) {
    var row = document.querySelector('#systemsRows [data-row="' + id + '"]');
    if (!row) return;
    row.setAttribute("data-state", state);
    var value = row.querySelector(".sheet-value");
    while (value.firstChild) value.removeChild(value.firstChild);
    var line = document.createElement("p");
    line.textContent = sentence;
    value.appendChild(line);
    if (fix) {
      var command = document.createElement("p");
      command.className = "sheet-fix";
      command.textContent = fix;
      value.appendChild(command);
    }
  }

  /* A reason arrives as a sentence fragment from the engine ("local
     speech-to-text is not installed"); read it inside our sentence without
     doubling its full stop. */
  function clause(text) {
    var s = String(text || "").trim().replace(/[.!]+$/, "");
    return s ? s.charAt(0).toLowerCase() + s.slice(1) : "";
  }

  function renderSystems(res) {
    var onboarding = res[0];
    var voice = res[1];
    var computer = res[2];
    var memory = res[3];
    var micInv = res[4];
    var wait = $("#systemsWait");
    var rows = $("#systemsRows");

    if (!onboarding && !voice && !computer && !memory) {
      if (rows) rows.hidden = true;
      if (wait) {
        wait.hidden = false;
        wait.textContent = "Rover is not answering, so there is nothing to report yet.";
      }
      return;
    }

    var resolved = (onboarding && onboarding.resolved) || {};
    if (!onboarding) {
      fillRow("model", "unknown", "Rover did not answer this one.");
    } else if (resolved.kind === "stub") {
      fillRow("model", "off", "No model yet, so answers come from an offline placeholder.", onboarding.fix);
    } else if (resolved.reachable === false) {
      fillRow("model", "off", resolved.name + " is set but not answering.", onboarding.fix);
    } else {
      var where = resolved.kind === "freekey"
        ? " from the " + resolved.provider + " free tier."
        : resolved.kind === "keyless"
          ? " from the " + resolved.provider + " free tier, with no key. Your words leave this machine for that endpoint."
          : resolved.kind === "pooled"
            ? " through your pooled service at " + (resolved.base_url || "this machine") + ". Your words leave this machine: it forwards to a hosted model."
            : resolved.kind === "local" ? " on this machine." : ".";
      /* The one line that says how to make this faster, beside the fact of what
         is answering: a local model is the answer to both speed and privacy. */
      var backup = onboarding.degraded && onboarding.degraded.active
        ? " On a backup model — " + ((onboarding.degraded.failed || {}).ref || "the configured model") + " did not answer."
        : "";
      var fix = onboarding.degraded && onboarding.degraded.active ? onboarding.fix : onboarding.speed;
      fillRow("model", "on", "Answering with " + resolved.name + where + backup, fix || "");
    }

    if (!voice) {
      fillRow("voice", "unknown", "Rover did not answer this one.");
    } else {
      var stt = voice.stt || {};
      var tts = voice.tts || {};
      if (voice.enabled === false) {
        fillRow("voice", "off", "Off: voice mode is disabled (set ROVER_VOICE_ENABLED=1).");
      } else if (!stt.available) {
        fillRow("voice", "off", "Off: " + clause(stt.reason || "local speech-to-text is not installed") + ".", stt.fix);
      } else if (micInv && Array.isArray(micInv.openable) && !micInv.openable.length) {
        /* the speech model is installed but no capture device on this PC can be
           opened: say that here too, not only under the dock. */
        fillRow("voice", "off", "No microphone is openable on this PC yet, so it cannot hear you." +
          (tts.available ? " Answers can still be spoken aloud." : ""));
      } else {
        fillRow("voice", "on", tts.available ? "Listening, and answers are spoken." : "Listening, with answers on the screen.");
      }
    }

    if (!computer) {
      fillRow("computer", "unknown", "Rover did not answer this one.");
    } else if (computer.halted) {
      fillRow("computer", "off", "Paused by the emergency stop, so it cannot touch the screen.", "rover emergency resume");
    } else {
      fillRow("computer", "on", "Can see this screen and click.");
    }

    var total = memory && typeof memory.total === "number" ? memory.total : null;
    var indexed = !!(memory && memory.index && memory.index.available);
    if (!memory) {
      fillRow("memory", "unknown", "Rover did not answer this one.");
    } else if (!total) {
      fillRow("memory", "on", "Nothing remembered yet.");
    } else if (!indexed) {
      fillRow("memory", "off", total + (total === 1 ? " thing is" : " things are") + " stored, but recall is not indexed.",
        "rover mem2 reindex");
    } else {
      fillRow("memory", "on", "Remembering " + total + (total === 1 ? " thing." : " things."));
    }

    if (wait) wait.hidden = true;
    if (rows) {
      rows.hidden = false;
      rows.setAttribute("data-settled", "true");
    }
  }

  /* The header badge mirrors the Systems row, so the answering model is
     visible without opening anything: the configured model's name and where it
     runs. When a backup is answering for it, the badge keeps naming what the
     person configured and says a backup is answering, so it agrees with the
     control room instead of looking like a different choice. */
  function renderModelBadge(onboarding) {
    var badge = $("#modelBadge");
    if (!badge || !onboarding) return;
    var resolved = onboarding.resolved || {};
    var configured = onboarding.configured || {};
    var answering = onboarding.answering || {};
    var degraded = onboarding.degraded || {};
    var configuredName = String(configured.name || "");
    var configuredRef = String(configured.ref || "");
    var answeringRef = String(answering.ref || resolved.model || "");
    var name = configuredName || resolved.name || "";
    if (!name && !resolved.kind) return;
    var kindSource = configured.kind || resolved.kind;
    var kind = kindSource === "local" ? "local"
      : kindSource === "stub" ? "stub" : "cloud";
    var words = kind === "local" ? "on this machine"
      : kind === "stub" ? "no model yet" : "cloud";
    var backup = !!(degraded.active || resolved.degraded || answering.degraded ||
      (configuredRef && answeringRef && configuredRef !== answeringRef));
    var backupName = String(answering.model || resolved.name || answeringRef || "");
    badge.setAttribute("data-kind", kind);
    var nameEl = $("#modelBadgeName");
    var kindEl = $("#modelBadgeKind");
    if (nameEl) nameEl.textContent = name || "no model";
    if (kindEl) kindEl.textContent = backup && backupName ? "backup: " + backupName : words;
    badge.title = backup && backupName
      ? "Configured " + name + " (" + words + "); backup answering: " + backupName
      : (resolved.name
        ? "Answering with " + resolved.name + " (" + words + ")"
        : "No model is answering yet");
    badge.hidden = false;
  }

  /* Offline is said in the header, in words: local answers keep working,
     cloud ones cannot. ``navigator.onLine`` is a hint, so the banner only
     shows when the browser itself reports offline. */
  function renderOffline() {
    var banner = $("#offlineBanner");
    if (!banner) return;
    var off = navigator.onLine === false;
    banner.hidden = !off;
    if (off) {
      var badgeKind = ($("#modelBadge") || {}).getAttribute
        ? $("#modelBadge").getAttribute("data-kind") : "";
      var text = $("#offlineText");
      if (text) {
        text.textContent = badgeKind === "cloud"
          ? "You are offline — the cloud model cannot answer right now. Install a local model (Ollama) to keep answering."
          : "You are offline — local answers still work.";
      }
    }
  }

  function checkSystems() {
    if (systems.busy) return;
    systems.busy = true;
    Promise.all([
      readJSON("/api/v1/onboarding/state"),
      readJSON("/voice/live/status"),
      readJSON("/computer/status"),
      readJSON("/memory/stats"),
      readJSON("/mic/devices")
    ]).then(function (res) {
      systems.busy = false;
      systems.at = Date.now();
      if (res[0] || res[1] || res[2] || res[3]) systems.data = res;
      renderModelBadge(res[0]);
      renderOffline();
      renderSystems(res);
    }).catch(function () {
      systems.busy = false;
    });
  }

  /* Voice picker + backup: fetched when the sheet opens (one minute cache,
     like the rows above). Downloading is a button — the click is the ask.
     At rest the section shows a few rows (installed voices first); the rest
     wait behind a disclosure instead of a wall of download buttons. */
  var picker = { at: 0, busy: false, voices: null, backups: null };
  var VOICE_AT_REST = 3;
  var BACKUP_AT_REST = 3;

  /* "en_GB-alan-low" reads as "British English · quick": the two things that
     differ between voices, in plain words. Unknown name shapes get none. */
  function voiceDescriptor(name) {
    var m = /^([a-z]{2})_([A-Z]{2})-[^-]+-([a-z]+)$/.exec(name || "");
    if (!m) return "";
    var place = m[1] === "en"
      ? ({ GB: "British English", US: "American English" }[m[2]] || m[2])
      : (m[1] + "-" + m[2]);
    var pace = { low: "quick", medium: "balanced", high: "best quality" }[m[3]] || m[3];
    return place + " · " + pace;
  }

  function voiceRow(voice) {
    var li = document.createElement("li");
    li.className = "voice-row";
    var text = document.createElement("span");
    text.className = "voice-text";
    var name = document.createElement("span");
    name.className = "voice-name";
    name.textContent = voice.name;
    text.appendChild(name);
    var desc = voiceDescriptor(voice.name);
    if (desc) {
      var note = document.createElement("span");
      note.className = "voice-desc";
      note.textContent = desc;
      text.appendChild(note);
    }
    var state = document.createElement("span");
    state.className = "voice-state";
    state.setAttribute("data-installed", voice.installed ? "true" : "false");
    state.textContent = voice.installed ? "installed" : "~60 MB";
    li.appendChild(text);
    li.appendChild(state);
    if (!voice.installed) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "voice-get";
      btn.textContent = "Get";
      btn.addEventListener("click", function () {
        btn.disabled = true;
        btn.textContent = "…";
        fetch("/speech/voices/download", {
          method: "POST",
          headers: headers({ "Content-Type": "application/json" }),
          body: JSON.stringify({ name: voice.name })
        }).then(function (r) { return r.json(); }).then(function (body) {
          if (body && body.success) {
            /* A downloaded voice moves to the top of the picker on redraw. */
            voice.installed = true;
            renderVoices();
          } else {
            btn.disabled = false;
            btn.textContent = "Retry";
            state.textContent = (body && body.error) || "failed";
          }
        }).catch(function () {
          btn.disabled = false;
          btn.textContent = "Retry";
          state.textContent = "failed";
        });
      });
      li.appendChild(btn);
    }
    return li;
  }

  /* Speaking speed: script-built in Diagnostics so the page keeps its single
     input line. Rates are words per minute; 1x is Piper's own 165 wpm. */
  var VOICE_SPEEDS = [
    { label: "0.8×", rate: 132 },
    { label: "1×", rate: 165 },
    { label: "1.25×", rate: 206 },
    { label: "1.5×", rate: 248 }
  ];

  function speedButtons() {
    var row = $("#voicePicker") ? $("#voicePicker").querySelector(".speed-row") : null;
    return row ? row.querySelectorAll(".speed-btn") : [];
  }

  function paintSpeedRow() {
    var buttons = speedButtons();
    for (var i = 0; i < buttons.length; i++) {
      var btn = buttons[i];
      btn.setAttribute("aria-pressed", String(Number(btn.getAttribute("data-rate")) === Number(voice.rate)));
    }
  }

  function pickSpeed(rate, status) {
    var buttons = speedButtons();
    for (var i = 0; i < buttons.length; i++) buttons[i].disabled = true;
    if (status) status.textContent = "";
    fetch("/voice/prefs", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ rate: rate })
    }).then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (body) {
        if (body && body.ok && body.prefs) {
          voice.rate = Number(body.prefs.rate) || voice.rate;
        } else if (status) {
          status.textContent = (body && body.error) || "Could not save the speed.";
        }
        for (var j = 0; j < buttons.length; j++) buttons[j].disabled = false;
        paintSpeedRow();
      })
      .catch(function () {
        for (var j = 0; j < buttons.length; j++) buttons[j].disabled = false;
        if (status) status.textContent = "Could not reach Rover.";
      });
  }

  function installSpeedRow() {
    var section = $("#voicePicker");
    if (!section) return null;
    var existing = section.querySelector(".speed-row");
    if (existing) { paintSpeedRow(); return existing; }
    var row = document.createElement("div");
    row.className = "speed-row";
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", "Speaking speed");
    var label = document.createElement("span");
    label.className = "speed-label";
    label.textContent = "Speaking speed";
    row.appendChild(label);
    var group = document.createElement("span");
    group.className = "speed-buttons";
    var status = document.createElement("span");
    status.className = "speed-status";
    status.setAttribute("role", "status");
    VOICE_SPEEDS.forEach(function (speed) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "speed-btn";
      btn.setAttribute("data-rate", String(speed.rate));
      btn.setAttribute("aria-pressed", String(Number(voice.rate) === speed.rate));
      btn.textContent = speed.label;
      btn.addEventListener("click", function () { pickSpeed(speed.rate, status); });
      group.appendChild(btn);
    });
    row.appendChild(group);
    row.appendChild(status);
    if (typeof section.insertBefore === "function") section.insertBefore(row, section.firstChild);
    else section.appendChild(row);
    return row;
  }

  function renderVoices() {
    var section = $("#voicePicker");
    var list = $("#voiceList");
    var more = $("#voiceMore");
    var moreList = $("#voiceMoreList");
    var label = $("#voiceMoreLabel");
    if (!section || !list || !more || !moreList || !picker.voices) return;
    while (list.firstChild) list.removeChild(list.firstChild);
    while (moreList.firstChild) moreList.removeChild(moreList.firstChild);
    var installed = [];
    var available = [];
    picker.voices.forEach(function (voice) {
      (voice.installed ? installed : available).push(voice);
    });
    var shown = available.slice(0, Math.max(0, VOICE_AT_REST - installed.length));
    var rest = available.slice(shown.length);
    installed.forEach(function (voice) { list.appendChild(voiceRow(voice)); });
    shown.forEach(function (voice) { list.appendChild(voiceRow(voice)); });
    rest.forEach(function (voice) { moreList.appendChild(voiceRow(voice)); });
    if (rest.length) {
      if (label) label.textContent = "More voices (" + rest.length + ")";
      more.hidden = false;
    } else {
      more.open = false;
      more.hidden = true;
    }
    installSpeedRow();
    section.hidden = !(installed.length || available.length || section.querySelector(".speed-row"));
  }

  function backupItem(row) {
    var li = document.createElement("li");
    li.className = "backup-row-item";
    var text = document.createElement("span");
    text.className = "backup-text";
    var name = document.createElement("span");
    name.className = "backup-name";
    name.textContent = row.name;
    var meta = document.createElement("span");
    meta.className = "backup-meta";
    meta.textContent = row.modified + " · " + Math.round((row.size || 0) / 1024) + " KB";
    text.appendChild(name);
    text.appendChild(meta);
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "backup-restore";
    btn.textContent = "Restore";
    btn.addEventListener("click", function () {
      if (!window.confirm("Restore " + row.name + "? Data files are replaced; keys are untouched.")) return;
      btn.disabled = true;
      fetch("/api/v1/backup/" + encodeURIComponent(row.name) + "/restore", {
        method: "POST", headers: headers()
      }).then(function (r) { return r.json(); }).then(function (body) {
        var status = $("#backupStatus");
        if (status) status.textContent = body && body.success
          ? "restored " + body.restored + " files"
          : "restore failed";
        btn.disabled = false;
      }).catch(function () { btn.disabled = false; });
    });
    li.appendChild(text);
    li.appendChild(btn);
    return li;
  }

  function renderBackups() {
    var section = $("#backupSection");
    var list = $("#backupList");
    var more = $("#backupMore");
    var moreList = $("#backupMoreList");
    var empty = $("#backupEmpty");
    if (!section || !list) return;
    while (list.firstChild) list.removeChild(list.firstChild);
    if (moreList) while (moreList.firstChild) moreList.removeChild(moreList.firstChild);
    var rows = (picker.backups || []).slice();
    var newest = rows.slice(0, BACKUP_AT_REST);
    var older = rows.slice(BACKUP_AT_REST);
    newest.forEach(function (row) { list.appendChild(backupItem(row)); });
    if (empty) empty.hidden = rows.length > 0;
    if (more && moreList) {
      older.forEach(function (row) { moreList.appendChild(backupItem(row)); });
      var label = $("#backupMoreLabel");
      if (older.length) {
        if (label) label.textContent = "Older backups (" + older.length + ")";
        more.hidden = false;
      } else {
        more.open = false;
        more.hidden = true;
      }
    }
    section.hidden = false;
  }

  function loadPicker() {
    if (picker.busy) return;
    if (picker.voices && Date.now() - picker.at < 60000) return;
    picker.busy = true;
    Promise.all([readJSON("/speech/voices"), readJSON("/api/v1/backup")]).then(function (res) {
      picker.busy = false;
      picker.at = Date.now();
      if (res[0] && res[0].voices) { picker.voices = res[0].voices; renderVoices(); }
      if (res[1] && res[1].backups) { picker.backups = res[1].backups; renderBackups(); }
    }).catch(function () { picker.busy = false; });
  }

  function openSystems() {
    var sheet = $("#systems");
    $("#systemsBtn").setAttribute("aria-expanded", "true");
    /* The answer is read when the surface opens and kept for a minute, so
       reopening is instant and nothing probes in the background. */
    if (!systems.data || Date.now() - systems.at > 60000) checkSystems();
    installSpeedRow();
    loadPicker();
    if (typeof sheet.showModal === "function") {
      if (!sheet.open) sheet.showModal();
    } else {
      sheet.setAttribute("open", "");
      sheet.classList.add("on");
    }
    var first = sheet.querySelector("summary, button");
    if (first) first.focus();
  }

  function closeSystems() {
    var sheet = $("#systems");
    $("#systemsBtn").setAttribute("aria-expanded", "false");
    if (typeof sheet.close === "function" && sheet.open) sheet.close();
    else { sheet.removeAttribute("open"); sheet.classList.remove("on"); }
  }

  /* ------------------------------------------------------------ the palette */

  var paletteReturn = null;
  var paletteField = null;

  /* Built on first open so the room's own markup keeps exactly one input line
     (a contract tests/test_first_run_onboarding.py pins). */
  function paletteInput() {
    if (paletteField) return paletteField;
    var el = document.createElement("input");
    el.id = "paletteInput";
    el.type = "text";
    el.autocomplete = "off";
    el.placeholder = "Where to?";
    el.setAttribute("aria-label", "Search where to go");
    el.addEventListener("input", function () {
      paletteActive = 0;
      renderPalette(el.value);
    });
    el.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); paletteMove(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); paletteMove(-1); }
      else if (e.key === "Enter") { e.preventDefault(); paletteGo(); }
    });
    $("#paletteSearch").appendChild(el);
    paletteField = el;
    return el;
  }

  function showPalette(on) {
    var host = $("#palette");
    if (!host) return;
    host.classList.toggle("open", !!on);
    host.setAttribute("aria-hidden", on ? "false" : "true");
    if (on) {
      paletteReturn = document.activeElement;
      paletteActive = 0;
      renderPalette("");
      paletteInput().value = "";
      /* A palette closed before this timer fires must not take focus back. */
      setTimeout(function () { if (host.classList.contains("open")) paletteInput().focus(); }, 0);
    } else {
      var back = paletteReturn && paletteReturn.focus ? paletteReturn : $("#systemsBtn");
      paletteReturn = null;
      if (back && back.focus) back.focus();
    }
  }

  /* Actions run inside the room (the transcript export) sit after the
     destinations. They are the only palette rows drawn as buttons. */
  var PALETTE_ACTIONS = [
    { name: "Save transcript", note: "download this conversation as Markdown", action: "export" },
    { name: "New conversation", note: "clear the thread and start fresh", action: "new" }
  ];

  function paletteItems() {
    var rows = SECTIONS.map(function (s) {
      return {
        name: s.name,
        note: s.note,
        href: s.href || ("/control?tab=" + encodeURIComponent(s.tab) + (s.anchor ? "#" + s.anchor : ""))
      };
    });
    PALETTE_ACTIONS.forEach(function (a) {
      rows.push({ name: a.name, note: a.note, action: a.action });
    });
    return rows;
  }

  function renderPalette(query) {
    var q = String(query || "").toLowerCase();
    var items = paletteItems().filter(function (it) {
      return !q || (it.name + " " + it.note).toLowerCase().indexOf(q) !== -1;
    });
    if (paletteActive >= items.length) paletteActive = Math.max(0, items.length - 1);
    var host = $("#paletteList");
    if (!items.length) {
      host.innerHTML = '<div class="empty-event">Nothing here matches that.</div>';
      return;
    }
    host.innerHTML = items.map(function (it, i) {
      var cls = "palette-item" + (i === paletteActive ? " active" : "");
      var label = "<b>" + it.name + "</b><span>" + it.note + "</span>";
      if (it.action) {
        return '<button type="button" class="' + cls + '" data-action="' + it.action + '">' + label + "</button>";
      }
      return '<a class="' + cls + '" href="' + it.href + '">' + label + "</a>";
    }).join("");
    var active = host.querySelectorAll(".palette-item")[paletteActive];
    if (active && active.scrollIntoView) active.scrollIntoView({ block: "nearest" });
  }

  function paletteMove(delta) {
    var count = $("#paletteList").querySelectorAll(".palette-item").length;
    if (!count) return;
    paletteActive = (paletteActive + delta + count) % count;
    renderPalette(paletteField ? paletteField.value : "");
  }

  function runPaletteAction(action) {
    if (action === "export") {
      showPalette(false);
      exportConversation();
    } else if (action === "new") {
      showPalette(false);
      startFreshConversation();
    }
  }

  function paletteGo() {
    var items = $("#paletteList").querySelectorAll(".palette-item");
    var it = items[paletteActive] || items[0];
    if (!it) return;
    if (it.getAttribute("data-action")) { runPaletteAction(it.getAttribute("data-action")); return; }
    if (it.getAttribute("href")) location.href = it.getAttribute("href");
  }

  /* ------------------------------------------------------ conversation search */

  /* Find in this conversation (Ctrl+F / Cmd+F, or the header's Search door).
     A sticky bar built by script - so the page keeps its single input line -
     that keeps only the exchanges whose question or answer contains the
     query, marks every occurrence with a <mark> built from text nodes (never
     injected markup), and puts the thread back exactly as it was when it closes.
     Nothing here leaves the page: search runs on the words already in it. */
  var finder = {
    open: false,
    query: "",
    hits: [],
    at: -1,
    returnTo: null,
    bar: null,
    field: null,
    count: null,
    prev: null,
    next: null
  };
  /* Controls are not conversation: words inside these are never marked. */
  var SEARCH_SKIP = { BUTTON: 1, A: 1, SUMMARY: 1, INPUT: 1, TEXTAREA: 1, SELECT: 1, SCRIPT: 1, STYLE: 1, MARK: 1, SVG: 1 };

  function hasClass(el, cls) {
    return (" " + String((el && el.className) || "") + " ").indexOf(" " + cls + " ") !== -1;
  }

  function addClass(el, cls) {
    if (el && !hasClass(el, cls)) el.className = (String(el.className || "") + " " + cls).replace(/^\s+/, "");
  }

  function removeClass(el, cls) {
    if (!el) return;
    el.className = String(el.className || "").split(/\s+/).filter(function (c) { return c && c !== cls; }).join(" ");
  }

  /* The query is plain text, never a pattern: escape it, then match without
     caring about case. Matching on the original string (not a lowercased
     copy) keeps every index exact for the slice that becomes a <mark>. */
  function searchPattern(query) {
    return new RegExp(String(query).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
  }

  /* Every text node under host that reads as words. */
  function searchTextNodes(host, out) {
    var kids = (host && host.childNodes) || [];
    for (var i = 0; i < kids.length; i += 1) {
      var node = kids[i];
      if (node.nodeType === 3) { out.push(node); continue; }
      if (node.nodeType !== 1 || SEARCH_SKIP[String(node.tagName || "").toUpperCase()]) continue;
      searchTextNodes(node, out);
    }
    return out;
  }

  /* Wrap every occurrence of the query in a <mark class="search-hit">. Each
     mark holds its own slice of the original text as a text node, so the
     words of the reply never change - only how they are wrapped. */
  function searchMark(host, re) {
    var nodes = searchTextNodes(host, []);
    var added = 0;
    for (var n = 0; n < nodes.length; n += 1) {
      var node = nodes[n];
      var parent = node.parentNode;
      var text = String(node.textContent || "");
      if (!parent || !text) continue;
      re.lastIndex = 0;
      var found = [];
      var m;
      while ((m = re.exec(text)) !== null) {
        if (!m[0].length) { re.lastIndex += 1; continue; }
        found.push({ at: m.index, text: m[0] });
      }
      if (!found.length) continue;
      var from = 0;
      for (var f = 0; f < found.length; f += 1) {
        var hit = found[f];
        if (hit.at > from) parent.insertBefore(document.createTextNode(text.slice(from, hit.at)), node);
        var mark = document.createElement("mark");
        mark.className = "search-hit";
        mark.textContent = hit.text;
        parent.insertBefore(mark, node);
        finder.hits.push(mark);
        added += 1;
        from = hit.at + hit.text.length;
      }
      if (from < text.length) parent.insertBefore(document.createTextNode(text.slice(from)), node);
      parent.removeChild(node);
    }
    return added;
  }

  /* Undo every mark and unhide every row, so the thread is left as it was:
     each mark is swapped for its plain text and the neighbouring text nodes
     are merged back together. Nothing from the search stays in the page. */
  function clearSearchHits() {
    var marks = document.querySelectorAll("#thread mark.search-hit");
    for (var i = 0; i < marks.length; i += 1) {
      var mark = marks[i];
      var parent = mark.parentNode;
      if (!parent) continue;
      parent.insertBefore(document.createTextNode(mark.textContent || ""), mark);
      parent.removeChild(mark);
      if (typeof parent.normalize === "function") parent.normalize();
    }
    var rows = document.querySelectorAll("#thread .exchange");
    for (var j = 0; j < rows.length; j += 1) removeClass(rows[j], "search-out");
    finder.hits = [];
    finder.at = -1;
  }

  function setSearchCount() {
    var n = finder.hits.length;
    if (finder.count) {
      if (!finder.query) finder.count.textContent = "";
      else if (!n) finder.count.textContent = "No matches";
      else finder.count.textContent = (finder.at + 1) + " of " + n + (n === 1 ? " match" : " matches");
    }
    if (finder.prev) finder.prev.disabled = !n;
    if (finder.next) finder.next.disabled = !n;
  }

  /* Make hit number "at" the current one (wrapping at both ends), scroll it
     into the middle of the stage and refresh the count. */
  function paintSearchHit(at, scroll) {
    var n = finder.hits.length;
    if (!n) { finder.at = -1; setSearchCount(); return; }
    finder.at = ((at % n) + n) % n;
    for (var i = 0; i < n; i += 1) {
      if (i === finder.at) addClass(finder.hits[i], "search-current");
      else removeClass(finder.hits[i], "search-current");
    }
    var hit = finder.hits[finder.at];
    if (scroll && hit && typeof hit.scrollIntoView === "function") {
      try { hit.scrollIntoView({ block: "center", inline: "nearest" }); }
      catch (err) { hit.scrollIntoView(); }
    }
    setSearchCount();
  }

  /* Run the query over the thread: mark the words, hide the exchanges with
     no hit, and land on the first hit. Returns how many hits there are. */
  function searchRun(query, scroll) {
    var q = String(query == null ? "" : query).trim();
    clearSearchHits();
    finder.query = q;
    if (!q) { setSearchCount(); return 0; }
    var re = searchPattern(q);
    var rows = document.querySelectorAll("#thread .exchange");
    for (var i = 0; i < rows.length; i += 1) {
      var row = rows[i];
      var before = finder.hits.length;
      var said = row.querySelector(".said");
      var reply = row.querySelector(".reply");
      if (said) searchMark(said, re);
      if (reply) searchMark(reply, re);
      if (finder.hits.length === before) addClass(row, "search-out");
    }
    if (finder.hits.length) paintSearchHit(0, scroll !== false);
    else setSearchCount();
    return finder.hits.length;
  }

  function searchStep(delta) {
    if (!finder.open || !finder.query || !finder.hits.length) return;
    paintSearchHit(finder.at + delta, true);
  }

  /* The thread changed while the bar was open (a turn ended, or the stored
     conversation was redrawn): rebuild the marks from the current words and
     stay on the same hit where possible. A silent no-op when search is shut. */
  function searchRefresh() {
    if (!finder.open || !finder.query) return;
    var keep = finder.at < 0 ? 0 : finder.at;
    var n = searchRun(finder.query, false);
    if (n) paintSearchHit(Math.min(keep, n - 1), false);
  }

  /* Built on first open, like the palette, so the room's own markup keeps
     exactly one input line. The bar sits at the top of the stage and sticks
     there while the filtered thread scrolls under it. */
  function searchBar() {
    if (finder.bar) return finder.bar;
    var bar = document.createElement("div");
    bar.className = "room-search";
    bar.id = "roomSearch";
    bar.setAttribute("role", "search");
    bar.setAttribute("aria-label", "Search this conversation");
    bar.hidden = true;
    var field = document.createElement("input");
    field.type = "text";
    field.id = "roomSearchInput";
    field.className = "room-search-field";
    field.autocomplete = "off";
    field.spellcheck = false;
    field.placeholder = "Search this conversation";
    field.setAttribute("aria-label", "Search this conversation");
    field.addEventListener("input", function () { searchRun(field.value, true); });
    field.addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        e.preventDefault();
        searchStep(e.shiftKey ? -1 : 1);
      } else if (e.key === "Escape") {
        /* Esc in the field closes the search and nothing else - it never
           reaches the room's handler to stop the running turn as well. */
        e.preventDefault();
        if (typeof e.stopPropagation === "function") e.stopPropagation();
        closeSearch();
      }
    });
    var count = document.createElement("span");
    count.className = "room-search-count";
    count.id = "roomSearchCount";
    count.setAttribute("role", "status");
    count.setAttribute("aria-live", "polite");
    var prev = document.createElement("button");
    prev.type = "button";
    prev.className = "room-search-step";
    prev.textContent = "Prev";
    prev.title = "Previous match (Shift+Enter)";
    prev.setAttribute("aria-label", "Previous match");
    prev.disabled = true;
    prev.addEventListener("click", function () { searchStep(-1); });
    var next = document.createElement("button");
    next.type = "button";
    next.className = "room-search-step";
    next.textContent = "Next";
    next.title = "Next match (Enter)";
    next.setAttribute("aria-label", "Next match");
    next.disabled = true;
    next.addEventListener("click", function () { searchStep(1); });
    var close = document.createElement("button");
    close.type = "button";
    close.className = "room-search-close";
    close.textContent = "Close";
    close.title = "Close search (Esc)";
    close.setAttribute("aria-label", "Close search");
    close.addEventListener("click", function () { closeSearch(); });
    bar.appendChild(field);
    bar.appendChild(count);
    bar.appendChild(prev);
    bar.appendChild(next);
    bar.appendChild(close);
    var turn = $(".turn");
    var stage = $("#stage");
    if (stage && typeof stage.insertBefore === "function") stage.insertBefore(bar, turn && turn.parentNode === stage ? turn : null);
    else if (turn && turn.parentNode) turn.parentNode.insertBefore(bar, turn);
    else if (document.body) document.body.appendChild(bar);
    finder.bar = bar;
    finder.field = field;
    finder.count = count;
    finder.prev = prev;
    finder.next = next;
    return bar;
  }

  function openSearch() {
    var bar = searchBar();
    var wasOpen = finder.open;
    if (!wasOpen) {
      var active = document.activeElement;
      finder.returnTo = active && active !== document.body && typeof active.focus === "function" ? active : null;
    }
    finder.open = true;
    bar.hidden = false;
    var field = finder.field;
    if (field) {
      field.focus();
      if (typeof field.select === "function") field.select();
    }
    return bar;
  }

  /* Esc or Close: drop the query, unwrap every mark, unhide every row, hide
     the bar and hand focus back where it came from. */
  function closeSearch() {
    if (!finder.open && !finder.bar) return;
    var back = finder.returnTo || $("#say");
    finder.returnTo = null;
    finder.open = false;
    finder.query = "";
    clearSearchHits();
    if (finder.bar) finder.bar.hidden = true;
    if (finder.field) finder.field.value = "";
    if (finder.count) finder.count.textContent = "";
    if (finder.prev) finder.prev.disabled = true;
    if (finder.next) finder.next.disabled = true;
    if (back && typeof back.focus === "function") back.focus();
  }

  /* A quiet "Search" door in the header, for phones and mice where Ctrl+F is
     out of reach. Built by script and out of the Tab walk on purpose (the
     header's walk is pinned, and Ctrl+F is the keyboard path to the bar). */
  function installSearchDoor() {
    var doors = document.querySelector(".room-doors");
    if (!doors || typeof doors.insertBefore !== "function" || document.getElementById("roomSearchDoor")) return null;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.id = "roomSearchDoor";
    btn.className = "systems room-search-door";
    btn.setAttribute("tabindex", "-1");
    btn.textContent = "Search";
    btn.title = "Search this conversation (Ctrl+F)";
    btn.addEventListener("click", function () { openSearch(); });
    doors.insertBefore(btn, doors.firstChild || null);
    return btn;
  }

  /* ---------------------------------------------------------------- wiring */

  function restore() {
    if (!sessionId) { restored = true; return; }
    restoreSeq += 1;
    var seq = restoreSeq;
    fetch("/conversation/" + encodeURIComponent(sessionId), { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (snap) {
        /* A new conversation started while this snapshot was in flight: the
           old turns must not be drawn into the fresh session. */
        if (seq !== restoreSeq) return;
        var turns = (snap && snap.turns) || [];
        hadTurns = turns.length > 0;
        restored = true;
        if (!turns.length) { hello(); return; }
        hello();
        /* The turn's thinking is on the turn, so a reload redraws the plan and
           the receipt from the server instead of from the page's memory. */
        var lastQ = "";
        var lastRun = "";
        var lastPlan = null;
        /* Every turn the server still keeps (it bounds the list), not just the
           last few - older messages stay reachable by scrolling the stage. */
        turns.forEach(function (t) {
          if (t.role === "user") {
            /* Two questions in a row mean the first never got an answer
               (stopped or failed): keep it with its quiet note instead of
               letting the next question overwrite it. */
            if (lastQ) {
              var unanswered = exchange(lastQ, lastRun);
              answer(unanswered.reply, "No answer was recorded for this turn.", "quiet");
            }
            lastQ = t.text || "";
            lastRun = validRunId(t.run_id) ? t.run_id : "";
            return;
          }
          if (t.role !== "assistant" || !lastQ) return;
          var made = exchange(lastQ, validRunId(t.run_id) ? t.run_id : lastRun);
          answer(made.reply, plain(t.text || ""));
          settleReceipt(made.row, t.thinking && t.thinking.receipt);
          settleNote(made.row);
          lastPlan = t.thinking && t.thinking.plan ? t.thinking.plan.steps : null;
          lastQ = "";
          lastRun = "";
        });
        /* A line whose answer never came back (stopped, or still running when
           the page was reloaded) still shows what was asked, with a quiet note
           instead of silently dropping the turn. */
        if (lastQ) {
          var pending = exchange(lastQ, lastRun);
          answer(pending.reply, "No answer was recorded for this turn.", "quiet");
        }
        if (lastPlan && lastPlan.length) drawPlan(lastPlan, false);
        markSaid();
        follow = true;
        toBottom(true);
        /* A reload can finish after Ctrl+F was already pressed. */
        searchRefresh();
      })
      .catch(function () {
        if (seq !== restoreSeq) return;
        restored = true; hello();
      });
  }

  function hello() {
    if (saidCount()) return;
    var p = $("#thread .hello");
    if (!p) {
      p = document.createElement("p");
      p.className = "hello";
      $("#thread").appendChild(p);
    }
    /* The onboarding state can arrive after restore() already greeted the
       room: rewrite the greeting so a custom companion name is not lost. */
    p.textContent = name === "Rover" ? "Ask me anything." : "I am " + name + ". Ask me anything.";
  }

  /* ------------------------------------------------------- the first contact */

  /* A greeting or a capability question, on the first turn, is the one moment
     the room answers without a model. Anything longer is a real request and
     goes where it always went. */
  function looksLikeFirstContact(text) {
    var t = String(text || "").toLowerCase().trim();
    if (!t || t.length > 240) return false;
    if (/^(hi|hello|hey|yo|hiya|good (morning|afternoon|evening))\b/.test(t)) return true;
    return /(what can you|what do you do|what are you|who are you|how can you help|what can i ask|help me with|what can i do with you)/.test(t);
  }

  function factRow(row) {
    var li = document.createElement("li");
    li.className = "first-look-row";
    li.setAttribute("data-state", row.state || "unknown");
    var label = document.createElement("span");
    label.className = "first-look-label";
    label.textContent = row.label || "";
    var value = document.createElement("div");
    value.className = "first-look-value";
    var line = document.createElement("p");
    line.className = "first-look-line";
    line.textContent = row.text || "";
    value.appendChild(line);
    if (row.fix) {
      var fix = document.createElement("p");
      fix.className = "first-look-fix";
      fix.textContent = row.fix;
      value.appendChild(fix);
    }
    li.appendChild(label);
    li.appendChild(value);
    return li;
  }

  function capabilityRow(cap, state) {
    var li = document.createElement("li");
    li.className = "first-look-cap";
    li.setAttribute("data-state", state);
    var name = document.createElement("span");
    name.className = "first-look-cap-name";
    name.textContent = cap.label || cap.key || "";
    var note = document.createElement("span");
    note.className = "first-look-cap-note";
    note.textContent = cap.blurb || (state === "off" ? "not available on this machine" : "");
    li.appendChild(name);
    li.appendChild(note);
    if (state === "off") {
      var why = document.createElement("span");
      why.className = "first-look-cap-fix";
      why.textContent = (cap.enable || "no single command enables it") + (cap.reason ? " — " + cap.reason : "");
      li.appendChild(why);
    }
    return li;
  }

  function loadEverything(host) {
    if (host.dataset.loaded === "true" || host.dataset.loading === "true") return;
    host.dataset.loading = "true";
    host.textContent = "Checking what this machine can do…";
    fetch("/api/v1/room/capabilities", { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) throw new Error("no capabilities");
        while (host.firstChild) host.removeChild(host.firstChild);
        var list = document.createElement("ul");
        list.className = "first-look-caps";
        (data.available || []).forEach(function (cap) { list.appendChild(capabilityRow(cap, "on")); });
        (data.unavailable || []).forEach(function (cap) { list.appendChild(capabilityRow(cap, "off")); });
        host.appendChild(list);
        /* The families are the map a person needs; the full inventory is one
           deliberate step deeper, so "cut the list" never means "delete a
           capability". The count is the registry's, not a promise. */
        if (data.registered) {
          var all = document.createElement("p");
          all.className = "first-look-all";
          all.appendChild(document.createTextNode(data.registered + " tools registered on this machine. "));
          var more = document.createElement("a");
          more.href = "/control?tab=capabilities";
          more.textContent = "Full inventory";
          all.appendChild(more);
          host.appendChild(all);
        }
        host.dataset.loaded = "true";
      })
      .catch(function () {
        host.textContent = "Rover did not answer, so this list would be a guess. Diagnostics shows what is available on this machine.";
      })
      .then(function () { delete host.dataset.loading; });
  }

  function renderFirstLook(card, rows, privacy, data) {
    var lead = card.querySelector(".first-look-lead");
    if (lead) lead.textContent = data.lead || "Ask me anything.";
    while (rows.firstChild) rows.removeChild(rows.firstChild);
    (data.rows || []).forEach(function (row) { rows.appendChild(factRow(row)); });
    privacy.textContent = data.privacy || "";
    privacy.setAttribute("data-privacy", data.privacy || "");
    card.setAttribute("data-model-kind", (data.model && data.model.kind) || "");
  }

  /* The first answer, drawn as the room's own card instead of model prose:
     four capabilities, the route's sentence, and "Everything" one click away.
     The card is removed with its exchange on a reload that has stored turns,
     so it is never a second, stale claim beside the conversation. */
  function firstLook(row, reply) {
    if (reply && reply.parentNode) reply.parentNode.removeChild(reply);
    var card = document.createElement("div");
    card.className = "first-look";
    card.setAttribute("role", "group");
    card.setAttribute("aria-label", "What Rover can do here");

    var lead = document.createElement("p");
    lead.className = "first-look-lead";
    lead.textContent = "Ask me anything.";
    card.appendChild(lead);

    var rows = document.createElement("ul");
    rows.className = "first-look-rows";
    card.appendChild(rows);

    var privacy = document.createElement("p");
    privacy.className = "first-look-privacy";
    card.appendChild(privacy);

    var more = document.createElement("details");
    more.className = "first-look-more";
    var summary = document.createElement("summary");
    summary.textContent = "Everything";
    more.appendChild(summary);
    var list = document.createElement("div");
    list.className = "first-look-list";
    more.appendChild(list);
    card.appendChild(more);
    row.appendChild(card);
    more.addEventListener("toggle", function () {
      if (more.open) loadEverything(list);
    });

    fetch("/api/v1/room/first-look", { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) throw new Error("no first look");
        renderFirstLook(card, rows, privacy, data);
        under(data.privacy_tag || modelLabel);
        if (data.privacy) $("#under").title = data.privacy;
      })
      .catch(function () {
        privacy.textContent = "Rover did not answer, so this list would be a guess. Diagnostics shows what is available on this machine.";
        under("Rover did not answer", "bad");
      })
      .then(function () {
        setBusy(false);
        mood("idle");
        /* First contact returns from say() before the stream path exists; the
           card still ends the turn, so a live call must re-open its mic here. */
        if (liveCall.on) liveCall.schedule(250);
        follow = true;
        toBottom(true);
        searchRefresh();
        $("#say").focus();
      });
  }

  /* ----------------------------------------------------------------- setup */

  /* A person whose machine has no model yet gets one small card in the room:
     use a local model on this machine, or paste a free key. It is shown only
     when the state says nothing can answer, sends one explicit choice, and
     never keeps, logs or repeats the key. Local preparation is polled with a
     bounded setTimeout chain (no interval) only while the installer is
     running; "Check again" re-reads the state when the person asks. */

  var SETUP_CHOICE_URL = "/api/v1/onboarding/brain";
  var SETUP_PREPARE_URL = "/api/v1/onboarding/prepare/status";
  var SETUP_POLL_MS = 2000;
  var SETUP_POLL_LIMIT = 120;

  var setupOpen = false;
  var setupBuilt = false;
  var setupDismissed = false;
  var setupBusy = false;
  var setupTimer = 0;
  var setupGeneration = 0;
  var setupState = null;
  var setupProvider = "";
  var setupParts = null;

  function localChoicePayload(state) {
    var serving = !!(state && state.detection && state.detection.ollama && state.detection.ollama.serving);
    return serving ? { choice: "local" } : { choice: "local", allow_install: true };
  }

  function setupKeyPayload(provider, key) {
    return { choice: "freekey", provider: String(provider || ""), key: String(key == null ? "" : key).trim() };
  }

  function safeSetupText(text, secret) {
    var clean = String(text == null ? "" : text);
    var value = String(secret || "");
    if (value) clean = clean.split(value).join("[hidden]");
    return clean;
  }

  function setupFreeChoices(state) {
    var rows = state && Array.isArray(state.free_key_options) ? state.free_key_options : [];
    var keys = (state && state.free_keys) || {};
    var out = [];
    rows.forEach(function (row) {
      if (!row || typeof row !== "object" || !row.provider || !row.label) return;
      var provider = String(row.provider);
      var url = String(row.url || "");
      out.push({
        provider: provider,
        label: String(row.label),
        url: /^https?:\/\//i.test(url) ? url : "",
        configured: !!(row.configured || keys[provider])
      });
    });
    return out;
  }

  function setSetupStatus(text, bad) {
    var el = $("#setupStatus");
    if (!el) return;
    el.textContent = text || "";
    el.hidden = !text;
    if (bad) el.setAttribute("data-tone", "bad");
    else el.removeAttribute("data-tone");
  }

  function setSetupBusy(parts, on) {
    setupBusy = !!on;
    if (!parts) return;
    if (parts.localBtn) parts.localBtn.disabled = setupBusy;
    if (parts.saveBtn) parts.saveBtn.disabled = setupBusy;
    if (parts.field) parts.field.disabled = setupBusy;
    if (parts.check) parts.check.disabled = setupBusy;
    if (parts.providers) {
      var chips = parts.providers.querySelectorAll("button");
      for (var i = 0; i < chips.length; i += 1) chips[i].disabled = setupBusy;
    }
  }

  function buildSetup() {
    if (setupBuilt) return setupParts;
    var body = $("#setupBody");
    var actions = $("#setupActions");
    if (!body || !actions) return null;

    var localSection = document.createElement("div");
    localSection.className = "setup-section";
    var localBtn = document.createElement("button");
    localBtn.type = "button";
    localBtn.id = "setupLocal";
    localBtn.className = "btn primary setup-local";
    localBtn.textContent = "Use a local model";
    localBtn.addEventListener("click", chooseLocal);
    localSection.appendChild(localBtn);
    var localNote = document.createElement("p");
    localNote.className = "setup-note";
    localNote.id = "setupLocalNote";
    localSection.appendChild(localNote);
    body.appendChild(localSection);

    var keySection = document.createElement("div");
    keySection.className = "setup-section";
    var sub = document.createElement("p");
    sub.className = "setup-sub";
    sub.textContent = "Or paste a free key.";
    keySection.appendChild(sub);
    var providers = document.createElement("div");
    providers.className = "setup-providers";
    providers.setAttribute("role", "group");
    providers.setAttribute("aria-label", "Free key providers");
    keySection.appendChild(providers);
    var row = document.createElement("div");
    row.className = "setup-keyrow";
    var label = document.createElement("label");
    label.className = "sr-only";
    label.setAttribute("for", "setupKey");
    label.textContent = "Paste your free key";
    row.appendChild(label);
    /* The key field is built here, never in the page's markup, and is a
       password field so the value is not left readable on screen. */
    var field = document.createElement("input");
    field.type = "password";
    field.id = "setupKey";
    field.autocomplete = "off";
    field.spellcheck = false;
    field.placeholder = "Paste your key";
    field.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); chooseKey(); }
    });
    row.appendChild(field);
    var saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.id = "setupKeySave";
    saveBtn.className = "setup-key-save";
    saveBtn.textContent = "Use this key";
    saveBtn.addEventListener("click", chooseKey);
    row.appendChild(saveBtn);
    keySection.appendChild(row);
    var linkNote = document.createElement("p");
    linkNote.className = "setup-note";
    var link = document.createElement("a");
    link.id = "setupKeyLink";
    link.className = "setup-link";
    link.target = "_blank";
    link.rel = "noopener";
    link.hidden = true;
    linkNote.appendChild(link);
    keySection.appendChild(linkNote);
    body.appendChild(keySection);

    var check = document.createElement("button");
    check.type = "button";
    check.id = "setupCheck";
    check.className = "setup-quiet";
    check.textContent = "Check again";
    check.addEventListener("click", checkSetup);
    actions.appendChild(check);
    var later = document.createElement("button");
    later.type = "button";
    later.id = "setupLater";
    later.className = "setup-quiet";
    later.textContent = "Not now";
    later.addEventListener("click", dismissSetup);
    actions.appendChild(later);

    setupParts = {
      localBtn: localBtn,
      localNote: localNote,
      providers: providers,
      field: field,
      saveBtn: saveBtn,
      link: link,
      check: check,
      later: later
    };
    setupBuilt = true;
    return setupParts;
  }

  function paintSetupLink(parts, choices) {
    var current = null;
    (choices || []).forEach(function (choice) {
      if (choice.provider === setupProvider) current = choice;
    });
    if (!current) {
      parts.link.hidden = true;
      return;
    }
    parts.link.hidden = false;
    if (current.url) parts.link.href = current.url;
    else parts.link.removeAttribute("href");
    parts.link.textContent = "Get a free " + current.label + " key";
  }

  function renderSetup(state) {
    var card = $("#setupCard");
    if (!card) return;
    setupState = state || null;
    var kind = (setupState && setupState.resolved && setupState.resolved.kind) || "";
    if (kind !== "stub" || setupDismissed) {
      setupOpen = false;
      setupGeneration += 1;
      setupTimer = 0;
      card.hidden = true;
      document.body.removeAttribute("data-setup");
      return;
    }
    var parts = buildSetup();
    if (!parts) return;
    card.hidden = false;
    setupOpen = true;
    /* While the card is open the character steps aside: the card is the
       first thing to do, and the dock must stay above the fold with it. */
    document.body.setAttribute("data-setup", "open");
    var smallest = String((setupState && setupState.smallest_model) || "");
    parts.localNote.textContent = smallest
      ? smallest + " downloads once, about 1.3 GB."
      : "A small model downloads once, about 1.3 GB.";

    var choices = setupFreeChoices(setupState);
    var selected = "";
    choices.forEach(function (choice) {
      if (choice.provider === setupProvider) selected = choice.provider;
    });
    if (!selected && choices.length) selected = choices[0].provider;
    setupProvider = selected;
    parts.providers.textContent = "";
    choices.forEach(function (choice) {
      var chip = document.createElement("button");
      chip.type = "button";
      chip.className = "setup-provider";
      chip.textContent = choice.label + (choice.configured ? " (saved)" : "");
      chip.setAttribute("data-provider", choice.provider);
      chip.setAttribute("aria-pressed", choice.provider === setupProvider ? "true" : "false");
      chip.addEventListener("click", function () {
        setupProvider = choice.provider;
        var chips = parts.providers.querySelectorAll("button");
        for (var i = 0; i < chips.length; i += 1) {
          chips[i].setAttribute("aria-pressed", chips[i].getAttribute("data-provider") === setupProvider ? "true" : "false");
        }
        paintSetupLink(parts, choices);
        if (parts.field && parts.field.focus) parts.field.focus();
      });
      parts.providers.appendChild(chip);
    });
    paintSetupLink(parts, choices);
    setSetupBusy(parts, setupBusy);
  }

  function postSetupChoice(payload) {
    return fetch(SETUP_CHOICE_URL, {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(payload)
    }).then(function (resp) {
      return resp.json().catch(function () { return null; }).then(function (body) {
        return body && typeof body === "object" ? body : {};
      });
    });
  }

  function pollSetupPrepare(tries) {
    setupGeneration += 1;
    var gen = setupGeneration;
    if (tries >= SETUP_POLL_LIMIT) {
      setSetupBusy(setupParts, false);
      setSetupStatus("Still preparing. Press Check again in a moment.", false);
      return;
    }
    setupTimer = setTimeout(function () {
      setupTimer = 0;
      if (gen !== setupGeneration || setupDismissed) return;
      fetch(SETUP_PREPARE_URL, { headers: headers() })
        .then(function (resp) { return resp.ok ? resp.json() : null; })
        .then(function (p) {
          if (gen !== setupGeneration) return;
          if (!p || typeof p !== "object") {
            setSetupBusy(setupParts, false);
            setSetupStatus("Rover did not answer. Press Check again in a moment.", true);
            return;
          }
          setSetupStatus(String(p.detail || "Preparing the local model..."), p.phase === "failed");
          if (p.phase === "running") { pollSetupPrepare(tries + 1); return; }
          if (p.phase === "done" && p.ok) {
            setSetupStatus("The local model is ready.", false);
            refreshSetupState();
            return;
          }
          setSetupBusy(setupParts, false);
        })
        .catch(function () {
          if (gen !== setupGeneration) return;
          setSetupBusy(setupParts, false);
          setSetupStatus("Rover did not answer. Press Check again in a moment.", true);
        });
    }, SETUP_POLL_MS);
  }

  function refreshSetupState() {
    return fetch("/api/v1/onboarding/state", { headers: headers() })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (!s) throw new Error("no state");
        setupBusy = false;
        applyRoomState(s);
        if (modelInfo.kind !== "stub") {
          under(modelLabel);
          setSetupStatus("", false);
        } else {
          if (setupParts) setSetupBusy(setupParts, false);
          setSetupStatus("", false);
        }
      })
      .catch(function () {
        setupBusy = false;
        if (setupParts) setSetupBusy(setupParts, false);
        setSetupStatus("Rover did not answer. Check again in a moment.", true);
      });
  }

  function chooseLocal() {
    if (setupBusy || !setupState) return;
    var parts = setupParts;
    setSetupBusy(parts, true);
    setSetupStatus("Starting the local model...", false);
    postSetupChoice(localChoicePayload(setupState))
      .then(function (body) {
        if (body && body.ok === true) {
          setSetupBusy(parts, false);
          setSetupStatus("Saved. Checking what answers...", false);
          refreshSetupState();
          return;
        }
        var prep = (body && body.prepare) || null;
        if (prep && prep.phase === "running") {
          setSetupStatus(String(prep.detail || "Preparing the local model..."), false);
          pollSetupPrepare(0);
          return;
        }
        setSetupBusy(parts, false);
        var why = (body && (body.error || body.detail)) || "The local model did not start.";
        var fix = body && body.fix;
        if (!prep && fix) {
          setSetupStatus(safeSetupText(why + " - " + fix, ""), true);
          return;
        }
        if (prep && prep.detail) {
          setSetupStatus(safeSetupText(prep.detail, ""), prep.phase === "failed");
          return;
        }
        setSetupStatus(safeSetupText(why, ""), true);
      })
      .catch(function () {
        setSetupBusy(parts, false);
        setSetupStatus("Rover did not answer. Check again in a moment.", true);
      });
  }

  function chooseKey() {
    if (setupBusy || !setupState) return;
    var parts = setupParts;
    if (!parts || !parts.field) return;
    var key = String(parts.field.value || "").trim();
    var provider = String(setupProvider || "");
    parts.field.value = "";
    if (!key) {
      setSetupStatus("Paste the key first.", true);
      return;
    }
    if (!provider) {
      setSetupStatus("Pick a provider first.", true);
      return;
    }
    setSetupBusy(parts, true);
    setSetupStatus("Saving the key...", false);
    postSetupChoice(setupKeyPayload(provider, key))
      .then(function (body) {
        if (body && body.ok === true) {
          setSetupBusy(parts, false);
          setSetupStatus("Saved. Checking what answers...", false);
          refreshSetupState();
          return;
        }
        setSetupBusy(parts, false);
        var why = (body && (body.error || body.detail)) || "The key was not saved.";
        setSetupStatus(safeSetupText(why, key), true);
      })
      .catch(function () {
        setSetupBusy(parts, false);
        setSetupStatus("Rover did not answer, so the key was not saved.", true);
      });
  }

  function checkSetup() {
    if (setupBusy) return;
    if (setupParts) setSetupBusy(setupParts, true);
    setSetupStatus("Checking this machine...", false);
    setupGeneration += 1;
    setupTimer = 0;
    refreshSetupState();
  }

  function dismissSetup() {
    setupDismissed = true;
    setupOpen = false;
    setupBusy = false;
    setupGeneration += 1;
    setupTimer = 0;
    var card = $("#setupCard");
    if (card) card.hidden = true;
    document.body.removeAttribute("data-setup");
    setSetupStatus("", false);
  }

  /* -------------------------------------------------------------- the survey */

  /* One quiet line above the dock, asked once ever. The server decides when:
     timing marks are on, at least eight replies have finished on this PC, and
     this survey version has no answer or dismissal on record. Checked on boot
     and when a turn finishes; no timer. Any answer or "Not now" is recorded as
     ui_survey (dismissed for Not now) and mirrored in settings.json by the
     server, so retention pruning never makes it ask again. */

  var SURVEY_URL = "/api/v1/usage/survey";
  var SURVEY_CHOICES = [
    { answer: "useful", label: "Useful" },
    { answer: "too_complicated", label: "Too complicated" },
    { answer: "not_sure", label: "Not sure yet" }
  ];
  var surveySettled = false;

  function surveyPayload(answer, note) {
    var payload = { answer: String(answer || "") };
    var clean = String(note == null ? "" : note).trim().slice(0, 280);
    if (clean) payload.note = clean;
    return payload;
  }

  function shouldShowSurvey(state) {
    return !!(state && state.needs_prompt === true && state.answered !== true);
  }

  function hideSurvey() {
    surveySettled = true;
    var card = $("#surveyCard");
    if (card) card.hidden = true;
  }

  function postSurvey(answer, note) {
    return fetch(SURVEY_URL, {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(surveyPayload(answer, note))
    }).then(function (resp) {
      return resp.json().catch(function () { return null; }).then(function (body) {
        if (!resp.ok || !body || body.ok !== true) {
          var why = body && (body.detail || body.message);
          throw new Error(typeof why === "string" && why ? why : "Rover did not save it (" + resp.status + ")");
        }
        return body;
      });
    });
  }

  function drawSurvey() {
    var existing = $("#surveyCard");
    if (existing) return existing;
    var dock = document.querySelector(".dock");
    if (!dock || !dock.parentNode) return null;
    var card = document.createElement("section");
    card.className = "survey";
    card.id = "surveyCard";
    card.setAttribute("aria-labelledby", "surveyTitle");
    card.hidden = true;
    var title = document.createElement("p");
    title.className = "survey-title";
    title.id = "surveyTitle";
    title.textContent = "How does Rover feel so far?";
    card.appendChild(title);
    var actions = document.createElement("div");
    actions.className = "survey-actions";
    card.appendChild(actions);
    var detail = null;
    var status = document.createElement("p");
    status.className = "survey-status";
    status.setAttribute("role", "status");
    status.hidden = true;
    card.appendChild(status);

    function setBusy(on) {
      var all = card.querySelectorAll("button");
      for (var i = 0; i < all.length; i += 1) all[i].disabled = on;
    }

    function sayStatus(text, bad) {
      status.textContent = text;
      status.hidden = !text;
      if (bad) status.setAttribute("data-tone", "bad");
      else status.removeAttribute("data-tone");
    }

    function answer(answerValue, note, button) {
      setBusy(true);
      sayStatus("Sending...", false);
      postSurvey(answerValue, note).then(function () {
        hideSurvey();
      }).catch(function (err) {
        setBusy(false);
        sayStatus("Not saved: " + String((err && err.message) || "could not reach Rover"), true);
      });
    }

    function showChoices() {
      if (detail) {
        detail.remove();
        detail = null;
      }
      actions.hidden = false;
      actions.textContent = "";
      sayStatus("", false);
      SURVEY_CHOICES.forEach(function (choice) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "survey-choice";
        b.textContent = choice.label;
        b.addEventListener("click", function () {
          if (choice.answer === "too_complicated") {
            showNote();
            return;
          }
          answer(choice.answer, "", b);
        });
        actions.appendChild(b);
      });
      var later = document.createElement("button");
      later.type = "button";
      later.className = "survey-later";
      later.textContent = "Not now";
      later.addEventListener("click", function () {
        hideSurvey();
        postSurvey("dismissed", "").catch(function () {
          /* hidden for this page; the next boot asks again only if still unanswered */
        });
      });
      actions.appendChild(later);
    }

    function showNote() {
      actions.hidden = true;
      sayStatus("", false);
      detail = document.createElement("div");
      detail.className = "survey-detail";
      var area = document.createElement("textarea");
      area.className = "survey-text";
      area.rows = 1;
      area.maxLength = 280;
      area.placeholder = "What feels complicated? (optional)";
      area.setAttribute("aria-label", "What feels complicated? (optional)");
      detail.appendChild(area);
      var row = document.createElement("div");
      row.className = "survey-actions";
      var sendBtn = document.createElement("button");
      sendBtn.type = "button";
      sendBtn.className = "survey-choice";
      sendBtn.textContent = "Send answer";
      sendBtn.addEventListener("click", function () { answer("too_complicated", area.value, sendBtn); });
      var cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "survey-later";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", showChoices);
      row.appendChild(sendBtn);
      row.appendChild(cancel);
      detail.appendChild(row);
      card.insertBefore(detail, status);
      area.focus();
    }

    showChoices();
    dock.parentNode.insertBefore(card, dock);
    return card;
  }

  function loadSurvey() {
    if (surveySettled) return Promise.resolve(false);
    return fetch(SURVEY_URL, { headers: headers() })
      .then(function (resp) { return resp.ok ? resp.json() : null; })
      .then(function (state) {
        if (!shouldShowSurvey(state)) return false;
        var card = drawSurvey();
        if (!card) return false;
        card.hidden = false;
        return true;
      })
      .catch(function () { return false; });
  }

  /* ------------------------------------------------------------ the theme toggle */
  /* The head script picks data-theme before the first paint; this keeps the
     Room button in sync and remembers the choice for the control room too. */
  function roomTheme() {
    var root = document.documentElement;
    var now = root && root.dataset ? root.dataset.theme : "";
    if (now === "light" || now === "dark") return now;
    try {
      var saved = localStorage.getItem("rover-theme");
      if (saved === "light" || saved === "dark") return saved;
    } catch (e) { /* private mode */ }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  function paintThemeButton(theme) {
    var btn = $("#themeToggle");
    var light = theme === "light";
    var next = light ? "Switch to dark theme" : "Switch to light theme";
    if (btn) {
      btn.setAttribute("aria-label", next);
      btn.setAttribute("title", next);
    }
    var label = $("#themeToggleLabel");
    if (label) label.textContent = light ? "Dark" : "Light";
  }
  function wireTheme() {
    var btn = $("#themeToggle");
    paintThemeButton(roomTheme());
    if (!btn) return;
    btn.addEventListener("click", function () {
      var next = roomTheme() === "light" ? "dark" : "light";
      var root = document.documentElement;
      if (root && root.dataset) root.dataset.theme = next;
      try { localStorage.setItem("rover-theme", next); } catch (e) { /* private mode */ }
      paintThemeButton(next);
    });
  }

  /* ---------------------------------------------------------------- the brief */

  /* One quiet card, on boot only: the morning brief or the evening digest the
     gateway computes on demand. No timer, no toast, no modal; a failed fetch
     leaves the card hidden exactly as the markup ships it. Dismissing remembers
     the local date in localStorage, so it stays gone until tomorrow. */

  var BRIEF_DISMISS_PREFIX = "rover.brief.dismissed.";

  function briefDismissed(localDate) {
    try {
      return localStorage.getItem(BRIEF_DISMISS_PREFIX + localDate) === "1";
    } catch (e) { return false; }
  }

  function dismissBrief() {
    var card = $("#briefCard");
    if (!card) return;
    var day = card.getAttribute("data-date") || "";
    if (day) {
      try { localStorage.setItem(BRIEF_DISMISS_PREFIX + day, "1"); } catch (e) { /* private mode: hides for this page only */ }
    }
    card.hidden = true;
  }

  function renderBrief(body) {
    var card = $("#briefCard");
    if (!card || !body || body.kind === "none" || !Array.isArray(body.lines)) return;
    var day = String(body.local_date || "");
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || briefDismissed(day)) return;
    var lines = body.lines.slice(0, 5).map(function (line) {
      return String(line == null ? "" : line).trim();
    }).filter(function (line) { return line.length > 0; });
    if (!lines.length) return;
    var title = $("#briefTitle");
    var list = $("#briefLines");
    if (!title || !list) return;
    /* Plain text nodes only: nothing from the server is ever parsed as markup. */
    title.textContent = String(body.title || (body.kind === "morning" ? "Morning brief" : "Evening digest"));
    list.textContent = "";
    lines.forEach(function (line) {
      var item = document.createElement("li");
      item.textContent = line;
      list.appendChild(item);
    });
    card.setAttribute("data-kind", String(body.kind));
    card.setAttribute("data-date", day);
    card.hidden = false;
  }

  function loadBrief() {
    fetch("/api/v1/brief/today", { headers: headers() })
      .then(function (resp) { return resp.ok ? resp.json() : null; })
      .then(function (body) { if (body) renderBrief(body); })
      .catch(function () { /* no card when Rover cannot be reached */ });
  }

  /* Slash commands: arrows walk the list, Tab completes, Esc closes. Esc and
     every new prefix drop the old highlight so reopening the list starts on
     the first match again. */
  function sayKeydown(e) {
    if (slashOpen && slashMatches.length) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        slashActive = (slashActive + (e.key === "ArrowDown" ? 1 : -1) + slashMatches.length) % slashMatches.length;
        paintSlash();
        paintHint("Enter runs " + slashMatches[slashActive].name + ". Tab completes, Esc closes the list.", "");
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        var box = $("#say");
        box.value = slashMatches[slashActive].name;
        syncCapture();
        return;
      }
      if (e.key === "Escape") {
        /* Closing the command list is all this Esc does: it must not reach
           the room's handler and also dismiss the brief, close the find bar
           or stop a running turn. */
        e.preventDefault();
        if (typeof e.stopPropagation === "function") e.stopPropagation();
        slashOpen = false;
        slashActive = 0;
        slashTyped = null;
        slashMatches = [];
        paintSlash();
        paintHint(idleHint(), "");
        return;
      }
    }
    /* Up arrow in an empty line brings back the last question, like a shell. */
    if (e.key !== "ArrowUp" || e.ctrlKey || e.metaKey || e.altKey) return;
    var input = $("#say");
    if (!lastSaid || input.value) return;
    e.preventDefault();
    input.value = lastSaid;
    try { input.setSelectionRange(lastSaid.length, lastSaid.length); } catch (err) {}
  }

  /* The line's submit: Enter runs the highlighted slash command even when only
     a prefix was typed (/ex runs /export, as the hint promises), and otherwise
     handles capture shortcuts or sends the message as a turn. */
  function submitLine(e) {
    e.preventDefault();
    var input = $("#say");
    if (busy) { stop(); return; }
    var text = (input.value || "").trim();
    if (!text) return;
    /* Slash commands are answered in the room: never sent to a model. */
    if (text.charAt(0) === "/") {
      var typed = text.split(/\s+/)[0];
      var name = typed;
      if (slashOpen && slashMatches.length) {
        var picked = slashMatches[slashActive] || slashMatches[0];
        if (picked) name = picked.name;
      }
      /* Arguments survive submission: /model deepseek switches the model
         instead of running the bare command. With whitespace typed the
         completion list is closed, so `name` is already the literal word. */
      var arg = text.slice(typed.length).trim();
      runSlash(arg ? name + " " + arg : name);
      return;
    }
    var kind = captureKind(text);
    if (kind) {
      var content = text.slice(CAPTURE[kind].prefix.length).trim();
      if (!content) { paintHint(CAPTURE[kind].empty, "bad"); return; }
      if (!captureBusy) saveCapture(kind, content);
      return;
    }
    input.value = "";
    say(text);
  }

  window.addEventListener("DOMContentLoaded", function () {
    wireTheme();
    installSearchDoor();
    document.body.setAttribute("data-busy", "false");
    document.body.setAttribute("data-said", "false");
    /* Only the stage scrolls (the dock is pinned on desktop); the moment the
       person scrolls up, stop following new output until they come back down. */
    var stage = $("#stage");
    if (stage && stage.addEventListener) {
      stage.addEventListener("scroll", function () { follow = nearBottom(); }, { passive: true });
    }

    installCaptureHint();
    installLineHelpers();
    loadRecentCaptures();
    loadBrief();
    loadSurvey();
    bindLiveNow();
    var briefDismiss = $("#briefDismiss");
    if (briefDismiss) briefDismiss.addEventListener("click", dismissBrief);
    $("#say").addEventListener("input", syncCapture);
    $("#say").addEventListener("keydown", sayKeydown);
    fetch("/api/v1/onboarding/state", { headers: headers() })
      .then(function (r) { return r.json(); })
      .then(function (s) { applyRoomState(s); })
      .catch(function () { hello(); });

    restore();

    $("#line").addEventListener("submit", submitLine);

    $("#go").addEventListener("click", function (e) {
      if (busy) { e.preventDefault(); stop(); }
    });

    wireMic();
    wireCall();
    liveCall.refresh();
    voiceStatus();
    /* The badge and the offline banner are header facts, not sheet facts:
       fetch the state once on load (the sheet's one-minute cache reuses it)
       and keep the banner honest as the connection comes and goes. */
    checkSystems();
    window.addEventListener("online", renderOffline);
    window.addEventListener("offline", renderOffline);
    renderOffline();

    $("#systemsBtn").addEventListener("click", openSystems);
    $("#planHead").addEventListener("click", function () {
      plan.open = !plan.open;
      paintPlan();
    });
    $("#systemsClose").addEventListener("click", closeSystems);
    var backupCreate = $("#backupCreate");
    if (backupCreate) backupCreate.addEventListener("click", function () {
      var status = $("#backupStatus");
      if (status) status.textContent = "backing up…";
      backupCreate.disabled = true;
      fetch("/api/v1/backup", { method: "POST", headers: headers() })
        .then(function (r) { return r.json(); })
        .then(function (body) {
          backupCreate.disabled = false;
          if (body && body.success) {
            if (status) status.textContent = "saved — " + body.files + " files";
            picker.voices = null; picker.at = 0;
            loadPicker();
          } else if (status) {
            status.textContent = "backup failed";
          }
        })
        .catch(function () {
          backupCreate.disabled = false;
          if (status) status.textContent = "backup failed";
        });
    });
    $("#systems").addEventListener("close", function () {
      $("#systemsBtn").setAttribute("aria-expanded", "false");
      $("#systemsBtn").focus();
    });
    /* A click on the dimmed room (the backdrop) is a click outside the panel:
       it closes the panel just like Close or Esc, and never eats a click that
       landed on the panel itself. */
    $("#systems").addEventListener("click", function (e) {
      if (e.target === $("#systems")) closeSystems();
    });
    $("#paletteClose").addEventListener("click", function () { showPalette(false); });
    $("#palette").addEventListener("click", function (e) {
      if (e.target === $("#palette")) showPalette(false);
    });
    /* Action rows (Save transcript) are buttons, not links: a click runs them
       and closes the palette. Destination links keep their native navigation. */
    $("#paletteList").addEventListener("click", function (e) {
      var target = e.target;
      while (target && target !== this && !(target.getAttribute && target.getAttribute("data-action"))) {
        target = target.parentNode;
      }
      if (target && target !== this && target.getAttribute("data-action")) {
        e.preventDefault();
        runPaletteAction(target.getAttribute("data-action"));
      }
    });
    /* The palette is a modal by role, so Tab stays inside it rather than
       walking into the room behind the scrim. */
    $("#palette").addEventListener("keydown", function (e) {
      if (e.key !== "Tab") return;
      var focusable = $("#palette").querySelectorAll("input, a.palette-item, button");
      if (!focusable.length) return;
      var first = focusable[0];
      var last = focusable[focusable.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });

    window.addEventListener("keydown", function (e) {
      var open = $("#palette").classList.contains("open");
      /* Ctrl+P never opens the palette behind the Diagnostics dialog (inert
         and invisible, where Esc would close the wrong layer) and AltGr
         layouts (Ctrl+Alt+P) are left as typing, like Ctrl+Alt+F below. */
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "p" && !$("#systems").open) {
        e.preventDefault();
        showPalette(!open);
        return;
      }
      /* Ctrl+F / Cmd+F finds in this conversation instead of the browser's
         page chrome. While Diagnostics (a modal) is open the browser's own
         find is left alone; an open palette steps aside for the find bar. */
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "f" && !$("#systems").open) {
        e.preventDefault();
        if (open) showPalette(false);
        openSearch();
        return;
      }
      /* Slash focuses the line from anywhere outside a field (like a chat
         app), unless a dialog is on top of the room. */
      var tag = e.target && e.target.tagName ? String(e.target.tagName).toLowerCase() : "";
      var typing = tag === "input" || tag === "textarea" || tag === "select" || !!(e.target && e.target.isContentEditable);
      if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey && !open && !$("#systems").open) {
        e.preventDefault();
        $("#say").focus();
        return;
      }
      if (e.key === "Escape") {
        if (open) { e.preventDefault(); showPalette(false); return; }
        if ($("#systems").open) { e.preventDefault(); closeSystems(); return; }
        /* The find bar closes on the first Esc, before the brief or a turn. */
        if (finder.open) { e.preventDefault(); closeSearch(); return; }
        var briefCard = $("#briefCard");
        if (briefCard && !briefCard.hidden) { e.preventDefault(); dismissBrief(); return; }
        /* Esc on the bare room stops the running turn, the keyboard twin of
           the Stop button. Dialogs above close first. */
        if (busy) { e.preventDefault(); stop(); return; }
      }
    });
  });

  /* The room's one record of what answers. Boot calls it once, and the setup
     card calls it again after a choice is saved so the footer, the badge and
     the card all read the same fresh state. */
  function applyRoomState(s) {
    if (!s || typeof s !== "object") { hello(); return; }
    name = s.name || "Rover";
    document.title = name;
    var roomName = $("#roomName");
    if (roomName) roomName.textContent = name;
    var brain = s.brain || {};
    modelInfo = { kind: (s.resolved && s.resolved.kind) || brain.kind, fix: s.fix || "" };
    /* One fact on the line after an answer: whether the words stayed here.
       The model ref, the endpoint and the routing reason are in Systems. */
    modelRef = (s.answering && s.answering.ref) || (s.resolved && s.resolved.model) || "";
    privacyFull = s.privacy || "";
    modelLabel = modelInfo.kind === "local"
      ? "answered on this machine"
      : (modelInfo.kind && modelInfo.kind !== "stub" ? "words leave this machine" : "");
    $("#under").title = privacyFull;
    if (s.degraded && s.degraded.active) {
      degradedNow = s.degraded;
      modelLabel = String(s.degraded.status_line || modelLabel);
      /* A reload must not hide the fact that the room is on a backup: the
         line stays until the configured model answers again. */
      under(modelLabel);
    }
    /* The first paint says nothing about the machinery. The one exception
       is a missing model, because that changes what the answer will be and
       a person deserves to know before they type. */
    if (modelInfo.kind === "stub") {
      mood("error");
      under("no model yet — Diagnostics explains what to install", "bad");
    }
    /* A copied home, a refused one, or a home that could not be published:
       the migration's own sentence is shown exactly once, on the first
       screen, before the person types. The page never invents one. */
    var migration = s.home_migration || null;
    if (migration && migration.attention && migration.notice) {
      var homeNotice = $("#homeNotice");
      if (homeNotice) {
        homeNotice.textContent = migration.notice;
        homeNotice.hidden = false;
      }
    }
    renderSetup(s);
    hello();
  }

  /* The room's own contract, exposed for the Node harness; not a page API. */
  window.RoverRoom = {
    sections: SECTIONS,
    captureKind: captureKind,
    plain: plain,
    splitNote: splitNote,
    drawPlan: drawPlan,
    doingBegin: doingBegin,
    doingPhase: doingPhase,
    doingEvent: doingEvent,
    doingEnd: doingEnd,
    approvalCard: approvalCard,
    paintThreadNow: paintThreadNow,
    settleReceipt: settleReceipt,
    routingLine: routingLine,
    setRouting: function (decision) { routingNow = decision || null; },
    checkSystems: checkSystems,
    renderBrief: renderBrief,
    dismissBrief: dismissBrief,
    briefDismissed: briefDismissed,
    loadBrief: loadBrief,
    surveyPayload: surveyPayload,
    shouldShowSurvey: shouldShowSurvey,
    loadSurvey: loadSurvey,
    hideSurvey: hideSurvey,
    renderSetup: renderSetup,
    localChoicePayload: localChoicePayload,
    setupKeyPayload: setupKeyPayload,
    safeSetupText: safeSetupText,
    renderModelBadge: renderModelBadge,
    applyRoomState: applyRoomState,
    replyTools: replyTools,
    dropReplyTools: dropReplyTools,
    copyText: copyText,
    conversationMarkdown: conversationMarkdown,
    exportConversation: exportConversation,
    paletteItems: paletteItems,
    runPaletteAction: runPaletteAction,
    paletteGo: paletteGo,
    installSpeedRow: installSpeedRow,
    pickSpeed: pickSpeed,
    voiceSpeeds: VOICE_SPEEDS,
    openSearch: openSearch,
    closeSearch: closeSearch,
    searchRun: searchRun,
    searchStep: searchStep,
    searchRefresh: searchRefresh,
    searchBar: searchBar,
    installSearchDoor: installSearchDoor,
    installLineHelpers: installLineHelpers,
    installCaptureHint: installCaptureHint,
    syncCapture: syncCapture,
    useChip: useChip,
    runSlash: runSlash,
    slashMatchesFor: slashMatchesFor,
    submitLine: submitLine,
    sayKeydown: sayKeydown,
    restore: restore,
    speak: speak,
    player: player,
    startFreshConversation: startFreshConversation,
    quickChips: QUICK_CHIPS,
    slashCommands: SLASH
  };
})();
