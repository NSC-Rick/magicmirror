/* Magic Mirror Remote — operator console client.
   Plain fetch + DOM. Talks only to /api/v1 with the session cookie;
   mutating calls carry X-Remote-CSRF + a per-tap X-Command-ID. The
   device API token never appears in this file or in served markup. */
"use strict";

const $ = (id) => document.getElementById(id);
const V = (v, suffix) => (v === null || v === undefined || v === "")
  ? "—" : v + (suffix || "");
const fmtDb = (v) => (v === null || v === undefined) ? "—"
  : Number(v).toFixed(1) + " dBFS";

let CSRF = null;
let FAST = null, SLOW = null;
let pollFails = 0;
let shuttingDown = false;   // accepted power-off — connectivity loss
                            // after this point is EXPECTED, not an error
let lastCalib = {active: false, outcome: null};
let volDragging = false;

/* ---------------- API ---------------- */

async function api(path, opts) {
  /* NEVER rejects — a timed-out/failed request returns {status: 0}
     so one bad endpoint degrades to "unavailable" instead of
     rejecting the whole Promise.all and killing every panel. */
  opts = opts || {};
  const headers = {"Accept": "application/json"};
  if (opts.method && opts.method !== "GET") {
    headers["Content-Type"] = "application/json";
    if (CSRF) headers["X-Remote-CSRF"] = CSRF;
    // dedup protection — one command id per operator tap
    headers["X-Command-ID"] = (crypto.randomUUID
      ? crypto.randomUUID() : String(Date.now()) + Math.random());
  }
  const ctl = (typeof AbortController !== "undefined")
    ? new AbortController() : null;
  const timer = ctl ? setTimeout(() => ctl.abort(), 8000) : null;
  try {
    const r = await fetch("/api/v1" + path, {
      method: opts.method || "GET",
      headers: headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      credentials: "same-origin",
      signal: ctl ? ctl.signal : undefined,
    });
    if (r.status === 401) {
      if (shuttingDown) return {status: r.status, body: null};
      // a remembered-device credential can re-mint the session at
      // /remote/session — probe once and retry before forcing re-login
      if (!opts._reprobed) {
        opts._reprobed = true;
        try {
          const s = await fetch("/remote/session",
            {credentials: "same-origin"});
          const sb = await s.json().catch(() => null);
          if (sb && sb.ok && sb.data.authenticated) {
            CSRF = sb.data.csrf;
            return api(path, opts);
          }
        } catch (e) { /* fall through to login */ }
      }
      showLogin("session expired — sign in again");
    }
    let body = null;
    try { body = await r.json(); } catch (e) { /* non-json */ }
    return {status: r.status, body: body};
  } catch (e) {
    return {status: 0, body: null};
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function cmd(path, body, msgEl) {
  const el = msgEl || $("actMsg");
  setMsg(el, "requested…", "");
  const r = await api(path, {method: "POST", body: body || {}});
  if (!r.body) { setMsg(el, "unavailable (no response)", "err"); return null; }
  if (!r.body.ok) {
    const e = r.body.error || {};
    setMsg(el, "failed: " + (e.message || e.code || r.status), "err");
    return null;
  }
  setMsg(el, "accepted", "okm");
  return r.body.data;
}

function setMsg(el, text, cls) {
  if (!el) return;
  el.textContent = text || "";
  el.className = "msg" + (cls ? " " + cls : "");
}

/* ---------------- fmt ---------------- */

function fmtUptime(sec) {
  if (sec === null || sec === undefined) return "—";
  sec = Math.max(0, Math.round(sec));
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600),
        m = Math.floor(sec % 3600 / 60), s = sec % 60;
  if (d) return d + "d " + h + "h " + m + "m";
  if (h) return h + "h " + m + "m";
  if (m) return m + "m " + s + "s";
  return s + "s";
}
function fmtClock(epoch) {
  if (!epoch) return "—";
  const d = new Date(epoch * 1000);
  return d.toLocaleDateString() + " " + d.toLocaleTimeString();
}
function fmtDur(ms) {
  if (ms === null || ms === undefined) return "—";
  return (ms / 1000).toFixed(1) + "s";
}

/* ---------------- views ---------------- */

function showLogin(note) {
  CSRF = null;
  stopPolling();
  $("consoleView").classList.add("hidden");
  $("loginView").classList.remove("hidden");
  if (note) setMsg($("loginMsg"), note, "err");
}
function showConsole() {
  $("loginView").classList.add("hidden");
  $("consoleView").classList.remove("hidden");
  startPolling();
}

async function doLogin() {
  const btn = $("loginBtn");
  btn.disabled = true;
  setMsg($("loginMsg"), "verifying…", "");
  try {
    const r = await fetch("/remote/login", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({token: $("loginToken").value,
        remember: !!$("loginRemember").checked}),
    });
    const b = await r.json().catch(() => null);
    if (!r.ok || !b || !b.ok) {
      setMsg($("loginMsg"),
        (b && b.error && b.error.message) || "login failed", "err");
      return;
    }
    CSRF = b.data.csrf;
    $("loginToken").value = "";
    setMsg($("loginMsg"), "", "");
    showConsole();
  } catch (e) {
    setMsg($("loginMsg"), "cannot reach runtime", "err");
  } finally {
    btn.disabled = false;
  }
}

