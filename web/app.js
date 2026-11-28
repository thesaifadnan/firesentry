// FireSentry dashboard. Plain JS, no build step, no CDN: works with no internet.
'use strict';
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const wsURL = (path) => (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + path;

let S = null;                 // latest state from the rover
let rtt = null;               // round trip to the rover, ms

// ---------------------------------------------------------------- plain-language names
const NAV = {
  MANUAL: 'Manual control', LOOK: 'Looking all around', EXPLORE: 'Exploring the room',
  TURN_AWAY: 'Turning away from an obstacle', BACKUP: 'Backing up', TRACK: 'Driving to the fire',
  HOLD: 'At the fire', REACQUIRE: 'Looking for the fire again', GAS_SEARCH: 'Searching for the smoke source',
  HAZARD: 'Fire alarm: holding position', FAULT: 'Stopped: fault',
};
const CMD = { F: 'Driving forward', B: 'Reversing', L: 'Turning left', R: 'Turning right' };
const BLOCK = { FRONT: 'Obstacle ahead: the motor controller refused', REAR: 'Obstacle behind: the motor controller refused',
  GAS: 'Smoke sensor lock is on', PAUSED: 'Emergency stop is on', HAZARD: 'Hazard latched' };

function toast(msg, ms = 2600) {
  const t = $('toast');
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, ms);
}

async function post(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  if (r.status === 401) location.href = '/login';
  let data = {};
  try { data = await r.json(); } catch (e) { /* empty */ }
  return { ok: r.ok, data };
}

// ---------------------------------------------------------------- loading screen
const boot = { done: false, t0: performance.now() };
function bootStep(name, state) {
  const li = document.querySelector(`[data-step="${name}"]`);
  if (li) { li.classList.toggle('ok', state === true); li.classList.toggle('bad', state === false); }
}
function bootUpdate() {
  if (boot.done || !S) return;
  const v = S.vision || {};
  bootStep('link', true);
  bootStep('arduino', S.arduino.fresh ? true : null);
  bootStep('camera', v.camera_ok ? true : (v.camera_error ? false : null));
  bootStep('model', v.healthy ? true : (v.model_error ? false : null));
  const allOk = S.arduino.fresh && v.camera_ok && v.healthy;
  if (allOk) finishBoot(450);
}
function finishBoot(delay = 0) {
  if (boot.done) return;
  boot.done = true;
  setTimeout(() => { $('boot').classList.add('done'); document.body.classList.remove('booting'); }, delay);
}
setTimeout(() => { if (!boot.done) $('bootSkip').hidden = false; }, 5000);
$('bootSkip').addEventListener('click', () => finishBoot());

// ---------------------------------------------------------------- live connection
const live = { ws: null, open: false, tries: 0, pollTimer: null };
function connect() {
  let ws;
  try { ws = new WebSocket(wsURL('/ws')); } catch (e) { return startPolling(); }
  live.ws = ws;
  ws.onopen = () => { live.open = true; live.tries = 0; stopPolling(); setLink(true); ping(); };
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.t === 'state') render(m.d);
    else if (m.t === 'pong' && m.id) { rtt = Math.round(performance.now() - m.id); }
    else if (m.t === 'drive') driveReply(m);
  };
  ws.onclose = () => {
    live.open = false; setLink(false);
    releaseDrive(false);
    live.tries += 1;
    if (live.tries >= 3) startPolling();
    setTimeout(connect, Math.min(5000, 600 * live.tries));
  };
  ws.onerror = () => ws.close();
}
function send(obj) { if (live.open) { live.ws.send(JSON.stringify(obj)); return true; } return false; }
function ping() { send({ t: 'ping', id: performance.now() }); }
setInterval(ping, 2000);

function startPolling() {          // fallback when WebSockets are not available
  if (live.pollTimer) return;
  live.pollTimer = setInterval(async () => {
    try {
      const r = await fetch('/api/state');
      if (r.status === 401) { location.href = '/login'; return; }
      render(await r.json()); setLink(true, 'Connected (slow mode)');
    } catch (e) { setLink(false); }
  }, 400);
}
function stopPolling() { clearInterval(live.pollTimer); live.pollTimer = null; }

