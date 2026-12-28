const $ = (s, r=document) => r.querySelector(s);
const $$ = (s, r=document) => [...r.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function bytes(n) {
  n = Number(n) || 0;
  const u = ["B","KB","MB","GB","TB"];
  let i = 0;
  while (n >= 1024 && i < u.length-1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}

function toast(msg, err=false) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("hidden", !msg);
  el.classList.toggle("err", !!err);
  if (msg) setTimeout(() => el.classList.add("hidden"), 4000);
}

async function api(url, opts={}) {
  // CSRF header required by the panel guard on mutating calls.
  const headers = { "X-Pulse-CSRF": "1", ...(opts.headers || {}) };
  const res = await fetch(url, { credentials: "same-origin", ...opts, headers });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    const msg = data.error || data.detail || "Wrong username or password";
    if (String(url).includes("/api/login") || String(url).includes("/api/setup-admin")) {
      throw new Error(msg);
    }
    showGate(await (await fetch("/api/me")).json());
    throw new Error(msg);
  }
  if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || res.statusText);
  return data;
}

function form(obj) {
  const f = new FormData();
  Object.entries(obj).forEach(([k,v]) => f.append(k, v ?? ""));
  return f;
}

function showGate(me) {
  $("#app").classList.add("hidden");
  const g = $("#gate");
  g.classList.remove("hidden");
  if (!me.has_admin) {
    g.innerHTML = `<div class="gate-card">
      <h1>Create admin</h1>
      <p>First launch. This login is only for the panel.</p>
      <label>Username<input id="gUser" value="admin"></label>
      <label>Password<input id="gPass" type="password"></label>
      <div class="actions"><button class="primary" id="gGo">Create and enter</button></div>
      <p class="hint" id="gErr"></p>
    </div>`;
    $("#gGo").onclick = async () => {
      try {
        await api("/api/setup-admin", { method: "POST", body: form({ user: $("#gUser").value, password: $("#gPass").value }) });
        await boot();
      } catch (e) { $("#gErr").textContent = e.message; }
    };
    return;
  }
  g.innerHTML = `<div class="gate-card">
    <h1>Pulse</h1>
    <p>Sign in to the download panel.</p>
    <label>Username<input id="gUser"></label>
    <label>Password<input id="gPass" type="password"></label>
    <div class="actions"><button class="primary" id="gGo">Enter</button></div>
    <p class="hint" id="gErr"></p>
  </div>`;
  $("#gGo").onclick = async () => {
    try {
      await api("/api/login", { method: "POST", body: form({ user: $("#gUser").value, password: $("#gPass").value }) });
      await boot();
    } catch (e) { $("#gErr").textContent = e.message; }
  };
}

function rowHtml(name, meta, pct, actions) {
  const w = Math.max(0, Math.min(100, Number(pct) || 0));
  return `<div class="row">
    <div class="row-top"><div class="name">${esc(name)}</div><div class="row-actions">${actions}</div></div>
    <div class="meta">${esc(meta)}</div>
    <div class="bar"><i style="width:${w}%"></i></div>
  </div>`;
}

function selectedIds() {
  const box = $("#tgChan");
  if (!box) return [];
  return [...new Set(box.value.split(/[\s,;]+/).filter(Boolean))];
}

function setSelectedIds(ids) {
  $("#tgChan").value = [...new Set(ids)].join("\n");
  drawChips();
  $$(".chat-row").forEach(row => {
    const id = row.getAttribute("data-id");
    const on = ids.includes(id);
    row.classList.toggle("on", on);
    const cb = row.querySelector("input");
    if (cb) cb.checked = on;
  });
}

function drawChips() {
  const el = $("#chatChips");
  if (!el) return;
  const names = Object.fromEntries((window._dialogs || []).map(d => [String(d.id), d.name]));
  el.innerHTML = selectedIds().map(id =>
    `<span class="chip-id">${esc(names[id] || id)} <button data-x="${esc(id)}">×</button></span>`
  ).join("");
  $$("#chatChips [data-x]").forEach(b => b.onclick = () => {
    setSelectedIds(selectedIds().filter(x => x !== b.getAttribute("data-x")));
  });
}

