
const $ = sel => document.querySelector(sel);
let cfg = null;
let lastHost = null;
let sessionToken = null;   // fallback auth for browsers that block cookies

async function api(path, opts) {
  const o = Object.assign({}, opts || {});
  if (sessionToken) o.headers = Object.assign({ "X-Kiosk-Token": sessionToken }, o.headers || {});
  const res = await fetch(path, o);
  if (o.body && !res.headers.get("content-type")?.includes("json")) return res.json().catch(() => ({}));
  let body = {};
  try { body = await res.json(); } catch (e) {}
  if (res.status === 401 && !path.startsWith("/api/login")) {
    showLogin();
    const lm = $("#login-msg");
    if (lm) { lm.textContent = "session expired \u2014 please sign in again"; lm.className = "msg err"; }
    throw new Error("session expired");
  }
  return { status: res.status, ...body };
}

function msg(el, text, ok) { el.textContent = text || ""; el.className = "msg " + (ok ? "ok" : "err"); }

function trace(step) {
  const el = $("#login-trace");
  if (!el) return;
  const t = new Date().toTimeString().slice(0, 8);
  el.textContent += `[${t}] ${step}\u2713\n`;
}

async function loadConfig() {
  cfg = await api("/api/config");
  const pages = Array.isArray(cfg.kiosk?.pages) ? cfg.kiosk.pages : [];
  $("#k-url").value = pages[0] || cfg.kiosk?.url || "";
  $("#k-flags").value = (cfg.kiosk?.browser_flags || []).join("\n");
  $("#k-browser").value = cfg.kiosk?.browser || "thorium";
  $("#k-pages").value = pages.join("\n");
  $("#k-rotate-secs").value = cfg.kiosk?.rotate_seconds ?? (cfg.kiosk?.rotate_minutes != null ? Math.round(cfg.kiosk.rotate_minutes * 60) : 0);
  const _idle = cfg.kiosk?.idle_timeout;
  $("#k-idle-secs").value = typeof _idle === "number" ? Math.round(_idle) : (parseInt(_idle, 10) || 0);
  $("#k-splash").checked = cfg.kiosk?.splash_enabled !== false;
  $("#k-page-css-enabled").checked = cfg.kiosk?.page_css_enabled !== false;
  $("#k-page-css").value = cfg.kiosk?.page_css || "";
  $("#d-scale").value = cfg.display?.scale ?? 1.0;
  $("#d-cursor-auto").checked = cfg.display?.cursor_autohide !== false;
  $("#d-cursor-secs").value = typeof cfg.display?.cursor_idle_seconds === "number" ? Math.round(cfg.display.cursor_idle_seconds) : 30;
  loadOutputs();
  renderPrinters();
  loadSchedule();
  loadAutoUpdate();
}

function stampVersion(){var v=(cfg&&cfg.system&&cfg.system.version)||"2.6.9";var c=(cfg&&cfg.commit)||"";var el=$("#ver-pill");if(el)el.textContent="v"+v+(c?"-"+c:"");}
function setTabTitle(){var h=(lastHost||(cfg&&cfg.system&&cfg.system.hostname))||"";document.title=h?(h+" \u00b7 Kiosk Control"):"Kiosk Control";}

function showApp() {
  $("#login-view").hidden = true;
  $("#app-view").hidden = false;
  loadConfig().catch(e => msg($("#k-msg"), e.message));
  loadStatus();
  loadProcs();
  stampVersion();
  setTabTitle();
  startClock();
  startStatusPoll();
  loadTime();
  loadSshState();
  setupScheduleInputs();
}
function showLogin() { $("#app-view").hidden = true; $("#login-view").hidden = false; $("#login-pw").focus(); }

let clockStarted = false;
function startClock() {
  if (clockStarted) return;
  clockStarted = true;
  const pwClock = $("#pw-clock"), pwDate = $("#pw-date");
  const tzName = (Intl.DateTimeFormat().resolvedOptions().timeZone || "").split("/").pop().replace("_", " ");
  const tick = () => {
    const now = new Date();
    if (pwClock) pwClock.textContent = now.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    if (pwDate) pwDate.textContent = now.toLocaleString([], { weekday: "short", day: "numeric", month: "short", year: "numeric" }) + (tzName ? ", " + tzName : "");
  };
  tick();
  setInterval(tick, 1000);
}

async function trySession() {
  trace("page loaded \u2014 checking for an existing session\u2026");
  let r;
  try { r = await api("/api/config"); }
  catch (e) { trace(`no valid session (${e.message}) \u2014 showing login form`); showLogin(); return; }
  if (r.status === 200) { cfg = r; showApp(); trace("existing session OK \u2014 app view shown"); return; }
  trace(`no valid session (HTTP ${r.status}) \u2014 showing login form`);
  showLogin();
}

$("#login-form").addEventListener("submit", async e => {
  e.preventDefault();
  const pw = $("#login-pw").value;
  trace(`sign-in clicked (password length ${pw.length})`);
  try {
    trace("POST /api/login sent\u2026");
    const r = await api("/api/login", { method: "POST", body: JSON.stringify({ password: pw }) });
    trace(`login response: ok=${r.ok} token=${r.token ? "yes" : "no"}`);
    if (r.ok) {
      sessionToken = r.token || null;
      $("#login-pw").value = "";
      const lm = $("#login-msg"); if (lm) { lm.textContent = ""; lm.className = "msg"; }
      showApp();
      trace("showApp() done \u2014 the dashboard should be visible now");
    }
    else msg($("#login-msg"), r.error || "wrong password");
  } catch (err) { trace(`ERROR: ${err}`); msg($("#login-msg"), err.message); }
});

async function logout() { sessionToken = null; await api("/api/logout", { method: "POST" }).catch(() => {}); location.reload(); }

// ---------- top-menu navigation (every section lives in the top bar) ----------
function activateNav(btn) {
  document.querySelectorAll("#topnav button").forEach(x => x.classList.toggle("active", x === btn));
}
document.querySelectorAll("#topnav button").forEach(b => b.addEventListener("click", () => {
  activateNav(b);
  const panel = b.dataset.panel;
  if (!panel) { // Dashboard / btop views
    const vid = "view-" + (b.dataset.view || "dashboard");
    document.getElementById("view-settings").classList.remove("remote-active");
    document.querySelectorAll(".view").forEach(v => v.classList.toggle("active", v.id === vid));
    termDisconnect();
    stopUpdPoll();
    return;
  }
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("active", v.id === "view-settings"));
  openPanel(panel);
}));

function openPanel(name) {
  const btn = document.querySelector('#topnav button[data-panel="' + name + '"]');
  if (btn) activateNav(btn);
  document.getElementById("view-settings").classList.toggle("remote-active", name === "remote");
  document.querySelectorAll(".panel").forEach(p => p.hidden = (p.id !== "panel-" + name));
  termDisconnect();
  stopUpdPoll();
  stopSuPoll();
  stopAutoIdlePoll();
  stopBrPoll();
  stopServPoll();
  if (name === "terminal") termConnect();
  else if (name === "updates-software") { suPoll(); loadSuToken(); loadSuChannel(); }
  else if (name === "updates-system") { updPoll(); loadBrowser(); if(!brTimer) brTimer=setInterval(loadBrowser,3000); }
  else if (name === "remote") { refreshVncMode(); ensureVnc(); }
  else if (name === "power") loadScheduleStatus();
  else if (name === "network") { loadNetwork(); syncHostnameField(); }
  else if (name === "logs") loadLogs();
  else if (name === "services") { loadServices(); if (!servTimer) servTimer = setInterval(loadServices, 3000); }
}

// ---------- schedule tab ----------
function renderChips(elId, times) {
  const el = $(elId);
  el.innerHTML = "";
  (times || []).forEach(t => {
    const s = document.createElement("span");
    s.className = "chip";
    s.dataset.t = t;
    s.textContent = t + " ";
    const x = document.createElement("button");
    x.type = "button";
    x.textContent = "\u00d7";
    x.onclick = () => s.remove();
    s.appendChild(x);
    el.appendChild(s);
  });
}

function chipTimes(elId) {
  return [...$(elId).querySelectorAll(".chip")].map(c => c.dataset.t);
}

async function loadSchedule() {
  try {
    if (!cfg?.schedule) cfg = await api("/api/config");
    const s = cfg.schedule || {};
    renderChips("#off-chips", s.display_off_times || []);
    renderChips("#on-chips", s.display_on_times || []);
    $("#reboot-time").value = s.auto_reboot_time || "";
  } catch (e) { /* not critical */ }
}

async function saveSchedule() {
  const value = {
    display_off_times: chipTimes("#off-chips"),
    display_on_times: chipTimes("#on-chips"),
    auto_reboot_time: $("#reboot-time").value,
  };
  try {
    const r = await api("/api/config", { method: "PUT", body: JSON.stringify({ section: "schedule", value }) });
    if (!r.ok) return msg($("#sch-msg"), r.error);
    cfg.schedule = value;
    const fmt = a => (Array.isArray(a) ? a.join(", ") : String(a));
    msg($("#sch-msg"), `Schedule saved — OFF ${fmt(value.display_off_times)} · ON ${fmt(value.display_on_times)} · reboot ${value.auto_reboot_time || "disabled"}. The scheduler picks it up within 15 s.`, true);
    loadScheduleStatus();
  } catch (e) { msg($("#sch-msg"), e.message); }
}

function addTime(kind) {
  const inp = $(kind === "off" ? "#off-new" : "#on-new");
  const el = $(kind === "off" ? "#off-chips" : "#on-chips");
  const t = inp.value;
  if (!t) return;
  if ([...el.querySelectorAll(".chip")].some(c => c.dataset.t === t)) { msg($("#sch-msg"), `"${t}" is already in the list.`, false); inp.value = ""; return; }
  renderChips("#" + el.id, [...chipTimes("#" + el.id), t]);
  inp.value = "";
  msg($("#sch-msg"), `Added ${t} — click "Save Schedule" to apply it.`, true);
}
// Add a scheduled time by pressing Enter (or leaving the field) too, so the
// native <input type="time"> dropdown can't steal the button click and silently drop it.
function setupScheduleInputs() {
  ["#off-new", "#on-new"].forEach(id => {
    const inp = $(id);
    if (!inp) return;
    const kind = id.includes("off") ? "off" : "on";
    inp.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); addTime(kind); } });
    inp.addEventListener("blur", () => { if (inp.value) addTime(kind); });
  });
}

// ---------- automatic GitHub self-update ----------
function toggleAutoControls() {
  const on = $("#su-auto-enable").checked;
  const c = $("#su-auto-controls");
  if (c) c.classList.toggle("su-auto-controls-off", !on);
}
function loadAutoUpdate() {
  try {
    const u = (cfg && cfg.updates) || {};
    const enable = $("#su-auto-enable");
    if (!enable) return;
    enable.checked = !!u.auto_update;
    $("#su-auto-install").checked = !!u.auto_install;
    let iv = parseInt(u.interval_minutes, 10);
    if (isNaN(iv)) iv = 360;
    const sel = $("#su-auto-interval");
    // pick the smallest preset >= stored interval, else the largest
    if (sel) {
      let chosen = sel.options[sel.options.length - 1].value;
      for (const o of Array.from(sel.options)) { if (parseInt(o.value, 10) >= iv) { chosen = o.value; break; } }
      sel.value = chosen;
    }
    toggleAutoControls();
    const badge = $("#su-auto-badge");
    if (badge) { badge.textContent = enable.checked ? "on" : "off"; badge.className = "state-badge " + (enable.checked ? "on" : "idle"); }
    renderAutoStatus();
  } catch (e) { /* not critical */ }
}
// Format an ISO timestamp as a short relative phrase ("in 42m", "3h ago").
function relTime(iso){
  if(!iso) return "";
  var t=new Date(iso).getTime();
  if(isNaN(t)) return iso.slice(11,16);
  var diff=Math.round((t-Date.now())/1000), abs=Math.abs(diff), h=Math.floor(abs/3600), m=Math.floor((abs%3600)/60), s=abs%60;
  if(abs<60) return "now";
  if(h>=24) return (abs/86400<2?"today":(diff<0?"tomorrow":"in "+Math.round(abs/86400)+"d"));
  if(h>0) return diff<0?(h+"h ago"):("in "+h+"h");
  if(m>0) return diff<0?(m+"m ago"):("in "+m+"m");
  return diff<0?(s+"s ago"):("in "+s+"s");
}
// Keep the "Automatic updates" schedule line fresh with last/next check + result.
function renderAutoStatus(){
  var txt=$("#su-auto-info-txt"), dot=$("#su-auto-info-dot");
  if(!txt) return;
  var on=!!($("#su-auto-enable")&&$("#su-auto-enable").checked);
  var s=SU||{}, res=s.last_result, last=s.last_check, nxt=s.next_check;
  if(dot) dot.className="su-auto-info-dot "+(on?"on":"idle");
  if(!on){ txt.textContent="Automatic updates off"; return; }
  var parts=[];
  if(nxt) parts.push("next "+relTime(nxt));
  else parts.push("checks every "+(($("#su-auto-interval")&&$("#su-auto-interval").value)||"360")+" min");
  txt.textContent=parts.join(" · ");
  if(res && res!=="checking\u2026") txt.textContent += " \u00b7 " + res;
  if(last) txt.textContent += " \u00b7 last " + relTime(last);
}
// Light poller so the auto-update line stays current even while idle (the fast
// suPoll stops when nothing is running). Skips while a check/update is active.
let autoInfoTimer=null;
function stopAutoIdlePoll(){ if(autoInfoTimer){ clearInterval(autoInfoTimer); autoInfoTimer=null; } }
function startAutoIdlePoll(){
  stopAutoIdlePoll();
  autoInfoTimer=setInterval(function(){
    if(SU && (SU.state==="checking"||SU.state==="running")) return;
    try { api("/api/selfupdate/status").then(function(r){ SU=r; renderAutoStatus(); loadSuToken(); }).catch(function(){}); }
    catch(e){}
  }, 20000);
}
async function saveAutoUpdate() {
  const value = {
    auto_update: $("#su-auto-enable").checked,
    auto_install: $("#su-auto-install").checked,
    interval_minutes: parseInt($("#su-auto-interval").value, 10) || 360,
  };
  try {
    const r = await api("/api/config", { method: "PUT", body: JSON.stringify({ section: "updates", value }) });
    if (!r.ok) return msg($("#su-auto-msg"), r.error);
    if (!cfg) cfg = {};
    cfg.updates = value;
    const when = value.auto_update ? `every ${value.interval_minutes} min` : "disabled";
    const inst = value.auto_update && value.auto_install ? " \u00b7 auto-install ON" : "";
    msg($("#su-auto-msg"), `Automatic updates ${when}${inst}. The scheduler picks this up within a minute.`, true);
  } catch (e) { msg($("#su-auto-msg"), e.message); }
}

