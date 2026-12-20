// End-to-end test of index.html: two real Chromium tabs, a local PeerJS
// signaling server, free (same-network, no STUN/TURN) mode.
const { start } = require('./harness');
const fs = require('fs'); const path = require('path'); const os = require('os'); const crypto = require('crypto');
const { execSync } = require('child_process');
const sha = b => crypto.createHash('sha256').update(b).digest('hex');
let failures = 0;
const check = (label, ok, extra) => { console.log((ok ? 'PASS ' : 'FAIL ') + label + (extra ? '  ' + extra : '')); if (!ok) failures++; };
async function until(fn, timeout, label) { const end = Date.now() + timeout;
  while (Date.now() < end) { const v = await fn(); if (v) return v; await new Promise(r => setTimeout(r, 200)); }
  throw new Error('timed out: ' + label); }
const rows = (p, sel) => p.$$eval(sel + ' .filerow', r => r.map(x => x.innerText.replace(/\s+/g, ' ').trim()));

async function connectPair(h, a = 'Alpha', b = 'Bravo') {
  const A = await h.page(a), B = await h.page(b);
  await A.click('#createRoomBtn');
  const code = await until(async () => { const t = await A.textContent('#roomCode'); return t.length === 6 && t; }, 15000, 'room code');
  await B.fill('#joinCode', code);
  await B.click('#joinStep button');
  await until(async () => /connected/.test(await A.textContent('#status')) && /connected/.test(await B.textContent('#status')), 30000, 'connect');
  await until(async () => (await B.$$('.device-row')).length && (await A.$$('.device-row')).length, 10000, 'device rows');
  return { A, B, code };
}