function renderChatList() {
  const box = $("#dialogBox");
  if (!box) return;
  const picked = new Set(selectedIds());
  const q = (($("#chatFilter") && $("#chatFilter").value) || "").toLowerCase();
  const rows = (window._dialogs || []).filter(d =>
    !q || String(d.name).toLowerCase().includes(q) || String(d.id).includes(q)
  );
  box.innerHTML = rows.length ? rows.map(d => `
    <label class="chat-row ${picked.has(String(d.id)) ? "on" : ""}" data-id="${esc(d.id)}">
      <input type="checkbox" ${picked.has(String(d.id)) ? "checked" : ""}>
      <span>${esc(d.name)}</span>
      <small>${esc(d.id)}</small>
    </label>`).join("") : `<div class="empty">No chats match.</div>`;
  $$(".chat-row").forEach(row => {
    // Label + checkbox: the browser toggles once and fires
    // change; a click handler here double-toggled it back.
    const cb = row.querySelector("input");
    cb.addEventListener("change", () => {
      const id = row.getAttribute("data-id");
      const cur = selectedIds();
      if (cb.checked && !cur.includes(id)) cur.push(id);
      setSelectedIds(cb.checked ? cur : cur.filter(x => x !== id));
    });
  });
  drawChips();
}

function filterChats() { renderChatList(); }

let filled = false;
function fillForms(s) {
  if (filled) return;
  filled = true;
  const e = s.env || {};
  $("#tgId").value = e.TG_API_ID || "";
  $("#tgHash").placeholder = e.TG_API_HASH_SET ? "unchanged (saved)" : "API hash";
  $("#tgPhone").value = e.TG_PHONE || "";
  $("#tgChan").value = (e.TG_CHANNEL_ID || "").replace(/,/g, "\n");
  drawChips();
  $("#jfUrl").value = e.JELLYFIN_URL || "";
  const qe = $("#torrentEngine"); if (qe) qe.value = e.TORRENT_ENGINE || "aria2";
  const qu = $("#qbitUrl"); if (qu && document.activeElement !== qu) qu.value = e.QBIT_URL || "";
  const qn = $("#qbitUser"); if (qn && document.activeElement !== qn) qn.value = e.QBIT_USERNAME || "";
  $("#jfKey").placeholder = e.JELLYFIN_KEY_SET ? "unchanged (saved)" : "API key";
  const smb = s.smb || {};
  $("#smbShare").value = smb.share || "library";
  $("#smbUser").value = smb.username || "pulse";
}