async function doLogout() {
  await fetch("/remote/logout", {method: "POST",
    credentials: "same-origin"}).catch(() => {});
  showLogin("signed out");
}

async function boot() {
  let b = null;
  try {
    const r = await fetch("/remote/session", {credentials: "same-origin"});
    b = await r.json().catch(() => null);
  } catch (e) { /* runtime unreachable */ }
  if (b && b.ok && b.data.authenticated) {
    CSRF = b.data.csrf;
    $("hdrIdentity").textContent =
      (b.data.device_name || "Magic Mirror") + " · " + b.data.device_id;
    showConsole();
  } else {
    $("loginView").classList.remove("hidden");
    if (b === null)
      setMsg($("loginMsg"), "cannot reach runtime — check connection",
             "err");
  }
}

/* ---------------- polling ---------------- */

function startPolling() {
  stopPolling();
  pollFast(); pollSlow();
  FAST = setInterval(() => { if (!document.hidden) pollFast(); }, 3000);
  SLOW = setInterval(() => { if (!document.hidden) pollSlow(); }, 12000);
}
function stopPolling() {
  if (FAST) clearInterval(FAST);
  if (SLOW) clearInterval(SLOW);
  FAST = SLOW = null;
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && CSRF) { pollFast(); pollSlow(); }
});

const okRes = (r) => r && r.body && r.body.ok;
function tryRender(fn, arg) {
  // one malformed payload must not take sibling panels down with it
  try { fn(arg); } catch (e) { /* keep polling */ }
}
function httpNote(st) {
  return st ? " (HTTP " + st + ")" : " (no response)";
}

async function pollFast() {
  const [st, dir] = await Promise.all([
    api("/status"), api("/experiences/director")]);
  const okc = okRes(st) || okRes(dir);
  connState(okc);
  if (okRes(st)) tryRender(renderStatus, st.body.data);
  if (okRes(dir)) tryRender(renderDirector, dir.body.data.director);
}

async function pollSlow() {
  const [life, diag, itx, sp, au, exps, seqs, groups, rules, runs, net,
         chars] =
    await Promise.all([
      api("/system/lifecycle"), api("/diagnostics"),
      api("/interaction/status"), api("/speech/status"),
      api("/audio/status"), api("/experiences"),
      api("/speech/sequences"), api("/speech/groups"),
      api("/speech/rules"),
      api("/reports?limit=8"), api("/network/status"),
      api("/characters")]);
  const okc = okRes(life) || okRes(diag);
  connState(okc);
  tryRender(renderLifecycle, okRes(life) ? life.body.data : null);
  tryRender(renderDiag, okRes(diag) ? diag.body.data : null);
  tryRender(renderInteraction,
            okRes(itx) ? itx.body.data.interaction : null);
  tryRender(renderSpeech, okRes(sp) ? sp.body.data.speech : null);
  tryRender(renderAudio, okRes(au) ? au.body.data.audio : null);
  renderExpList(exps);
  renderSeqList(seqs, groups, rules);
  renderRunList(runs);
  tryRender(renderNet, okRes(net) ? net.body.data.network : null);
  if (okRes(chars))
    window.__chars = chars.body.data.profiles || {};
}

function connState(okc) {
  if (okc) {
    pollFails = 0;
    setPill($("connPill"), "connected", "ok");
  } else {
    pollFails++;
    setPill($("connPill"), pollFails >= 2 ? "disconnected" : "retrying",
            pollFails >= 2 ? "bad" : "warn");
  }
}
function setPill(el, text, cls) {
  el.textContent = text;
  el.className = "pill" + (cls ? " " + cls : "");
}

/* ---------------- render: dashboard ---------------- */