function setLink(ok, text) {
  const l = $('link');
  l.classList.toggle('ok', ok); l.classList.toggle('bad', !ok);
  $('linkText').textContent = text || (ok ? (rtt != null ? `Connected, ${rtt} ms` : 'Connected') : 'Reconnecting');
}

// ---------------------------------------------------------------- video
const vid = { ws: null, open: false, frames: 0, fps: 0, t: performance.now(), lastFrame: 0, bmp: null, w: 0, h: 0, asked: 0 };
const canvas = $('video'), ctx = canvas.getContext('2d');

function connectVideo() {
  const ws = new WebSocket(wsURL('/ws/video'));
  ws.binaryType = 'blob';
  vid.ws = ws;
  // Local Wi-Fi (short round trip): one frame in flight, then a short pause, so video never fills
  // a slow hotspot link and drive commands are not stuck behind it. Over the internet (long round
  // trip, e.g. Tailscale Funnel ~0.5 s) one-at-a-time would cap video at ~2 fps, so several
  // requests are kept going: about one per 150 ms of round trip, at most 4.
  let inflight = 0;
  const target = () => (rtt == null || rtt < 150) ? 1 : Math.min(4, Math.ceil(rtt / 150));
  const ask = () => {
    while (ws.readyState === 1 && inflight < target()) { inflight++; vid.asked = performance.now(); ws.send('n'); }
  };
  ws.onopen = () => { vid.open = true; inflight = 0; ask(); };
  ws.onmessage = async (ev) => {
    inflight = Math.max(0, inflight - 1);
    const took = performance.now() - vid.asked;
    try {
      const bmp = await createImageBitmap(ev.data);
      if (vid.bmp && vid.bmp.close) vid.bmp.close();
      vid.bmp = bmp; vid.w = bmp.width; vid.h = bmp.height;
      vid.frames += 1; vid.lastFrame = performance.now();
      $('vpMsg').hidden = true;
    } catch (e) { /* skip a bad frame */ }
    const gap = target() > 1 ? 0 : Math.min(400, took * (drive.cmd ? 1.0 : 0.35));
    setTimeout(ask, gap);
  };
  ws.onclose = () => { vid.open = false; setTimeout(connectVideo, 1500); };
  ws.onerror = () => ws.close();
}

function fitCanvas() {
  const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const w = Math.round(r.width * dpr), h = Math.round(r.height * dpr);
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  return { W: w, H: h, dpr };
}

// detection boxes are drawn here, from the detection data, so the video is never re-encoded for them
const seen = new Map();     // box key -> first time seen (for the draw-in animation)
function drawFrame(now) {
  const { W, H, dpr } = fitCanvas();
  ctx.clearRect(0, 0, W, H);
  if (vid.bmp) {
    const s = Math.min(W / vid.w, H / vid.h), dw = vid.w * s, dh = vid.h * s, ox = (W - dw) / 2, oy = (H - dh) / 2;
    ctx.drawImage(vid.bmp, ox, oy, dw, dh);
    if (S && S.detections && S.det_age_s != null && S.det_age_s < 1.0) {
      const [fw, fh] = S.det_frame && S.det_frame[0] ? S.det_frame : [vid.w, vid.h];
      const k = dw / fw;
      const keep = new Set();
      for (const d of S.detections) {
        const [x1, y1, x2, y2] = d.box;
        const key = d.role + Math.round(x1 / 40) + ':' + Math.round(y1 / 40);
        keep.add(key);
        if (!seen.has(key)) seen.set(key, now);
        const p = Math.min(1, (now - seen.get(key)) / 220);       // 0..1 draw-in
        drawBox(ox + x1 * k, oy + y1 * k, (x2 - x1) * k, (y2 - y1) * k, d, p, dpr);
      }
      for (const key of seen.keys()) if (!keep.has(key)) seen.delete(key);
    }
  }
  // stats once a second
  if (now - vid.t >= 1000) {
    vid.fps = vid.frames * 1000 / (now - vid.t); vid.frames = 0; vid.t = now;
    const v = (S && S.vision) || {};
    const size = v.frame_size && v.frame_size[0] ? `${v.frame_size[0]}×${v.frame_size[1]}` : '';
    $('vidInfo').textContent = size ? `Live ${size}` : 'Live';
    const parts = [`${vid.fps.toFixed(0)} fps`];
    if (rtt != null) parts.push(`${rtt} ms link`);
    if (v.infer_fps != null && window.innerWidth > 560) parts.push(`detecting ${v.infer_fps} times a second`);
    $('vidStats').textContent = parts.join(', ');
    autoQuality(v);
    const stale = now - vid.lastFrame > 2500;
    $('liveDot').classList.toggle('on', !stale && vid.lastFrame > 0);
    if (stale && vid.lastFrame > 0) { $('vpMsg').hidden = false; $('vpMsg').textContent = 'Video paused: waiting for the rover'; }
  }
  requestAnimationFrame(drawFrame);
}

