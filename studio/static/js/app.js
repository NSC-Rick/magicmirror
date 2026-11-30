/* Magic Mirror Studio — shared frontend helpers */

function toast(msg, kind) {
  const box = document.getElementById('toasts');
  const el = document.createElement('div');
  el.className = 'toast ' + (kind || 'ok');
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

async function api(url, opts) {
  opts = opts || {};
  if (opts.json !== undefined) {
    opts.body = JSON.stringify(opts.json);
    opts.headers = Object.assign({'Content-Type': 'application/json'}, opts.headers || {});
    delete opts.json;
  }
  const resp = await fetch(url, opts);
  let body = {};
  try { body = await resp.json(); } catch (e) {}
  if (!resp.ok || body.ok === false) {
    const msg = (body.error && body.error.message) || ('HTTP ' + resp.status);
    throw new Error(msg);
  }
  return body.data !== undefined ? body.data : body;
}

function fmtBytes(n) {
  if (!n && n !== 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return n.toFixed(i === 0 ? 0 : 1) + ' ' + units[i];
}

function fmtDuration(s) {
  if (s === null || s === undefined) return '—';
  return Math.round(s * 10) / 10 + 's';
}

function stateBadge(state, simulated) {
  const cls = state === 'ERROR' ? 'err'
    : (state === 'DORMANT' ? '' : (state === 'MAINTENANCE' ? 'warn' : 'cyan'));
  return '<span class="badge ' + cls + '">' + state +
    (simulated ? ' · sim' : '') + '</span>';
}

function post(url, data) {
  return api(url, {method: 'POST', json: data || {}});
}