function renderStatus(s) {
  window.__lastStatus = s;
  // sequence-engine run transitions (director handled separately)
  if (window.__seqRunning && !s.experience_running && watchExp)
    fetchRunResult(watchExp);
  window.__seqRunning = !!s.experience_running;
  $("dashState").textContent = s.state || "—";
  $("dUptime").textContent = fmtUptime(s.uptime_sec);
  $("dStarted").textContent = fmtClock(s.started_at);
  $("dMaint").classList.toggle("hidden", !s.maintenance);
  const ch = (window.__chars || {})[s.active_character_id] || {};
  $("dChar").textContent =
    s.active_character_id ? (ch.name || s.active_character_id) : "—";
  const itx = s.interaction || {};
  $("dMic").textContent = itx.provider === undefined ? "unavailable"
    : (itx.capturing ? "capturing" : (itx.simulated ? "simulated" :
      (itx.connected === false ? "disconnected" : "idle"))) +
      (itx.device ? " · " + itx.device : "");
  const sp = s.speech;
  $("dSpeech").textContent = sp == null ? "unavailable"
    : (sp.enabled === false ? "disabled"
      : (sp.inhibited ? "inhibited (" + (sp.inhibition_reason || "?") + ")"
        : (sp.capturing ? "listening" : (sp.mode || "—"))));
}

function renderDirector(d) {
  if (!d) { $("dExp").textContent = "unavailable"; return; }
  const box = $("expRunning");
  // run-completion transition → surface the recorded outcome
  if (window.__dirRunning && d.state !== "running" && watchExp)
    fetchRunResult(watchExp);
  window.__dirRunning = d.state === "running";
  if (d.state === "running") {
    $("dExp").textContent = (d.name || d.exp_id || "?") +
      (d.scene_id ? " · " + d.scene_id : "");
    box.classList.remove("hidden");
    box.innerHTML =
      '<div class="t">Running: ' + esc(d.name || d.exp_id) + '</div>' +
      '<div class="dim">scene ' + esc(d.scene_id || "—") +
      ' · stage ' + esc(d.stage || "—") +
      ' · ' + fmtDur(d.elapsed_ms) + ' elapsed</div>';
  } else {
    // a classic sequence run shows in /status, not the director
    const seq = window.__lastStatus && window.__lastStatus.experience_running;
    if (seq) {
      $("dExp").textContent = seq;
      box.classList.remove("hidden");
      box.innerHTML = '<div class="t">Running: ' + esc(seq) + '</div>' +
        '<div class="dim">sequence engine</div>';
    } else {
      $("dExp").textContent = d.busy ? "busy" : "none";
      box.classList.add("hidden");
    }
  }
  markLaunchButtons(d);
}

function renderLifecycle(d) {
  if (!d) return;
  const l = d.lifecycle || {};
  // uptime only — lifecycle.started_at is a monotonic stamp, not a
  // wall clock; /status.started_at stays the display authority
  if (l.uptime_s != null) $("dUptime").textContent = fmtUptime(l.uptime_s);
  if (l.version) $("dVersion").textContent = l.version;
}

function renderDiag(d) {
  if (!d) return;
  $("dTemp").textContent = V(d.cpu_temp_c, " °C");
}

function renderNet(n) {
  if (!n) { $("dNet").textContent = "unavailable"; return; }
  $("dNet").textContent =
    n.available === false ? "unavailable"
    : (n.connected ? ((n.ip || "?") + (n.ssid ? " · " + n.ssid : ""))
      : (n.state || "offline"));
}

/* ---------------- render: audio ---------------- */

function renderAudio(a) {
  if (!a) {
    $("volVal").textContent = "—";
    $("volEff").textContent = "unavailable";
    setPill($("audMute"), "—", "");
    return;
  }
  const m = a.master || {};
  $("volVal").textContent = m.volume != null ? m.volume + "%" : "—";
  if (!volDragging && m.volume != null) $("volSlider").value = m.volume;
  setPill($("audMute"), m.muted ? "muted" : "live", m.muted ? "bad" : "ok");
  $("muteBtn").textContent = m.muted ? "Unmute" : "Mute";
  const link = a.media_link || {};
  const eff = link.player_pct != null ? link.player_pct
    : link.effective_pct;
  $("volEff").textContent = eff != null ? eff + "%" : "unavailable";
}

/* ---------------- render: speech ---------------- */

function renderSpeech(sp) {
  /* /speech/status — richer than the /status health blurb; updates
     the dashboard speech cell. sp === null → endpoint failed. */
  if (!sp) { $("dSpeech").textContent = "unavailable"; return; }
  $("dSpeech").textContent =
    sp.enabled === false ? "disabled"
    : (sp.inhibited ? "inhibited (" + (sp.inhibition_reason || "?") + ")"
      : (sp.listening ? "listening · " + (sp.mode || "")
        : (sp.mode || "—")));
}

/* ---------------- render: interaction ---------------- */