// If HD or 720p cannot keep up with the connection for 6 s, drop to SD (once per page load,
// so choosing HD again by hand sticks).
const auto = { slow: 0, done: false };
function autoQuality(v) {
  if (auto.done || !v.profile || v.profile === 'sd' || !vid.lastFrame) { auto.slow = 0; return; }
  const produced = v.stream_fps || 0;
  auto.slow = (vid.fps < 7 && produced >= 10) ? auto.slow + 1 : 0;
  if (auto.slow >= 6) {
    auto.done = true;
    post('/api/stream', { profile: 'sd' });
    toast('Slow connection: video switched to SD to keep it smooth');
  }
}
document.querySelectorAll('[data-profile]').forEach(b => b.addEventListener('click', () => { auto.done = true; }));

function drawBox(x, y, w, h, d, p, dpr) {
  const fire = d.role === 'fire';
  const col = fire ? '#F0A532' : '#A9BFC9';
  const L = Math.min(w, h) * 0.28 * (0.4 + 0.6 * p);         // corner bracket length
  const grow = (1 - p) * 10 * dpr;
  x -= grow; y -= grow; w += grow * 2; h += grow * 2;
  ctx.save();
  ctx.globalAlpha = 0.35 + 0.65 * p;
  ctx.strokeStyle = col; ctx.lineWidth = 2.5 * dpr; ctx.lineCap = 'round';
  ctx.fillStyle = fire ? 'rgba(240,165,50,.08)' : 'rgba(169,191,201,.08)';
  ctx.fillRect(x, y, w, h);
  ctx.beginPath();
  for (const [cx, cy, sx, sy] of [[x, y, 1, 1], [x + w, y, -1, 1], [x, y + h, 1, -1], [x + w, y + h, -1, -1]]) {
    ctx.moveTo(cx, cy + sy * L); ctx.lineTo(cx, cy); ctx.lineTo(cx + sx * L, cy);
  }
  ctx.stroke();
  const label = `${fire ? 'Fire' : 'Smoke'} ${Math.round(d.conf * 100)}%`;
  ctx.font = `600 ${12.5 * dpr}px system-ui, -apple-system, sans-serif`;
  const tw = ctx.measureText(label).width, ph = 20 * dpr, pw = tw + 14 * dpr;
  const ly = y - ph - 4 * dpr < 0 ? y + 4 * dpr : y - ph - 4 * dpr;
  ctx.fillStyle = col; roundRect(x, ly, pw, ph, 5 * dpr); ctx.fill();
  ctx.fillStyle = fire ? '#2A1A02' : '#13232A';
  ctx.textBaseline = 'middle'; ctx.fillText(label, x + 7 * dpr, ly + ph / 2 + 0.5);
  ctx.restore();
}
function roundRect(x, y, w, h, r) {
  ctx.beginPath(); ctx.moveTo(x + r, y); ctx.arcTo(x + w, y, x + w, y + h, r); ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r); ctx.arcTo(x, y, x + w, y, r); ctx.closePath();
}

document.querySelectorAll('[data-profile]').forEach(b => b.addEventListener('click', async () => {
  const r = await post('/api/stream', { profile: b.dataset.profile });
  if (r.ok) toast(`Video set to ${b.textContent}`);
}));
$('fsBtn').addEventListener('click', () => {
  const vp = $('viewport');
  if (document.fullscreenElement) document.exitFullscreen();
  else if (vp.requestFullscreen) vp.requestFullscreen();
});