async function displayPower(state) {
  try {
    const r = await api("/api/display/power", { method: "POST", body: JSON.stringify({ state }) });
    msg($("#dp-msg"), r.ok ? `Display is now ${r.actual}.` : (r.error || (`requested ${state}, actual ${r.actual}`)), !!r.ok);
  } catch (e) { msg($("#dp-msg"), e.message); }
}

async function uploadBootImage() {
  const f = $("#bi-file").files[0];
  if (!f) return msg($("#bi-msg"), "Choose an image first.");
  try {
    const res = await fetch("/api/boot-image", { method: "POST", body: f, headers: { "Content-Type": f.type } });
    let r = {};
    try { r = await res.json(); } catch (e) {}
    if (!r.ok) return msg($("#bi-msg"), r.error || (`upload failed (${res.status})`));
    const img = $("#bi-preview");
    img.src = "/boot-image?t=" + Date.now();
    img.hidden = false;
    msg($("#bi-msg"), `Uploaded ${f.name} (${(r.bytes / 1024).toFixed(0)} KiB) — shown at the next browser start.`, true);
  } catch (e) { msg($("#bi-msg"), e.message); }
}

function kv(label, value, cls) {
  return `<div class="kv-row"><span class="kv-l">${label}</span><span class="kv-r ${cls || ""}">${value}</span></div>`;
}
function ago(iso) {
  if (!iso) return "";
  const s = Math.round((Date.now() - Date.parse(iso)) / 1000);
  return `running · tick ${s}s ago`;
}
function renderSchedStatus(r) {
  const el = $("#sched-status");
  if (!el) return;
  const cfg = (r && r.config) || {};
  const sc = (r && r.scheduler) || {};
  const off = (cfg.display_off_times || []).length ? (cfg.display_off_times || []).join(", ") : "none";
  const on = (cfg.display_on_times || []).length ? (cfg.display_on_times || []).join(", ") : "none";
  const rb = cfg.auto_reboot_time ? cfg.auto_reboot_time : "disabled";
  const exp = sc.expected_display || "—";
  const act = sc.actual_display == null ? "unknown" : sc.actual_display;
  const expCls = exp === "on" ? "on" : exp === "off" ? "off" : "muted";
  const actCls = act === "on" ? "on" : act === "off" ? "off" : "muted";
  let daemon = "not running";
  if (sc.updated) daemon = ago(sc.updated);
  else if (r && r.status === 200) daemon = "no status file";
  const next = (sc.next_events || []).length ? sc.next_events.join(" · ") : "none upcoming";
  el.innerHTML =
    kv("display OFF times", off) +
    kv("display ON times", on) +
    kv("auto-reboot", rb) +
    kv("daemon", daemon, sc.updated ? "on" : "off") +
    kv("expected display", exp, expCls) +
    kv("actual display", act, actCls) +
    kv("next events", next);
}
async function loadScheduleStatus() {
  try {
    const r = await api("/api/schedule");
    renderSchedStatus(r);
  } catch (e) { $("#sched-status").innerHTML = `<span class="off">error: ${e.message}</span>`; }
}

