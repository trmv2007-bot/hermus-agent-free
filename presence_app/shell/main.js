// ROVER presence shell — a thin, always-on-top, click-through window that
// hosts the served renderer page (`/presence/overlay`).
//
// The window covers the whole virtual desktop so one canvas can draw the
// character on one monitor and its arrow pointing at a button on another.
// Nothing here paints: the art lives in the renderer, which the shell only
// hosts, positions and unblocks.
//
// Click-through policy: the window ignores every mouse event (`forward: true`
// still delivers mousemove so the renderer can feel the pointer) and the
// renderer asks for interactivity back only while the pointer is over the
// character itself. So the desktop underneath is fully usable — the overlay
// never eats a click.

const fs = require("fs");
const path = require("path");
const { app, BrowserWindow, ipcMain, powerMonitor, screen, shell: electronShell } = require("electron");

// The shell is optional software and must not share one Electron profile with
// every other install on the machine: the profile carries the single-instance
// lock, so a second install would quit before its window existed. The install's
// own data directory already names every other durable byte it writes.
const DATA_DIR = process.env.ROVER_DATA_DIR || process.env.rover_DATA_DIR || process.env.rover_DATA_DIR;
if (DATA_DIR) {
  const profile = path.join(DATA_DIR, "presence_shell", "profile");
  fs.mkdirSync(profile, { recursive: true });
  app.setPath("userData", profile);
}

const PRESENCE_URL = process.env.ROVER_PRESENCE_URL || process.env.rover_PRESENCE_URL || "http://127.0.0.1:8000/presence/overlay";
const TOKEN = process.env.ROVER_PRESENCE_TOKEN || "";
const INPUT_POLL_MS = 1000;
const INPUT_POST_MS = 2000;

let win = null;
let inputTimer = null;
let cursorTimer = null;
let character = null;
let windowArea = { x: 0, y: 0 };
let cursorIgnored = true;
let lastPostedIdle = -1;
let postedAt = 0;

function apiBase() {
  try {
    return new URL(PRESENCE_URL).origin;
  } catch (err) {
    return "http://127.0.0.1:8000";
  }
}

// Query token is only for page navigations (the overlay page and the browser
// room), whose HTML loads assets/EventSource before a script can set a header.
// JSON API calls in this process send X-Rover-Token instead (see postJson).
function withTokenQuery(url) {
  if (!TOKEN) return url;
  const target = new URL(url);
  target.searchParams.set("token", TOKEN);
  return target.toString();
}

function dockPath() {
  return path.join(app.getPath("userData"), "dock.json");
}

function readDock() {
  try {
    const body = JSON.parse(fs.readFileSync(dockPath(), "utf8"));
    const x = Number(body.x);
    const y = Number(body.y);
    if (Number.isFinite(x) && Number.isFinite(y)) return { x, y };
  } catch (err) {
    if (err.code !== "ENOENT") {
      console.error("presence shell: could not read the saved dock", err);
    }
  }
  return null;
}

function writeDock(position) {
  const x = Number(position && position.x);
  const y = Number(position && position.y);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  try {
    fs.mkdirSync(path.dirname(dockPath()), { recursive: true });
    fs.writeFileSync(dockPath(), JSON.stringify({ x: Math.round(x), y: Math.round(y) }));
  } catch (err) {
    console.error("presence shell: could not save the dock position", err);
  }
}

function withDock(url) {
  const dock = readDock();
  if (!dock) return url;
  const target = new URL(url);
  target.searchParams.set("dock", `${Math.round(dock.x)},${Math.round(dock.y)}`);
  return target.toString();
}

async function postJson(path, body) {
  try {
    const headers = { "Content-Type": "application/json" };
    if (TOKEN) headers["X-Rover-Token"] = TOKEN;
    const res = await fetch(`${apiBase()}${path}`, {
      method: "POST",
      headers,
      body: JSON.stringify(body ?? {}),
    });
    return res.ok;
  } catch (err) {
    return false;
  }
}

function displayLayout() {
  return screen.getAllDisplays().map((display, index) => ({
    index,
    scale: display.scaleFactor,
    bounds: display.bounds,
    physical: {
      x: Math.round(display.bounds.x * display.scaleFactor),
      y: Math.round(display.bounds.y * display.scaleFactor),
      w: Math.round(display.bounds.width * display.scaleFactor),
      h: Math.round(display.bounds.height * display.scaleFactor),
    },
  }));
}

function virtualBounds() {
  const displays = screen.getAllDisplays();
  const left = Math.min(...displays.map((d) => d.bounds.x));
  const top = Math.min(...displays.map((d) => d.bounds.y));
  const right = Math.max(...displays.map((d) => d.bounds.x + d.bounds.width));
  const bottom = Math.max(...displays.map((d) => d.bounds.y + d.bounds.height));
  return { x: left, y: top, width: right - left, height: bottom - top };
}