function render(s) {
  fillForms(s);
  $("#botChip").textContent = s.bot ? "Bot running" : "Bot stopped";
  const vc = $("#versionChip");
  if (vc && s.version) vc.textContent = "v" + s.version;
  $("#botChip").className = "chip " + (s.bot ? "on" : "off");
  const lib = s.library || {};
  const jf = s.jellyfin || {};
  const activeJobs = (s.jobs || []).filter(j => j.state === "running" || j.state === "pending");
  const ariaGids = new Set((s.aria || []).map(d => d.gid));
  const qbitHashes = new Set((s.qbit || []).flatMap(q => q.hashes || [q.hash]));
  const qbitJob = (q) => (s.jobs || []).find(j =>
    ["running", "pending", "cancel-requested"].includes(j.state) &&
    ((j.qbit_hash && (q.hashes || [q.hash]).includes(j.qbit_hash)) ||
     String(q.tags || "").split(",").map(t => t.trim())
       .includes(`pulse-job-${j.id}`)));
  const qbitActions = (q) => {
    const j = qbitJob(q);
    if (!j) return "";
    return `${j.paused
        ? `<button data-jobact="resume" data-jobid="${j.id}">Resume</button>`
        : `<button data-jobact="pause" data-jobid="${j.id}">Pause</button>`}
       <button data-job="${j.id}">Cancel</button>`;
  };
  const nonAriaJobs = activeJobs.filter(j =>
    (!j.gid || !ariaGids.has(j.gid)) &&
    (!j.qbit_hash || !qbitHashes.has(j.qbit_hash)));
  const activeCount = nonAriaJobs.length + (s.aria||[]).length + (s.qbit||[]).length;
  $("#stats").innerHTML = [
    ["🤖", "Bot", s.bot ? "Running" : "Stopped", s.bot ? "Watching your channels" : "Start it from the top bar", s.bot ? "ok" : "bad"],
    ["✈️", "Telegram", s.telegram_session ? "Session saved" : "Login needed", s.telegram_session ? "Signed in and ready" : "Finish setup to download", s.telegram_session ? "ok" : "warn"],
    ["🎬", "Jellyfin", jf.ok ? jf.detail : jf.detail || "—", jf.ok ? "Library refresh connected" : "Check URL / API key in Setup", jf.ok ? "ok" : "bad"],
    ["📚", "Library", lib.smb_serving || lib.smb_mounted ? "Sharing on LAN" : "Local /library", lib.smb_serving || lib.smb_mounted ? "Visible to Jellyfin & PCs" : "Stored on this server", lib.smb_serving || lib.smb_mounted ? "ok" : "warn"],
    ["⬇️", "Active", String(activeCount), activeCount ? "Transfers in progress" : "Queue is quiet", activeCount ? "ok" : ""],
    ["🔒", "Access", (s.security && s.security.bind) || "192.168.1.17:8787", "LAN + tailnet only", "ok"],
  ].map(([icon,k,v,sub,c]) => `<div class="stat"><div class="stat-top"><span class="stat-icon">${icon}</span><span>${esc(k)}</span><i class="stat-dot ${esc(c)}"></i></div><b class="${esc(c)}">${esc(v)}</b><small>${esc(sub)}</small></div>`).join("");
  const ovStatus = $("#ovStatus"), ovSub = $("#ovStatusSub"), ovPulse = $("#ovPulse");
  if (ovStatus) {
    const healthy = s.bot && s.telegram_session && jf.ok;
    ovStatus.textContent = healthy ? "All systems go" : (s.bot ? "Running, needs a look" : "Bot stopped");
    ovSub.textContent = activeCount ? `${activeCount} transfer${activeCount === 1 ? "" : "s"} active right now`
      : (healthy ? "Idle and ready for your next file" : "Check the cards below");
    if (ovPulse) ovPulse.className = "ov-pulse" + (healthy ? " on" : (s.bot ? " warn" : " off"));
  }
  const live = (s.aria || []).filter(d => d.status === "active" || d.status === "waiting" || d.status === "paused");
  const ovLive = $("#ovLiveCount");
  if (ovLive) ovLive.textContent = `${live.length + (s.qbit||[]).length + nonAriaJobs.length} active`;
  const liveRows = live.map(d =>
    rowHtml(d.name || d.gid, `${d.status} · ${bytes(d.done)} / ${bytes(d.total)} · ${bytes(d.speed)}/s · ${d.peers||0} peers · ${Math.round(Number(d.progress)||0)}%`, d.progress,
      `<button data-aria="${esc(d.gid)}" data-act="pause">Pause</button>
       <button data-aria="${esc(d.gid)}" data-act="resume">Resume</button>
       <button data-aria="${esc(d.gid)}" data-act="cancel">Cancel</button>`))
    .concat((s.qbit || []).map(q =>
      rowHtml(q.name || q.hash, `${q.status} · ${bytes(q.done)} / ${bytes(q.total)} · ${bytes(q.speed)}/s · ${q.peers||0} peers · ${Math.round(Number(q.progress)||0)}%`, q.progress, qbitActions(q))))
    .concat(nonAriaJobs.map(j =>
      rowHtml(`#${j.id} · ${j.name}`, `${j.type} · ${j.state} · ${bytes(j.done_bytes)} / ${bytes(j.total_bytes)} · ${bytes(j.speed)}/s`, j.progress,
        `<button data-job="${j.id}">Cancel</button>`)));
  $("#liveList").innerHTML = liveRows.length ? liveRows.join("")
    : `<div class="empty"><strong>Nothing moving yet</strong>Send a file or magnet in Telegram, or queue a link under Downloads.</div>`;

  $("#ariaList").innerHTML = ((s.aria || []).length || (s.qbit || []).length) ? (s.qbit || []).map(q =>
    rowHtml(q.name || q.hash, `qBittorrent · ${q.status} · ${bytes(q.done)} / ${bytes(q.total)} · ${bytes(q.speed)}/s · ${q.peers||0} peers`, q.progress, qbitActions(q))
  ).join("") + (s.aria || []).map(d =>
    rowHtml(d.name || d.gid, `${d.status} · ${bytes(d.done)} / ${bytes(d.total)} · ${bytes(d.speed)}/s`, d.progress,
      `<button data-aria="${esc(d.gid)}" data-act="pause">Pause</button>
       <button data-aria="${esc(d.gid)}" data-act="resume">Resume</button>
       <button data-aria="${esc(d.gid)}" data-act="cancel">Remove torrent</button>`)
  ).join("") : `<div class="empty"><strong>Torrent list is clear</strong>Finished torrents vanish on purpose. The video stays in the library.</div>`;

  $("#jobList").innerHTML = (s.jobs || []).length ? s.jobs.map(j =>
    rowHtml(`#${j.id} · ${j.name}`, `${j.type} · ${j.state} · ${j.dest || ""}`, j.progress,
      (j.state === "running" || j.state === "pending")
        ? `<button data-job="${j.id}">Cancel</button>`
        : (j.state === "failed" || j.state === "cancelled")
          ? `<button data-retry="${j.id}">Retry</button>` : "")
  ).join("") : `<div class="empty"><strong>Queue is empty</strong>New Telegram files and links will land here with progress.</div>`;

  $("#logBox").textContent = s.log || "(no log yet)";
  if (typeof renderHomeJobs === "function") renderHomeJobs(s);
  const smbOn = lib.smb_serving || lib.smb_mounted || (s.smb && s.smb.enabled);
  const unc = (s.smb && s.smb.unc) || "\\\\192.168.1.17\\library";
  $("#smbStatus").innerHTML = smbOn
    ? `<span class="ok">This machine is sharing.</span> Connect from Ubuntu/Jellyfin as <code>${esc(unc)}</code>`
    : `<span class="warn">SMB server is off.</span> Files stay on this Debian box until you enable.`;
}

