// Real-browser test of lanshare.py: the computer's own page (localhost) and a
// "phone" page whose traffic comes from 127.0.0.5, through a small TCP relay.
const { launchBrowser } = require('./harness');
const net = require('net'); const fs = require('fs'); const path = require('path');
const crypto = require('crypto'); const { spawn } = require('child_process'); const os = require('os');
let failures = 0;
const check = (label, ok) => { console.log((ok ? 'PASS ' : 'FAIL ') + label); if (!ok) failures++; };
const sha = b => crypto.createHash('sha256').update(b).digest('hex');
const REPO = process.argv[2] || path.resolve(__dirname, '../..');
async function waitCount(page, sel, n, timeout) { const end = Date.now() + timeout;
  while (Date.now() < end) { if ((await page.$$(sel)).length >= n) return; await new Promise(r => setTimeout(r, 200)); }
  throw new Error('timed out waiting for ' + n + ' x ' + sel); }
const PORT = 8611, PHONE_PORT = 8612;
const live = new Set();
function relay(listenPort, target, sourceAddr) {
  return net.createServer(c => { live.add(c); c.on('close', () => live.delete(c)); const u = net.connect({ port: target, host: '127.0.0.1', localAddress: sourceAddr });
    c.pipe(u); u.pipe(c); c.on('error', () => u.destroy()); u.on('error', () => c.destroy()); }).listen(listenPort, '127.0.0.1');
}
(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ls-br-'));
  const srv = spawn('python3', [path.join(REPO, 'lanshare.py'), '--port', PORT, '--dir', dir, '--name', 'Akhil MacBook', '--no-discovery']);
  let out = ''; srv.stdout.on('data', d => out += d);
  await new Promise(r => setTimeout(r, 800));
  const rl = relay(PHONE_PORT, PORT, '127.0.0.5');
  const browser = await launchBrowser();
  const mk = async (url) => { const ctx = await browser.newContext({ acceptDownloads: true });
    await ctx.route(/cdnjs/, r => r.abort()); const p = await ctx.newPage(); p.errs = [];
    p.on('pageerror', e => p.errs.push(e.message)); p.on('dialog', d => { p.errs.push('dialog ' + d.message()); d.dismiss(); });
    await p.goto(url); return p; };
  const host = await mk(`http://127.0.0.1:${PORT}/`);
  const phone = await mk(`http://127.0.0.1:${PHONE_PORT}/`);
  await host.waitForSelector('.device'); await phone.waitForSelector('.device');
  check('computer page lists the phone', (await host.$$eval('.device .name', e => e.map(x => x.textContent))).length === 1);
  check('phone page lists the computer by name', (await phone.$$eval('.device .name', e => e.map(x => x.textContent))).includes('Akhil MacBook'));

  // phone -> computer: 3 files incl. a 150MB one and a non-English name, via the file picker (what a phone uses)
  const big = crypto.randomBytes(150 * 1024 * 1024);
  const files = [{ name: 'IMG_0001.HEIC', mimeType: 'image/heic', buffer: crypto.randomBytes(2_345_678) },
                 { name: 'नमस्ते 🎉.txt', mimeType: 'text/plain', buffer: Buffer.from('hello from the phone') },
                 { name: 'video.mov', mimeType: 'video/quicktime', buffer: big }];
  await phone.click('.device'); 
  const srcDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ls-src-'));
  for (const f of files) fs.writeFileSync(path.join(srcDir, f.name), f.buffer);
  // (Playwright drops non-ASCII file paths, so small files go in as buffers.)
  await phone.setInputFiles('#fileInput', files.filter(f => f.buffer.length < 40e6));
  await phone.setInputFiles('#fileInput', files.filter(f => f.buffer.length >= 40e6).map(f => path.join(srcDir, f.name)));
  const t0 = Date.now();
  try { await waitCount(phone, '#outgoing .info.ok', files.length, 120000); }
  catch (e) { console.log('outgoing rows:', await phone.$$eval('#outgoing .row', r => r.map(x => x.innerText.replace(/\s+/g, ' ')))); console.log(phone.errs); throw e; }
  console.log('phone->computer done in', ((Date.now() - t0) / 1000).toFixed(1) + 's');
  for (const f of files) check('phone -> computer, saved intact: ' + f.name, fs.existsSync(path.join(dir, f.name)) && sha(fs.readFileSync(path.join(dir, f.name))) === sha(f.buffer));
  await waitCount(host, '#incoming .row', 3, 10000);
  check('computer page lists the 3 received files', (await host.$$('#incoming .row')).length === 3);

  // computer -> phone: the phone's page downloads it automatically
  const payload = crypto.randomBytes(20 * 1024 * 1024);
  const dl = phone.waitForEvent('download', { timeout: 60000 });
  await host.click('.device');
  await host.setInputFiles('#fileInput', { name: 'Slides final.pdf', mimeType: 'application/pdf', buffer: payload });
  const d = await dl;
  check('computer -> phone: download starts by itself and is intact', d.suggestedFilename() === 'Slides final.pdf' && sha(fs.readFileSync(await d.path())) === sha(payload));

  // a folder from the computer's page to the phone
  const fdir = fs.mkdtempSync(path.join(os.tmpdir(), 'ls-folder-'));
  fs.mkdirSync(path.join(fdir, 'Trip', 'day1'), { recursive: true });
  fs.writeFileSync(path.join(fdir, 'Trip', 'day1', 'a.jpg'), 'aaa'); fs.writeFileSync(path.join(fdir, 'Trip', 'b.jpg'), 'bbbb');
  let downloads = [];
  phone.on('download', x => downloads.push(x.suggestedFilename()));
  await host.setInputFiles('#folderInput', path.join(fdir, 'Trip'));
  await waitCount(phone, '#incoming .row', 3, 20000);
  const folderRows = await phone.$$eval('#incoming .fname', e => e.map(x => x.textContent));
  check('folder computer -> phone keeps paths', folderRows.includes('Trip/day1/a.jpg') && folderRows.includes('Trip/b.jpg'));
  // Wi-Fi drop in the middle of a big upload from the phone: cut every
  // connection, keep the phone off the network for 4s, then bring it back.
  const big2 = crypto.randomBytes(300 * 1024 * 1024);
  fs.writeFileSync(path.join(srcDir, 'big2.bin'), big2);
  await phone.click('.device');
  await phone.setInputFiles('#fileInput', path.join(srcDir, 'big2.bin'));
  await new Promise(r => setTimeout(r, 700));
  rl.close(); for (const c of live) c.destroy();
  console.log('network cut while uploading, phone shows:', await phone.$eval('#outgoing .row .info', e => e.textContent));
  await new Promise(r => setTimeout(r, 4000));
  console.log('after 4s offline, phone shows:', await phone.$eval('#outgoing .row .info', e => e.textContent));
  const rl2 = relay(PHONE_PORT, PORT, '127.0.0.5');
  await waitCount(phone, '#outgoing .info.ok', 4, 120000);
  check('300MB upload survives a 4s network cut and arrives intact', sha(fs.readFileSync(path.join(dir, 'big2.bin'))) === sha(big2));
  rl2.close();
  check('no page errors', !host.errs.length && !phone.errs.length);
  await browser.close(); srv.kill(); console.log(out.trim().split('\n').slice(-4).join('\n'));
  console.log(failures ? failures + ' FAILED' : 'ALL PASSED');
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
