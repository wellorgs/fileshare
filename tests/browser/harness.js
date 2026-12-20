// Test harness: local PeerJS signaling server + static server for the repo,
// CDN scripts served from node_modules, two headless Chromium contexts.
const http = require('http');
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');
const { ExpressPeerServer } = require('peer');
const express = require('express');

// Package folder, found via the module's main file (fflate doesn't export package.json).
const pkgDir = name => { const main = require.resolve(name); return main.slice(0, main.lastIndexOf(path.sep + 'node_modules' + path.sep) + 14 + name.length); };
// Only for running these tests against the pre-2026-12 index.html, which had
// no FILESHARE_SIGNALING hook: points PeerJS at the local signaling server.
const SHIM = `
;(function(){ const P = window.Peer; function W(id, opts){ if (typeof id === 'object') { opts = id; id = undefined; }
  opts = Object.assign({ host: '127.0.0.1', port: 9000, path: '/', secure: false }, opts || {});
  return id === undefined ? new P(opts) : new P(id, opts); }
  W.prototype = P.prototype; window.Peer = W; })();`;

// Uses Playwright's own Chromium (npx playwright install chromium), or the
// browser at CHROMIUM_PATH if set.
async function launchBrowser(extraArgs = []) {
  const opts = { headless: true, args: extraArgs };
  if (process.env.CHROMIUM_PATH) { opts.executablePath = process.env.CHROMIUM_PATH; opts.args = ['--no-sandbox', ...extraArgs]; }
  return chromium.launch(opts);
}

async function start(repoDir, { shimPeer = false, hideIps = true, entitlements = null } = {}) {
  const app = express();
  const peerHttp = http.createServer(app).listen(9000, '127.0.0.1');
  app.use('/', ExpressPeerServer(peerHttp, { path: '/' }));
  const peerServer = peerHttp;
  const files = http.createServer((req, res) => {
    const p = path.join(repoDir, decodeURIComponent(req.url.split('?')[0]).replace(/^\/+/, '') || 'index.html');
    fs.readFile(p, (err, data) => { if (err) { res.writeHead(404); res.end(); return; }
      res.writeHead(200, { 'Content-Type': p.endsWith('.html') ? 'text/html' : 'application/octet-stream' }); res.end(data); });
  }).listen(8123, '127.0.0.1');
  const browser = await launchBrowser(hideIps ? [] : ['--disable-features=WebRtcHideLocalIpsWithMdns']);
  async function page(name) {
    const ctx = await browser.newContext({ acceptDownloads: true });
    await ctx.route(/unpkg\.com\/peerjs/, r => r.fulfill({ contentType: 'text/javascript',
      body: fs.readFileSync(path.join(pkgDir('peerjs'), 'dist/peerjs.min.js'), 'utf8') + (shimPeer ? SHIM : '') }));
    await ctx.route(/fflate/, r => r.fulfill({ contentType: 'text/javascript', body: fs.readFileSync(path.join(pkgDir('fflate'), 'umd/index.js'), 'utf8') }));
    await ctx.route(/qrcode/, r => r.fulfill({ contentType: 'text/javascript', body: 'window.QRCode=function(){};' }));
    await ctx.route(/fonts\.(googleapis|gstatic)|workers\.dev|metered/, r => r.abort());
    await ctx.addInitScript(([n, ent]) => {
      localStorage.setItem('shareName', n);
      window.FILESHARE_SIGNALING = { host: '127.0.0.1', port: 9000, path: '/', secure: false };
      if (ent) window.FILESHARE_ENTITLEMENTS = ent;
    }, [name, entitlements]);
    const p = await ctx.newPage();
    p.logs = [];
    p.on('console', m => p.logs.push(m.type() + ': ' + m.text()));
    p.on('pageerror', e => p.logs.push('pageerror: ' + e.message));
    p.on('dialog', d => { p.logs.push('dialog: ' + d.message()); d.dismiss().catch(() => {}); });
    await p.goto('http://127.0.0.1:8123/index.html');
    return p;
  }
  async function stop() { await browser.close(); files.close(); peerServer.close && peerServer.close(); }
  return { page, stop, browser };
}
module.exports = { start, launchBrowser };
