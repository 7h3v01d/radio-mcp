/* RADIO//MCP front panel. State lives on the server; this page renders it and plays the audio. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const audio = $("audio");
  const clientId = (() => {
    try {
      let id = sessionStorage.getItem("rmcp-client");
      if (!id) { id = "gui-" + Math.random().toString(36).slice(2, 10); sessionStorage.setItem("rmcp-client", id); }
      return id;
    } catch { return "gui-" + Math.random().toString(36).slice(2, 10); }
  })();

  let S = null;              // latest server snapshot
  let armed = false;         // user gesture received → audio allowed
  let loadedSession = -1;    // which tune session the <audio> element holds
  let audioState = "idle";
  let audioError = "";
  let storing = false;
  let lastLogT = 0;
  let lastMcpCalls = 0;
  let hls = null;

  // ── helpers ─────────────────────────────────
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  const hms = (t) => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
  const dur = (s) => `${pad(Math.floor(s / 3600))}:${pad(Math.floor(s / 60) % 60)}:${pad(s % 60)}`;

  async function api(path, body) {
    const r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401) { showLogin(); throw new Error("unauthorized"); }
    if (!r.ok) { toast(j.detail || `Request failed (${r.status})`, true); throw new Error(j.detail); }
    return j;
  }
  let toastTimer;
  function toast(msg, bad = false) {
    const t = $("toast"); t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), 3500);
  }

  // ── audio engine ────────────────────────────
  function report(state, error = "") {
    audioState = state; audioError = error;
    fetch("/api/client", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ client_id: clientId, state, error }) }).catch(() => {});
    renderLeds();
  }
  setInterval(() => report(audioState, audioError), 10000);

  function unload() {
    if (hls) { hls.destroy(); hls = null; }
    audio.pause(); audio.removeAttribute("src"); audio.load();
  }

  function loadHls(cb) {
    if (window.Hls) return cb();
    const s = document.createElement("script");
    s.src = "/static/vendor/hls.min.js";
    s.onload = cb; s.onerror = () => report("error", "could not load bundled hls.js");
    document.head.appendChild(s);
  }

  function startStream(url) {
    unload();
    const isHls = /\.m3u8(\?|$)/i.test(url);
    const go = () => audio.play().catch((e) => { if (e.name === "AbortError") return; /* superseded by a newer tune */ report(e.name === "NotAllowedError" ? "blocked" : "error", e.message || String(e)); });
    if (isHls && !audio.canPlayType("application/vnd.apple.mpegurl")) {
      loadHls(() => { hls = new Hls(); hls.loadSource(url); hls.attachMedia(audio); go(); });
    } else { audio.src = url; go(); }
    report("buffering");
  }

  function syncAudio() {
    if (!S) return;
    audio.volume = S.muted ? 0 : S.volume / 100;
    if (S.output !== "browser") { if (loadedSession !== -1) { unload(); loadedSession = -1; } return; }
    if (S.playing && S.stream_url) {
      if (!armed) { if (audioState !== "blocked") report("blocked"); return; }
      if (loadedSession !== S.session) { loadedSession = S.session; startStream(S.stream_url); }
    } else if (loadedSession !== -1) {
      loadedSession = -1; unload(); report("idle");
    }
  }

  audio.addEventListener("playing", () => report("playing"));
  audio.addEventListener("waiting", () => report("buffering"));
  audio.addEventListener("stalled", () => audioState === "playing" || report("buffering"));
  audio.addEventListener("error", () => {
    if (!audio.getAttribute("src") && !hls) return;
    const codes = { 1: "aborted", 2: "network error", 3: "decode error", 4: "stream format not supported / unreachable" };
    report("error", codes[audio.error?.code] || "playback error");
  });

  function arm() {
    if (armed) return;
    armed = true;
    // unlock audio with a silent play inside the gesture
    audio.muted = true; audio.play().catch(() => {}).finally(() => { audio.muted = false; });
    $("arm-overlay").hidden = true;
    report("idle");
    loadedSession = -1;
    syncAudio();
    toast("Audio output armed — this browser is now the speaker.");
  }

  // ── rendering ───────────────────────────────
  function renderLeds() {
    const set = (id, cls) => { $(id).className = "led " + cls; };
    set("led-pwr", armed ? "on green" : "on blink");
    const a = S?.audio?.state;
    const audible = S?.playing && audioState === "playing";
    set("led-audio", audible ? "on green" : S?.playing && (audioState === "error") ? "on red" : S?.playing ? "on blink" : "");
    const w = $("state-word");
    let word = "STANDBY", cls = "";
    if (S?.playing) {
      if (S.output === "mpv") { word = a === "playing" ? "ON AIR · MPV" : "STARTING"; cls = "live"; }
      else if (!armed) { word = "ARM REQUIRED"; cls = "warn"; }
      else if (audioState === "playing") { word = "ON AIR"; cls = "live"; }
      else if (audioState === "error") { word = "NO CARRIER"; cls = "warn"; }
      else { word = "TUNING…"; }
    }
    w.textContent = word; w.className = "chip state " + cls;
    $("output").textContent = S ? (S.output === "mpv" ? "MPV (SERVER)" : armed ? "THIS BROWSER" : "NOT ARMED") : "—";
  }

  function render() {
    const st = S.station;
    $("station-name").textContent = st ? st.name : "NO SIGNAL";
    $("codec").textContent = st?.codec || (S.stream_meta?.content_type || "").split("/")[1]?.toUpperCase() || "---";
    const br = st?.bitrate || S.stream_meta?.br;
    $("br").textContent = br ? `${br} KBPS` : "--- KBPS";
    $("country").textContent = st?.country || "--";
    $("ch").textContent = S.active_preset ? `CH ${pad(S.active_preset)}` : st ? "CH EX" : "CH --";
    $("genre").textContent = S.stream_meta?.genre || st?.tags?.split(",")[0] || "—";

    const title = S.now_playing || (S.playing ? (st?.tags ? st.tags.split(",").slice(0, 3).join(" · ").toUpperCase() : "LIVE STREAM") : "— AWAITING CARRIER —");
    const tk = $("now-title");
    if (tk.dataset.v !== title) {
      tk.dataset.v = title; tk.textContent = title; tk.classList.remove("scroll");
      requestAnimationFrame(() => { if (tk.scrollWidth > tk.parentElement.clientWidth) tk.classList.add("scroll"); });
    }

    // transport
    $("play-icon").setAttribute("href", S.playing ? "#i-stop" : "#i-play");
    $("play-label").textContent = S.playing ? "STOP" : "PLAY";
    $("btn-play").classList.toggle("lit", S.playing);
    $("btn-arm").classList.toggle("lit", armed);
    $("btn-mute").classList.toggle("lit", S.muted);
    $("btn-mute").classList.toggle("danger", true);
    if (!dragging) setKnob(S.volume);
    $("vol-val").classList.toggle("muted", S.muted);

    // sleep
    const left = S.sleep_at ? Math.max(0, Math.round((S.sleep_at - Date.now() / 1000) / 60)) : null;
    $("sleep-left").textContent = left === null ? "OFF" : `${left} MIN`;
    document.querySelectorAll("#sleep-btns button").forEach((b) => b.classList.toggle("on", left === null ? b.dataset.m === "0" : false));

    // message overlay
    const m = S.message;
    $("vfd-msg").hidden = !m;
    if (m) $("vfd-msg-text").textContent = m.text;

    renderPresets(); renderLog(); renderTracks(); renderLeds(); renderAccess(); renderClients();
    renderLibrary(); renderSchedule(); renderRecording();
    $("ver").textContent = "v" + S.version;
    if (S.mcp.calls !== lastMcpCalls) {
      lastMcpCalls = S.mcp.calls;
      $("mcp-count").textContent = `MCP CALLS ${S.mcp.calls}`;
      if (S.mcp.last) flashMcp(S.mcp.last.tool);
    }
  }

  function renderPresets() {
    const g = $("presets");
    g.classList.toggle("storing", storing);
    g.innerHTML = S.presets.map((p, i) => `
      <button class="preset ${p ? "" : "empty"} ${S.active_preset === i + 1 ? "active" : ""}" data-slot="${i + 1}" title="${p ? esc(p.name) : "Empty slot"}">
        <span class="lamp"></span>
        <span class="num">${pad(i + 1)}</span>
        <span class="nm">${p ? esc(p.name) : "— EMPTY —"}</span>
        <span class="tg">${p ? esc((p.tags || p.country || "").split(",").slice(0, 2).join(" · ")) : ""}</span>
        ${p && S.library ? `<span class="hl ${health(p.id)}" title="${esc(hlTitle(p.id))}"></span>` : ""}
      </button>`).join("");
  }

  function renderLog() {
    const el = $("log");
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    el.innerHTML = S.log.map((l) => `<div class="ln ${l.level} ${l.t > lastLogT && lastLogT ? "fresh" : ""}"><span class="ts">${hms(l.t)}</span><span class="src ${l.src}">${l.src.toUpperCase()}</span><span class="m">${esc(l.msg)}</span></div>`).join("");
    if (S.log.length) lastLogT = S.log[S.log.length - 1].t;
    if (nearBottom) el.scrollTop = el.scrollHeight;
  }

  function renderTracks() {
    $("tracks").innerHTML = S.history.length
      ? S.history.map((h) => `<li><span class="t">${hms(h.t).slice(0, 5)}</span><div><div class="ti">${esc(h.title)}</div><div class="st">${esc(h.station)}</div></div></li>`).join("")
      : `<li class="empty">NO TITLES RECEIVED YET</li>`;
  }


  // ── LIBRARY ─────────────────────────────────
  let libTag = "", favIds = new Set();
  const HL_WORD = { ok: "STREAM OK", slow: "SLOW TO START", dead: "DEAD", checking: "CHECKING…", unknown: "NOT CHECKED YET" };
  const health = (id) => (S.library?.health?.[id]?.state) || "unknown";
  const hlTitle = (id) => { const h = S.library?.health?.[id]; if (!h) return HL_WORD.unknown; return `${HL_WORD[h.state] || h.state}${h.error ? " · " + h.error : ""}${h.latency_ms != null ? " · " + h.latency_ms + " ms" : ""}${h.checked ? " · checked " + hms(h.checked).slice(0, 5) : ""}`; };
  function renderLibrary() {
    const L = S.library; if (!L) return;
    favIds = new Set(L.favorites.map((f) => f.id));
    $("btn-check").textContent = L.checking ? "CHECKING…" : "CHECK ALL";
    $("btn-check").disabled = L.checking;
    const tags = L.tags;
    if (libTag && !tags.includes(libTag)) libTag = "";
    $("lib-tags").innerHTML = tags.map((t) => `<button data-tag="${esc(t)}" class="${t === libTag ? "on" : ""}">#${esc(t.toUpperCase())}</button>`).join("");
    const q = $("lib-q").value.trim().toLowerCase();
    const list = L.favorites.filter((f) => (!libTag || f.fav_tags.includes(libTag)) &&
      (!q || f.name.toLowerCase().includes(q) || (f.tags || "").toLowerCase().includes(q) || f.fav_tags.join(" ").includes(q)));
    const dead = L.favorites.filter((f) => health(f.id) === "dead").length;
    $("lib-hint").textContent = `${L.favorites.length} FAVOURITES` + (dead ? ` · ${dead} DEAD` : "") + (L.auto_repair ? " · AUTO-REPAIR" : "");
    $("lib-list").innerHTML = list.length ? list.map((f) => {
      const h = health(f.id);
      return `<div class="row ${h} ${S.station?.id === f.id && S.playing ? "playing" : ""}" data-id="${esc(f.id)}">
        <span class="hl ${h}" title="${esc(hlTitle(f.id))}"></span>
        <div class="info"><div class="n">${esc(f.name)}</div>
          <div class="d"><span class="tagz">${esc(f.fav_tags.map((t) => "#" + t).join(" "))}</span> ${esc([f.country, f.codec, f.bitrate ? f.bitrate + "k" : "", f.plays ? "▶ " + f.plays : ""].filter(Boolean).join(" · "))}${f.note ? " · " + esc(f.note) : ""}</div></div>
        <div class="acts">
          ${h === "dead" ? `<button class="key xs warn" data-act="repair" title="Find a working stream for this station">REPAIR</button>` : ""}
          <button class="key xs" data-act="tags" title="Edit tags">#</button>
          <button class="key xs" data-act="rm" title="Remove from favourites">✕</button>
          <button class="key xs key-main" data-act="play" title="Play"><svg><use href="#i-play"/></svg></button>
        </div></div>`;
    }).join("") : `<div class="empty">${L.favorites.length ? "NO FAVOURITES MATCH" : "NO FAVOURITES YET — PRESS ★ FAV ON THE DISPLAY OR ON A SEARCH RESULT"}</div>`;
    const fb = $("fav-btn");
    fb.hidden = !S.station;
    const isFav = S.station && favIds.has(S.station.id);
    fb.classList.toggle("on", !!isFav);
    fb.title = isFav ? "In favourites (click to remove)" : "Add the current station to favourites";
    $("sf-stations").innerHTML = [...L.favorites.map((f) => f.name), ...S.presets.filter(Boolean).map((p) => p.name)]
      .filter((v, i, a) => a.indexOf(v) === i).map((n) => `<option value="${esc(n)}">`).join("");
  }
  $("lib-q").addEventListener("input", () => S && renderLibrary());
  $("lib-tags").addEventListener("click", (e) => { const b = e.target.closest("[data-tag]"); if (!b) return; libTag = libTag === b.dataset.tag ? "" : b.dataset.tag; renderLibrary(); });
  $("btn-check").onclick = () => api("/api/health/check", {}).then((j) => {
    const v = Object.values(j.results || {}); const d = v.filter((h) => h.state === "dead").length;
    toast(d ? `${d} of ${v.length} streams are dead — use REPAIR` : `All ${v.length} streams OK`, d > 0);
  }).catch(() => {});
  $("lib-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]"); if (!b) return;
    const id = b.closest(".row").dataset.id;
    const f = S.library.favorites.find((x) => x.id === id); if (!f) return;
    const act = b.dataset.act;
    if (act === "play") { arm(); api("/api/play", { target: id }); }
    else if (act === "rm") { if (confirm(`Remove ${f.name} from favourites?`)) api("/api/favorites/remove", { target: id }); }
    else if (act === "tags") {
      const t = prompt(`Tags for ${f.name} (comma separated):`, f.fav_tags.join(", "));
      if (t !== null) api("/api/favorites/update", { target: id, tags: t });
    } else if (act === "repair") {
      b.textContent = "…"; b.disabled = true;
      const j = await api("/api/health/repair", { target: id }).catch(() => null);
      toast(j?.repaired ? `${f.name} repaired with a new stream` : (j?.hint || "Repair failed"), !j?.repaired);
    }
  });
  $("fav-btn").onclick = () => {
    if (!S.station) return;
    if (favIds.has(S.station.id)) { if (confirm(`Remove ${S.station.name} from favourites?`)) api("/api/favorites/remove", { target: S.station.id }); }
    else api("/api/favorites", { target: S.station.id }).then(() => toast(`★ ${S.station.name} added to favourites`));
  };

  // ── SCHEDULE ────────────────────────────────
  const KIND_ICON = { alarm: "ALARM", show: "SHOW", record: "REC", stop: "STOP" };
  function renderSchedule() {
    const sc = S.schedule; if (!sc) return;
    const w = $("sched-warn"); w.hidden = !sc.warning; w.textContent = sc.warning ? "⚠ " + sc.warning : "";
    $("next-alarm").textContent = sc.next ? `${sc.next.when.split(" ").slice(0, 1)[0].toUpperCase()} ${sc.next.when.split(" ").pop()}` : "—";
    $("next-alarm").title = sc.next ? `${sc.next.kind} · ${sc.next.label || ""} · in ${sc.next.in_min} min` : "";
    $("sched-list").innerHTML = sc.entries.length ? sc.entries.map((e) => `
      <div class="sched ${e.enabled ? "" : "off"}" data-id="${esc(e.id)}">
        <span class="kind ${e.kind}">${KIND_ICON[e.kind]}</span>
        <span class="tm">${esc(e.time)}</span>
        <div class="what"><b>${esc(e.label || e.station || (e.kind === "stop" ? "Stop playback" : "Last station"))}</b>
          <small>${esc([e.days.toUpperCase(), e.label && e.station ? e.station : "", e.minutes ? e.minutes + " MIN" : "", e.volume != null ? "VOL " + e.volume : "", e.fade ? "FADE " + e.fade + "S" : "", e.next ? "NEXT " + e.next.toUpperCase() : "", e.created_by && !["user", "gui"].includes(e.created_by) ? "BY " + e.created_by.toUpperCase() : ""].filter(Boolean).join(" · "))}</small></div>
        <div class="acts">
          <button class="mini-sw ${e.enabled ? "on" : ""}" data-act="toggle" title="${e.enabled ? "Disable" : "Enable"}" aria-pressed="${e.enabled}"></button>
          <button class="key xs" data-act="test" title="Run it now to test">TEST</button>
          <button class="key xs" data-act="rm" title="Delete">✕</button>
        </div>
      </div>`).join("") : `<div class="empty">NOTHING SCHEDULED</div>`;
  }
  $("sched-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-act]"); if (!b) return;
    const id = b.closest(".sched").dataset.id, en = S.schedule.entries.find((x) => x.id === id);
    if (b.dataset.act === "toggle") api("/api/schedule/enable", { id, enabled: !en.enabled }).catch((er) => toast(er.message, true));
    else if (b.dataset.act === "rm") { if (confirm(`Delete this ${en.kind} at ${en.time}?`)) api("/api/schedule/remove", { id }); }
    else if (b.dataset.act === "test") { arm(); api("/api/schedule/test", { id }).then(() => toast(`Testing ${en.kind}…`)).catch((er) => toast(er.message, true)); }
  });
  const kindSel = $("sf-kind");
  const syncForm = () => {
    const k = kindSel.value;
    $("sf-min").placeholder = k === "alarm" ? "STOP AFTER MIN" : k === "stop" ? "—" : "LENGTH MIN";
    $("sf-min").disabled = k === "stop"; $("sf-station").disabled = k === "stop";
    $("sf-station").placeholder = k === "record" ? "STATION (REQUIRED)" : "STATION (BLANK = LAST)";
  };
  kindSel.addEventListener("change", syncForm); syncForm();
  $("sched-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const body = { kind: kindSel.value, time: $("sf-time").value, days: $("sf-days").value,
      station: $("sf-station").value.trim(), minutes: +$("sf-min").value || 0, label: $("sf-label").value.trim() };
    api("/api/schedule", body).then((j) => {
      toast(`${body.kind.toUpperCase()} set · next ${j.entry.next || "—"}`);
      $("sf-label").value = ""; $("sf-min").value = "";
    }).catch((er) => toast(er.message, true));
  });

  // ── RECORDING ───────────────────────────────
  let recFiles = [], recFolder = "", lastRecSig = null;
  const mb = (b) => (b / 1e6).toFixed(b < 1e7 ? 1 : 0) + " MB";
  async function loadRecordings() {
    const j = await api("/api/recordings").catch(() => null);
    if (!j) return;
    recFiles = j.files; recFolder = j.folder; renderRecording();
  }
  function renderRecording() {
    const R = S.recording; if (!R) return;
    const now = Date.now() / 1000;
    R.active.forEach((a) => { a.elapsed_s = Math.max(0, Math.round(now - a.started)); a.remaining_s = Math.max(0, Math.round(a.until - now)); });
    const sig = R.active.map((a) => a.id).join();
    if (sig !== lastRecSig) { lastRecSig = sig; loadRecordings(); }
    const curRec = S.station && R.active.find((a) => a.station === S.station.name);
    $("btn-rec").classList.toggle("lit", R.active.length > 0);
    $("btn-rec").title = R.active.length ? "Stop recording" : "Record the current station (60 min)";
    $("rec-chip").hidden = !R.active.length;
    $("rec-chip").textContent = R.active.length ? `● REC ${dur(R.active[0].elapsed_s).slice(1)}` + (R.active.length > 1 ? ` +${R.active.length - 1}` : "") : "● REC";
    $("rec-folder").textContent = (recFolder || R.dir).toUpperCase();
    $("rec-folder").title = recFolder || R.dir;
    const act = R.active.map((a) => `
      <div class="recf on" data-id="${esc(a.id)}"><span class="live"></span>
        <div><b>${esc(a.station)}</b><small>RECORDING · ${dur(a.elapsed_s)} · ${mb(a.bytes)} · ${a.tracks} TRACKS · ${Math.ceil(a.remaining_s / 60)} MIN LEFT</small></div>
        <div class="acts"><button class="key xs" data-act="stop" title="Stop and save"><svg><use href="#i-stop"/></svg></button></div></div>`).join("");
    const files = recFiles.filter((f) => !f.recording).map((f) => `
      <div class="recf" data-file="${esc(f.file)}"><span class="live"></span>
        <div><b title="${esc(f.file)}">${esc(f.station || f.file)}</b><small>${esc(new Date((f.started || f.modified) * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }).toUpperCase())} · ${f.duration_s ? dur(f.duration_s) + " · " : ""}${mb(f.bytes)}${f.tracks ? " · " + f.tracks + " TRACKS" : ""}</small></div>
        <div class="acts">
          <a class="key xs" href="/api/recordings/file/${encodeURIComponent(f.file)}?download=false" target="_blank" rel="noopener" title="Listen"><svg><use href="#i-play"/></svg></a>
          <a class="key xs" href="/api/recordings/file/${encodeURIComponent(f.file)}" title="Download">⤓</a>
          <button class="key xs" data-act="del" title="Delete">✕</button>
        </div></div>`).join("");
    $("rec-list").innerHTML = act + files || `<div class="empty">NO RECORDINGS YET — PRESS REC ON THE TRANSPORT</div>`;
  }
  $("rec-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-act]"); if (!b) return;
    if (b.dataset.act === "stop") api("/api/record/stop", { id: b.closest(".recf").dataset.id });
    else if (b.dataset.act === "del") {
      const f = b.closest(".recf").dataset.file;
      if (confirm(`Delete ${f}? This removes the file from disk.`)) api("/api/recordings/delete", { id: f }).then(loadRecordings);
    }
  });
  $("btn-rec").onclick = () => {
    if (S?.recording?.active.length) return api("/api/record/stop", {});
    if (!S?.station) return toast("Tune a station first, then press REC.", true);
    api("/api/record/start", { minutes: 60 }).then((j) => toast(`● Recording ${j.recording.station} (60 min max)`)).catch((er) => toast(er.message, true));
  };

  // ── CONNECT panel ───────────────────────────
  let snippets = [], snipSel = "url", reveal = false;
  const copyText = (t) => navigator.clipboard?.writeText(t).then(() => toast("Copied"), () => toast("Copy failed", true));
  async function loadConnect() {
    const j = await api(`/api/connect?reveal=${reveal ? 1 : 0}`).catch(() => null);
    if (!j) return;
    snippets = j.snippets;
    $("snip-reveal").hidden = !j.auth;
    $("snip-reveal").textContent = reveal ? "HIDE TOKEN" : "SHOW TOKEN";
    $("connect-hint").textContent = j.auth ? "TOKEN AUTH ON · ANY MCP CLIENT" : "OPEN PROTOCOL · ANY MCP CLIENT";
    $("snip-tabs").innerHTML = snippets.map((x) => `<button role="tab" data-id="${x.id}" aria-selected="${x.id === snipSel}">${esc(x.title.toUpperCase())}</button>`).join("");
    showSnip();
  }
  function showSnip() {
    const x = snippets.find((v) => v.id === snipSel) || snippets[0];
    if (!x) return;
    $("snip-body").textContent = x.body;
    $("snip-note").textContent = x.note;
    document.querySelectorAll("#snip-tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.id === x.id));
  }
  $("snip-tabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { snipSel = b.dataset.id; showSnip(); } });
  $("snip-copy").onclick = async () => {
    if (!reveal && $("snip-reveal").hidden === false) {  // copy the real token, not the masked one
      const j = await api("/api/connect?reveal=1").catch(() => null);
      const x = j?.snippets.find((v) => v.id === snipSel); if (x) return copyText(x.body);
    }
    copyText($("snip-body").textContent);
  };
  $("snip-reveal").onclick = () => { reveal = !reveal; loadConnect(); };

  function loadTools() {
    api("/api/tools").then((tools) => {
      $("tool-profile").textContent = `${tools.length} · ${S?.mcp?.profile?.toUpperCase() || ""}`;
      $("tools").innerHTML = tools.map((t) => `<div class="tool" data-tool="${esc(t.name)}"><span class="rw ${t.read_only ? "" : "w"}">${t.read_only ? "READ" : "WRITE"}</span><b>${esc(t.name)}()</b><small title="${esc(t.description)}">${esc(t.description)}</small></div>`).join("");
    }).catch(() => {});
  }
  function flashMcp(tool) {
    const led = $("led-mcp"); led.classList.add("flash"); setTimeout(() => led.classList.remove("flash"), 600);
    const el = document.querySelector(`.tool[data-tool="${CSS.escape(tool)}"]`);
    if (el) { el.classList.add("hit"); setTimeout(() => el.classList.remove("hit"), 2500); }
  }
  const ago = (t) => { const d = Math.max(0, Date.now() / 1000 - t); return d < 60 ? `${Math.round(d)}s ago` : d < 3600 ? `${Math.round(d / 60)}m ago` : `${Math.round(d / 3600)}h ago`; };
  function renderClients() {
    const cs = S.mcp.clients || [];
    $("clients").innerHTML = cs.length ? cs.map((c) => `
      <div class="client ${Date.now() / 1000 - c.last < 120 ? "live" : ""}"><i></i>
        <div><b>${esc(c.name)}${c.version ? ` <small>${esc(c.version)}</small>` : ""}</b><br><small>${esc(c.transport)} · last: ${esc(c.last_tool || "")}()</small></div>
        <div class="meta">${c.calls} call${c.calls === 1 ? "" : "s"}<br>${ago(c.last)}</div>
      </div>`).join("") : `<div class="empty">NO MCP CLIENT HAS CALLED IN YET</div>`;
  }

  // ── LLM ACCESS panel ────────────────────────
  let capDragging = false, capTimer;
  const setPerms = (changes) => api("/api/permissions", changes).catch(() => {});
  function renderAccess() {
    const p = S.permissions; if (!p) return;
    const m = $("perm-master");
    m.classList.toggle("off", !p.enabled);
    m.setAttribute("aria-pressed", p.enabled);
    $("master-word").textContent = p.enabled ? "MCP LINK ENABLED" : "MCP KILL SWITCH ON";
    $("master-sub").textContent = p.enabled ? "Assistants can see and control the radio within the limits below"
                                            : "All AI access blocked: assistants can't see or control the radio";
    $("master-act").textContent = p.enabled ? "KILL" : "RESTORE";
    $("perm-grid").classList.toggle("locked", !p.enabled);
    document.querySelectorAll("#perm-grid input").forEach((i) => { i.checked = !!p[i.dataset.perm]; });
    if (!capDragging) $("perm-cap").value = p.max_volume;
    $("perm-cap-val").textContent = pad(capDragging ? +$("perm-cap").value : p.max_volume, 3);
    const recent = S.mcp.last && Date.now() / 1000 - S.mcp.last.t < 90;
    const led = $("led-mcp");
    if (!led.classList.contains("flash")) led.className = "led" + (!p.enabled ? " on red" : recent ? " on green" : "");
  }
  $("perm-master").onclick = () => {
    const on = !S.permissions.enabled;
    if (!on && !confirm("Engage the kill switch? Connected assistants will lose all access to the radio until you restore it.")) return;
    setPerms({ enabled: on });
  };
  $("perm-grid").addEventListener("change", (e) => { const i = e.target; if (i.dataset.perm) setPerms({ [i.dataset.perm]: i.checked }); });
  const cap = $("perm-cap");
  cap.addEventListener("input", () => { capDragging = true; $("perm-cap-val").textContent = pad(+cap.value, 3); clearTimeout(capTimer); capTimer = setTimeout(() => setPerms({ max_volume: +cap.value }), 200); });
  cap.addEventListener("change", () => { capDragging = false; setPerms({ max_volume: +cap.value }); });

  // ── login (LAN mode with token) ─────────────
  function showLogin() { $("login").hidden = false; setTimeout(() => $("login-token").focus(), 50); }
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: $("login-token").value }) });
    if (r.ok) location.reload(); else { $("login-err").textContent = "Wrong token."; $("login-token").select(); }
  });

  // ── knob ────────────────────────────────────
  const ticks = $("ticks");
  const NT = 31;
  for (let i = 0; i < NT; i++) {
    const a = -135 + (270 * i) / (NT - 1);
    const t = document.createElement("i");
    t.style.transform = `rotate(${a + 180}deg) translateY(56px)`;
    ticks.appendChild(t);
  }
  let dragging = false, volLocal = 70, volTimer;
  function setKnob(v) {
    volLocal = v;
    $("knob").style.transform = `rotate(${-135 + 2.7 * v}deg)`;
    $("knob").setAttribute("aria-valuenow", v);
    $("vol-val").textContent = pad(v, 3);
    $("vol-bar").style.width = v + "%";
    [...ticks.children].forEach((t, i) => t.classList.toggle("on", i <= Math.round((v / 100) * (NT - 1)) && v > 0));
  }
  function changeVol(v) {
    v = Math.max(0, Math.min(100, Math.round(v)));
    if (v === volLocal) return;
    setKnob(v);
    audio.volume = S?.muted ? 0 : v / 100;
    clearTimeout(volTimer);
    volTimer = setTimeout(() => api("/api/volume", { level: v }).catch(() => {}), 120);
  }
  const knob = $("knob");
  let startY = 0, startV = 0;
  knob.addEventListener("pointerdown", (e) => { dragging = true; startY = e.clientY; startV = volLocal; knob.setPointerCapture(e.pointerId); });
  knob.addEventListener("pointermove", (e) => { if (dragging) changeVol(startV + (startY - e.clientY) * 0.6); });
  knob.addEventListener("pointerup", () => { dragging = false; });
  knob.addEventListener("pointercancel", () => { dragging = false; });
  knob.addEventListener("wheel", (e) => { e.preventDefault(); changeVol(volLocal + (e.deltaY < 0 ? 2 : -2)); }, { passive: false });
  knob.addEventListener("keydown", (e) => {
    const d = { ArrowUp: 2, ArrowRight: 2, ArrowDown: -2, ArrowLeft: -2, PageUp: 10, PageDown: -10 }[e.key];
    if (d) { e.preventDefault(); changeVol(volLocal + d); }
  });

  // ── buttons ─────────────────────────────────
  $("arm-big").onclick = arm;
  $("btn-arm").onclick = arm;
  $("btn-play").onclick = () => { arm(); S?.playing ? api("/api/stop", {}) : api("/api/resume", {}).catch(() => api("/api/play", { target: "1" })); };
  $("btn-prev").onclick = () => { arm(); api("/api/step", { direction: -1 }); };
  $("btn-next").onclick = () => { arm(); api("/api/step", { direction: 1 }); };
  $("btn-mute").onclick = () => api("/api/mute", { muted: !S?.muted });
  $("btn-store").onclick = () => {
    storing = !storing;
    $("btn-store").classList.toggle("lit", storing);
    $("preset-hint").textContent = storing ? "SELECT A SLOT TO STORE THE CURRENT STATION" : "CLICK TO TUNE · STORE THEN SLOT TO SAVE · RIGHT-CLICK TO CLEAR";
    if (S) renderPresets();
  };
  $("presets").addEventListener("click", (e) => {
    const b = e.target.closest(".preset"); if (!b) return;
    const slot = +b.dataset.slot;
    if (storing) { api("/api/preset/save", { slot }).then(() => toast(`Stored to P${pad(slot)}`)); $("btn-store").click(); return; }
    if (!S.presets[slot - 1]) return toast(`P${pad(slot)} is empty — tune a station, press STORE, then this slot.`);
    arm(); api("/api/play", { target: String(slot) });
  });
  $("presets").addEventListener("contextmenu", (e) => {
    const b = e.target.closest(".preset"); if (!b) return;
    e.preventDefault();
    const slot = +b.dataset.slot;
    if (S.presets[slot - 1] && confirm(`Clear preset ${slot}?`)) api("/api/preset/clear", { slot });
  });
  $("sleep-btns").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) api("/api/sleep", { minutes: +b.dataset.m }); });
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input")) return;
    if (e.key === " ") { e.preventDefault(); $("btn-play").click(); }
    else if (/^[1-8]$/.test(e.key)) { arm(); api("/api/play", { target: e.key }).catch(() => {}); }
    else if (e.key === "m") $("btn-mute").click();
  });

  // ── search ──────────────────────────────────
  let lastResults = [];
  $("search-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = $("q").value.trim(), tag = $("tag").value.trim(), country = $("cc").value.trim();
    if (/^https?:\/\//i.test(q)) { arm(); api("/api/play", { target: q }); return; }
    if (!q && !tag && !country) return;
    const box = $("results");
    box.innerHTML = `<div class="empty">SCANNING…</div>`;
    const p = new URLSearchParams({ q, tag, country, limit: 30 });
    const j = await api("/api/search?" + p).catch(() => ({ ok: false, error: "request failed", stations: [] }));
    lastResults = j.stations || [];
    box.innerHTML = (j.ok ? "" : `<div class="err">⚠ ${esc(j.error)}${lastResults.length ? " — showing local matches" : ""}</div>`) +
      (lastResults.length ? lastResults.map((s, i) => `
        <div class="row">
          ${s.favicon ? `<img src="${esc(s.favicon)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.outerHTML='<div class=fav>${esc((s.name || "?")[0])}</div>'">` : `<div class="fav">${esc((s.name || "?")[0])}</div>`}
          <div class="info"><div class="n">${esc(s.name)}</div><div class="d">${esc([s.country, s.codec, s.bitrate ? s.bitrate + "k" : "", s.tags].filter(Boolean).join(" · "))}</div></div>
          <div class="acts">
            <button class="key small" data-fav="${i}" title="Add to favourites"><svg width="14" height="14"><use href="#i-star"/></svg></button>
            <select data-i="${i}" aria-label="Store to preset"><option value="">STORE…</option>${[1, 2, 3, 4, 5, 6, 7, 8].map((n) => `<option value="${n}">P${pad(n)}</option>`).join("")}</select>
            <button class="key small key-main" data-play="${i}"><svg width="14" height="14"><use href="#i-play"/></svg></button>
          </div>
        </div>`).join("") : (j.ok ? `<div class="empty">NO STATIONS FOUND</div>` : ""));
  });
  $("results").addEventListener("click", (e) => {
    const fv = e.target.closest("[data-fav]");
    if (fv) { const st = lastResults[+fv.dataset.fav]; api("/api/favorites", { target: st.id }).then(() => toast(`★ ${st.name} added to favourites`)); return; }
    const b = e.target.closest("[data-play]"); if (!b) return;
    arm(); api("/api/play", { target: lastResults[+b.dataset.play].id });
  });
  $("results").addEventListener("change", (e) => {
    const s = e.target.closest("select"); if (!s || !s.value) return;
    const st = lastResults[+s.dataset.i];
    api("/api/preset/save", { slot: +s.value, target: st.id }).then(() => toast(`Stored ${st.name} to P${pad(+s.value)}`));
    s.value = "";
  });

  // ── spectrum (procedural; most radio streams block real analysis via CORS) ──
  const cv = $("spectrum"), cx = cv.getContext("2d");
  const N = 48, lv = new Float32Array(N), pk = new Float32Array(N);
  let seed = 1;
  function frame(ts) {
    const w = cv.clientWidth, h = cv.clientHeight, dpr = devicePixelRatio || 1;
    if (cv.width !== w * dpr || cv.height !== h * dpr) { cv.width = w * dpr; cv.height = h * dpr; }
    cx.setTransform(dpr, 0, 0, dpr, 0, 0);
    cx.clearRect(0, 0, w, h);
    const live = S?.playing && (audioState === "playing" || S?.output === "mpv") && !S?.muted;
    const vol = (S?.volume ?? 70) / 100;
    const bw = w / N, seg = 4, gap = 2, rows = Math.floor(h / (seg + gap));
    const t = ts / 1000;
    for (let i = 0; i < N; i++) {
      let target = 0;
      if (live) {
        const f = i / N;
        const shape = Math.pow(1 - f, 0.7) * 0.9 + 0.1;
        const beat = Math.max(0, Math.sin(t * 7.3)) ** 6 * (f < 0.25 ? 0.5 : 0.1);
        seed = (seed * 16807) % 2147483647;
        const noise = (seed / 2147483647) * 0.45;
        target = Math.min(1, (shape * (0.45 + 0.25 * Math.sin(t * 1.7 + i * 0.4)) + noise * shape + beat) * (0.5 + vol * 0.6));
      }
      lv[i] += (target - lv[i]) * (target > lv[i] ? 0.5 : 0.12);
      pk[i] = Math.max(lv[i], pk[i] - 0.008);
      const on = Math.round(lv[i] * rows);
      for (let r = 0; r < rows; r++) {
        const y = h - (r + 1) * (seg + gap);
        const hot = r / rows > 0.82;
        cx.fillStyle = r < on ? (hot ? "#ff6a3d" : "#ffb000") : "rgba(255,176,0,0.07)";
        cx.fillRect(i * bw + 1, y, bw - 2, seg);
      }
      const py = h - Math.round(pk[i] * rows) * (seg + gap);
      if (pk[i] > 0.02) { cx.fillStyle = "#ffd166"; cx.fillRect(i * bw + 1, py, bw - 2, 2); }
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // ── clock ───────────────────────────────────
  setInterval(() => {
    const d = new Date();
    $("clock").textContent = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    if (S) {
      S.uptime += 1;
      $("uptime").textContent = "UPTIME " + dur(S.uptime);
      if (S.message && S.message.until < Date.now() / 1000) { S.message = null; $("vfd-msg").hidden = true; }
      if (S.recording?.active.length) renderRecording();
    }
  }, 1000);

  // ── live link ───────────────────────────────
  function connect() {
    const es = new EventSource("/api/events");
    es.onopen = () => $("led-link").className = "led on green";
    es.onmessage = (e) => { S = JSON.parse(e.data); render(); syncAudio(); };
    es.onerror = () => { $("led-link").className = "led on red blink"; };
  }
  let booted = false;
  fetch("/api/state").then((r) => {
    if (r.status === 401) return showLogin();
    connect(); report("idle"); loadConnect(); loadTools(); booted = true;
  }).catch(() => { connect(); });
  setInterval(() => { if (booted && S) renderClients(); }, 5000);
})();