// ---------------------------------------------------------------- driving
// Hold a button: the command is sent every 100 ms over the live connection. The rover keeps
// moving while they arrive and stops 0.6 s after the last one, or at once on release.
const drive = { cmd: null, timer: null, btn: null };
function canDrive() {
  return S && S.nav.mode === 'manual' && !S.motion.estop && !S.motion.hazard_latched && S.arduino.fresh;
}
function pressDrive(cmd, btn) {
  if (drive.cmd === cmd) return;
  releaseDrive(false);
  if (!canDrive()) { explainNoDrive(); return; }
  drive.cmd = cmd; drive.btn = btn;
  if (btn) btn.classList.add('held');
  const tick = (first) => {
    if (!send({ t: 'drive', cmd, first })) post('/api/drive', { cmd });   // fallback without live link
  };
  tick(true);
  drive.timer = setInterval(() => tick(false), 100);
  setDriveMsg(CMD[cmd], 'moving');
}
function releaseDrive(sendStop = true) {
  if (drive.timer) clearInterval(drive.timer);
  const was = drive.cmd;
  drive.timer = null; drive.cmd = null;
  if (drive.btn) drive.btn.classList.remove('held');
  drive.btn = null;
  if (sendStop && was) { if (!send({ t: 'stop' })) post('/api/stop'); setDriveMsg('Stopped'); }
}
function driveReply(m) {             // only sent when the rover refused
  if (!m.ok) { releaseDrive(false); setDriveMsg(cap(m.msg), 'warn'); }
}
function explainNoDrive() {
  if (!S) return setDriveMsg('Not connected yet', 'warn');
  if (S.nav.mode !== 'manual') return setDriveMsg('Switch to Manual to drive', 'warn');
  if (S.motion.estop) return setDriveMsg('Release the emergency stop first', 'warn');
  if (S.motion.hazard_latched) return setDriveMsg('Acknowledge the hazard first', 'warn');
  if (!S.arduino.fresh) return setDriveMsg('Motor controller is not answering', 'warn');
}
function setDriveMsg(text, cls = '') { const el = $('driveMsg'); el.textContent = text; el.className = 'drive-msg ' + cls; }
const cap = (s) => s ? s.charAt(0).toUpperCase() + s.slice(1) : '';

document.querySelectorAll('.dir[data-cmd]').forEach(b => {
  b.addEventListener('pointerdown', e => { e.preventDefault(); b.setPointerCapture(e.pointerId); pressDrive(b.dataset.cmd, b); });
  b.addEventListener('pointerup', () => releaseDrive());
  b.addEventListener('pointercancel', () => releaseDrive());
  b.addEventListener('lostpointercapture', () => { if (drive.btn === b) releaseDrive(); });
  b.addEventListener('contextmenu', e => e.preventDefault());
});
$('stopBtn').addEventListener('click', () => { releaseDrive(false); send({ t: 'stop' }) || post('/api/stop'); setDriveMsg('Stopped'); });
const KEYS = { w: 'F', arrowup: 'F', s: 'B', arrowdown: 'B', a: 'L', arrowleft: 'L', d: 'R', arrowright: 'R' };
document.addEventListener('keydown', e => {
  if (e.target.closest('input, textarea')) return;
  const k = e.key.toLowerCase();
  if (k === ' ') { e.preventDefault(); releaseDrive(); send({ t: 'stop' }); return; }
  if (KEYS[k] && !e.repeat) { e.preventDefault(); pressDrive(KEYS[k], document.querySelector(`.dir[data-cmd="${KEYS[k]}"]`)); }
});
document.addEventListener('keyup', e => { if (KEYS[e.key.toLowerCase()] === drive.cmd) releaseDrive(); });
window.addEventListener('blur', () => releaseDrive());
document.addEventListener('visibilitychange', () => { if (document.hidden) releaseDrive(); });