async function refresh() {
  try {
    const s = await api("/api/state");
    render(s);
  } catch (e) {
    if (e.message !== "auth") console.warn(e);
  }
}

function bind() {
  $$("nav button").forEach(b => b.onclick = () => {
    $$("nav button").forEach(x => x.classList.toggle("on", x === b));
    $$(".view").forEach(v => v.classList.add("hidden"));
    $("#view-" + b.dataset.view).classList.remove("hidden");
    $("#title").textContent = b.textContent;
  });
  $("#logoutBtn").onclick = async () => { await api("/api/logout", { method: "POST" }); location.reload(); };
  $("#startBtn").onclick = async () => { try { await api("/api/bot/start", { method: "POST" }); toast("Bot start requested"); refresh(); } catch(e){ toast(e.message,true);} };
  $("#stopBtn").onclick = async () => { try { await api("/api/bot/stop", { method: "POST" }); toast("Bot stopped"); refresh(); } catch(e){ toast(e.message,true);} };

  $("#sendCodeBtn").onclick = async () => {
    try {
      const d = await api("/api/tg/send-code", { method: "POST", body: form({
        api_id: $("#tgId").value, api_hash: $("#tgHash").value, phone: $("#tgPhone").value
      })});
      toast(d.detail || "Code sent"); $("#tgHash").value = "";
    } catch(e){ toast(e.message,true); }
  };
  const btBtn = $("#botTokenBtn");
  if (btBtn) btBtn.onclick = async () => {
    try {
      const d = await api("/api/bot-token", { method: "POST",
        body: form({ token: $("#botToken").value }) });
      toast(d.detail || "Saved"); $("#botToken").value = ""; refresh();
    } catch (e) { toast(e.message, true); }
  };
  $("#verifyBtn").onclick = async () => {
    try {
      const d = await api("/api/tg/verify", { method: "POST", body: form({
        code: $("#tgCode").value, password: $("#tg2fa").value
      })});
      toast(d.detail || "Verified");
    } catch(e){ toast(e.message,true); }
  };
  $("#saveChanBtn").onclick = async () => {
    try {
      const d = await api("/api/tg/channel", { method: "POST", body: form({ channel_id: selectedIds().join(",") })});
      toast(d.detail || "Chats saved — bot restarted");
    } catch(e){ toast(e.message,true); }
  };
  const filt = $("#chatFilter");
  if (filt) filt.addEventListener("input", () => filterChats());
  $("#listChatsBtn").onclick = async () => {
    try {
      const d = await api("/api/tg/dialogs");
      window._dialogs = d.dialogs || [];
      renderChatList();
      toast("Tick the groups, then Save selected chats");
    } catch(e){ toast(e.message,true); }
  };
  $("#saveJfBtn").onclick = async () => {
    try {
      const d = await api("/api/jellyfin", { method: "POST", body: form({ url: $("#jfUrl").value, key: $("#jfKey").value })});
      toast(d.detail || "Saved", !d.ok); $("#jfKey").value = "";
    } catch(e){ toast(e.message,true); }
  };

  const smb = async (action) => {
    try {
      const d = await api("/api/smb", { method: "POST", body: form({
        share: $("#smbShare").value,
        username: $("#smbUser").value, password: $("#smbPass").value,
        action
      })});
      toast(d.detail || action);
      refresh();
    } catch(e){ toast(e.message,true); }
  };
  $("#addBtn").onclick = async () => {
    try {
      const d = await api("/api/add", { method: "POST", body: form({
        url: $("#addUrl").value, folder: $("#addFolder").value
      })});
      toast(d.detail || "Queued");
      $("#addUrl").value = "";
      refresh();
    } catch(e){ toast(e.message,true); }
  };
  const qbitBtn = $("#saveQbitBtn");
  if (qbitBtn) qbitBtn.onclick = async () => {
    try {
      const d = await api("/api/qbittorrent", { method: "POST", body: form({
        url: $("#qbitUrl").value, username: $("#qbitUser").value,
        password: $("#qbitPass").value, engine: $("#torrentEngine").value })});
      toast(d.detail || "Saved", !d.ok);
      $("#qbitPass").value = "";
    } catch(e){ toast(e.message,true); }
  };
  const ariaBtn = $("#saveAriaBtn");
  if (ariaBtn) ariaBtn.onclick = async () => {
    try {
      const d = await api("/api/aria-secret", { method: "POST", body: form({ secret: $("#ariaSecret").value })});
      toast(d.detail || "Saved");
      $("#ariaSecret").value = "";
    } catch(e){ toast(e.message,true); }
  };
  $("#smbEnableBtn").onclick = () => smb("enable");
  $("#smbDisableBtn").onclick = () => smb("disable");

  document.body.addEventListener("click", async (ev) => {
    const a = ev.target.closest("[data-aria]");
    if (a) {
      try { await api(`/api/aria/${a.dataset.aria}/${a.dataset.act}`, { method: "POST" }); refresh(); }
      catch(e){ toast(e.message,true); }
    }
    const j = ev.target.closest("[data-job]");
    if (j) {
      try { await api(`/api/job/${j.dataset.job}/cancel`, { method: "POST" }); refresh(); }
      catch(e){ toast(e.message,true); }
    }
    const r = ev.target.closest("[data-retry]");
    if (r) {
      try { await api(`/api/job/${r.dataset.retry}/retry`, { method: "POST" }); toast("Re-queued"); refresh(); }
      catch(e){ toast(e.message,true); }
    }
    if (ev.target.closest("#clearJobsBtn")) {
      try {
        const d = await api("/api/jobs/clear", { method: "POST" });
        toast(`Cleared ${d.removed} finished job(s)`); refresh();
      } catch(e){ toast(e.message,true); }
    }
  });
}