function renderInteraction(itx) {
  if (!itx) { setPill($("itxState"), "unavailable", "bad"); return; }
  const p = itx.provider || {}, c = itx.config || {};
  setPill($("itxState"),
    p.capturing ? "capturing" : (p.simulated ? "simulated" : "idle"),
    p.capturing ? "ok" : "warn");
  $("iDevice").textContent = p.device ||
    (p.simulated ? "simulated-mic" : "—");
  $("iLevel").textContent = fmtDb(p.level_dbfs);
  $("iAmbient").textContent = fmtDb(p.ambient_dbfs);
  $("iThresh").textContent = fmtDb(p.threshold_dbfs);
  // level meter: dBFS -80..0
  if (p.level_dbfs != null) {
    const pct = Math.max(0, Math.min(100, (p.level_dbfs + 80) / 80 * 100));
    $("iLevelBar").style.width = pct + "%";
  }
  if (p.threshold_dbfs != null) {
    $("iThreshMark").style.left =
      Math.max(0, Math.min(100, (p.threshold_dbfs + 80) / 80 * 100)) + "%";
  }
  renderCalib(itx, p);
  // applied settings (readback, not merely requested values)
  if (c.sensitivity !== undefined) {
    $("fSens").value = c.sensitivity;
    $("sSens").textContent = c.sensitivity;
  }
  if (c.min_speech_ms !== undefined) $("fMinSpeech").value = c.min_speech_ms;
  if (c.end_silence_ms !== undefined) $("fEndSil").value = c.end_silence_ms;
  if (c.response_timeout_s !== undefined)
    $("fTimeout").value = c.response_timeout_s;
  if (c.suppress_ms !== undefined) $("fSuppress").value = c.suppress_ms;
}

function renderCalib(itx, p) {
  const box = $("calibBox");
  const running = !!itx.calibrating;
  const out = itx.calibration_outcome;
  $("calibCancelBtn").disabled = !running;
  if (running) {
    lastCalib.active = true;
    box.className = "calib-box run";
    box.textContent = "Calibrating — keep the room quiet…";
    $("dCalib").textContent = "measuring…";
    return;
  }
  if (lastCalib.active && out) {
    // terminal transition observed through the same status contract
    lastCalib.active = false;
    lastCalib.outcome = out;
  }
  if (out) {
    const okc = out.outcome === "completed" || out.ambient_dbfs != null;
    box.className = "calib-box " + (okc ? "good" : "bad");
    box.textContent = "Calibration " + (out.outcome || "finished") +
      (out.ambient_dbfs != null
        ? " — ambient floor " + Number(out.ambient_dbfs).toFixed(1)
          + " dBFS" : "") +
      (out.reason ? " (" + out.reason + ")" : "");
  }
  $("dCalib").textContent =
    running ? "measuring…"
    : (p.ambient_dbfs != null ? fmtDb(p.ambient_dbfs) : "uncalibrated");
}

/* ---------------- render: experiences ---------------- */

let watchExp = null;    // launched exp id awaiting a final result

function renderExpList(res) {
  const el = $("expList");
  if (!okRes(res)) {
    el.innerHTML = '<div class="dim pad">experience list unavailable'
      + httpNote(res.status) + ' — tap Refresh</div>';
    return;
  }
  // id → name map also resolves voice-rule targets
  window.__expNames = {};
  for (const e of res.body.data.experiences || [])
    window.__expNames[e.id] = e.name;
  renderExperiences(res.body.data.experiences);
}

function renderExperiences(list) {
  const el = $("expList");
  if (!list || !list.length) {
    el.innerHTML = '<div class="dim pad">No experiences deployed on this device.</div>';
    return;
  }
  el.innerHTML = "";
  for (const e of list) {
    const div = document.createElement("div");
    div.className = "exp-item";
    div.innerHTML =
      '<div><div class="exp-name">' + esc(e.name) + '</div>' +
      '<div class="exp-meta">' +
      esc(e.character_id || "—") +
      (e.version ? " · v" + esc(e.version) : "") +
      ' · ' + esc(e.kind || "?") +
      (e.director_armed === false && e.kind !== "sequence"
        ? " · not armed" : "") +
      '</div></div>';
    const b = document.createElement("button");
    b.className = "btn primary";
    b.textContent = "Launch";
    b.dataset.exp = e.id;
    b.onclick = () => launchExp(e.id, e.kind);
    div.appendChild(b);
    el.appendChild(div);
  }
  markLaunchButtons(window.__director || null);
}

function markLaunchButtons(d) {
  window.__director = d;
  const seqRunning = window.__lastStatus &&
    window.__lastStatus.experience_running;
  const busy = !!seqRunning || (d && (d.state === "running" || d.busy));
  document.querySelectorAll("#expList button[data-exp]").forEach(b => {
    b.disabled = !!busy;
    b.textContent = busy ? "Busy" : "Launch";
  });
}

/* ---------------- device power ---------------- */