// ---------- network & wifi (NetworkManager) ----------
function nEsc(s) {
  return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function loadNetwork() {
  const el = $("#n-overview");
  try {
    const [net, eth] = await Promise.all([api("/api/network"), api("/api/network/ethernet")]);
    if (net.error) throw new Error(net.error);
    const lines = [];
    for (const i of net.interfaces || []) {
      const act = net.active?.[i.name];
      lines.push(`${String(i.name).padEnd(8)} ${String(i.type).padEnd(10)} ${i.state}${act ? "  (" + act + ")" : ""}`);
    }
    for (const a of net.ipv4 || []) lines.push(`IPv4     ${a.iface}: ${a.addr}`);
    if (net.gateway) lines.push("Gateway  " + net.gateway);
    if (net.dns?.length) lines.push("DNS      " + net.dns.join(", "));
    el.textContent = lines.length ? lines.join("\n") : "(no interfaces reported)";

    const rows = (net.wifi_saved || []).map(s =>
      `<tr><td>${nEsc(s.name)}</td><td class="muted">${s.device ?? ""}</td>
       <td style="text-align:right;white-space:nowrap">
         <button class="btn secondary" onclick="wifiDisconnect('${nEsc(s.name)}')">Disconnect</button> ` +
      `<button class="btn danger" onclick="wifiRemove('${nEsc(s.name)}')">Remove</button></td></tr>`).join("");
    $("#n-saved-list").innerHTML = rows || '<tr><td colspan="3" class="muted">(none saved)</td></tr>';

    $("#e-mode").value = (eth.mode === "manual") ? "static" : "dhcp";
    if (eth.addresses?.length) {
      const [addr, pfx] = eth.addresses[0].split("/");
      $("#e-addr").value = addr || "";
      const bits = parseInt(pfx || "24", 10);
      if (!isNaN(bits)) {
        const m = (0xFFFFFFFF << (32 - bits) & 0xFFFFFFFF).toString(16).padStart(8, "0");
        $("#e-mask").value = [0, 1, 2, 3].map(i => parseInt(m.substr(i * 2, 2), 16)).join(".");
      }
    }
    if (eth.gateway) $("#e-gw").value = eth.gateway;
    if (eth.dns?.length) $("#e-dns").value = eth.dns.join(", ");
    ethModeChanged();
  } catch (e) { el.textContent = "error: " + e.message; }
}

async function wifiScan() {
  const el = $("#n-scan-msg");
  el.textContent = "scanning…";
  try {
    const r = await api("/api/network/wifi/scan", { method: "POST" });
    if (r.error) throw new Error(r.error);
    const rows = (r.networks || []).map(n =>
      `<tr><td>${nEsc(n.ssid)}</td><td>${n.signal}%</td><td class="muted">${nEsc(n.security)}</td>
       <td style="text-align:right"><button class="btn secondary" onclick="openConnectBox('${nEsc(n.ssid)}')">Connect</button></td></tr>`).join("");
    $("#n-wifi-list").innerHTML = rows || `<tr><td colspan="4" class="muted">${r.note ? nEsc(r.note) : "(no networks found)"}</td></tr>`;
    el.textContent = (r.networks?.length ?? 0) + " network(s) found";
  } catch (e) { el.textContent = e.message; }
}

let _wifiPick = null;
function openConnectBox(ssid) {
  _wifiPick = ssid;
  $("#n-ssid").textContent = ssid;
  $("#n-wifi-pw").value = "";
  $("#n-connect-box").hidden = false;
  $("#n-wifi-pw").focus();
}
function closeConnectBox() { $("#n-connect-box").hidden = true; _wifiPick = null; }

async function wifiDoConnect() {
  const el = $("#n-msg");
  try {
    const r = await api("/api/network/wifi/connect", {
      method: "POST",
      body: JSON.stringify({ ssid: _wifiPick, password: $("#n-wifi-pw").value }) });
    if (!r.ok) return msg(el, (r.error || "connect failed") + " — " + (r.detail || ""));
    closeConnectBox();
    msg(el, `Connected to ${_wifiPick}.`, true);
    loadNetwork();
  } catch (e) { msg(el, e.message); }
}

async function wifiDisconnect(ssid) {
  const el = $("#n-msg");
  try {
    const r = await api("/api/network/wifi/disconnect", { method: "POST", body: JSON.stringify({ ssid }) });
    msg(el, (r.ok ? `Disconnected from ${ssid}.` : ((r.error || "disconnect failed") + " — " + (r.detail || ""))), !!r.ok);
    loadNetwork();
  } catch (e) { msg(el, e.message); }
}

async function wifiRemove(name) {
  const el = $("#n-msg");
  if (!confirm(`Remove saved network '${name}'?`)) return;
  try {
    const r = await api("/api/network/wifi/" + encodeURIComponent(name), { method: "DELETE" });
    msg(el, (r.ok ? `Removed ${name}.` : ((r.error || "remove failed") + " — " + (r.detail || ""))), !!r.ok);
    loadNetwork();
  } catch (e) { msg(el, e.message); }
}

function ethModeChanged() { $("#e-static-fields").hidden = ($("#e-mode").value !== "static"); }

// Keep the Network "Device name" field synced with the live hostname so it can be
// viewed/edited without a round-trip; never clobber an in-progress edit.
function syncHostnameField() {
  const el = $("#n-hostname"); if (!el) return;
  if (document.activeElement === el) return;
  let v = lastHost || (cfg && cfg.system && cfg.system.hostname);
  if (v) { el.value = v; return; }
  // first open: grab the hostname once so the field is never blank
  api("/api/status").then(r => { lastHost = r && r.hostname; el.value = (r && r.hostname) || ""; }).catch(() => {});
}

// Apply a new device name. Backend rewrites /etc/hostname + /etc/hosts and restarts
// SMB/mDNS discovery, returning hostname_applied with the result.
async function saveHostname() {
  const el = $("#n-hostname");
  const val = (el.value || "").trim();
  const msgEl = $("#n-msg");
  if (!/^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/.test(val)) {
    msgEl.textContent = "Invalid hostname (letters, digits or hyphens, 2–63 chars).";
    msgEl.className = "msg err"; return;
  }
  msgEl.textContent = "Applying device name…"; msgEl.className = "msg";
  try {
    const r = await api("/api/config", { method: "PUT", body: JSON.stringify({ section: "system", value: { hostname: val } }) });
    if (!r.ok) throw new Error(r.error || "apply failed");
    const d = r.hostname_applied;
    msgEl.textContent = (d && d.detail) ? (d.detail + ".") : ("Saved — device name updated.");
    msgEl.className = (d && d.ok) ? "msg ok" : "msg err";
    if (d && d.ok) { el.value = val; lastHost = val; }
  } catch (e) { msgEl.textContent = e.message; msgEl.className = "msg err"; }
}

async function saveEthernet() {
  const el = $("#n-msg");
  const mode = $("#e-mode").value;
  const body = { mode };
  if (mode === "static") {
    body.address = $("#e-addr").value.trim();
    body.netmask = $("#e-mask").value.trim();
    body.gateway = $("#e-gw").value.trim();
    body.dns = $("#e-dns").value;
  }
  try {
    const r = await api("/api/network/ethernet", { method: "POST", body: JSON.stringify(body) });
    if (!r.ok) return msg(el, (r.error || "apply failed") + " — " + (r.detail || ""));
    msg(el, `Wired settings applied (${mode}).`, true);
    loadNetwork();
  } catch (e) { msg(el, e.message); }
}

async function saveKiosk() {
  const pages = $("#k-pages").value.split("\n").map(s => s.trim()).filter(Boolean);
  const value = {
    url: (pages[0] || $("#k-url").value).trim(),
    browser_flags: $("#k-flags").value.split("\n").map(s => s.trim()).filter(Boolean),
    browser: $("#k-browser").value,
    pages,
    rotate_seconds: Number($("#k-rotate-secs").value) || 0,
    idle_timeout: Number($("#k-idle-secs").value) || 0,
    splash_enabled: $("#k-splash").checked,
    page_css_enabled: $("#k-page-css-enabled").checked,
    page_css: $("#k-page-css").value,
  };
  try {
    const r = await api("/api/config", { method: "PUT", body: JSON.stringify({ section: "kiosk", value }) });
    if (!r.ok) return msg($("#k-msg"), r.error);
    await restartBrowser();
    msg($("#k-msg"), "Saved — browser restarting with new settings.", true);
  } catch (e) { msg($("#k-msg"), e.message); }
}

async function restartBrowser() {
  try {
    const r = await api("/api/kiosk/restart", { method: "POST" });
    if (!r.ok) throw new Error(r.error || "restart failed");
  } catch (e) { msg($("#k-msg"), e.message); }
}
// Send the kiosk browser back to its configured home page (Kiosk menu URL).
// Restarting relaunches Chromium at pages[0], which clears any page it wandered onto.
async function sendHome() {
  const btn = document.querySelector('#panel-remote button[data-home]');
  const msgEl = $("#vnc-msg");
  try {
    if (btn) { btn.disabled = true; }
    if (msgEl) { msgEl.textContent = "Sending browser home — restarting the browser…"; msgEl.className = "msg"; }
    const r = await api("/api/kiosk/restart", { method: "POST" });
    if (!r.ok) throw new Error(r.error || "restart failed");
    if (msgEl) { msgEl.textContent = "Browser restarted — it will show the home page shortly."; msgEl.className = "msg ok"; }
  } catch (e) {
    if (msgEl) { msgEl.textContent = e.message; msgEl.className = "msg err"; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---------- multi-monitor display ----------
let outputsInfo = null;

async function loadOutputs() {
  try {
    const r = await api("/api/outputs");
    if (r.status !== 200) throw new Error(r.error || "no display info");
    outputsInfo = r.outputs;
    renderOutputs(r.configured);
  } catch (e) {
    $("#out-list").innerHTML = `<p style="color:var(--muted)">Could not enumerate displays: ${e.message}</p>`;
    outputsInfo = null;
  }
}

function renderOutputs(configured) {
  const wrap = $("#out-list");
  wrap.innerHTML = "";
  if (!outputsInfo) return;
  for (const [name, info] of Object.entries(outputsInfo)) {
    const card = document.createElement("div");
    card.className = "out-card";
    card.dataset.name = name;
    if (!info.connected) {
      card.innerHTML = `<div class="row" style="display:flex;gap:10px;align-items:center">
        <strong>${name}</strong><span class="pill">disconnected</span></div>`;
      wrap.appendChild(card);
      continue;
    }
    const cfgOut = (configured && configured[name]) || {};
    const modes = info.modes.length ? [...info.modes]
                                    : [{ mode: "1920x1080", preferred: true, rates: [60] }];
    modes.sort((a, b) => (b.preferred - a.preferred));
    const cur = cfgOut.resolution || (info.current ? info.current.join("x") : null);
    const selMode = (modes.find(m => m.mode === cur) || modes[0]).mode;

    card.innerHTML = `
      <div class="row" style="display:flex;gap:12px;align-items:center;margin-bottom:8px">
        <strong>${name}</strong><span class="pill on">connected</span>
        ${info.current ? `<span class="pill">current ${info.current.join("x")}</span>` : ""}
      </div>
      <div class="grid2" style="margin-bottom:14px">
        <label style="display:flex;align-items:center;gap:8px;margin:0"><input type="checkbox" class="o-enabled" checked style="width:auto"> enabled</label>
        <div><label>Mode</label><select class="o-mode"></select></div>
        <div><label>Refresh (Hz)</label><select class="o-rate"></select></div>
        <div><label>Rotation</label><select class="o-rot">
          <option value="0">Normal (0\u00b0)</option><option value="90">Right (90\u00b0)</option>
          <option value="180">Inverted (180\u00b0)</option><option value="270">Left (270\u00b0)</option>
        </select></div>
      </div>
      <div class="row" style="display:flex;gap:14px;align-items:center;margin-bottom:6px">
        <label style="display:flex;align-items:center;gap:8px;margin:0"><input type="checkbox" class="o-auto" checked style="width:auto"> auto position</label>
        <span style="color:var(--muted);font-size:13px">or place at</span>
        <input type="number" class="o-x" placeholder="x" disabled style="max-width:90px">
        <input type="number" class="o-y" placeholder="y" disabled style="max-width:90px">
      </div>`;

    const modeSel = card.querySelector(".o-mode");
    for (const m of modes) {
      const o = document.createElement("option");
      o.value = m.mode;
      o.textContent = m.mode + (m.preferred ? " (preferred)" : "");
      modeSel.appendChild(o);
    }
    modeSel.value = selMode;

    const rateSel = card.querySelector(".o-rate");
    function fillRates() {
      const m = modes.find(x => x.mode === modeSel.value) || modes[0];
      rateSel.innerHTML = "";
      for (const r of m.rates) {
        const o = document.createElement("option");
        o.value = String(Math.round(r));
        o.textContent = r + " Hz";
        rateSel.appendChild(o);
      }
      const want = cfgOut.refresh_rate ? String(cfgOut.refresh_rate) : null;
      const vals = m.rates.map(x => String(Math.round(x)));
      rateSel.value = vals.includes(want) ? want : vals[0];
    }
    fillRates();
    modeSel.onchange = fillRates;

    card.querySelector(".o-rot").value = String(cfgOut.rotation ?? 0);
    if (cfgOut.pos && cfgOut.pos.length === 2) {
      card.querySelector(".o-auto").checked = false;
      card.querySelector(".o-x").disabled = false;
      card.querySelector(".o-y").disabled = false;
      card.querySelector(".o-x").value = String(cfgOut.pos[0]);
      card.querySelector(".o-y").value = String(cfgOut.pos[1]);
    }
    const autoBox = card.querySelector(".o-auto");
    autoBox.onchange = () => {
      card.querySelector(".o-x").disabled = autoBox.checked;
      card.querySelector(".o-y").disabled = autoBox.checked;
    };

    wrap.appendChild(card);
  }
}

async function saveDisplay() {
  if (!outputsInfo) return msg($("#d-msg"), "No display info loaded — refresh the page first.");
  const value = { scale: parseFloat($("#d-scale").value), cursor_autohide: $("#d-cursor-auto").checked, cursor_idle_seconds: parseInt($("#d-cursor-secs").value || "0", 10) };
  value.outputs = {};
  for (const [name, info] of Object.entries(outputsInfo)) {
    if (!info.connected) continue;
    const card = document.querySelector(`.out-card[data-name="${CSS.escape(name)}"]`);
    if (!card) continue;
    const auto = card.querySelector(".o-auto").checked;
    value.outputs[name] = {
      enabled: card.querySelector(".o-enabled").checked,
      resolution: card.querySelector(".o-mode").value,
      refresh_rate: parseInt(card.querySelector(".o-rate").value, 10),
      rotation: parseInt(card.querySelector(".o-rot").value, 10),
      pos: auto ? null : [parseInt(card.querySelector(".o-x").value || "0", 10),
                          parseInt(card.querySelector(".o-y").value || "0", 10)],
    };
  }
  try {
    const r = await api("/api/config", { method: "PUT", body: JSON.stringify({ section: "display", value }) });
    if (!r.ok) return msg($("#d-msg"), r.error);
    const d = r.display_applied || {};
    msg($("#d-msg"), (d.ok ? "Applied. " : "Saved, but live apply failed: ") + (d.detail || ""), !!d.ok);
    loadOutputs();
  } catch (e) { msg($("#d-msg"), e.message); }
}

// ---------- power ----------
async function power(action) {
  const verb = action === "reboot" ? "Rebooting" : "Shutting down";
  if (!confirm(`${verb} this kiosk now?`)) return;
  try {
    const r = await api("/api/system/" + action, { method: "POST" });
    msg($("#pw-msg"), (r.ok ? verb + "\u2026" : "") + " " + (r.detail || ""), !!r.ok);
  } catch (e) { msg($("#pw-msg"), e.message); }
}

// ---------- terminal (WebSocket) ----------
let termWs = null;
const termOutEl = () => $("#term-out");

function termAppend(text) {
  const el = termOutEl();
  // strip escape sequences we don't emulate; keep plain text + CR/LF
  let clean = text
    .replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "")          // CSI: colors, cursor moves
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?/g, "")  // OSC (title etc.)
    .replace(/\x1b[=>]/g, "");                        // mode switches
  el.textContent += clean;
  if (el.textContent.length > 200000) el.textContent = el.textContent.slice(-150000);
  el.scrollTop = el.scrollHeight;
}

function termConnect() {
  if (termWs && termWs.readyState === WebSocket.OPEN) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  let ws;
  try { ws = new WebSocket(`${proto}://${location.host}/ws/terminal?cols=100&rows=24`); }
  catch (e) { return msg($("#t-msg"), e.message); }
  ws.onopen = () => {
    msg($("#t-msg"), "connected — bash ready", true);
    termOutEl().focus();
  };
  ws.onmessage = ev => { if (typeof ev.data === "string") termAppend(ev.data); };
  ws.onclose = () => { termWs = null; msg($("#t-msg"), "disconnected"); };
  ws.onerror = () => { try { ws.close(); } catch (e) {} };
  termWs = ws;
}

function termDisconnect() {
  if (!termWs) return;
  try { termWs.close(); } catch (e) {}
  termWs = null;
}

termOutEl().addEventListener("click", () => termOutEl().focus());
termOutEl().addEventListener("keydown", e => {
  if (!termWs || termWs.readyState !== WebSocket.OPEN) return;
  let data = null;
  if (e.key === "Enter") data = "\r";
  else if (e.key === "Backspace") data = "\x7f";
  else if (e.key === "Tab") { e.preventDefault(); data = "\t"; }
  else if (["ArrowUp", "ArrowDown", "ArrowRight", "ArrowLeft"].includes(e.key)) {
    data = "\x1b[" + { ArrowUp: "A", ArrowDown: "B", ArrowRight: "C", ArrowLeft: "D" }[e.key];
  }
  else if (e.ctrlKey && !e.shiftKey && !e.altKey) {
    const c = e.key.toLowerCase();
    if (c >= "a" && c <= "z") data = String.fromCharCode(c.charCodeAt(0) - 96);
  }
  else if (e.key.length === 1 && !e.ctrlKey) data = e.key;
  if (data !== null) { e.preventDefault(); termWs.send(data); }
});

const escHtml = s => String(s).replace(/[&<>\"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

function printerStatusCell(st) {
  if (!st || (st.state === undefined && st.online === undefined)) return '<span class="pill">unknown</span>';
  // Prefer the backend's explicit online flag; fall back to parsing state for old payloads.
  const online = (st.online !== undefined) ? st.online : !/disabled|offline|error/i.test(st.state || "");
  const stateTxt = st.state || (online ? "idle" : "offline");
  const label = st.reason ? `${stateTxt} — ${st.reason}` : stateTxt;
  const badge = online ? (stateTxt === "idle" ? "online" : `${stateTxt} · online`) : "offline";
  return `<span class="pill ${online ? "on" : "bad"}" title="${escHtml(label)}">${escHtml(badge)}</span>` +
    (st.state && st.state !== "unknown" && st.state !== stateTxt ? ` <span style="color:var(--muted);font-size:12px">${escHtml(st.state)}</span>` : "") +
    (st.reason ? ` <span style="color:var(--muted);font-size:12px">${escHtml(st.reason)}</span>` : "");
}

async function renderPrinters() {
  const list = cfg?.printers || [];
  // live per-printer state from CUPS (lpstat) — online/idle vs disabled/offline + reason
  let live = {};
  try {
    const r = await api("/api/printers");
    for (const p of (r.printers || [])) live[p.name] = p;
  } catch (e) { /* CUPS unreachable — status shows "unknown" */ }
  $("#p-list").innerHTML = "";
  if (!list.length) {
    $("#p-list").innerHTML = '<tr><td colspan="4" class="muted">(no printers configured)</td></tr>';
    return;
  }
  for (const p of list) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${p.name}</td><td style="color:var(--muted);font-size:13px">${p.uri}</td>
      <td>${printerStatusCell(live[p.name])}</td>
      <td class="btns">
        <button class="btn secondary" data-act="test">Test</button>
        <button class="btn danger" data-act="del">Remove</button>
      </td>`;
    tr.querySelector('[data-act=test]').onclick = () => testPrinter(p.name, tr);
    tr.querySelector('[data-act=del]').onclick = async () => {
      const r = await api("/api/printers/" + encodeURIComponent(p.name), { method: "DELETE" });
      msg($("#p-msg"), r.ok ? `Removed ${p.name}.` : (r.error || r.detail), !!r.ok);
      loadConfig();
    };
    $("#p-list").appendChild(tr);
  }
}

async function addPrinter() {
  const body = { name: $("#p-name").value.trim(), uri: $("#p-uri").value.trim() };
  try {
    const r = await api("/api/printers/add", { method: "POST", body: JSON.stringify(body) });
    if (!r.ok) return msg($("#p-msg"), (r.error || "") + " " + (r.detail || ""));
    $("#p-name").value = ""; $("#p-uri").value = "";
    msg($("#p-msg"), `Added ${body.name}.`, true);
    loadConfig();
  } catch (e) { msg($("#p-msg"), e.message); }
}

async function testPrinter(name, tr) {
  const cell = tr.querySelector(".btns");
  cell.innerHTML = '<span class="pill">printing\u2026 (waiting for result)</span>';
  try {
    // the server waits until CUPS reports a real outcome — success or failure reason
    const r = await api("/api/printers/test", { method: "POST", body: JSON.stringify({ name }) });
    msg($("#p-msg"), r.ok ? `${name}: ${r.result || "printed"}` : `Print failed (${name}): ${r.result || r.detail || "unknown error"}`, !!r.ok);
  } catch (e) { msg($("#p-msg"), e.message); }
  loadConfig();   // re-fetch live status — the queue may have changed
}

// ---------- dashboard status ----------
let cpuHistory = [], memHistory = [], netRxHist = [], netTxHist = [];
let coreHist = [];                       // per-core CPU% history (array of arrays)
let memUsedHist = [], memCachedHist = [], memBuffHist = [];   // bytes, btop-style MEM chart
let dioRdHist = [], dioWrHist = [];
let lastNetBytes = null, lastNetTs = 0;
let lastDiskBytes = null, lastDiskTs = 0;
let lastStat = null, lastStatTs = 0;
let statusTimer = null;

let statusSeq = 0, statusRendered = 0;
function startStatusPoll() {
  if (!statusTimer) statusTimer = setInterval(() => { loadStatus(); loadProcs(); }, 2000);
}

async function loadStatus() {
  const seq = ++statusSeq;   // render any response newer than what's on screen — slow ones never starve
  let s;
  try { s = await api("/api/status"); } catch (e) { return; }
  if (seq <= statusRendered) return;   // an even newer response already painted
  statusRendered = seq;
  // dashboard header pill — the server now reports a real routable IP
  const hp2 = $("#host-pill2"); if (hp2) hp2.textContent = s.ip || "no ip";
  const m = s.metrics || {};

  // btop top bar uptime — kept as a live system metric alongside CPU/MEM/DISK/Load
  const upTxt = m.uptime_seconds != null ? fmtUptime(m.uptime_seconds)
    : ((s.uptime.match(/up\s+([0-9hms ]+)/) || [])[1] || "—");
  $("#st-uptime").textContent = upTxt;
  if (m.loadavg) {
    const lt = `${m.loadavg.l1} ${m.loadavg.l5} ${m.loadavg.l15}`;
    const sl = $("#st-load"); if (sl) sl.textContent = lt;
    const pl = $("#proc-load"); if (pl) pl.textContent = lt;
  }

  // Clamp to [0,100] defensively so a transient counter hiccup can never render
  // an impossible header value like "CPU 150%".
  const cpuTotalRaw = m.cpu?.total_pct;
  const cpuTotal = cpuTotalRaw == null ? null : Math.max(0, Math.min(100, cpuTotalRaw));
  if (cpuTotal != null) {
    const ct = $("#cpu-total"); if (ct) ct.textContent = cpuTotal;
    const t2 = $("#cpu-total2"); if (t2) t2.textContent = cpuTotal + "%";
    const bf = $("#cpu-bar-fill"); if (bf) bf.style.width = Math.min(cpuTotal, 100) + "%";
    cpuHistory.push(cpuTotal);
    if (cpuHistory.length > 90) cpuHistory.shift();
  }

  // processor model name (Processor subtitle + power widget MODEL row)
  const cm = m.cpu_model;
  if (cm) {
    const el1 = $("#cpu-model"); if (el1) el1.textContent = cm;
    const el2 = $("#pw-model"); if (el2) el2.textContent = cm;
  }

  // OS pretty name (power widget OS row) — real /etc/os-release PRETTY_NAME
  if (s.os_pretty) { const eo = $("#pw-os"); if (eo) eo.textContent = s.os_pretty; }
  // remember live hostname for the Network device-rename field
  lastHost = s.hostname || null;
  // reflect the kiosk's hostname in the browser tab (e.g. "kiosk-01 \u00b7 Kiosk Control")
  setTabTitle();

  // per-core history for the btop-style CPU chart
  if (Array.isArray(m.cpu?.cores)) {
    if (coreHist.length !== m.cpu.cores.length) coreHist = m.cpu.cores.map(() => []);
    m.cpu.cores.forEach((p, i) => {
      coreHist[i].push(p);
      if (coreHist[i].length > 90) coreHist[i].shift();
    });
  }

  const mem = m.memory;
  if (mem && mem.total) {
    const pct = pctOf(mem.used, mem.total);
    $("#st-mem").textContent = fmtBytes(mem.used);
    const mp = $("#mem-pct"); if (mp) mp.textContent = pct;
    $("#mem-text").textContent = fmtBytes(mem.total);
    memUsedHist.push(mem.used);
    memCachedHist.push(mem.cached || 0);
    memBuffHist.push(mem.buffers || 0);
    [memUsedHist, memCachedHist, memBuffHist].forEach(a => { if (a.length > 90) a.shift(); });
    const ms = $("#mem-sub"); if (ms) ms.textContent = `${fmtBytes(mem.used)} of ${fmtBytes(mem.total)}`;
    const ma = $("#mem-avail"); if (ma && mem.available != null) ma.textContent = fmtBytes(mem.available);
    $("#swap-text").textContent = mem.swap_total > 0 ? `Swap ${fmtBytes(mem.swap_used)} / ${fmtBytes(mem.swap_total)}` : "No swap";
  }

  const rootDisk = (m.disk || []).find(d => d.mount === "/");
  if (rootDisk) {
    $("#dr-fill2").style.width = rootDisk.pcent + "%";
    $("#dr-label").textContent = rootDisk.pcent + "%";
    $("#dr-size").textContent = `${fmtBytes(rootDisk.used)} used of ${fmtBytes(rootDisk.size)}`;
    const dp = $("#disk-pct"); if (dp) dp.textContent = rootDisk.pcent;
  }
  const bootDisk = (m.disk || []).find(d => d.mount === "/boot");
  if (bootDisk) {
    $("#db-fill2").style.width = bootDisk.pcent + "%";
    $("#db-label").textContent = bootDisk.pcent + "%";
    $("#db-size").textContent = `${fmtBytes(bootDisk.used)} used`;
  }

  // network throughput history (rate between polls)
  if (m.net && m.net.rx_bytes != null) {
    const now = Date.now();
    if (lastNetBytes && now > lastNetTs) {
      const dt = Math.max((now - lastNetTs) / 1000, 0.5);
      netRxHist.push(Math.max(0, (m.net.rx_bytes - lastNetBytes.rx) / dt));
      netTxHist.push(Math.max(0, (m.net.tx_bytes - lastNetBytes.tx) / dt));
      if (netRxHist.length > 90) netRxHist.shift();
      if (netTxHist.length > 90) netTxHist.shift();
    }
    lastNetBytes = { rx: m.net.rx_bytes, tx: m.net.tx_bytes };
    lastNetTs = now;
    $("#net-tag").textContent = "\u2193 " + fmtRate(netRxHist[netRxHist.length - 1] || 0) + "   \u2191 " + fmtRate(netTxHist[netTxHist.length - 1] || 0);
  }

  // disk I/O history (rate between polls)
  if (m.diskio && m.diskio.rd_bytes != null) {
    const now = Date.now();
    if (lastDiskBytes && now > lastDiskTs) {
      const dt = Math.max((now - lastDiskTs) / 1000, 0.5);
      dioRdHist.push(Math.max(0, (m.diskio.rd_bytes - lastDiskBytes.rd) / dt));
      dioWrHist.push(Math.max(0, (m.diskio.wr_bytes - lastDiskBytes.wr) / dt));
      if (dioRdHist.length > 90) dioRdHist.shift();
      if (dioWrHist.length > 90) dioWrHist.shift();
    }
    lastDiskBytes = { rd: m.diskio.rd_bytes, wr: m.diskio.wr_bytes };
    lastDiskTs = now;
    $("#dio-tag").textContent = "R " + fmtRate(dioRdHist[dioRdHist.length - 1] || 0) + "   W " + fmtRate(dioWrHist[dioWrHist.length - 1] || 0);
  }

  // btop-style graph panels — per-core CPU lines + total; used/cached/buff memory
  const palette = ["#4f8bff", "#a78bfa", "#22d3ee", "#fbbf24", "#fb7185", "#86efac"];
  if (cpuHistory.length >= 2) {
    const seriesList = coreHist.map((h, i) => ({ data: h, color: palette[i % palette.length], width: 1.5 }));
    seriesList.push({ data: cpuHistory, color: "#dbe4ff", width: 2.5 });
    drawChart($("#cpu-chart"), seriesList, { max: 100 });
  }
  if (memUsedHist.length >= 2) {
    drawChart($("#mem-chart"), [
      { data: memUsedHist, color: "#4f8bff", fill: true },
      { data: memCachedHist, color: "#22d3ee" },
      { data: memBuffHist, color: "#a78bfa" },
    ]);
  }
  if (dioRdHist.length >= 2) {
    drawChart($("#dio-chart"), [
      { data: dioRdHist, color: "#22d3ee", fill: true },
      { data: dioWrHist, color: "#fbbf24", fill: false },
    ]);
  }
  if (netRxHist.length >= 2) {
    drawChart($("#net-chart"), [
      { data: netRxHist, color: "#22d3ee", fill: true },
      { data: netTxHist, color: "#fbbf24", fill: false },
    ]);
  }

  // CPU temperature → Processor card footer (no longer a fake service row)
  if (s.cpu_temp) $("#proc-temp").textContent = String(s.cpu_temp).replace("temp=", "").replace("'", "");
  // CPU frequency + instantaneous power draw → Processor card footer. n/a where
  // the kernel exposes no backing interface (a stock Pi has no universal watt sensor)
  const fr = s.cpu_freq_mhz; const fe = $("#proc-freq"); if (fe) fe.textContent = fr != null ? fr + " MHz" : "n/a";
  const pw = s.cpu_power_watts; const we = $("#proc-watt"); if (we) we.textContent = pw != null ? pw + " W" : "n/a";

  // core count summary (per-core detail dropped — overall load bar shows usage)
  if (Array.isArray(m.cpu?.cores)) {
    $("#cpu-cores-tag").textContent = m.cpu.cores.length + " cores";
  }

  // interfaces (NETWORK panel subtitle) + TCP counts + errors/drops
  if (Array.isArray(m.interfaces)) {
    const v4 = a => (a.address || "").split("/")[0];
    // useful IPv4 only — drop IPv6, loopback (127.) and link-local (169.254.),
    // and skip interfaces that have no such address so loopback never shows up
    const parts = m.interfaces.map(it => ({ name: it.name,
      addrs: (it.addresses || []).filter(a =>
        a.family === "inet" && !v4(a).startsWith("127.") && !v4(a).startsWith("169.254."))
        .map(a => v4(a)) })).filter(p => p.addrs.length);
    $("#net-sub").textContent = parts.length
      ? parts.map(p => `${p.name} ${p.addrs.join(", ")}`).join("   ·   ")
      : "(no address)";
  }
  if (m.tcp) $("#tcp-count").textContent = `${m.tcp.established} est / ${m.tcp.listening} listen`;
  if (m.neterr) {
    const n = m.neterr.rx_errs + m.neterr.tx_errs + m.neterr.rx_drop + m.neterr.tx_drop;
    $("#net-errs").textContent = String(n);
  }

  // /proc/stat rates: context switches + interrupts per second (delta between polls)
  if (m.stat && m.stat.ctxt != null) {
    const now = Date.now();
    if (lastStat && now > lastStatTs) {
      const dt = Math.max((now - lastStatTs) / 1000, 0.5);
      $("#ctx-rate").textContent = fmtNum(Math.max(0, m.stat.ctxt - lastStat.ctxt) / dt);
      if (m.stat.intr != null && lastStat.intr != null)
        $("#intr-rate").textContent = fmtNum(Math.max(0, m.stat.intr - lastStat.intr) / dt);
    }
    lastStat = { ctxt: m.stat.ctxt, intr: m.stat.intr };
    lastStatTs = now;
  }

  // processes subtitle: running / blocked from /proc/stat
  if (m.stat && m.stat.procs_running != null)
    $("#procs-sub").textContent = `${m.stat.procs_running} running · ${m.stat.procs_blocked ?? "?"} blocked`;

  // disk I/O panel: device name + cumulative totals since boot
  if (m.diskio) {
    const ds = $("#dio-sub"); if (ds && m.diskio.device) ds.textContent = m.diskio.device;
    $("#dio-rd-total").textContent = fmtBytes(m.diskio.rd_bytes);
    $("#dio-wr-total").textContent = fmtBytes(m.diskio.wr_bytes);
  }
}

function fmtBytes(n) {
  if (n == null) return "\u2014";
  const gb = n / 1073741824;
  if (gb >= 1) return gb.toFixed(1) + " GB";
  return Math.round(n / 1048576) + " MB";
}

function fmtUptime(sec) {
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), mi = Math.floor((sec % 3600) / 60);
  return (d ? d + "d " : "") + h + "h " + mi + "m";
}

function pctOf(used, total) { return total > 0 ? Math.round(100 * used / total) : 0; }

function setDonut(id, pct) {
  const c = document.getElementById(id);
  if (!c) return;
  const r = parseFloat(c.getAttribute("r"));
  const C = 2 * Math.PI * r;
  c.style.strokeDasharray = `${(Math.min(Math.max(pct, 0), 100) / 100) * C} ${C}`;
}

function drawSpark(canvas, data) {
  const ctx = canvas.getContext("2d");
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  if (data.length < 2) return;
  // gridline at 50% (theme-aware)
  ctx.strokeStyle = cssVar("--muted") + "40";
  ctx.beginPath(); ctx.moveTo(0, h / 2); ctx.lineTo(w, h / 2); ctx.stroke();
  ctx.beginPath();
  data.forEach((v, i) => {
    const x = (i / (data.length - 1)) * w;
    const y = h - (Math.min(v, 100) / 100) * (h - 4) - 2;
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#4f8bff";
  ctx.lineWidth = 2;
  ctx.stroke();
}

function cssVar(name) {
  return (getComputedStyle(document.documentElement).getPropertyValue(name) || "").trim() || "#6b6f7e";
}

function niceMax(v) {
  const pow = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 5, 10]) if (v <= m * pow) return m * pow;
  return 10 * pow;
}

function fmtAxis(v) {
  if (v >= 1e6) return (v / 1e6).toFixed(1) + "M";
  if (v >= 1e3) return Math.round(v / 1e3) + "k";
  return String(Math.round(v));
}

function fmtRate(bps) {
  if (bps >= 1e6) return (bps / 1e6).toFixed(2) + " MB/s";
  if (bps >= 1e3) return Math.round(bps / 1e3) + " kB/s";
  return Math.round(bps) + " B/s";
}

function fmtNum(n) {
  if (n == null || isNaN(n)) return "\u2014";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return Math.round(n / 1e3) + "k";
  return String(Math.round(n));
}

function drawChart(canvas, seriesList, opts = {}) {
  // Render at the element's actual CSS size (DPI-aware) so charts stay crisp
  // when flexbox stretches them to fill their card.
  const dpr = window.devicePixelRatio || 1;
  const w0 = canvas.clientWidth || Math.round(canvas.width / dpr);
  const h0 = canvas.clientHeight || Math.round(canvas.height / dpr);
  if (canvas.width !== Math.round(w0 * dpr) || canvas.height !== Math.round(h0 * dpr)) {
    canvas.width = Math.round(w0 * dpr);
    canvas.height = Math.round(h0 * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const w = w0, h = h0;
  ctx.clearRect(0, 0, w, h);
  if (!seriesList.length || Math.max(...seriesList.map(s => s.data.length)) < 2) {
    ctx.fillStyle = cssVar("--muted");
    ctx.font = "12px sans-serif";
    ctx.fillText("collecting data\u2026", 8, h / 2);
    return;
  }
  let maxV = opts.max != null ? opts.max : 0;
  if (opts.max == null) {
    for (const s of seriesList) for (const v of s.data) maxV = Math.max(maxV, v);
    maxV = niceMax(Math.max(maxV, 1));
  }
  // gridlines + y-axis labels — adaptive: squashed sparkline charts (dashboard
  // forces ~36px) would overlap all five axis labels into an unreadable blob,
  // so they skip the text and use fewer, saner-spaced gridlines instead.
  const small = h < 56;
  const steps = small ? 2 : 4;
  ctx.font = "10px sans-serif";
  // size the left gutter to the widest axis label so numbers never spill past
  // the canvas edge (clipped) or into the plot area (overlap). Sparklines skip
  // labels entirely, so they keep a tiny gutter.
  let padL = small ? 4 : 8;
  if (!small) {
    for (let g = 0; g <= steps; g++) {
      const lw = ctx.measureText(fmtAxis(maxV * g / steps)).width;
      if (lw > padL) padL = lw;
    }
    padL += 8;   // gap between label right edge and plot start
  }
  for (let g = 0; g <= steps; g++) {
    const y = h - 14 - (h - 22) * g / steps;
    ctx.strokeStyle = cssVar("--muted") + "2e";
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w, y); ctx.stroke();
    if (!small) {
      ctx.fillStyle = cssVar("--muted");
      // right-align so the label's right edge sits just left of the plot; the
      // gutter is sized to fit it, so nothing clips or overlaps the lines
      ctx.textAlign = "right";
      ctx.fillText(fmtAxis(maxV * g / steps), padL - 4, y + 3);
    }
  }
  ctx.textAlign = "left";
  for (const s of seriesList) {
    const n = s.data.length;
    if (n < 2) continue;
    const pts = s.data.map((v, i) => [
      padL + (w - padL - 4) * i / (n - 1),
      h - 14 - (h - 22) * Math.min(Math.max(v, 0), maxV) / maxV,
    ]);
    if (s.fill) {
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (const [x, y] of pts.slice(1)) ctx.lineTo(x, y);
      ctx.lineTo(pts[n - 1][0], h - 14); ctx.lineTo(pts[0][0], h - 14); ctx.closePath();
      const grad = ctx.createLinearGradient(0, 0, 0, h);
      grad.addColorStop(0, s.color + "55");
      grad.addColorStop(1, s.color + "00");
      ctx.fillStyle = grad; ctx.fill();
    }
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (const [x, y] of pts.slice(1)) ctx.lineTo(x, y);
    const strokeStyle = s.color;
    ctx.strokeStyle = strokeStyle; ctx.lineWidth = s.width || 2; ctx.lineJoin = "round"; ctx.stroke();
    if ((s.width || 2) >= 2) {
      const [lx, ly] = pts[n - 1];
      ctx.beginPath(); ctx.arc(lx, ly, 3, 0, Math.PI * 2); ctx.fillStyle = s.color; ctx.fill();
    }
  }
}



// ---------- updates tab ----------
let updTimer = null;
function stopUpdPoll() { if (updTimer) { clearInterval(updTimer); updTimer = null; } }

// ---------- themed terminal updater UI ----------
let SU = {}, APT = {}, updActive = null;   // 'su' | 'apt' | null
// Kiosk browser (Thorium) update state — polled from /api/updates/browser and
// rendered as a compact control inside the System Updates panel.
let BR = {state:"idle", installed:null, latest:null, available:false, pct:0, phase:"", log_tail:[]};
let brTimer = null;
function stopBrPoll(){ if(brTimer){ clearInterval(brTimer); brTimer=null; } }
var BLD = "█", BLK = "░";          // progress-bar glyphs

function esc(v){ if (v == null) return ""; var t = String(v), o = ""; for (var i=0;i<t.length;i++){var c=t[i]; o += c==="&"?"&amp;":c==="<"?"&lt;":c===">"?"&gt;":c==='"'?"&quot;":c;} return o; }
function aptPct(tail){ for (var i=tail.length-1;i>=0;i--){var str=tail[i];var k=str.indexOf("%");if(k>0){var num="";for(var j=k-1;j>=0;j--){var ch=str[j];if(ch>="0"&&ch<="9")num=ch+num;else break;}return parseInt(num,10)||0;}}return null; }
function bar(f){ f=Math.max(0,Math.min(1,(f||0)));var n=28,fill=Math.round(f*n);return "["+BLD.repeat(fill)+BLK.repeat(n-fill)+"]"; }
function termFail(mode,text){ if(mode==="su")SU={state:"error",error:text||"Update failed",commits_ahead:[],log_tail:[text||"Update failed"]};else APT={state:"error",error:text||"Install failed",upgradable_count:0,upgradable:[],log_tail:[text||"Install failed"]};updActive=mode;renderTerm(); }
function renderTerm(){
  if(updActive==="apt"){ renderAptList(APT); renderUpdProgress("apt"); return; }
  if(updActive==="su") renderSuPanel();
  else renderUpdProgress("su");
}

// A shared, always-visible progress bar for the updater. Shows an animated
// bar while checking/installing and a real percentage when one is reported;
// hidden at rest so it never clutters the idle state. Works for both the
// Kiosk Software (GitHub) and System (APT) updaters.
function renderUpdProgress(kind){
  if(kind==="su") return;   // Software Updates uses the #su-hero (option B)
  var r = kind==="apt"?APT:SU;
  var el = $("#"+(kind==="apt"?"apt-progress":"su-progress"));
  if(!el) return;
  var st=(r&&r.state)||"idle";
  if(st==="checking"){
    el.hidden=false;
    el.innerHTML='<div class="upd-pb-track"><div class="upd-pb-fill upd-pb-anim"></div></div>'+
      '<div class="upd-pb-label">'+(kind==="apt"?"Scanning for upgradable packages&hellip;":"Checking GitHub&hellip;")+'</div>';
    return;
  }
  if(st==="running"){
    el.hidden=false;
    var pct=0, status="";
    if(kind==="apt"){
      var p=aptPct((r&&r.log_tail)||[]);
      pct=p!=null?p:0;
      status=p==null?"Applying updates&hellip;":"Installing updates &mdash; "+p+"%";
    } else {
      var pr=Array.isArray(r.progress)?r.progress:[0,0];
      var tf=pr[1]||0, df=pr[0]||0;
      pct=tf>0?Math.round(df/tf*100):0;
      status=pct>0?("Installing &mdash; "+pct+"%"):"Downloading files&hellip;";
    }
    el.innerHTML='<div class="upd-pb-track"><div class="upd-pb-fill" style="width:'+pct+'%"></div></div>'+
      '<div class="upd-pb-label">'+status+'</div>';
    return;
  }
  el.hidden=true;
}

function shortTime(d){ if(!d) return ""; try{var x=new Date(d);if(isNaN(x))return "";return String(x.getHours()).padStart(2,"0")+":"+String(x.getMinutes()).padStart(2,"0");}catch(e){return "";} }
function shortDate(d){ if(!d) return ""; try{var x=new Date(d);if(isNaN(x))return (d||"").slice(0,10);var M=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];return M[x.getMonth()]+" "+x.getDate();}catch(e){return (d||"").slice(0,10);} }

function renderChecklist(r){
  if(updActive==="apt"){
    var st=r.state||"idle";
    if(st==="checking") return '<p class="upd-empty">Scanning for upgradable packages&hellip;</p>';
    var up=r.upgradable||[];
    if(st==="running"||(r.upgradable_count||0)>0){
      if(!up.length) return '<p class="upd-empty">Applying updates&hellip;</p>';
      var out=[];
      for(var i=0;i<up.length;i++){ out.push('<div class="upd-row'+(st==="running"?" upd-now":" upd-late")+'"><span class="upd-ck">'+(st==="running"? "\u21bb" : "")+'</span><div class="upd-rtxt"><div class="upd-m">'+esc(up[i])+'</div></div></div>'); }
      return out.join("");
    }
    return '<p class="upd-empty">&#10003; System is current &mdash; no upgradable packages</p>';
  }
  var st=r.state||"idle";
  if(st==="checking") return '<p class="upd-empty">Checking GitHub&hellip;</p>';
  if (r.rate_limited || r.state === "unreachable") return '<p class="upd-empty">&#9888; <span style="color:#ffd166">GitHub check rate limit reached</span> &mdash; results may be slow or stale. Add a token to raise the limit. <a href="https://github.com/settings/tokens?type=beta" target="_blank" rel="noopener">Add a token</a></p>';
  var commits=r.commits_ahead||[];
  if(st==="error") return '<p class="upd-empty upd-err">&#10007; Update failed &mdash; '+esc(r.error||"see log below")+'</p>';
  if(!commits.length){
    return '<p class="upd-empty">Press &ldquo;Check&rdquo; to see available updates.</p>';
  }
  var pr=Array.isArray(r.progress)?r.progress:[0,0];
  var f=pr[1]>0?Math.min(1,(pr[0]||0)/pr[1]):0;
  var done=Math.floor(f*commits.length);
  var inst=(r.installed_commit||"").trim();
  var out=[];
  for(var i=0;i<commits.length;i++){
    var c=commits[i]; var sha=(c.sha||"").slice(0,8); var full=c.full_sha||c.sha||""; var url=c.url||"#";
    var meta=(c.author||"").trim(); if(c.date) meta=meta?(meta+" / "+shortDate(c.date)):shortDate(c.date);
    // mark the row that matches the build currently running on this device
    var isCur = inst && (c.sha===inst || String(c.sha).startsWith(inst) || String(inst).startsWith(c.sha));
    var curBadge = isCur ? ' <span class="upd-cur" title="Build currently running on this device">\u25CF current build</span>' : '';
    var cls="upd-row", icon="", sub='<div class="upd-meta" title="'+esc(full)+'">'+esc(meta)+'</div>';
    var installing = (st==="running");
    if(installing && i<done){ cls+=" upd-done"; icon="\u2713"; }
    else if(installing && i===done){ cls+=" upd-now"; icon="\u21bb"; sub+='<div class="upd-mini"><i style="width:'+Math.round(f*100)+'%"></i></div>'; }
    out.push('<div class="'+cls+'"><span class="upd-ck">'+icon+'</span><div class="upd-rtxt"><div class="upd-m"><a href="'+url+'" target="_blank" rel="noopener">'+esc(c.message||"")+'</a>'+curBadge+'</div>'+sub+'</div></div>');
  }
  return out.join("");
}

function renderAptList(r){
  var el=$("#apt-checklist"); if(!el) return;
  var st=(r&&r.state)||"idle";
  if(st==="checking"){ el.innerHTML='<p class="upd-empty">Scanning for upgradable packages&hellip;</p>'; return; }
  if(st==="running"){ var p=aptPct((r&&r.log_tail)||[]); el.innerHTML='<p class="upd-empty">'+(p==null?"Resolving packages&hellip;":"Installing updates &mdash; "+p+"%")+'</p>'; return; }
  if(st==="error"){ el.innerHTML='<p class="upd-empty upd-err">&#10007; Install failed &mdash; '+esc((r&&r.error)||"see log below")+'</p>'; return; }
  var c=(r&&r.upgradable_count)||0, up=(r&&r.upgradable)||[];
  if(c>0){
    var out=[], cap=80;
    for(var i=0;i<up.length && i<cap;i++){ out.push('<span class="pkg-chip">'+esc(up[i])+'</span>'); }
    if(up.length>cap) out.push('<span class="pkg-chip more">+'+(up.length-cap)+" more</span>");
    el.innerHTML=out.join("");
  } else { el.innerHTML='<p class="upd-empty">&#10003; System is current &mdash; no upgradable packages</p>'; }
}

// Concept-B terminal rail for Software Updates (right column) + split-grid renderer.
function suRailHead(){
  return '<div class="su-rail-head"><span class="su-dots"><span></span><span></span><span></span></span><span class="su-rail-lbl">kiosk-updater</span></div>';
}
function suLogCls(t){
  t=String(t||""); var s=t.trim();
  if(/error|failed|could not|refus|denied|traceback/i.test(t)) return "l-err";
  if(s.charAt(0)==="$") return "l-cmd";
  if(/verified|downloaded|applied|complete|wrote|saved/i.test(t)) return "l-ok";
  if(/downloading|unpacking|applying|fetching|cloning|receiving|resolving/i.test(t)) return "l-go";
  if(s.slice(-1)==="%") return "l-bar";
  return "l-dim";
}
function suLogLines(r, live, max){
  r=r||{}; var tail=(r.log_tail||[]); if(!tail.length) return "";
  // live = show more of the tail (auto-scrolling console); max = show everything
  var limit = (max!=null) ? max : (live?30:16);
  var out=[], n=Math.max(0,tail.length-limit);
  for(var i=n;i<tail.length;i++){ var t=String(tail[i]); if(t==="") continue; out.push('<div class="'+suLogCls(t)+'">'+esc(t)+'</div>'); }
  return out.join("");
}
// Compact, console-friendly preview of the commits that are available to install.
// Rendered inside the always-on console so the commit list is never lost when we
// switched to the log-first layout. Each row links to the full GitHub commit page.
function suCommitPreview(r){
  var commits=(r&&r.commits_ahead)||[]; if(!commits.length) return "";
  var out=['<div class="su-commit-list">'];
  for(var i=0;i<commits.length;i++){
    var c=commits[i];
    var sha=(c.sha||"").slice(0,12);
    var url=c.url||"#";
    var meta=(c.author||"").trim(); if(c.date) meta=meta?(meta+" \u00b7 "+shortDate(c.date)):shortDate(c.date);
    out.push('<a class="su-commit" href="'+url+'" target="_blank" rel="noopener">'+
      '<span class="su-commit-sha">\u2022 '+esc(sha)+'</span>'+
      '<span class="su-commit-msg">'+esc(c.message||"")+'</span>'+
      (meta?'<span class="su-commit-meta">'+esc(meta)+'</span>':'')+
      '</a>');
  }
  out.push('</div>');
  return out.join("");
}
function suRailFooter(r){
  var inst=(r.installed_version||"").trim(), lat=(r.latest_version||"").trim();
  var pill = (inst && lat && lat!==inst) ? (''+esc(inst)+' -> '+esc(lat)) : (inst?('v'+esc(inst)):'');
  return '<div class="su-rfoot"><span class="su-eta">'+(r.state==="running"?"Panel restarts when done":"Ready")+'</span>'+(pill?'<span class="su-pill">'+pill+'</span>':'')+'</div>';
}
function renderSuRail(r){
  var commits=(r.commits_ahead||[]), st=r.state||"idle";
  var pr=Array.isArray(r.progress)?r.progress:[0,0];
  var tf=pr[1]||0, df=pr[0]||0;
  var pct = (st==="running" && tf>0) ? Math.round(df/tf*100) : 0;
  var idx = (st==="running" && tf>0) ? Math.min(commits.length-1, Math.floor((df/tf)*commits.length)) : -1;
  var big, phase;
  if(st==="checking"){ big='&#8635;'; phase='CHECKING GITHUB&hellip;'; }
  else if(st==="error"){ big='&#10007;'; phase='FAILED'; }
  else if(st==="running"){ big=pct; phase='INSTALLING &middot; COMMIT '+((idx>=0?idx+1:0))+' OF '+(commits.length||0); }
  else { big=(commits.length||0); phase=(commits.length?'AVAILABLE':'IDLE'); }
  var body='<div class="su-big-body"><div class="su-big">'+big+'</div><div class="su-phase">'+phase+'</div>';
  if(st==="running") body+='<div class="su-rprog"><i style="width:'+pct+'%"></i></div>';
  body+='</div>';
  var lines=suLogLines(r);
  // Console stays visible during active states even before output lands.
  if(!lines && (st==="checking"||st==="running")) lines='<div class="l-dim">Waiting for output&hellip;</div>';
  var log=lines?'<div class="su-log">'+lines+'</div>':'';
  return '<div class="su-rail">'+suRailHead()+body+log+suRailFooter(r)+'</div>';
}

async function updPoll() {
  let r;
  try { r = await api("/api/updates/status"); } catch (e) { return; }
  APT = r;
  updActive = "apt";
  var label = r.state === "running" ? (r.current || "working") : (r.state || "idle");
  var badge = $("#apt-badge");
  if (badge) { badge.textContent = label; badge.className = "state-badge " + r.state; }
  var needReboot = !!r.reboot_required && r.state !== "running";
  var rb = $("#u-reboot-btn");
  if (rb) rb.hidden = !needReboot;
  renderTerm();
  if (r.state === "running") { if (!updTimer) updTimer = setInterval(updPoll, 1500); } else stopUpdPoll();
}

async function startUpdate(kind) {
  var path = kind === "check" ? "/api/updates/check" : "/api/updates/install";
  updActive = "apt";
  APT = { state: kind==="check"?"checking":"running", log_tail:[], upgradable_count:0, upgradable:[], error:null };
  try {
    var r = await api(path, { method: "POST" });
    if (!r.ok) { termFail("apt", r.error || "Install failed"); return; }
    renderTerm();
    updPoll();
  } catch (e) { termFail("apt", e.message); }
}

// ---------- kiosk browser update (Thorium) in the System Updates panel ----------
async function loadBrowser(){
  try { let r = await api("/api/updates/browser"); if(r && typeof r === "object") BR = r; } catch(e){}
  renderBrowser();
}
function renderBrowser(){
  var ver = $("#br-ver"), btn = $("#br-update-btn"), log = $("#br-log");
  if(ver){
    var inst = (BR&&BR.installed)||null, lat = (BR&&BR.latest)||null;
    if(BR.state==="running"){ ver.innerHTML = '<b>Updating browser&hellip;</b> '+esc((BR.phase||"")); }
    else if(inst && lat){
      ver.innerHTML = 'Thorium <b>'+esc(inst)+'</b>';
      if(BR.available && lat !== inst) ver.innerHTML += ' &nbsp;<span style="color:#ffd166">&rarr; '+esc(lat)+' available</span>';
      else if(!BR.available && lat === inst) ver.innerHTML += ' <span style="color:#7fe6a0">up to date</span>';
    }
    else if(inst){ ver.innerHTML = 'Thorium <b>'+esc(inst)+'</b>'; }
    else if(lat){ ver.innerHTML = 'Running stock Chromium &mdash; Thorium <b>'+esc(lat)+' available</b>'; }
    else { ver.innerHTML = (BR.state==="checking"?"Checking browser version&hellip;":"Kiosk browser"); }
  }
  if(btn){
    if(BR.state==="running"){ btn.disabled=true; btn.textContent="Installing…"; btn.className="btn secondary"; }
    else if(BR.available){ btn.disabled=false; btn.textContent="Update browser"; btn.className="btn primary"; }
    else { btn.disabled=true; btn.textContent=(BR.installed?"Up to date":"Check"); btn.className="btn secondary"; }
  }
  renderBrowserProgress();
  renderBrowserLog(log);
}
function renderBrowserProgress(){
  var el = $("#br-progress"); if(!el) return;
  var st=(BR&&BR.state)||"idle", pct=(BR&&BR.pct)||0;
  if(st==="running"){
    el.hidden=false;
    if(pct>0){ el.innerHTML='<div class="upd-pb-track"><div class="upd-pb-fill" style="width:'+pct+'%"></div></div><div class="upd-pb-label">'+esc((BR.phase||"Updating browser…"))+' — '+pct+'%</div>'; }
    else { el.innerHTML='<div class="upd-pb-track"><div class="upd-pb-fill upd-pb-anim"></div></div><div class="upd-pb-label">'+esc((BR.phase||"Updating browser…"))+'</div>'; }
    return;
  }
  el.hidden=true;
}
function renderBrowserLog(el){
  if(!el) el = $("#br-log"); if(!el) return;
  var tail=(BR&&BR.log_tail)||[];
  var atBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 24;
  if(!tail.length && BR.state==="idle"){ el.innerHTML='<p class="upd-empty">Press “Update browser” to check for a new version.</p>'; return; }
  var out=[];
  for(var i=tail.length-1;i>=0;i--){
    var t=String(tail[i]), cls="l-info";
    if(/updated|available|Installing from/.test(t)) cls="l-ok";
    else if(/error|failed|Could not|exited/i.test(t)) cls="l-err";
    out.push('<div class="'+cls+'">'+esc(t)+'</div>');
  }
  el.innerHTML=out.join("");
  if(BR.state==="running" && atBottom){ el.scrollTop = el.scrollHeight; }
}
async function updateBrowser(){
  var btn=$("#br-update-btn"); if(btn){ btn.disabled=true; btn.textContent="Checking…"; }
  BR.state="checking"; BR.log_tail=[]; renderBrowser();
  try {
    var r = await api("/api/updates/browser", {method:"POST"});
    if(!r || !r.ok){ BR.state="error"; BR.log_tail.push((r&&r.error)||"Update failed"); renderBrowser(); return; }
    BR.state="running";
    if(!brTimer) brTimer=setInterval(loadBrowser, 2500);
  } catch(e){ BR.state="error"; BR.log_tail.push(e.message||String(e)); renderBrowser(); }
}

// ---------- github self-update (checklist wizard) ----------
let suTimer = null;
function stopSuPoll() { if (suTimer) { clearInterval(suTimer); suTimer = null; } }
let suBusy = false;   // guard against double-check / double-install
let suPhase = "idle";  // idle | running | done  — drives the Portainer-style panel

// remember the commit list so the checklist survives a mid-update disconnect

async function suPoll() {
  let r;
  try { r = await api("/api/selfupdate/status"); }
  catch (e) { setTimeout(suPoll, 1500); return; }
  SU = r;
  updActive = "su";
  var notice = $("#su-notice");
  if (notice) notice.hidden = !(r.rate_limited === true);
  if (r.rate_limited === true) msg($("#su-msg"), "GitHub rate limit reached - checks may be slow or stale. Add a token for higher limits.", false);
  var label = (r.state === "running" || r.state === "checking") ? (r.current || "working") : (r.state || "idle");
  var badge = $("#u-badge");
  if (badge) { badge.textContent = label; badge.className = "state-badge " + r.state; }
  renderTerm();
  var btn = $("#su-upd-btn");
  var busy = r.state === "running" || r.state === "checking";
  if (btn) {
    if (!btn.dataset.orig) btn.dataset.orig = "Check";
    var hasUpd = !!(r.available && ((r.commits_ahead || []).length > 0));
    if (busy) {
      btn.disabled = true;
      btn.className = "btn secondary is-checking";
      btn.innerHTML = '<span class="spin-ico" aria-hidden="true"></span> ' + (r.state === "checking" ? "Checking\u2026" : "Updating\u2026");
    } else if (hasUpd) {
      btn.disabled = false;
      btn.className = "btn primary";
      btn.innerHTML = "Update";
      btn.title = "Install v" + (r.latest_version || "?");
    } else {
      btn.disabled = false;
      btn.className = "btn secondary";
      btn.innerHTML = btn.dataset.orig;
      btn.title = "Already on the latest version";
    }
  }
  if (busy) { if (!suTimer) suTimer = setInterval(suPoll, 1500); } else { stopSuPoll(); startAutoIdlePoll(); }
  // Keep the auto-update schedule line fresh on every status fetch
  renderAutoStatus();
  // Keep the Portainer in-progress log live while an update runs
  if (suPhase === "running" && (SU.state === "running" || SU.state === "checking")) renderSuPanel();
  return SU;
}

// Map the real per-file download progress onto one checklist row per commit.

// ---------- commit date helper ----------
function fmtCommitDate(d) {
  if (!d) return "";
  try {
    const dt = new Date(d);
    if (isNaN(dt)) return d;
    const dd = String(dt.getDate()).padStart(2, "0");
    const mm = String(dt.getMonth() + 1).padStart(2, "0");
    return dd + "/" + mm + "/" + dt.getFullYear();
  } catch (e) { return d; }
}

async function startSelfUpdate(kind) {
  if (kind !== "check") return;   // 'update' is applied directly by confirmSuUpdate()
  if (suBusy) return;
  const btn = $("#su-upd-btn");
  const orig = btn ? (btn.dataset.orig || btn.innerHTML) : "";
  if (orig && !btn.dataset.orig) btn.dataset.orig = orig;
  suBusy = true;
  // Flip to a checking state immediately so the panel doesn't jump from idle
  // straight to a result (which reads as 'no updates' then suddenly 'updates').
  SU = SU || {};
  SU.state = "checking";
  updActive = "su";
  if (btn) { btn.disabled = true; btn.className = "btn secondary is-checking"; btn.innerHTML = '<span class="spin-ico" aria-hidden="true"></span> Checking\u2026'; }
  renderSuPanel();
  try {
    const r = await api("/api/selfupdate/check", { method: "POST" });
    if (!r.ok) { termFail("su", r.error || "Check failed"); finishSu(); return; }
    msg($("#su-msg"), "Checking GitHub\u2026", true);
    const done = await suPoll();
    if (!done) { finishSu(); return; }
    const n = (done.commits_ahead || []).length;
    // A 'drift' row means local files differ from GitHub even though the
    // commit marker already matches HEAD -- surface it explicitly.
    const isDrift = !!done.content_drift && done.commits_ahead && done.commits_ahead[0] && done.commits_ahead[0].sha === "drift";
    if (done.state === "unreachable") msg($("#su-msg"), "GitHub unreachable right now", false);
    else if (isDrift) msg($("#su-msg"), "Local kiosk files are out of sync with GitHub \u2014 run Update to restore them.", true);
    else if (n > 0) msg($("#su-msg"), n + " update(s) available", true);
    else msg($("#su-msg"), "Up to date \u2014 on " + (done.installed_version || "?"), true);
  } catch (e) { termFail("su", e.message); }
  finishSu();
}

// --- Update flow: apply (no prompt) -> live log -> finished summary -> auto restart ---

// Single button: "Check" when idle with nothing to update, applies updates
// directly (no prompt) when any are available.
function onUpdBtn(){
  if (suPhase === "running" || suPhase === "done") return;
  // No confirmation step: apply updates straight away when any are available.
  var has = !!(SU && SU.available) || ((SU && (SU.commits_ahead || []).length) > 0);
  if (has) confirmSuUpdate(); else startSelfUpdate("check");
}

// After a successful update, restart the kiosk browser automatically so users
// see the new version, then reload this admin page so the administrator does too.
async function autoKioskRestart(){
  try {
    var r = await api("/api/kiosk/restart", { method: "POST" });
    msg($("#su-msg"), "Kiosk browser restarting&hellip; reloading admin page\u2026", !!r.ok);
  } catch (e) { msg($("#su-msg"), "Restart failed \u2014 " + e.message, false); }
  // Reload the admin panel to serve freshly-applied assets. The kiosk display
  // refreshes itself when the lightdm session loop relaunches the browser.
  setTimeout(function(){ location.reload(); }, 1500);
}

async function confirmSuUpdate() {
  if (suBusy) return;
  suBusy = true;
  suPhase = "running";
  SU = SU || {};
  SU.state = "running";
  updActive = "su";
  renderSuPanel();
  try {
    const r = await api("/api/selfupdate/update", { method: "POST" });
    if (!r.ok) { termFail("su", r.error || "Update failed"); SU._doneBad = true; SU._doneMsg = r.error || "Update failed"; suPhase = "done"; renderSuPanel(); return; }
    msg($("#su-msg"), "Updating from GitHub \u2014 this can take a minute.", true);
    const done = await suPoll();
    const bad = !!(done && (done.state === "error" || done.state === "unreachable"));
    SU._doneBad = bad;
    SU._doneMsg = bad ? (done.error || "GitHub unreachable right now")
                      : "Update complete \u2014 on " + (done.installed_version || done.latest_version || "?");
    SU._doneCommits = ((done && done.commits_ahead || []).length) || 0;
    suPhase = "done";
    renderSuPanel();
    msg($("#su-msg"), SU._doneMsg, bad ? false : true);
    // Always restart so the freshly-applied update is viewable by users + admin
    if (!bad) autoKioskRestart();
  } catch (e) {
    SU._doneBad = true; SU._doneMsg = e.message || "Update failed";
    suPhase = "done"; renderSuPanel();
    termFail("su", e.message);
  } finally {
    var btn = $("#su-upd-btn");
    if (btn) {
      if (!btn.dataset.orig) btn.dataset.orig = "Check";
      btn.disabled = false;
      // flip back to Check when up to date, stay Update when more are available
      var hasUpd = !!(SU && SU.available) || ((SU && (SU.commits_ahead || []).length) > 0);
      if (hasUpd) { btn.className = "btn primary"; btn.innerHTML = "Update"; btn.title = "Install v" + (SU.latest_version || "?"); }
      else { btn.className = "btn secondary"; btn.innerHTML = "Check"; btn.title = "Already on the latest version"; }
    }
    suBusy = false;
  }
}
function dismissSuDone() { suPhase = "idle"; if (SU) SU.state = "idle"; renderTerm(); renderSuPanel(); }

// Portainer-style single panel: idle summary | live in-progress log | finished report
function renderSuPanel() {
  var split=$("#su-split"); if(!split) return;
  if(suPhase==="running"){
    var lines=suLogLines(SU, true);
    if(!lines) lines='<div class="l-dim">Waiting for output&hellip;</div>';
    var n=(SU&&(SU.commits_ahead||[]).length)||0, lat=(SU&&SU.latest_version)||"?";
    split.innerHTML=
      '<div class="su-panel su-panel-inprog">' +
        '<div class="su-panel-head"><span class="su-status-dot inprog"></span><span class="su-status-lbl">In Progress</span>' +
          '<span class="su-panel-meta">Updating kiosk &rarr; v'+esc(lat)+' &middot; '+n+' commit(s)</span></div>' +
          '<div class="su-log su-log-live">'+lines+'</div>' +
        '</div>';
    var lg=split.querySelector(".su-log-live"); if(lg) lg.scrollTop=lg.scrollHeight;
    return;
  }
  if(suPhase==="done"){
    var bad=!!(SU&&SU._doneBad);
    var full=suLogLines(SU, false, 200);
    if(!full) full='<div class="l-dim">No output recorded.</div>';
    split.innerHTML=
      '<div class="su-panel su-panel-done">' +
        '<div class="su-panel-head"><span class="su-status-dot '+(bad?"err":"ok")+'"></span><span class="su-status-lbl">'+(bad?"Failed":"Finished")+'</span>' +
          '<span class="su-panel-meta">'+esc((SU._doneMsg||""))+'</span></div>' +
          '<div class="su-summary">' +
            '<div class="su-sum-row"><span>Result</span><b class="'+(bad?"c-err":"c-ok")+'">'+(bad?"Failed":"Success")+'</b></div>' +
            '<div class="su-sum-row"><span>Commits applied</span><b>'+esc((SU._doneCommits!=null?SU._doneCommits:"\u2014"))+'</b></div>' +
            '<div class="su-sum-row"><span>Status</span><b>'+esc((SU._doneMsg||"\u2014"))+'</b></div>' +
          '</div>' +
          '<div class="su-log su-log-full">'+full+'</div>' +
          '<div class="su-panel-actions"><button class="btn primary" onclick="dismissSuDone()">Done</button></div>' +
        '</div>';
    return;
  }
  // idle / checking: always-on console rail so check + update output shows live
  var st=(SU&&SU.state)||"idle";
  var checking=(st==="checking");
  var n=(SU&&(SU.commits_ahead||[]).length)||0;
  var lines=suLogLines(SU, true);
  if(!lines){
    lines = checking
      ? '<div class="l-dim">Checking GitHub&hellip;</div>'
      : '<div class="l-dim">Press “Check” to scan GitHub for updates.</div>';
  }
  // When updates are available, show a compact commit list inside the console,
  // appended after any log lines (or below the idle prompt when there are none).
  if(n>0) lines += suCommitPreview(SU);
  var dotCls = checking ? "inprog" : (n>0 ? "ok" : "idle");
  var headLabel = checking ? "Checking" : (n>0 ? "Updates available" : "Ready");
  var meta = checking ? "GitHub self-update" : (n>0 ? n+" commit(s) available" : "GitHub self-update");
  split.innerHTML=
    '<div class="su-panel su-panel-console">' +
      '<div class="su-panel-head"><span class="su-status-dot '+dotCls+'"></span><span class="su-status-lbl">'+headLabel+'</span>' +
        '<span class="su-panel-meta">'+meta+'</span></div>' +
        '<div class="su-log su-log-live">'+lines+'</div>' +
      '</div>';
  var lg=split.querySelector(".su-log-live"); if(lg && (checking||n>0)) lg.scrollTop=lg.scrollHeight;
}


// settle button + commit list after a check (suPoll already set the label)
function finishSu() {
  suBusy = false;
  renderSuPanel();
}

// ---------- GitHub token management ----------
async function loadSuToken() {
  try {
    const r = await api("/api/selfupdate/token");
    const has = !!(r && r.has_token);
    const dot = $("#su-token-dot"), st = $("#su-token-status");
    if (dot) dot.className = "su-dot " + (has ? "on" : "off");
    if (st) st.innerHTML = has
      ? "Token configured \u2014 checks use it"
      : "No token \u2014 using anonymous access (rate-limited to 60/hour). <a href=\"https://github.com/settings/tokens?type=beta\" target=\"_blank\" rel=\"noopener\">Get a token&rarr;</a>";
  } catch (e) {}
}
async function saveSuToken() {
  const val = ($("#su-token") || {}).value || "";
  try {
    const r = await api("/api/selfupdate/token", { method: "POST", body: JSON.stringify({ token: val }) });
    if (!r.ok) return msg($("#su-msg"), r.error || "Could not save token");
    const nowHas = !!(r && r.has_token);
    $("#su-token").value = "";
    loadSuToken();
    msg($("#su-msg"), nowHas
      ? "GitHub token saved \u2014 re-checking GitHub\u2026"
      : "Token cleared \u2014 checks will use anonymous access for now.", true);
    // Re-run a check so the new token (or its removal) takes effect at once.
    startSelfUpdate("check");
  } catch (e) { msg($("#su-msg"), e.message); }
}
function clearSuToken() {
  $("#su-token").value = "";
  saveSuToken();
}

// ---------- self-update channel (stable / beta) ----------
var SU_channel = "stable";   // persisted via config.json on the device
async function loadSuChannel() {
  try {
    const r = await api("/api/selfupdate/channel");
    const ch = (r && r.channel) || "stable";
    SU_channel = ch;
    document.querySelectorAll("#su-channel .seg-btn").forEach(b => {
      b.classList.toggle("active", b.dataset.channel === ch);
    });
    const desc = $("#su-channel-desc");
    if (desc) desc.textContent = (r && r.description)
      ? r.description : (ch === "beta"
        ? "Every commit on main \u2014 bleeding edge"
        : "Updates only when a new version is published");
  } catch (e) {} 
}
async function setSuChannel(ch) {
  if (ch === SU_channel) return;   // nothing to do
  try {
    const r = await api("/api/selfupdate/channel", { method: "POST", body: JSON.stringify({ channel: ch }) });
    if (!r.ok) return msg($("#su-msg"), r.error || "Could not save channel");
    SU_channel = ch;
    document.querySelectorAll("#su-channel .seg-btn").forEach(b => {
      b.classList.toggle("active", b.dataset.channel === ch);
    });
    msg($("#su-msg"), "Channel set to " + (ch === "beta" ? "Beta" : "Stable") + " \u2014 re-checking GitHub\u2026", true);
    // Re-run a check so the new channel takes effect at once.
    startSelfUpdate("check");
  } catch (e) { msg($("#su-msg"), e.message); }
}

// ---------- screen tab ----------
async function ensureVnc() {
  await refreshVncMode();
  const f = $("#vnc-frame");
  // Always verify screen sharing is really up before (re)loading the viewer —
  // a stuck unit can look "active" while x11vnc is dead, and clicking this
  // button again should recover it.
  try {
    let s;
    try { s = await api("/api/status"); } catch (e) {}
    if (!(s && s.vnc_active)) {
      msg($("#sc-msg"), "Starting screen sharing…", true);
      await api("/api/services", { method: "POST",
        body: JSON.stringify({ name: "kiosk-vnc", action: "start" }) });
      for (let i = 0; i < 25; i++) {
        await new Promise(r => setTimeout(r, 1000));
        try { s = await api("/api/status"); } catch (e) { continue; }
        if (s && s.vnc_active) break;
      }
    }
    if (!(s && s.vnc_active)) {
      throw new Error("screen sharing didn't come up — check the Services card on the dashboard");
    }
  } catch (e) { msg($("#sc-msg"), e.message, false); }
  // Point straight at websockify (:6080) — same origin as the shareable
  // direct link, so noVNC's WebSocket connects to ws://host:6080/websockify.
  f.src = vncUrl();
}

let VNC = { gated: false, token: "" };
async function refreshVncMode() {
  try {
    const r = await api("/api/vnc/status");
    VNC.gated = !!r.gated;
    VNC.token = r.token || "";
    const m = $("#vnc-mode");
    if (m) m.textContent = VNC.gated ? "(gated — password required)" : "(open — no password)";
  } catch (e) {}
}
function vncUrl() {
  let u = `${location.protocol}//${location.hostname}:6080/vnc.html?autoconnect=true&resize=scale`;
  if (VNC.gated && VNC.token) u += "&token=" + encodeURIComponent(VNC.token);
  return u;
}
async function setVncPassword() {
  const pw = ($("#vnc-pw").value || "").trim();
  try {
    const r = await api("/api/vnc/token", { method: "POST", body: JSON.stringify({ token: pw }) });
    if (!r.ok) return msg($("#vnc-msg"), r.error);
    $("#vnc-pw").value = "";
    msg($("#vnc-msg"), VNC.gated ? "View password set — viewers must enter it." : "View is open again (no password).", true);
    await refreshVncMode();
  } catch (e) { msg($("#vnc-msg"), e.message); }
}
async function clearVncPassword() {
  $("#vnc-pw").value = "";
  try {
    const r = await api("/api/vnc/token", { method: "POST", body: JSON.stringify({ token: "" }) });
    if (!r.ok) return msg($("#vnc-msg"), r.error);
    msg($("#vnc-msg"), "View is open again (no password).", true);
    await refreshVncMode();
  } catch (e) { msg($("#vnc-msg"), e.message); }
}

async function copyVncLink() {
  const u = vncUrl();
  try { await navigator.clipboard.writeText(u); msg($("#sc-msg"), "Direct link copied to clipboard.", true); }
  catch (e) { window.prompt("Copy this link:", u); }
}

// ---------- btop-style process table (with search filter) ----------
let lastProcs = [];
let servTimer = null;
const MAXHIST = 24;      // live sparkline history (~72s at the 3s poll)
let servHist = {};
// summed CPU% / MEM across all services, drives the totals strip above the table
const servTot = { cpu: [], mem: [] };

async function loadProcs() {
  let r;
  try { r = await api("/api/processes"); } catch (e) { return; }
  if (!Array.isArray(r.procs)) return;
  lastProcs = r.procs;
  renderProcs($("#proc-search") ? $("#proc-search").value.trim() : "");
}

function renderProcs(filter) {
  const el = $("#proc-list");
  if (!el) return;
  let procs = lastProcs;
  if (filter) {
    const q = filter.toLowerCase();
    procs = procs.filter(p => String(p.pid).includes(q)
      || p.user.toLowerCase().includes(q)
      || p.name.toLowerCase().includes(q));
  } else {
    procs = procs.slice(0, 6);   // keep the dashboard compact — search shows all matches
  }
  const maxCpu = Math.max(1, ...procs.map(p => p.cpu));
  el.innerHTML = procs.map(p => `
    <div class="proc-row">
      <span>${p.pid}</span>
      <span class="muted">${p.user}</span>
      <span class="proc-name" title="${p.name} — ${p.user}">${p.name}</span>
      <span class="pval"><i style="width:${Math.min(100, p.cpu / maxCpu * 100).toFixed(1)}%"></i><b>${p.cpu.toFixed(1)}</b></span>
      <span class="pval mem"><i style="width:${Math.min(100, p.mem).toFixed(1)}%"></i><b>${p.mem.toFixed(1)}</b></span>
    </div>`).join("") || '<div class="muted" style="padding:8px 0;">no matching processes</div>';
  const tag = $("#procs-tag");
  if (tag) tag.textContent = procs.length + " of " + lastProcs.length + " · live";
}

$("#proc-search").addEventListener("input", e => renderProcs(e.target.value.trim()));

// ---------- services tab ----------
function stopServPoll() { if (servTimer) { clearInterval(servTimer); servTimer = null; } }

async function loadServices() {
  let r;
  try { r = await api("/api/services"); } catch (e) { $("#serv-tag").textContent = "offline"; return; }
  if (!Array.isArray(r.services)) return;
  // Rolling per-service history drives the live sparklines (~72s at 3s poll).
  // Preserve it across polls so each line builds a visible wave; only drop keys
  // for services that disappeared this cycle. Resetting servHist every poll left
  // each service with a single point, so the sparklines never showed a graph.
  const alive = new Set((r.services || []).map(s => s.name));
  for (const k of Object.keys(servHist)) if (!alive.has(k)) delete servHist[k];
  r.services.forEach(function (s) {
    var key = s.name || ("svc-" + (s.pid != null ? s.pid : Math.random().toString(36).slice(2)));
    var h = (servHist[key] = servHist[key] || []);
    h.push({ cpu: (s.cpu == null) ? null : parseFloat(s.cpu),
             mem: (s.mem_mb == null) ? null : parseFloat(s.mem_mb) });
    if (h.length > MAXHIST) h.shift();
  });
  // totals for the summary strip
  let tc = 0, tm = 0, hasCpu = false, hasMem = false;
  r.services.forEach(function (s) {
    if (s.cpu != null && isFinite(parseFloat(s.cpu))) { tc += parseFloat(s.cpu); hasCpu = true; }
    if (s.mem_mb != null && s.mem_mb !== "" && isFinite(parseFloat(s.mem_mb))) { tm += parseFloat(s.mem_mb); hasMem = true; }
  });
  servTot.cpu.push(hasCpu ? tc : null);
  servTot.mem.push(hasMem ? tm : null);
  if (servTot.cpu.length > MAXHIST) servTot.cpu.shift();
  if (servTot.mem.length > MAXHIST) servTot.mem.shift();
  renderServices(r.services);
}

function svcDot(color) { return '<span class="svc-dot" style="background:' + color + '"></span>'; }

// compact totals strip: label + current value + live sparkline, flat (no inner boxes)
function renderServSum(services) {
  var el = $("#serv-sum"); if (!el) return;
  function box(lbl, hist, valTxt, color) {
    return '<div class="svc-sum-box"><span class="svc-sum-lbl">' + lbl + '</span>'
         + '<b class="svc-sum-val">' + valTxt + '</b>'
         + spark(hist, color) + '</div>';
  }
  var lastCpu = servTot.cpu.length ? servTot.cpu[servTot.cpu.length - 1] : null;
  var lastMem = servTot.mem.length ? servTot.mem[servTot.mem.length - 1] : null;
  el.innerHTML = box("Total CPU", servTot.cpu, lastCpu == null ? "&mdash;" : lastCpu.toFixed(1) + "%", "#37cfa6")
               + box("Memory", servTot.mem, lastMem == null ? "&mdash;" : (lastMem >= 1024 ? (lastMem / 1024).toFixed(2) + " GB" : Math.round(lastMem) + " MB"), "#22d3ee");
}

// compact SVG sparkline from a values array. Scaled against the series' own
// recent range (with a floor for constant data) so low/idle values still show a
// visible graph, plus a filled area underneath for weight.
function spark(vals, color) {
  var W = 64, H = 18, P = 2;
  var data = vals.filter(function (v) { return v != null && isFinite(v); });
  if (!data.length) {
    return '<svg class="spark" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none"><line x1="' + P + '" y1="' + (H - P) + '" x2="' + (W - P) + '" y2="' + (H - P) + '" stroke="rgba(255,255,255,.10)"></svg>';
  }
  var n = data.length, step = (W - 2 * P) / Math.max(1, n - 1);
  var max = data[0], min = data[0];
  for (var i = 1; i < n; i++) { if (data[i] > max) max = data[i]; if (data[i] < min) min = data[i]; }
  var range = max - min;
  if (range <= 0) range = Math.max(1, Math.abs(min) * 0.25 + 0.5);   // constant series -> show a full band
  var topY = P, botY = H - P;
  var pts = [];
  for (var k = 0; k < n; k++) {
    var x = P + k * step;
    var y = botY - (data[k] - min) / range * (botY - topY);
    pts.push(x.toFixed(1) + ',' + y.toFixed(1));
  }
  return '<svg class="spark" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">'
       + '<polygon points="' + P + ',' + botY + ' ' + pts.join(' ') + ' ' + (W - P) + ',' + botY + '" fill="' + color + '" opacity="0.18"></polygon>'
       + '<polyline fill="none" stroke="' + color + '" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" points="' + pts.join(' ') + '"></svg>';
}

function renderServices(services) {
  var running = 0, down = 0;
  var rows = services.map(function (s) {
    var load = s.load || "";
    var active = s.active || "inactive";
    var sub = s.sub || "";
    var missing = load && load !== "loaded";
    var failed = active === "failed" || (active === "inactive" && sub === "failed");
    var starting = active === "activating" || sub === "starting";
    var up = !missing && !failed && !starting && active === "active";
    if (up) running++; else down++;
    var color = missing ? "#ef4444" : failed ? "#ef4444" : starting ? "#f59e0b" : up ? "#22c55e" : "#ef4444";
    var stateTxt = missing ? "missing" : active + "/" + sub;
    var key = s.name || "";
    var cpuCell = (s.cpu == null)
      ? '<span class="muted">&mdash;</span>'
      : '<div class="svc-metric">' + spark(servHist[key] || [], '#37cfa6') + '<span class="svc-metval">' + parseFloat(s.cpu).toFixed(1) + '</span></div>';
    var memCell = (s.mem_mb == null || s.mem_mb === "")
      ? '<span class="muted">&mdash;</span>'
      : '<div class="svc-metric">' + spark(servHist[key] || [], '#22d3ee') + '<span class="svc-metval">' + Math.round(s.mem_mb) + ' MB</span></div>';
    return '<tr><td class="svc-health">' + svcDot(color) + '</td>'
      + '<td><span class="svc-name">' + s.name + '</span></td>'
      + '<td class="muted">' + stateTxt + '</td>'
      + '<td class="svc-upt">' + (s.uptime || '&mdash;') + '</td>'
      + '<td class="muted">' + (s.pid != null ? s.pid : '&mdash;') + '</td>'
      + '<td class="svc-msvc">' + cpuCell + '</td>'
      + '<td class="svc-msvc">' + memCell + '</td></tr>';
  }).join("");
  $("#serv-list").innerHTML = rows || '<tr><td colspan="7" class="muted">(no services)</td></tr>';
  renderServSum(services);
  $("#serv-sub").textContent = running + " running · " + down + " down";
  $("#serv-tag").textContent = services.length + " units · live";
}

// ---------- screenshot ----------
async function takeShot() {
  try {
    const res = await fetch("/api/screenshot");
    if (!res.ok) {
      let b = {}; try { b = await res.json(); } catch (e) {}
      return msg($("#sc-msg"), (b.error || "screenshot failed") + " " + (b.detail || ""));
    }
    $("#shot-img").src = URL.createObjectURL(await res.blob());
    $("#shot-img").hidden = false;
    msg($("#sc-msg"), "Screenshot captured.", true);
  } catch (e) { msg($("#sc-msg"), e.message); }
}

// ---------- time & date ----------
async function loadTime() {
  try {
    const r = await api("/api/time");
    $("#time-now").textContent = `${r.now}   [${r.timezone}]   NTP: ${r.ntp}`;
    const sel = $("#tz-select");
    sel.innerHTML = "";
    for (const z of r.zones) {
      const o = document.createElement("option");
      o.value = z; o.textContent = z;
      sel.appendChild(o);
    }
    if (r.timezone && [...sel.options].some(o => o.value === r.timezone)) sel.value = r.timezone;
  } catch (e) { $("#time-now").textContent = e.message; }
}

async function setTz() {
  try {
    const r = await api("/api/time/set", { method: "POST",
      body: JSON.stringify({ timezone: $("#tz-select").value }) });
    if (!r.ok) return msg($("#time-msg"), r.error);
    msg($("#time-msg"), `Timezone set to ${r.timezone}.`, true);
    loadTime();
  } catch (e) { msg($("#time-msg"), e.message); }
}

async function syncNtp() {
  try {
    const r = await api("/api/time/sync", { method: "POST" });
    if (!r.ok) return msg($("#time-msg"), (r.error || "sync failed") + " " + (r.detail || ""));
    msg($("#time-msg"), `Clock synced — NTP ${r.ntp}.`, true);
    loadTime();
  } catch (e) { msg($("#time-msg"), e.message); }
}

// ---------- ssh toggle ----------
async function loadSshState() {
  try { const r = await api("/api/system/ssh"); $("#ssh-toggle").checked = !!r.enabled; } catch (e) {}
}

async function toggleSsh() {
  try {
    const on = $("#ssh-toggle").checked;
    const r = await api("/api/system/ssh", { method: "POST",
      body: JSON.stringify({ enabled: on }) });
    msg($("#ssh-msg"), r.ok ? `SSH is now ${on ? "enabled" : "disabled"}.` :
        (r.error || "") + " " + (r.detail || ""), !!r.ok);
  } catch (e) { msg($("#ssh-msg"), e.message); }
}

// ---------- service logs ----------
async function loadLogs() {
  const unit = $("#log-unit").value, lines = $("#log-lines").value;
  try {
    const r = await api(`/api/logs?unit=${encodeURIComponent(unit)}&lines=${lines}`);
    if (!r.log) return msg($("#log-msg"), (r.error || "failed") + " " + (r.detail || ""));
    $("#log-out").textContent = r.log;
    msg($("#log-msg"), `last ${lines} lines of ${unit}`, true);
  } catch (e) { msg($("#log-msg"), e.message); }
}

// ---------- backup / restore ----------
async function downloadConfig() {
  try {
    const res = await fetch("/api/config/download");
    if (!res.ok) return msg($("#bk-msg"), "download failed");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await res.blob());
    a.download = "kiosk-config.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    msg($("#bk-msg"), "Config downloaded.", true);
  } catch (e) { msg($("#bk-msg"), e.message); }
}

async function uploadConfig() {
  const f = $("#cfg-file").files[0];
  if (!f) return msg($("#bk-msg"), "Choose a config file first.");
  try {
    const res = await fetch("/api/config/upload", { method: "POST", body: f });
    let b = {}; try { b = await res.json(); } catch (e) {}
    if (!res.ok) return msg($("#bk-msg"), b.error || "upload failed");
    $("#cfg-file").value = "";
    msg($("#bk-msg"), "Config restored. Restart the browser to apply kiosk changes.", true);
  } catch (e) { msg($("#bk-msg"), e.message); }
}

async function changePassword() {
  const body = { current: $("#pw-cur").value, new: $("#pw-new").value };
  try {
    const r = await api("/api/password", { method: "PUT", body: JSON.stringify(body) });
    if (!r.ok) return msg($("#s-msg"), r.error);
    $("#pw-cur").value = ""; $("#pw-new").value = "";
    msg($("#s-msg"), "Password changed.", true);
  } catch (e) { msg($("#s-msg"), e.message); }
}

/* ---------- file pickers: show chosen filename next to button ---------- */
function bindFilePick(inputId, nameId) {
  const inp = $(inputId), nm = $(nameId);
  if (!inp || !nm) return;
  inp.addEventListener("change", () => {
    const f = inp.files && inp.files[0];
    nm.textContent = f ? (f.name.length > 34 ? f.name.slice(0, 16) + "\u2026" + f.name.slice(-17) : f.name) : "";
  });
}
bindFilePick("#bi-file", "#bi-fname");
bindFilePick("#cfg-file", "#cfg-fname");

trySession();