(async () => {
  const hideIps = process.argv[3] !== 'show-ips';
  const h = await start(process.argv[2] || require('path').resolve(__dirname, '../..'), { hideIps });
  const { A, B } = await connectPair(h);
  check('two tabs connect with no STUN/TURN (local only, mDNS ' + (hideIps ? 'on' : 'off') + ')', true);
  const ice = await A.evaluate(async () => JSON.stringify(await iceConfigPromise));
  check('free mode uses no STUN/TURN servers', ice === '{"iceServers":[]}', ice);
  const pair = await A.evaluate(async () => {
    const conn = [...conns.values()][0].conn; const stats = await conn.peerConnection.getStats(); let out = null;
    stats.forEach(r => { if (r.type === 'transport' && r.selectedCandidatePairId) { const p = stats.get(r.selectedCandidatePairId);
      out = [stats.get(p.localCandidateId).candidateType, stats.get(p.remoteCandidateId).candidateType]; } });
    return { pair: out, chunk: chunkSizeFor(conn) };
  });
  check('connection is a direct host-to-host path', pair.pair && pair.pair.every(t => t === 'host' || t === 'prflx'), JSON.stringify(pair));

  async function sendAndReceive(files, expectDownloads, sender = A, receiver = B) {
    const got = [];
    const onDl = d => got.push(d);
    receiver.on('download', onDl);
    await sender.setInputFiles('#fileInput', files);
    await sender.click('#sendBtn');
    await until(() => got.length >= expectDownloads, 180000, 'downloads');
    receiver.off('download', onDl);
    const out = [];
    for (const d of got) out.push({ name: d.suggestedFilename(), data: fs.readFileSync(await d.path()) });
    return out;
  }

  // assorted files incl. 0 bytes, odd names, a block-mode 100MB file
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fs-e2e-'));
  const big = crypto.randomBytes(100 * 1024 * 1024);
  fs.writeFileSync(path.join(tmp, 'movie.mp4'), big);
  const small = [{ name: 'empty.txt', mimeType: 'text/plain', buffer: Buffer.alloc(0) },
                 { name: 'photo.HEIC', mimeType: 'image/heic', buffer: crypto.randomBytes(5_123_457) },
                 { name: 'résumé – final (2).pdf', mimeType: 'application/pdf', buffer: crypto.randomBytes(300_001) }];
  let t0 = Date.now();
  let res = await sendAndReceive(small, 3);
  for (const f of small) {
    // This test Chromium build (headless shell, no ICU) names every non-ASCII
    // download "download"; real Chrome keeps the name. Match on content.
    const r = res.find(x => x.name === f.name) || res.find(x => x.name === 'download' && x.data.length === f.buffer.length);
    check('received intact: ' + f.name + ' (' + f.buffer.length + ' bytes)', r && sha(r.data) === sha(f.buffer), r ? '' : 'names: ' + JSON.stringify(res.map(x => x.name)));
  }
  t0 = Date.now();
  res = await sendAndReceive(path.join(tmp, 'movie.mp4'), 1);
  check('100MB file streamed in blocks and received intact', sha(res[0].data) === sha(big), ((Date.now() - t0) / 1000).toFixed(1) + 's');
  await until(async () => (await rows(A, '#historyList')).filter(r => /delivered/.test(r)).length >= 4, 15000, 'delivered rows');
  check('sender shows verified delivery for all 4', (await rows(A, '#historyList')).filter(r => /verified/.test(r)).length === 4);

  // two different files with the same name (iPhone photo picker)
  res = await sendAndReceive([{ name: 'image.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('one') },
                              { name: 'image.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('two!') }], 2);
  check('same-name files both arrive with their own content', res.map(r => r.data.toString()).sort().join(',') === 'one,two!');
  await until(async () => (await rows(A, '#activeList')).length === 0, 10000, 'queue empty').catch(() => {});
  check('no transfer left stuck in the sender queue', (await rows(A, '#activeList')).length === 0, JSON.stringify(await rows(A, '#activeList')));

  // a filename that is HTML
  await B.evaluate(() => { window.__pwned = false; });
  const evil = '<img src=x onerror="window.__pwned=true">.txt';
  res = await sendAndReceive([{ name: evil, mimeType: 'text/plain', buffer: Buffer.from('x') }], 1);
  check('HTML in a filename is shown as text, not run', (await B.evaluate(() => window.__pwned)) === false &&
    (await B.$$eval('#historyList .name', n => n.map(x => x.textContent))).includes(evil));

  // receiver -> sender direction works too
  res = await sendAndReceive([{ name: 'back.txt', mimeType: 'text/plain', buffer: Buffer.from('reply') }], 1, B, A);
  check('sending works in the other direction', res[0].data.toString() === 'reply');

  // folder -> zip
  const fdir = path.join(tmp, 'Project'); fs.mkdirSync(path.join(fdir, 'src', 'deep'), { recursive: true });
  fs.writeFileSync(path.join(fdir, 'README.md'), '# hi'); fs.writeFileSync(path.join(fdir, '.env.example'), 'A=1');
  fs.writeFileSync(path.join(fdir, 'src', 'deep', 'data.bin'), crypto.randomBytes(9_000_000));
  const got = []; B.on('download', d => got.push(d));
  await A.setInputFiles('#folderInput', fdir);
  await A.click('#sendBtn');
  await until(() => got.length >= 1, 60000, 'zip download');
  const zp = path.join(tmp, 'out.zip'); fs.copyFileSync(await got[0].path(), zp);
  const listing = execSync(`python3 -c "import zipfile,sys,hashlib; z=zipfile.ZipFile(sys.argv[1]); print(sorted(z.namelist())); print(z.testzip())" ${zp}`).toString();
  check('folder arrives as a valid zip with every file', /'Project\/\.env\.example', 'Project\/README\.md', 'Project\/src\/deep\/data\.bin'/.test(listing) && /None/.test(listing), got[0].suggestedFilename() + ' ' + listing.trim().replace(/\n/g, ' '));

  // zip planning for very large folders (fake File-like objects, nothing read)
  const plan = await A.evaluate(() => {
    const files = [];
    for (let i = 0; i < 130000; i++) files.push({ name: i + '.txt', webkitRelativePath: 'Huge/' + i + '.txt', size: 10 });
    files.push({ name: 'disk.img', webkitRelativePath: 'Huge/disk.img', size: 5 * 1024 ** 3 });
    for (let i = 0; i < 3; i++) files.push({ name: 'v' + i, webkitRelativePath: 'Huge/v' + i, size: 1.5 * 1024 ** 3 });
    return planFolderZips(files).map(j => j.isFolderZip ? { name: j.name, n: j.files.length, gb: +(j.size / 1024 ** 3).toFixed(2) } : { alone: j.name });
  });
  check('huge folder is split into zips under 60k files / 3.5GB, oversize file sent alone',
    plan.every(j => j.alone || (j.n <= 60000 && j.gb < 3.5)) && plan.some(j => j.alone === 'disk.img') &&
    plan.reduce((n, j) => n + (j.n || 0), 0) === 130003, JSON.stringify(plan));

  // ice server parsing for the paid relay path
  const shapes = await A.evaluate(() => [
    normalizeIceServers([{ urls: ['stun:a'] }, { urls: ['turn:b'], username: 'u', credential: 'c' }]).length,
    normalizeIceServers({ iceServers: [{ urls: ['stun:a'] }] }).length,
    normalizeIceServers({ iceServers: { urls: ['turn:b'], username: 'u', credential: 'c' } }).length,
    normalizeIceServers({ error: 'x' }).length]);
  check('relay credentials accepted in all Cloudflare response shapes', JSON.stringify(shapes) === '[2,1,1,0]', JSON.stringify(shapes));

  // receiver vanishes in the middle of a big transfer: sender must fail fast, not hang
  const big2 = path.join(tmp, 'big2.bin'); fs.writeFileSync(big2, crypto.randomBytes(200 * 1024 * 1024));
  await A.setInputFiles('#fileInput', big2);
  await A.click('#sendBtn');
  await until(async () => (await rows(A, '#activeList')).some(r => /MB\/s|KB\/s/.test(r)), 30000, 'big2 started');
  t0 = Date.now();
  await B.goto('about:blank');  // tab closed / phone left the page
  const failedRow = await until(async () => (await rows(A, '#historyList')).find(r => /big2\.bin/.test(r) && /failed/.test(r)), 30000, 'sender notices');
  check('sender reports the dropped receiver instead of hanging', !!failedRow, ((Date.now() - t0) / 1000).toFixed(1) + 's: ' + failedRow);
  check('sender shows the device as offline', (await A.$$eval('.device-row', r => r.map(x => x.innerText))).some(t => /offline/.test(t)));

  // sender vanishes mid-transfer: receiver row must not spin forever
  const pair2 = await connectPair(h, 'Charlie', 'Delta');
  await pair2.A.setInputFiles('#fileInput', big2);
  await pair2.A.click('#sendBtn');
  await until(async () => (await rows(pair2.B, '#activeList')).some(r => /receiving/.test(r)), 30000, 'receiving');
  await pair2.A.goto('about:blank');
  const note = await until(async () => (await rows(pair2.B, '#historyList')).find(r => /disconnected/.test(r)), 30000, 'receiver notices');
  check('receiver shows the sender dropped instead of spinning', !!note, note);

  const errs = [A, pair2.B].flatMap(p => p.logs.filter(l => /pageerror|Uncaught/.test(l)));
  check('no uncaught page errors', errs.length === 0, errs.join(' | '));
  await h.stop();
  console.log(failures ? failures + ' FAILED' : 'ALL PASSED');
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