async function doShutdown() {
  if (shuttingDown) return;               // idempotent — one request
  if (!confirm(
    "Power off the Mirror?\n\nThe Raspberry Pi will shut down " +
    "safely — use this before unplugging or moving it. It stays " +
    "off until it is powered back on."))
    return;
  const btn = $("shutdownBtn");
  btn.disabled = true;                    // repeated taps are inert
  setMsg($("pwrMsg"), "requesting shutdown…", "");
  const r = await api("/system/shutdown",
    {method: "POST", body: {reason: "remote console shutdown"}});
  if (!r.body || !r.body.ok) {
    // never accepted — this IS an unexpected failure
    btn.disabled = false;
    setMsg($("pwrMsg"),
      "shutdown request failed" + httpNote(r.status) +
      " — check connection and try again", "err");
    return;
  }
  shuttingDown = true;
  $("pwrPill").classList.remove("hidden");
  // no new launches while the mirror powers down
  document.querySelectorAll(
    "[data-act], #expList button, #seqList button, #cfgApply")
    .forEach(b => b.disabled = true);
  setMsg($("pwrMsg"),
    "shutdown accepted — the Mirror is powering off. The " +
    "connection will drop shortly; that is expected.", "okm");
  setPill($("connPill"), "shutting down", "warn");
  stopPolling();
  // expected loss of connectivity — light probe until the socket
  // dies; ONLY failures before acceptance count as errors.
  const probe = setInterval(async () => {
    const p = await api("/system/shutdown/status");
    if (!p.body) {
      clearInterval(probe);
      setMsg($("pwrMsg"),
        "connection closed — the Mirror is powering off. " +
        "Power it back on to use the console again.", "okm");
      setPill($("connPill"), "powered off", "bad");
    }
  }, 3000);
}

async function launchExp(id, kind) {
  if (shuttingDown) return;
  /* Two launch paths exist on the runtime contract: directed defs run
     through the director (/experiences/start), classic sequences run
     through the sequence engine (/experiences/execute). The list's
     `kind` field picks the right one. */
  const seq = (kind === "sequence");
  const d = await cmd(
    seq ? "/experiences/execute" : "/experiences/start",
    seq ? {experience_id: id}
        : {experience_id: id, source: "remote"},
    $("actMsg"));
  if (d) {
    watchExp = d.exp_id || d.executing || id;
    setMsg($("actMsg"),
      "accepted — " + (watchExp) + " starting", "okm");
    $("expResult").classList.add("hidden");
    pollFast();
  }
}

function fetchRunResult(expId, tries) {
  /* Final outcome from the Run Report index — the report is finalized
     asynchronously, so allow a few retries before giving up. */
  tries = tries === undefined ? 4 : tries;
  api("/reports?experience_id=" + encodeURIComponent(expId) +
      "&limit=1").then(res => {
    const list = okRes(res) ? res.body.data.reports : [];
    if (list.length) {
      const rep = list[0];
      const box = $("expResult");
      box.classList.remove("hidden");
      box.textContent = "Last run: " +
        (rep.outcome || rep.status || "unknown") +
        (rep.elapsed_ms != null ? " · " + fmtDur(rep.elapsed_ms) : "") +
        (rep.warnings ? " · " + rep.warnings + " warning(s)" : "");
      watchExp = null;
    } else if (tries > 0) {
      setTimeout(() => fetchRunResult(expId, tries - 1), 1500);
    } else {
      watchExp = null;
    }
  });
}

/* ---------------- render: summoning sequences + voice rules ------------- */

const expName = (id) =>
  (window.__expNames || {})[id] || id || "—";

function renderSeqList(s, g, r) {
  /* Two read-only sections: standalone summoning sequences (specs +
     live progression + reset) and voice activation rules (phrase
     reference). Legacy inline group rules render alongside sequences.
     Failure states are explicit — never leave "loading…" standing. */
  const seqs = okRes(s) ? s.body.data.sequences : null;
  const rules = okRes(r) ? r.body.data.rules : null;
  const groups = okRes(g) ? g.body.data.groups : null;
  if (seqs == null && rules == null) {
    $("seqList").innerHTML =
      '<div class="dim pad">summoning data unavailable' +
      httpNote((s && s.status) || (r && r.status)) +
      ' — tap Refresh</div>';
    $("voiceRules").innerHTML =
      '<div class="dim pad">voice rules unavailable — tap Refresh</div>';
    return;
  }
  renderSequences(seqs || [], rules || [], groups || {});
  renderVoiceRules(rules, groups);
}

function seqPhrasesHtml(ruleRefs) {
  /* The exact phrases to speak — primary prominent, alternates
     expandable. Phrases live on the rules that target the sequence. */
  const enabled = ruleRefs.filter(r => r.enabled !== false);
  if (!enabled.length)
    return '<div class="dim">no enabled voice rule targets this ' +
      'sequence</div>';
  return enabled.map(r => {
    const alts = (r.phrases || []).filter(Boolean);
    return '<div class="vr-phrase">&ldquo;' + esc(r.phrase || "—") +
      '&rdquo;</div>' +
      (alts.length
        ? '<details class="vr-alts"><summary>' + alts.length +
          ' alternative phrase' + (alts.length > 1 ? "s" : "") +
          '</summary>' +
          alts.map(p => '<div class="vr-alt">&ldquo;' + esc(p) +
            '&rdquo;</div>').join('') + '</details>'
        : '');
  }).join('');
}

