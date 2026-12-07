// Shbeeb Wallet desktop app: the same wallet page as the coin site (../web, copied into app/ at build time),
// served from a private app:// origin so its encrypted vault and swap records live in this app's own storage.
// Keeping the app open lets it answer takes on your offers and finish swaps while the website tab is closed.
const { app, BrowserWindow, protocol, shell, Menu, session } = require('electron');
const path = require('path');
const fs = require('fs');

const WEB = fs.existsSync(path.join(__dirname, 'app')) ? path.join(__dirname, 'app') : path.join(__dirname, '..', 'web');
const TYPES = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8' };
const CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src *; form-action 'none'; base-uri 'none'";

protocol.registerSchemesAsPrivileged([{ scheme: 'shbeeb-wallet', privileges: { standard: true, secure: true, supportFetchAPI: true } }]);
if (!app.requestSingleInstanceLock()) app.quit();

let win;
function open() {
  win = new BrowserWindow({
    width: 1180, height: 820, minWidth: 380, minHeight: 560, backgroundColor: '#0d0f14', title: 'Shbeeb Wallet',
    icon: path.join(__dirname, 'assets', 'icon-1024.png'),
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true, nodeIntegration: false, spellcheck: false },
  });
  win.webContents.on('console-message', e => { if (e.level === 'error' || e.level === 3) console.error('[page]', e.message); });
  win.webContents.on('did-fail-load', (_e, code, desc, url) => console.error('[load]', code, desc, url));
  win.loadURL('shbeeb-wallet://app/index.html');
  if (process.env.SHBEEB_WALLET_SELFTEST) win.webContents.once('did-finish-load', () => setTimeout(async () => {   // used by the build check
    console.log('[selftest]', JSON.stringify(await win.webContents.executeJavaScript('document.body.innerText.slice(0, 120)')));
    app.quit();
  }, 3000));
  win.webContents.setWindowOpenHandler(({ url }) => { if (/^https:\/\//.test(url)) shell.openExternal(url); return { action: 'deny' }; });
  win.webContents.on('will-navigate', (e, url) => { if (!url.startsWith('shbeeb-wallet://app/')) { e.preventDefault(); if (/^https:\/\//.test(url)) shell.openExternal(url); } });
  win.on('closed', () => { win = null; });
}

app.on('second-instance', () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
app.whenReady().then(() => {
  protocol.handle('shbeeb-wallet', req => {
    const u = new URL(req.url);
    const name = path.normalize(decodeURIComponent(u.pathname)).replace(/^[/\\]+/, '') || 'index.html';
    const file = path.join(WEB, name);
    if (!file.startsWith(WEB + path.sep) || !fs.existsSync(file)) return new Response('not found', { status: 404 });
    return new Response(fs.readFileSync(file), { headers: { 'Content-Type': TYPES[path.extname(file)] || 'application/octet-stream', 'Content-Security-Policy': CSP } });
  });
  session.defaultSession.setPermissionRequestHandler((_wc, perm, cb) => cb(perm === 'clipboard-sanitized-write'));
  const mac = process.platform === 'darwin';
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(mac ? [{ role: 'appMenu' }] : []),
    { role: 'editMenu' },
    { label: 'View', submenu: [{ role: 'reload' }, { role: 'resetZoom' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { type: 'separator' }, { role: 'togglefullscreen' }] },
    { role: 'windowMenu' },
    { role: 'help', submenu: [{ label: 'Shbeeb Coin website', click: () => shell.openExternal('https://sloan-shbeeb.tail4a894c.ts.net/coin/') }] },
  ]));
  open();
  app.on('activate', () => { if (!win) open(); });
});
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
