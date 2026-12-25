const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("game", {
  start: () => ipcRenderer.send("ready"),
  send: message => ipcRenderer.send("game", message),
  look: look => ipcRenderer.send("look", look),
  onMessage: handle => ipcRenderer.on("game", (_event, line) => handle(JSON.parse(line))),
  onView: handle => ipcRenderer.on("view", (_event, action) => handle(action)),
});