async function boot() {
  const me = await fetch("/api/me").then(r => r.json());
  if (!me.authed) { showGate(me); return; }
  $("#gate").classList.add("hidden");
  $("#app").classList.remove("hidden");
  await refresh();
  // Report (never execute) available updates; upgrade via scripts/update.sh.
  try {
    const u = await api("/api/update/check");
    if (u.update_available) {
      const b = $("#updateBanner");
      b.innerHTML = `Update available: v${esc(u.current)} → v${esc(u.latest)}. ` +
        `Run <code>scripts/update.sh</code> on the server. ` +
        (u.release_url ? `<a href="${esc(u.release_url)}" target="_blank" rel="noopener">Release notes</a>` : "");
      b.classList.remove("hidden");
    }
  } catch(e) { /* offline / not configured — stay silent */ }
}

bind();
boot();
setInterval(() => {
  if (!document.hidden && !$("#app").classList.contains("hidden")) refresh();
}, 2500);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("#app").classList.contains("hidden")) refresh();
});

// --- 2.4.0: speed chart, library browser, settings ---
let libPath = "";
async function drawChart() {
  // Logged out, /api/history 401s and api() re-renders the login
  // gate, wiping whatever the user has typed. Only poll authed.
  if (document.hidden || $("#app").classList.contains("hidden")) return;
  const cv = $("#speedChart"); if (!cv) return;
  const cssW = cv.clientWidth, cssH = 180;
  if (!cssW) return;  // Overview hidden: don't poll or size to a guess
  try {
    const h = await api("/api/history");
    const samples = h.samples || [];
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    // Round the backing size: at fractional DPR (1.25/1.5/2.625)
    // cssW*dpr is fractional, canvas width truncates to an integer,
    // and an exact comparison then reset (cleared) the canvas on
    // every poll.
    const bw = Math.round(cssW * dpr), bh = Math.round(cssH * dpr);
    if (cv.width !== bw || cv.height !== bh) { cv.width = bw; cv.height = bh; }
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const W = cssW, H = cssH;
    ctx.clearRect(0, 0, W, H);
    if (!samples.length) return;
    const max = Math.max(...samples.map(x => x.speed), 1024);
    const last = samples[samples.length - 1];
    const nowEl = $("#ovSpeedNow"), peakEl = $("#ovSpeedPeak");
    if (nowEl) nowEl.textContent = bytes(last.speed) + "/s";
    if (peakEl) peakEl.textContent = bytes(max) + "/s";
    // gridlines
    ctx.strokeStyle = "rgba(147,160,184,.14)"; ctx.lineWidth = 1;
    [0.25, 0.5, 0.75].forEach(f => {
      const y = 14 + f * (H - 34);
      ctx.beginPath(); ctx.moveTo(6, y); ctx.lineTo(W - 6, y); ctx.stroke();
    });
    const pt = (x, i) => [
      i / Math.max(1, samples.length - 1) * (W - 12) + 6,
      H - 12 - (x.speed / max) * (H - 34)];
    // gradient area fill
    const grad = ctx.createLinearGradient(0, 0, 0, H);
    grad.addColorStop(0, "rgba(45,212,191,.38)");
    grad.addColorStop(0.6, "rgba(56,189,248,.14)");
    grad.addColorStop(1, "rgba(56,189,248,0)");
    ctx.beginPath();
    samples.forEach((x, i) => { const [px, py] = pt(x, i); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); });
    ctx.lineTo(W - 6, H - 12); ctx.lineTo(6, H - 12); ctx.closePath();
    ctx.fillStyle = grad; ctx.fill();
    // glowing line
    ctx.beginPath();
    samples.forEach((x, i) => { const [px, py] = pt(x, i); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); });
    ctx.strokeStyle = "#5eead4"; ctx.lineWidth = 2.5; ctx.lineJoin = "round"; ctx.lineCap = "round";
    ctx.shadowColor = "rgba(45,212,191,.55)"; ctx.shadowBlur = 10; ctx.stroke();
    ctx.shadowBlur = 0;
    // last point
    const [lx, ly] = pt(last, samples.length - 1);
    ctx.beginPath(); ctx.arc(lx, ly, 4, 0, Math.PI * 2);
    ctx.fillStyle = "#5eead4"; ctx.fill();
    ctx.strokeStyle = "rgba(255,255,255,.85)"; ctx.lineWidth = 1.5; ctx.stroke();
  } catch (e) { /* silent */ }
}
async function loadLibrary(path) {
  libPath = path || "";
  try {
    const d = await api("/api/library?path=" + encodeURIComponent(libPath));
    $("#libPath").textContent = "/" + (d.path || "");
    $("#libList").innerHTML = d.entries.length ? d.entries.map(e =>
      `<div class="row"><div class="row-top"><div class="name">${e.dir ? "📁" : "🎞️"} ${esc(e.name)}</div>
       ${e.dir ? `<button data-lib="${esc(e.path)}">Open</button>` : `<span>${bytes(e.size)}</span>`}
       </div></div>`).join("") : `<div class="empty">Empty folder.</div>`;
  } catch (e) { toast(e.message, true); }
}
async function loadSettings() {
  try {
    const d = await api("/api/settings"); const v = d.settings || {};
    $("#setWorkers").value = v.workers ?? 3;
    $("#setParallel").value = v.tg_parallel ?? 4;
    $("#setSpeed").value = v.speed_limit_kbps ?? 0;
    $("#setCleanDone").value = v.cleanup_complete_secs ?? 30;
    $("#setCleanTmp").value = v.cleanup_transient_secs ?? 10;
  } catch (e) { /* silent */ }
}
document.addEventListener("DOMContentLoaded", () => {
  const up = $("#libUp");
  if (up) up.onclick = () => loadLibrary(libPath.split("/").slice(0, -1).join("/"));
  const sv = $("#saveSettingsBtn");
  if (sv) sv.onclick = async () => {
    try {
      const d = await api("/api/settings", { method: "POST", body: form({
        workers: $("#setWorkers").value, tg_parallel: $("#setParallel").value,
        speed_limit_kbps: $("#setSpeed").value,
        cleanup_complete_secs: $("#setCleanDone").value,
        cleanup_transient_secs: $("#setCleanTmp").value })});
      toast(d.detail || "Settings saved");
    } catch (e) { toast(e.message, true); }
  };
  document.body.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-lib]");
    if (b) loadLibrary(b.dataset.lib);
    const nav = ev.target.closest("nav button");
    if (nav && nav.dataset.view === "library") loadLibrary(libPath);
    if (nav && nav.dataset.view === "settings") loadSettings();
    if (nav && nav.dataset.view === "overview") drawChart();
  });
  setInterval(drawChart, 2500);
});