function renderSequences(seqs, rules, groups) {
  const el = $("seqList");
  // legacy inline group rules render as sequences too — same state shape
  const legacy = rules.filter(r => r.group && r.group.id &&
                                   r.enabled !== false);
  if (!seqs.length && !legacy.length) {
    el.innerHTML = '<div class="dim pad">No summoning sequences ' +
      'configured — sequences are managed in Studio.</div>';
    return;
  }
  el.innerHTML = "";
  for (const s of seqs) {
    const st = s.state || {};
    const members = (s.members || [])
      .concat(s.terminal_experience_id ? [s.terminal_experience_id] : []);
    const done = new Set();
    let hist = st.position || 0;
    for (let i = 0; i < hist && i < members.length; i++)
      done.add(members[i]);
    let dots = "";
    for (const m of members) {
      const cls = done.has(m) ? "done"
        : (st.pending && st.pending.exp_id === m ? "pend" : "avail");
      dots += '<span class="seq-dot ' + cls + '" title="' +
        esc(expName(m)) + '"></span>';
    }
    const ruleRefs = rules.filter(r => r.sequence_id === s.id);
    const status = st.status || "ready";
    const statusTxt = {
      ready: "Ready", running: "Running",
      cooldown: "Inter-summon cooldown",
      end_of_sequence_cooldown: "End-of-sequence cooldown",
      exhausted: "Complete", disabled: "Disabled"}[status] || status;
    const div = document.createElement("div");
    div.className = "vr-item";
    div.innerHTML =
      '<div class="vr-head"><span class="vr-name">' +
      esc(s.name || s.id) + '</span>' +
      '<span class="pill ' + (s.enabled !== false ? "ok" : "") + '">' +
      (s.enabled !== false ? "enabled" : "disabled") + '</span></div>' +
      (s.description ? '<div class="vr-desc dim">' +
        esc(s.description) + '</div>' : '') +
      seqPhrasesHtml(ruleRefs) +
      '<div class="vr-meta">' +
      '<div class="vr-row"><span>Progress</span><b>' +
        (st.position || 0) + ' of ' + (st.length || members.length) +
        ' completed</b></div>' +
      (st.last_completed
        ? '<div class="vr-row"><span>Last</span><b>' +
          esc(expName(st.last_completed)) + '</b></div>' : '') +
      (st.next
        ? '<div class="vr-row"><span>Next</span><b>' +
          esc(expName(st.next)) + '</b></div>' : '') +
      '<div class="vr-row"><span>Status</span><b>' +
        esc(statusTxt) +
        (st.cooldown_remaining_s > 0 ? ' · ' +
          Math.ceil(st.cooldown_remaining_s) + 's' : '') +
        (st.eos_remaining_s > 0 ? ' · ' +
          Math.ceil(st.eos_remaining_s) + 's' : '') +
        '</b></div>' +
      '</div>' +
      '<div class="vr-seq"><div class="seq-prog">' +
      (dots || '<span class="dim">—</span>') +
      '<button class="btn ghost sm vr-reset" data-sid="' +
      esc(s.id) + '" data-kind="seq">Reset</button></div></div>';
    el.appendChild(div);
  }
  for (const r of legacy) {
    // legacy inline group spec — same dots/progress from /speech/groups
    const g = groups[r.group.id] || {};
    const members = r.group.members || [];
    const hist = new Set(g.history || []);
    let dots = "";
    for (const m of members) {
      const cls = hist.has(m) ? "done"
        : (g.pending && g.pending.exp_id === m ? "pend" : "avail");
      dots += '<span class="seq-dot ' + cls + '" title="' +
        esc(expName(m)) + '"></span>';
    }
    const div = document.createElement("div");
    div.className = "vr-item";
    div.innerHTML =
      '<div class="vr-head"><span class="vr-name">' +
      esc(r.name || r.id) + '</span>' +
      '<span class="pill">inline</span></div>' +
      seqPhrasesHtml([r]) +
      '<div class="vr-meta">' +
      '<div class="vr-row"><span>Progress</span><b>' +
        hist.size + ' of ' + members.length + ' completed</b></div>' +
      (g.cooldown_remaining_s > 0
        ? '<div class="vr-row"><span>Cooldown</span><b>' +
          Math.ceil(g.cooldown_remaining_s) + 's</b></div>' : '') +
      '</div>' +
      '<div class="vr-seq"><div class="seq-prog">' + dots +
      '<button class="btn ghost sm vr-reset" data-sid="' +
      esc(r.group.id) + '" data-kind="group">Reset</button></div></div>';
    el.appendChild(div);
  }
  el.querySelectorAll(".vr-reset").forEach(b => {
    b.onclick = () => seqReset(b.dataset.sid, b.dataset.kind, b);
  });
}