function createWindow() {
  const area = virtualBounds();
  windowArea = area;
  win = new BrowserWindow({
    x: area.x,
    y: area.y,
    width: area.width,
    height: area.height,
    transparent: true,
    frame: false,
    hasShadow: false,
    resizable: false,
    movable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    focusable: false,
    show: false,
    type: "toolbar",
    backgroundColor: "#00000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
    },
  });

  win.setAlwaysOnTop(true, "screen-saver");
  win.setIgnoreMouseEvents(true, { forward: true });
  cursorIgnored = true;
  win.loadURL(withDock(withTokenQuery(PRESENCE_URL)));
  // The window is created hidden on purpose: the renderer calls
  // presenceShell.show() only when the gateway snapshot says ROVER is watching
  // the PC or interacting with something (or a pinned page asks for it).
  win.webContents.on("did-finish-load", () => {
    // The bridge owns the layout: the renderer and the API must agree on how a
    // physical pixel maps to a DIP one, and there is exactly one copy of that.
    postJson("/api/presence/displays", displayLayout());
  });
  win.on("closed", () => {
    win = null;
  });
}

function setCursorIgnored(ignored) {
  if (!win || win.isDestroyed() || cursorIgnored === ignored) return;
  cursorIgnored = ignored;
  win.setIgnoreMouseEvents(ignored, { forward: true });
}

// Forwarded mousemove stops arriving while another app holds the foreground on
// Windows (Electron #33281), which is the normal case for a companion. The
// main process can always read the real pointer, so the hit-testing decision
// does not depend on the forwarding path.
function startCursorWatch() {
  cursorTimer = setInterval(() => {
    if (!win || win.isDestroyed() || !character) return;
    if (character.passthrough) {
      setCursorIgnored(true);
      return;
    }
    let point = null;
    try {
      point = screen.getCursorScreenPoint();
    } catch (err) {
      return;
    }
    const x = point.x - windowArea.x;
    const y = point.y - windowArea.y;
    const near = Math.hypot(x - character.x, y - character.y) < character.r * 1.35;
    setCursorIgnored(!near);
  }, 80);
}

// The person's keyboard quiet time, so a subtitle never appears mid-typing.
// powerMonitor measures system-wide input, which is exactly the signal the
// renderer needs and the page cannot observe on its own.
function startInputWatch() {
  inputTimer = setInterval(() => {
    if (!win || win.isDestroyed()) return;
    let idleSeconds = 0;
    try {
      idleSeconds = powerMonitor.getSystemIdleTime();
    } catch (err) {
      return;
    }
    win.webContents.send("presence:input-idle", idleSeconds);
    const now = Date.now();
    if (now - postedAt > INPUT_POST_MS && idleSeconds !== lastPostedIdle) {
      lastPostedIdle = idleSeconds;
      postedAt = now;
      postJson("/api/presence/input", { idle_ms: idleSeconds * 1000 });
    }
  }, INPUT_POLL_MS);
}

ipcMain.on("presence:set-interactive", (_event, interactive) => {
  if (!win || win.isDestroyed()) return;
  cursorIgnored = !interactive;
  win.setIgnoreMouseEvents(!interactive, { forward: true });
});

ipcMain.on("presence:character", (_event, entry) => {
  if (!entry || typeof entry !== "object") return;
  const x = Number(entry.x);
  const y = Number(entry.y);
  const r = Number(entry.r);
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(r) || r <= 0) return;
  character = { x, y, r, passthrough: Boolean(entry.passthrough) };
  if (character.passthrough) setCursorIgnored(true);
});

ipcMain.on("presence:hide", () => {
  if (win && !win.isDestroyed()) win.hide();
});

ipcMain.on("presence:show", () => {
  if (!win || win.isDestroyed()) return;
  if (!win.isVisible()) win.showInactive();
});

ipcMain.on("presence:save-dock", (_event, position) => {
  writeDock(position);
});

ipcMain.on("presence:open-room", () => {
  // The click is the person's own action: opening the room and taking focus is
  // the point of it. Nothing here fires on its own.
  try {
    electronShell.openExternal(withTokenQuery(`${apiBase()}/`));
  } catch (err) {
    /* an unavailable browser must not take the character down */
  }
});

ipcMain.handle("presence:ready", () => ({ url: PRESENCE_URL, platform: process.platform, dock: readDock() }));

const single = app.requestSingleInstanceLock();
if (!single) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win && !win.isDestroyed()) win.showInactive();
  });
  app.commandLine.appendSwitch("enable-transparent-visuals");
  app.whenReady().then(() => {
    createWindow();
    startInputWatch();
    startCursorWatch();
  });
  app.on("window-all-closed", () => {
    if (inputTimer) clearInterval(inputTimer);
    if (cursorTimer) clearInterval(cursorTimer);
    app.quit();
  });
}