// --- 2.5.0 lite-Jellyseerr home ---
function etaText(done, total, speed) {
  done = Number(done) || 0; total = Number(total) || 0; speed = Number(speed) || 0;
  if (!total || done >= total) return "";
  if (!speed) return "ETA —";
  let s = Math.round((total - done) / speed);
  if (s < 60) return `ETA ${s}s`;
  if (s < 3600) return `ETA ${Math.floor(s / 60)}m ${s % 60}s`;
  return `ETA ${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

function renderHomeJobs(s) {
  const el = $("#homeJobs"); if (!el) return;
  const active = (s.jobs || []).filter(j =>
    ["running", "pending", "cancel-requested"].includes(j.state));
  const recent = (s.jobs || []).filter(j => j.state === "done").slice(0, 3);
  const card = (j) => {
    const pct = Math.max(0, Math.min(100, Number(j.progress) || 0));
    const state = j.state === "done" ? "Available"
      : j.paused ? "Paused" : j.state;
    const meta = [j.type, state,
      j.total_bytes ? `${bytes(j.done_bytes)} / ${bytes(j.total_bytes)}` : "",
      j.speed && !j.paused ? `${bytes(j.speed)}/s` : "",
      j.state === "running" && !j.paused
        ? etaText(j.done_bytes, j.total_bytes, j.speed) : "",
    ].filter(Boolean).join(" · ");
    const actions = j.state === "done"
      ? `<span class="badge">Available</span>`
      : `${j.paused
          ? `<button data-jobact="resume" data-jobid="${j.id}">Resume</button>`
          : `<button data-jobact="pause" data-jobid="${j.id}">Pause</button>`}
         <button data-job="${j.id}">Cancel</button>`;
    return `<div class="row upload-card">
      <div class="row-top"><div class="name">${esc(j.name)}</div>
      <div class="row-actions"><span class="pct">${pct.toFixed(0)}%</span>${actions}</div></div>
      <div class="meta">${esc(meta)}</div>
      <div class="bar"><i style="width:${pct}%"></i></div></div>`;
  };
  el.innerHTML = (active.length || recent.length)
    ? [...active, ...recent].map(card).join("")
    : `<div class="empty"><strong>No uploads yet</strong>Send a magnet, link or file in Telegram, or queue one under Downloads.</div>`;
}

function renderHero(it) {
  const el = $("#homeHero"); if (!el) return;
  if (!it) { el.innerHTML = ""; return; }
  const bg = it.has_backdrop
    ? `/api/poster/${esc(it.id)}?type=Backdrop&w=800`
    : (it.has_poster ? `/api/poster/${esc(it.id)}?w=800` : "");
  el.innerHTML = `<section class="hero">
    ${bg ? `<img class="hero-bg" alt="" src="${bg}" onerror="this.remove()">` : ""}
    <div class="hero-shade"></div>
    <div class="hero-body">
      ${it.has_poster ? `<img class="hero-poster" alt="" src="/api/poster/${esc(it.id)}?w=400" onerror="this.remove()">` : ""}
      <div class="hero-text">
        <span class="badge">Recently added</span>
        <h2>${esc(it.name)}</h2>
        <p class="hero-sub">${[it.year, it.type,
          it.rating ? "★ " + Number(it.rating).toFixed(1) : ""]
          .filter(Boolean).map(esc).join(" · ")}</p>
        ${it.overview ? `<p class="hero-overview">${esc(it.overview)}</p>` : ""}
      </div>
    </div>
  </section>`;
}

let homeLoadedFor = null;
let homeSeq = 0;
async function loadHome(q = "") {
  const wall = $("#posterWall"); if (!wall) return;
  if ($("#app").classList.contains("hidden")) return;
  const seq = ++homeSeq;  // only the latest request may paint
  if (!q) wall.innerHTML = Array.from({length: 12}, () =>
    `<div class="poster skeleton"><div class="art"></div>
     <div class="pmeta"><div class="sk-line"></div><div class="sk-line short"></div></div></div>`).join("");
  try {
    const d = await api("/api/home" + (q ? "?q=" + encodeURIComponent(q) : ""));
    if (seq !== homeSeq) return;  // stale search response
    homeLoadedFor = q;
    $("#homeWallTitle").textContent = q ? `Results for “${q}”` : "Recently added";
    const hint = $("#homeHint");
    if (!d.jellyfin_ok) {
      hint.textContent = d.detail || "Jellyfin unavailable.";
      renderHero(null);
      wall.innerHTML = `<div class="empty"><strong>Poster wall unavailable</strong>${esc(d.detail || "")}</div>`;
      return;
    }
    hint.textContent = d.items.length ? "" : "Nothing here yet — finished downloads appear after Jellyfin scans them.";
    renderHero(q ? null : d.items.find(i => i.has_backdrop) || d.items[0]);
    wall.innerHTML = d.items.map(it => `
      <article class="poster">
        <div class="art">${it.has_poster
          ? `<img loading="lazy" alt="" src="/api/poster/${esc(it.id)}?w=400"
               onerror="this.parentNode.textContent='🎬'">`
          : "🎬"}</div>
        <div class="pmeta">
          <div class="pname" title="${esc(it.name)}">${esc(it.name)}</div>
          <div class="psub">
            ${it.year ? `<span>${esc(it.year)}</span>` : ""}
            <span class="badge dim">${esc(it.type)}</span>
            ${it.rating ? `<span>★ ${Number(it.rating).toFixed(1)}</span>` : ""}
          </div>
        </div>
      </article>`).join("");
  } catch (e) { if (e.message !== "auth") console.warn(e); }
}

document.addEventListener("DOMContentLoaded", () => {
  let debounce = null;
  const q = $("#homeQ");
  if (q) q.addEventListener("input", () => {
    clearTimeout(debounce);
    debounce = setTimeout(() => loadHome(q.value.trim()), 350);
  });
  document.body.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-jobact]");
    if (b) {
      try {
        await api(`/api/job/${b.dataset.jobid}/${b.dataset.jobact}`,
                  { method: "POST" });
        refresh();
      } catch (e) { toast(e.message, true); }
    }
    const nav = ev.target.closest("nav button");
    if (nav && nav.dataset.view === "home") loadHome(($("#homeQ") || {}).value?.trim() || "");
  });
  // First paint once authed; refresh() keeps upload cards live.
  const iv = setInterval(() => {
    if (!$("#app").classList.contains("hidden") && homeLoadedFor === null) {
      loadHome(""); clearInterval(iv);
    }
  }, 600);
});