function renderVoiceRules(rules, groups) {
  /* Standalone experience-targeted rules — the operator's phrase
     reference. Sequence-targeted rules appear in the section above. */
  const el = $("voiceRules");
  if (rules == null) {
    el.innerHTML = '<div class="dim pad">voice rules unavailable ' +
      '— tap Refresh</div>';
    return;
  }
  const standalone = rules.filter(r => r.enabled !== false &&
    !r.sequence_id && !(r.group && r.group.id));
  if (!standalone.length) {
    el.innerHTML = '<div class="dim pad">No standalone voice ' +
      'activation rules enabled.</div>';
    return;
  }
  el.innerHTML = "";
  for (const r of standalone) {
    const rs = r.required_state;
    const rsTxt = Array.isArray(rs) && rs.length ? rs.join(" or ")
      : "any";
    const alts = (r.phrases || []).filter(Boolean);
    const div = document.createElement("div");
    div.className = "vr-item";
    div.innerHTML =
      '<div class="vr-head"><span class="vr-name">' +
      esc(r.name || r.id) + '</span>' +
      '<span class="pill ok">enabled</span></div>' +
      '<div class="vr-phrase">&ldquo;' + esc(r.phrase || "—") +
      '&rdquo;</div>' +
      (alts.length
        ? '<details class="vr-alts"><summary>' + alts.length +
          ' alternative phrase' + (alts.length > 1 ? "s" : "") +
          '</summary>' +
          alts.map(p => '<div class="vr-alt">&ldquo;' + esc(p) +
            '&rdquo;</div>').join('') + '</details>'
        : '') +
      '<div class="vr-meta">' +
      '<div class="vr-row"><span>Experience</span><b>' +
        esc(expName(r.experience_id)) + '</b></div>' +
      '<div class="vr-row"><span>Cooldown</span><b>' +
        (r.cooldown_s || 0) + 's</b></div>' +
      '<div class="vr-row"><span>Required state</span><b>' +
        esc(rsTxt) + '</b></div>' +
      '</div>';
    el.appendChild(div);
  }
}

async function seqReset(sid, kind, btn) {
  // two-tap confirmation — resetting progression is deliberate;
  // refused server-side (409) while a sequence run is in flight
  if (btn.dataset.arm !== "1") {
    btn.dataset.arm = "1";
    btn.textContent = "Tap again to confirm";
    setTimeout(() => { btn.dataset.arm = "0"; btn.textContent = "Reset"; },
               4000);
    return;
  }
  btn.dataset.arm = "0"; btn.textContent = "Reset";
  const d = kind === "seq"
    ? await cmd("/speech/sequences/reset", {sequence_id: sid})
    : await cmd("/speech/groups/reset", {group_id: sid});
  if (d) setMsg($("actMsg"), "sequence '" + sid + "' reset", "okm");
  pollSlow();
}

/* ---------------- render: runs ---------------- */

function renderRunList(res) {
  if (!okRes(res)) {
    $("runsList").innerHTML =
      '<div class="dim pad">run history unavailable'
      + httpNote(res.status) + ' — tap Refresh</div>';
    return;
  }
  renderRuns(res.body.data.reports);
}

function renderRuns(list) {
  const el = $("runsList");
  if (!list || !list.length) {
    el.innerHTML = '<div class="dim pad">No runs recorded yet.</div>';
    return;
  }
  el.innerHTML = "";
  for (const r of list) {
    const div = document.createElement("div");
    div.className = "run-item";
    const oc = r.outcome || r.status || "unknown";
    div.innerHTML =
      '<div><div class="run-name">' + esc(r.experience_name || "—") +
      '</div><div class="run-id">' + esc(r.run_id || r.id || "") +
      ' · ' + fmtDur(r.elapsed_ms) +
      (r.started_at ? ' · ' + new Date(r.started_at).toLocaleTimeString()
        : "") +
      (r.warnings ? ' · <span class="run-warn">⚠ ' + r.warnings +
        ' warning(s)</span>' : "") +
      ' · <a class="run-link" data-rid="' + esc(r.id) + '">report</a>' +
      '</div></div>' +
      '<span class="run-out ' + esc(oc) + '">' + esc(oc) + '</span>';
    el.appendChild(div);
  }
  el.querySelectorAll(".run-link").forEach(a => {
    a.onclick = () => showReport(a.dataset.rid);
  });
}

