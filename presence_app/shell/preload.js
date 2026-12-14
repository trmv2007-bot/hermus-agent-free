// The only bridge between the renderer page and the shell.
//
// Deliberately tiny: the page can ask whether the pointer is over the
// character (so the shell can stop ignoring the mouse there), ask to be shown
// or hidden, and subscribe to system input idleness. It cannot reach Node, the
// filesystem, or any other process.

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("presenceShell", {
  ready: () => ipcRenderer.invoke("presence:ready"),
  setInteractive: (interactive) => ipcRenderer.send("presence:set-interactive", Boolean(interactive)),
  character: (entry) => ipcRenderer.send("presence:character", entry),
  hide: () => ipcRenderer.send("presence:hide"),
  show: () => ipcRenderer.send("presence:show"),
  openRoom: () => ipcRenderer.send("presence:open-room"),
  saveDock: (position) => {
    const x = Array.isArray(position) ? position[0] : position?.x;
    const y = Array.isArray(position) ? position[1] : position?.y;
    ipcRenderer.send("presence:save-dock", { x: Number(x), y: Number(y) });
  },
  onInputIdle: (handler) => {
    ipcRenderer.on("presence:input-idle", (_event, idleSeconds) => handler(idleSeconds));
  },
});