// ---------------------------------------------------------------- other controls
document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', async () => {
  if (S && S.nav.mode === b.dataset.mode) return;
  if (b.dataset.mode === 'auto' && !confirm('Start patrol? The rover will drive on its own. Keep the emergency stop within reach.')) return;
  releaseDrive();
  const r = await post('/api/mode', { mode: b.dataset.mode });
  toast(r.ok ? (b.dataset.mode === 'auto' ? 'Patrol started' : 'Manual control') : cap(r.data.msg));
}));
async function toggleEstop() {
  releaseDrive(false);
  const on = !(S && S.motion.estop);
  await post('/api/estop', { on });
  toast(on ? 'Emergency stop on: motors locked' : 'Emergency stop released');
}
$('estopBtn').addEventListener('click', toggleEstop);
$('estopBtn2').addEventListener('click', toggleEstop);
$('ackBtn').addEventListener('click', async () => { await post('/api/hazard/ack'); toast('Acknowledged'); });
async function power(action) {
  const q = action === 'shutdown'
    ? 'Shut down the rover? The motors stop and the Raspberry Pi turns off.\n\nTo start it again you will need to press the power button on the Pi (or unplug and plug it back in).'
    : 'Restart the rover? The motors stop, and the dashboard reconnects in about a minute.';
  if (!confirm(q)) return;
  releaseDrive(false);
  const r = await post('/api/system/power', { action });
  if (!r.ok) { toast(cap(r.data.msg || 'Could not do that'), 5000); return; }
  $('poweredTitle').textContent = action === 'shutdown' ? 'The rover is shutting down' : 'The rover is restarting';
  $('poweredText').textContent = action === 'shutdown'
    ? 'Wait until the green light on the Raspberry Pi stops blinking (about 15 seconds) before unplugging it or switching off the motor battery.\n\nTo start the rover again: press the small power button on the Raspberry Pi 5 (next to the USB-C power socket), or unplug the power and plug it back in. The FireSentry app starts by itself; open this page again after about one minute.'
    : 'This takes about a minute. This page reconnects by itself when the rover is back.';
  $('powered').hidden = false;
  if (action === 'reboot') {
    const back = setInterval(async () => {
      try { const x = await fetch('/api/state'); if (x.ok) { clearInterval(back); location.reload(); } } catch (e) { /* still down */ }
    }, 5000);
  }
}
$('shutdownBtn').addEventListener('click', () => power('shutdown'));
$('rebootBtn').addEventListener('click', () => power('reboot'));
$('tgTest').addEventListener('click', async () => {
  const r = await post('/api/telegram/test');
  toast(r.data.enabled ? 'Test message queued' : 'Telegram is not set up in .env');
});
const sim = { fire: false, smoke: false, gas: false };
document.querySelectorAll('[data-sim]').forEach(b => b.addEventListener('click', async () => {
  const k = b.dataset.sim; sim[k] = !sim[k];
  b.setAttribute('aria-pressed', String(sim[k]));
  await post('/api/sim', k === 'gas' ? { gas_boost: sim.gas ? 200 : 0 } : { [k]: sim[k] });
}));