async function showReport(rid) {
  const box = $("reportView");
  box.classList.remove("hidden");
  box.textContent = "loading report " + rid + "…";
  const r = await api("/reports/" + encodeURIComponent(rid));
  if (r.body && r.body.ok) {
    box.textContent = JSON.stringify(r.body.data.report, null, 1);
  } else {
    box.textContent = "report unavailable (" + r.status + ")";
  }
}

/* ---------------- commands ---------------- */

function esc(s) {
  return String(s === null || s === undefined ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function confirmApplied(checkFn, label, msgEl) {
  /* "accepted" means the request was received — this confirms the
     resulting state actually landed before claiming success. */
  const el = msgEl || $("actMsg");
  for (let i = 0; i < 5; i++) {
    await sleep(700);
    if (await checkFn()) {
      setMsg(el, "applied — " + label, "okm");
      pollFast();
      return;
    }
  }
  setMsg(el, "accepted — awaiting state confirmation", "warn");
  pollFast();
}

async function quickAction(act) {
  if (shuttingDown) return;
  if (act === "launch") {
    document.getElementById("expCard").scrollIntoView({behavior: "smooth"});
    return;
  }
  if (act === "awaken") {
    const d = await cmd("/animation/state", {state: "AWAKENING"});
    if (d) await confirmApplied(async () => {
      const r = await api("/status");
      const s = okRes(r) ? r.body.data.state : null;
      return s === "AWAKENING" || s === "IDLE";
    }, "mirror awakened");
  } else if (act === "abort") {
    // /experiences/stop covers the sequence engine AND aborts the director
    const d = await cmd("/experiences/stop", {});
    if (d) await confirmApplied(async () => {
      const [s, dir] = await Promise.all([
        api("/status"), api("/experiences/director")]);
      const seqDone = okRes(s) && !s.body.data.experience_running;
      const dirDone = okRes(dir) &&
        (dir.body.data.director || {}).state !== "running";
      return seqDone && dirDone;
    }, "all execution stopped");
  } else if (act === "dormant") {
    await cmd("/experiences/stop", {});
    const d = await cmd("/playback/black", {});
    if (d) await confirmApplied(async () => {
      const r = await api("/status");
      return okRes(r) && r.body.data.state === "DORMANT";
    }, "mirror dormant");
  } else if (act === "calibrate") {
    const d = await cmd("/interaction/calibrate", {seconds: 3});
    if (d) {
      setMsg($("actMsg"), "calibration running — keep room quiet", "okm");
      pollSlow();
    }
  } else if (act === "calibcancel") {
    const d = await cmd("/interaction/calibrate/cancel", {});
    if (d) await confirmApplied(async () => {
      const r = await api("/interaction/status");
      return okRes(r) && !r.body.data.interaction.calibrating;
    }, "calibration cancelled");
  }
  setTimeout(pollFast, 800);
}

/* ---------------- wiring ---------------- */

document.addEventListener("DOMContentLoaded", () => {
  $("loginBtn").onclick = doLogin;
  $("loginToken").addEventListener("keydown", (e) => {
    if (e.key === "Enter") doLogin();
  });
  $("logoutBtn").onclick = doLogout;
  $("shutdownBtn").onclick = doShutdown;
  document.querySelectorAll("[data-act]").forEach(b => {
    b.onclick = () => quickAction(b.dataset.act);
  });
  $("expRefresh").onclick = () => pollSlow();
  $("seqRefresh").onclick = () => pollSlow();
  $("runsRefresh").onclick = () => pollSlow();
  $("volSlider").addEventListener("input", () => {
    volDragging = true;
    $("volVal").textContent = $("volSlider").value + "%";
  });
  $("volSlider").addEventListener("change", async () => {
    volDragging = false;
    const d = await cmd("/audio/volume",
      {bus: "master", level: parseInt($("volSlider").value, 10)});
    if (d) $("volVal").textContent = d.level + "%";
    pollSlow();
  });
  $("muteBtn").onclick = async () => {
    const muted = $("audMute").textContent !== "muted";
    await cmd("/audio/mute", {bus: "master", muted: muted});
    pollSlow();
  };
  $("fSens").addEventListener("input", () => {
    $("sSens").textContent = $("fSens").value;
  });
  $("cfgApply").onclick = async () => {
    const body = {
      sensitivity: parseInt($("fSens").value, 10),
      min_speech_ms: parseInt($("fMinSpeech").value, 10),
      end_silence_ms: parseInt($("fEndSil").value, 10),
      response_timeout_s: parseInt($("fTimeout").value, 10),
      suppress_ms: parseInt($("fSuppress").value, 10),
    };
    const d = await cmd("/interaction/config", body, $("cfgMsg"));
    if (d) {
      const rb = d.readback || {};
      setMsg($("cfgMsg"),
        "applied — threshold " +
          (rb.threshold_dbfs != null ? rb.threshold_dbfs + " dBFS" : "—"),
        "okm");
      pollSlow();
    }
  };
  boot();
});
