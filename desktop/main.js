const { app, BrowserWindow, ipcMain, dialog, shell, Menu, nativeTheme, screen } = require("electron");
const { spawn } = require("node:child_process");
const readline = require("node:readline");
const path = require("node:path");
const fs = require("node:fs");

const ROOT = path.join(__dirname, "..");
const DATA = process.env.GAME_DATA_DIR || path.join(ROOT, "data");
app.setName("The Game");
app.setPath("userData", path.join(DATA, "desktop"));

let win, game, errors = "", leaving = false;
let waiting = [];

function startGame() {
  const args = process.env.GAME_BACKEND ? [process.env.GAME_BACKEND] : ["-m", "game.window"];
  game = spawn(process.env.GAME_PYTHON || "python3", args, { cwd: ROOT });
  readline.createInterface({ input: game.stdout }).on("line", line => {
    if (waiting) waiting.push(line);
    else if (!win.isDestroyed()) win.webContents.send("game", line);
  });
  game.stderr.on("data", chunk => {
    process.stderr.write(chunk);
    errors = (errors + chunk).slice(-3000);
  });
  game.stdin.on("error", () => {});
  game.on("error", error => ended(-1, String(error)));
  game.on("exit", code => ended(code, errors));
}

function ended(code, details) {
  game = null;
  if (code && !leaving) {
    const log = path.join(app.getPath("userData"), "last-error.txt");
    fs.writeFileSync(log, details);
    dialog.showErrorBox("The game stopped", "Your last completed turn is saved, so you can open the game again.\n\nWhat went wrong is written in " + log);
  }
  leaving = true;
  app.quit();
}
const PLACE = path.join(app.getPath("userData"), "window.json");
function savedPlace() {
  try {
    const place = JSON.parse(fs.readFileSync(PLACE, "utf8")), { workArea: a } = screen.getDisplayMatching(place);
    const seen = place.x < a.x + a.width - 80 && place.x + place.width > a.x + 80
      && place.y >= a.y - 1 && place.y < a.y + a.height - 80;
    return seen ? place : null;
  } catch { return null; }
}

const tell = message => game && game.stdin.write(JSON.stringify(message) + "\n");

app.whenReady().then(() => {
  const { width, height } = screen.getPrimaryDisplay().workAreaSize;
  win = new BrowserWindow({
    width: Math.min(1320, width), height: Math.min(860, height), ...savedPlace(),
    minWidth: 420, minHeight: 480, title: "The Game", backgroundColor: "#17110c",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      sandbox: true, contextIsolation: true, nodeIntegration: false,
    },
  });
  win.webContents.on("will-navigate", event => event.preventDefault());
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("https://")) shell.openExternal(url);
    return { action: "deny" };
  });
  win.on("close", event => {
    fs.writeFileSync(PLACE, JSON.stringify(win.getNormalBounds()));
    if (leaving || !game) return;
    event.preventDefault();
    leaving = true;
    tell({ t: "quit" });
    setTimeout(() => { game?.kill(); app.exit(); }, 6000).unref();
  });
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: app.name, submenu: [{ role: "about" }, { type: "separator" },
      { label: "Settings", accelerator: "CmdOrCtrl+,", click: () => win.webContents.send("view", "settings") },
      { type: "separator" }, { role: "hide" }, { role: "hideOthers" }, { type: "separator" }, { role: "quit" }] }, { role: "editMenu" },
    { label: "Panels", submenu: ["World", "You", "Exits", "People here", "Quests", "Rumors", "Bag", "Journal", "People", "Places"].map((label, i) => (
      { label, accelerator: i < 9 ? `CmdOrCtrl+${i + 1}` : undefined, click: () => win.webContents.send("view", `panel:${i + 1}`) })) },
    { label: "View", submenu: [
      { label: "Bigger", accelerator: "CmdOrCtrl+=", click: () => win.webContents.send("view", "bigger") },
      { label: "Smaller", accelerator: "CmdOrCtrl+-", click: () => win.webContents.send("view", "smaller") },
      { label: "Normal size", accelerator: "CmdOrCtrl+0", click: () => win.webContents.send("view", "normal") },
      { label: "Show or hide the panels", accelerator: "CmdOrCtrl+\\", click: () => win.webContents.send("view", "panels") },
      { type: "separator" }, { role: "togglefullscreen" }, { role: "toggleDevTools" }] },
    { role: "windowMenu" },
  ]));
  ipcMain.on("ready", () => {
    for (const line of waiting || []) win.webContents.send("game", line);
    waiting = null;
  });
  ipcMain.on("game", (_event, message) => tell(message));
  ipcMain.on("look", (_event, { color, light }) => {
    nativeTheme.themeSource = light ? "light" : "dark";
    win.setBackgroundColor(color);
  });
  startGame();
  win.loadFile(path.join(__dirname, "index.html"));
});

app.on("window-all-closed", () => app.quit());