// ---------------------------------------------------------------- rendering
function dist(v) {
  if (v === -1) return { text: 'Fault', cls: '', lit: -1 };
  if (v === 999) return { text: 'Clear', cls: '', lit: 0 };
  const L = (S && S.limits) || { safety_cm: 10, clear_cm: 20 };
  const near = L.clear_cm, mid = L.clear_cm * 2, far = L.clear_cm * 4;      // 20 / 40 / 80 cm
  const lit = v < near ? 3 : v < mid ? 2 : v < far ? 1 : 0;
  return { text: `${v} cm`, cls: v < L.safety_cm * 1.5 ? 'close' : v < near ? 'near' : '', lit };
}
function setArcs(id, v) {
  const g = $(id), d = dist(v), paths = g.querySelectorAll('path');
  g.classList.toggle('fault', d.lit === -1);
  g.classList.toggle('amber', d.lit === 2);
  g.classList.toggle('red', d.lit === 3);
  paths.forEach((p, i) => p.classList.toggle('on', d.lit > 0 && i >= 3 - d.lit));   // outer arcs first
  return d;
}
function fmtUp(s) {
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60;
  return h ? `Up ${h} h ${m} min` : `Up ${m} min`;
}
function ago(ts) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.floor(s / 60)} min ago` : new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

let lastIncident;                     // undefined until the first state arrives
function render(s) {
  const prevLevel = S ? S.hazard.level : 0;
  S = s;
  const inc = s.incident ? s.incident.id : null;
  if (lastIncident !== undefined && inc && inc !== lastIncident) {    // a new alert was raised
    toast(`Alert sent: ${s.hazard.headline}`, 5000);
    loadIncidents();
  }
  lastIncident = inc;
  if (s.hazard.level >= 2 && prevLevel < 2 && navigator.vibrate) navigator.vibrate([300, 150, 300]);
  bootUpdate();
  const a = s.arduino, t = a.telemetry, v = s.vision || {}, h = s.hazard, sys = s.system || {}, n = s.nav;
  if (live.open) setLink(true);

  // status band
  const st = $('status');
  st.className = 'status lvl' + h.level;
  $('headline').textContent = h.headline || 'All clear';
  let why = h.reasons && h.reasons.length ? h.reasons.join('; ') : '';
  if (!why) why = h.gas && h.gas.warmup ? 'Smoke sensor warming up' : (a.fresh ? 'Nothing detected' : 'Motor controller not answering');
  $('reasons').textContent = why;
  $('ackBtn').hidden = !(s.motion.hazard_latched || n.state === 'HAZARD');

  // header controls
  document.querySelectorAll('[data-mode]').forEach(b => b.setAttribute('aria-checked', String(b.dataset.mode === n.mode)));
  for (const id of ['estopBtn', 'estopBtn2']) {
    const e = $(id); e.classList.toggle('on', s.motion.estop);
    e.textContent = s.motion.estop ? 'Release stop' : 'Emergency stop';
  }
  document.querySelectorAll('[data-profile]').forEach(b => b.setAttribute('aria-checked', String(b.dataset.profile === v.profile)));

  // drive
  const ok = canDrive();
  document.querySelectorAll('.dir[data-cmd]').forEach(b => { b.disabled = !ok; });
  if (!ok && drive.cmd) releaseDrive(false);
  if (drive.cmd) {
    const b = a.blocked_now;
    setDriveMsg(b && BLOCK[b] ? BLOCK[b] : CMD[drive.cmd], b ? 'warn' : 'moving');
  } else if (!ok) explainNoDrive();
  else if ($('driveMsg').classList.contains('warn') || $('driveMsg').textContent === 'Stopped') setDriveMsg('Ready');
  $('driveHint').textContent = n.mode === 'manual' ? 'Hold a button, or use W A S D' : 'Patrol is driving';

  // surroundings
  const f = setArcs('arcFront', a.fresh ? t.front : -1), r = setArcs('arcRear', a.fresh ? t.rear : -1);
  $('frontVal').textContent = a.fresh ? f.text : '--'; $('frontVal').parentElement.className = 'prox-read front ' + f.cls;
  $('rearVal').textContent = a.fresh ? r.text : '--'; $('rearVal').parentElement.className = 'prox-read rear ' + r.cls;
  $('navMode').textContent = n.mode === 'auto' ? 'Patrol' : 'Manual';
  const note = t.front === -1 || t.rear === -1 ? 'A distance sensor is not answering: check its wiring.'
    : (s.limits ? `Forward and reverse stop below ${s.limits.safety_cm} cm. Patrol keeps ${s.limits.standoff_cm} cm from a possible fire.` : '');
  $('proxNote').textContent = note;

  // smoke sensor
  const g = h.gas || {};
  $('gasVal').textContent = a.fresh ? t.gas : '--';
  const dEl = $('gasDelta');
  if (g.warmup || g.delta == null) { dEl.textContent = 'warming up'; dEl.className = ''; }
  else { dEl.textContent = `${g.delta >= 0 ? '+' : ''}${Math.round(g.delta)} over normal`; dEl.className = g.delta >= 30 ? 'up' : ''; }
  $('gasInfo').textContent = t.gas_lock ? 'Motor controller gas lock is on: motion blocked.'
    : g.warmup ? 'The sensor needs about a minute to heat up before readings count.'
    : `Normal level ${g.baseline}, changing ${g.rate >= 0 ? '+' : ''}${g.rate} per second.`;
  $('gasState').textContent = t.gas_lock ? 'Lock on' : (g.warning ? 'Rising' : g.suspect ? 'Above normal' : 'MQ-2');

  // patrol
  $('navState').textContent = n.mode === 'auto' ? (NAV[n.state] || n.state) : 'Manual control';
  $('navDetail').textContent = n.fault ? cap(n.fault) : (n.mode === 'auto' ? cap(n.detail) || ' ' : 'Patrol is off.');
  $('navAlert').textContent = n.alert ? 'Alert sent' : '';
  $('timeline').innerHTML = (s.nav_history || []).slice(0, 8).map(e =>
    `<li><time>${new Date(e.t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</time><span><b>${esc(NAV[e.state] || e.state)}</b>${e.detail ? ', ' + esc(e.detail) : ''}</span></li>`).join('');

  // detection info on the video
  const fire = h.fire || {};
  const di = $('detInfo');
  if (s.detections && s.detections.length) {
    let txt = `${s.detections.length} detection${s.detections.length > 1 ? 's' : ''}`;
    if (fire.flicker != null) txt += `, flicker ${fire.flicker.toFixed(3)}`;
    if (fire.static) txt += ' (not moving)';
    di.textContent = txt; di.hidden = false;
  } else di.hidden = true;

  // health
  const cpu = sys.cpu, temp = sys.temp_c;
  setStat('cpu', cpu != null ? `${Math.round(cpu)}%` : '--', cpu > 85 ? 'warn' : '');
  setStat('temp', temp != null ? `${temp.toFixed(0)}°C` : '--', temp > 80 ? 'bad' : temp > 70 ? 'warn' : '');
  setStat('ram', sys.ram_pct != null ? `${Math.round(sys.ram_pct)}%` : '--', sys.ram_pct > 85 ? 'warn' : '');
  setStat('infer', v.model_error ? 'Error' : (v.infer_ms != null ? `${Math.round(v.infer_ms)} ms` : '--'), v.model_error ? 'bad' : '');
  $('infer').title = v.infer_fps != null ? `${v.infer_fps} detections per second` : '';
  setStat('stream', v.camera_ok === false ? 'No camera' : (v.stream_fps != null ? `${Math.round(v.stream_fps)} fps` : '--'), v.camera_ok === false ? 'bad' : '');
  $('stream').title = v.stream_kb != null ? `${Math.round(v.stream_kb)} kB per frame, camera ${v.grab_fps} fps` : '';
  setStat('loop', `${s.loop_hz} Hz`, s.loop_hz < 8 ? 'warn' : '');
  $('uptime').textContent = fmtUp(s.uptime_s);
  const flags = sys.throttle_flags || [];
  const nowFlags = flags.filter(x => x.includes('now'));
  $('power').textContent = nowFlags.length ? `Power problem now: ${nowFlags.join(', ')}. Readings are not reliable.`
    : flags.length ? `Power dipped earlier (${flags.join(', ')}). Check the supply.` : 'Power supply is fine.';
  $('power').className = 'sub' + (flags.length ? ' bad' : '');

  // telegram
  const tg = s.telegram;
  $('tgState').textContent = !tg.enabled ? 'Telegram off' : tg.last_error ? 'Telegram failing' : 'Telegram on';
  $('tgInfo').textContent = !tg.enabled ? 'Add the bot token to .env to get alerts.'
    : tg.pending ? `${tg.pending} waiting to send` : (tg.last_ok ? `Last sent ${ago(tg.last_ok)}` : 'Nothing sent yet');

  $('simCard').hidden = !s.sim;
}
function setStat(id, text, cls = '') { const el = $(id); el.textContent = text; el.className = cls; }

// ---------------------------------------------------------------- gas chart, incidents, log
async function getJSON(path) {
  const r = await fetch(path);
  if (r.status === 401) { location.href = '/login'; return []; }
  return r.json();
}
async function drawGas() {
  let data;
  try { data = await getJSON('/api/gas_history'); } catch (e) { return; }
  const cv = $('gasChart'), c = cv.getContext('2d'), dpr = window.devicePixelRatio || 1;
  const W = cv.width = cv.clientWidth * dpr, H = cv.height = 90 * dpr;
  c.clearRect(0, 0, W, H);
  if (data.length < 2) return;
  // zoom in on the reading so small changes are visible (minimum window of 6 ADC steps)
  const vals = data.map(d => d[1]).concat(data.map(d => d[2]).filter(x => x != null));
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = Math.max(1, (hi - lo) * 0.15);
  lo -= pad; hi += pad;
  if (hi - lo < 6) { const m = (hi + lo) / 2; lo = m - 3; hi = m + 3; }
  const x = i => i / (data.length - 1) * W, y = v => H - (v - lo) / (hi - lo) * (H - 8 * dpr) - 4 * dpr;
  // area under the reading
  c.beginPath(); data.forEach((d, i) => i ? c.lineTo(x(i), y(d[1])) : c.moveTo(x(i), y(d[1])));
  c.lineTo(W, H); c.lineTo(0, H); c.closePath();
  const grad = c.createLinearGradient(0, 0, 0, H); grad.addColorStop(0, 'rgba(240,165,50,.28)'); grad.addColorStop(1, 'rgba(240,165,50,0)');
  c.fillStyle = grad; c.fill();
  c.beginPath(); data.forEach((d, i) => i ? c.lineTo(x(i), y(d[1])) : c.moveTo(x(i), y(d[1])));
  c.strokeStyle = '#F0A532'; c.lineWidth = 2 * dpr; c.lineJoin = 'round'; c.stroke();
  // normal level
  c.beginPath(); c.setLineDash([4 * dpr, 4 * dpr]);
  data.forEach((d, i) => { if (d[2] == null) return; i ? c.lineTo(x(i), y(d[2])) : c.moveTo(x(i), y(d[2])); });
  c.strokeStyle = '#8DA3AB'; c.lineWidth = 1.2 * dpr; c.stroke(); c.setLineDash([]);
  // scale labels so the zoom is not misleading
  c.fillStyle = '#8DA3AB'; c.font = `${10.5 * dpr}px system-ui, sans-serif`; c.textBaseline = 'top';
  c.fillText(String(Math.round(hi)), 4 * dpr, 2 * dpr);
  c.textBaseline = 'bottom'; c.fillText(String(Math.round(lo)), 4 * dpr, H - 2 * dpr);
}
async function loadIncidents() {
  let data;
  try { data = await getJSON('/api/incidents'); } catch (e) { return; }
  $('incidents').innerHTML = data.length ? data.map(i => `
    <li>
      ${i.snapshot ? `<a href="/snapshots/${encodeURIComponent(i.snapshot)}" target="_blank" rel="noopener"><img src="/snapshots/${encodeURIComponent(i.snapshot)}" alt="Camera view when the alert started" loading="lazy"></a>` : '<span class="noimg"></span>'}
      <div><b class="l${i.max_level}">${esc(i.headline)}</b>
      <small>${new Date(i.opened_at * 1000).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}, ${i.resolved_at ? 'resolved' : 'still active'}</small></div>
    </li>`).join('') : '<li class="empty">No alerts yet. When the rover sees a possible fire it shows up here with a photo.</li>';
}
async function loadLogs() {
  if (!document.querySelector('.log').open) return;
  let data;
  try { data = await getJSON('/api/logs'); } catch (e) { return; }
  $('logCount').textContent = `${data.length} recent events`;
  $('logs').innerHTML = data.slice().reverse().map(l =>
    `<li class="${esc(l.level)}"><span>${esc(l.t)}</span><span>${esc(l.src)}</span><span>${esc(l.msg)}</span></li>`).join('');
}
document.querySelector('.log').addEventListener('toggle', loadLogs);

// inside the Android app already: no need to offer the download
if (/; wv\)/.test(navigator.userAgent)) $('appLink').remove();

// ---------------------------------------------------------------- start
connect();
connectVideo();
requestAnimationFrame(drawFrame);
drawGas(); setInterval(drawGas, 3000);
loadIncidents(); setInterval(loadIncidents, 6000);
setInterval(loadLogs, 3000);
