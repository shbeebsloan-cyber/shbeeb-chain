// Shbeeb Wallet desktop app: the same wallet page as the coin site (../web, copied into app/ at build time),
// served from a private app:// origin so its encrypted vault and swap records live in this app's own storage.
// Keeping the app open lets it answer takes on your offers and finish swaps while the website tab is closed.
const { app, BrowserWindow, protocol, shell, Menu, session, ipcMain } = require('electron');
const http = require('http');
const os = require('os');
const path = require('path');
const fs = require('fs');

const WEB = fs.existsSync(path.join(__dirname, 'app')) ? path.join(__dirname, 'app') : path.join(__dirname, '..', 'web');
const TYPES = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8' };
const CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src *; form-action 'none'; base-uri 'none'";

protocol.registerSchemesAsPrivileged([{ scheme: 'shbeeb-wallet', privileges: { standard: true, secure: true, supportFetchAPI: true } }]);
if (!app.requestSingleInstanceLock()) app.quit();

let win;

// ---- the Shbeeb Coin node on this computer (main network RPC, signed in with its cookie file)
function nodeDataDir() {
  if (process.platform === 'darwin') return path.join(os.homedir(), 'Library', 'Application Support', 'Shbeeb');
  if (process.platform === 'win32') return path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'), 'Shbeeb');
  return path.join(os.homedir(), '.shbeeb');
}
function nodeRpc(method, params = [], wallet = null) {
  let auth;
  try { auth = fs.readFileSync(path.join(nodeDataDir(), '.cookie'), 'utf8').trim(); }
  catch { return Promise.reject(new Error('No Shbeeb Coin node is running on this computer. Start it, then try again.')); }
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port: 9732, method: 'POST', path: wallet ? `/wallet/${encodeURIComponent(wallet)}` : '/',
      headers: { 'Content-Type': 'application/json', Authorization: 'Basic ' + Buffer.from(auth).toString('base64') }, timeout: 30000 }, res => {
      let d = ''; res.on('data', c => { d += c; });
      res.on('end', () => { try { const r = JSON.parse(d); r.error ? reject(new Error(r.error.message)) : resolve(r.result); } catch { reject(new Error(`The node answered HTTP ${res.statusCode}`)); } });
    });
    req.on('timeout', () => req.destroy(new Error('The node did not answer in time')));
    req.on('error', e => reject(e.code === 'ECONNREFUSED' ? new Error('No Shbeeb Coin node is running on this computer. Start it, then try again.') : e));
    req.end(JSON.stringify({ jsonrpc: '1.0', id: 0, method, params }));
  });
}
/** The SHBC key chain (active wpkh receive descriptor, with private key) of the node wallet holding the most coins. */
async function nodeWalletKey() {
  try {
    let names = await nodeRpc('listwallets');
    if (!names.length) {
      names = (await nodeRpc('listwalletdir')).wallets.map(w => w.name);
      for (const n of names) { try { await nodeRpc('loadwallet', [n]); } catch {} }
    }
    if (!names.length) return { error: 'Your node has no wallet yet.' };
    let best = null;
    for (const name of names) {
      const b = (await nodeRpc('getbalances', [], name)).mine;
      const total = b.trusted + b.untrusted_pending + b.immature;
      const d = (await nodeRpc('listdescriptors', [true], name)).descriptors
        .find(x => x.active && !x.internal && x.desc.startsWith('wpkh(') && /prv/.test(x.desc));
      if (d && (!best || total > best.total)) best = { wallet: name, desc: d.desc.replace(/#.*$/, ''), total };
    }
    return best ? { wallet: best.wallet, desc: best.desc } : { error: 'No wallet with private keys was found in your node.' };
  } catch (e) { return { error: e.message }; }
}
ipcMain.handle('node-wallet-key', nodeWalletKey);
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
    if (process.env.SHBEEB_WALLET_SELFTEST === 'node') {
      const r = await nodeWalletKey();
      console.log('[selftest-node]', JSON.stringify({ wallet: r.wallet, error: r.error, gotKey: /^wpkh\([xt]prv/.test(r.desc || '') }));
    }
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
