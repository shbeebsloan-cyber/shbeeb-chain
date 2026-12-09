// The Shbeeb AI website for sloanshbeeb.com: the static site plus the account/chat service, on one local port.
// shbeeb-front.py terminates HTTPS for the domain and passes requests here.
//   node ai-site.js [--listen 127.0.0.1:8789] [--root /var/www/sloanshbeeb] [--service 127.0.0.1:8787]
'use strict';
const http = require('http');
const fs = require('fs');
const path = require('path');

const arg = (name, def) => { const i = process.argv.indexOf('--' + name); return i > 0 ? process.argv[i + 1] : def; };
const [host, port] = arg('listen', '127.0.0.1:8789').split(':');
const root = path.resolve(arg('root', '/var/www/sloanshbeeb'));
const [svcHost, svcPort] = arg('service', '127.0.0.1:8787').split(':');
const COIN_SITE = arg('coin', 'https://shbeebcoin.com');

// Paths that belong to the account & chat service (same list the Tailscale address uses).
const SERVICE = /^\/(api|auth|chat|account|device|download)(\/|$)|^\/(chat|account)\.(js|css)$|^\/logo\.svg$|^\/health$/;
const TYPES = { '.html': 'text/html; charset=utf-8', '.css': 'text/css', '.js': 'text/javascript', '.json': 'application/json',
  '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif',
  '.ico': 'image/x-icon', '.txt': 'text/plain; charset=utf-8', '.xml': 'application/xml', '.zip': 'application/zip',
  '.dmg': 'application/x-apple-diskimage', '.mp4': 'video/mp4', '.woff2': 'font/woff2', '.pdf': 'application/pdf' };

function proxy(req, res) {
  const up = http.request({ host: svcHost, port: svcPort, method: req.method, path: req.url,
    headers: { ...req.headers, 'x-forwarded-proto': 'https' } }, r => {
    res.writeHead(r.statusCode, r.headers);
    r.pipe(res);
  });
  up.on('error', () => { if (!res.headersSent) res.writeHead(502, { 'Content-Type': 'text/plain' }); res.end('The account service is restarting. Try again in a moment.\n'); });
  req.pipe(up);
}

function serveFile(req, res, pathname) {
  let file = path.join(root, decodeURIComponent(pathname));
  if (!file.startsWith(root + path.sep) && file !== root) { res.writeHead(400); return res.end(); }
  fs.stat(file, (err, st) => {
    if (!err && st.isDirectory()) {
      if (!pathname.endsWith('/')) { res.writeHead(301, { Location: pathname + '/' }); return res.end(); }
      file = path.join(file, 'index.html');
      st = fs.existsSync(file) ? fs.statSync(file) : null;
    }
    if (err || !st || !st.isFile()) {
      const notFound = path.join(root, '404.html');
      res.writeHead(404, { 'Content-Type': 'text/html; charset=utf-8' });
      return fs.existsSync(notFound) ? fs.createReadStream(notFound).pipe(res) : res.end('<h1>Not found</h1>');
    }
    const type = TYPES[path.extname(file).toLowerCase()] || 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': type, 'Content-Length': st.size, 'X-Content-Type-Options': 'nosniff',
      'Cache-Control': /\.(html|json|xml|txt)$/.test(file) ? 'no-cache' : 'public, max-age=3600',
      'Strict-Transport-Security': 'max-age=31536000' });
    if (req.method === 'HEAD') return res.end();
    fs.createReadStream(file).pipe(res);
  });
}

http.createServer((req, res) => {
  let pathname;
  try { pathname = new URL(req.url, 'http://x').pathname; } catch { res.writeHead(400); return res.end(); }
  if (SERVICE.test(pathname)) return proxy(req, res);
  if (pathname === '/coin' || pathname.startsWith('/coin/')) {      // the coin site has its own domain now
    res.writeHead(301, { Location: COIN_SITE + (pathname.slice(5) || '/') });
    return res.end();
  }
  if (req.method !== 'GET' && req.method !== 'HEAD') { res.writeHead(405); return res.end(); }
  serveFile(req, res, pathname);
}).listen(Number(port), host, () => console.log(`Shbeeb AI site on http://${host}:${port} (files ${root})`));
