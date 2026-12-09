const state = {
  mode: "sync",
  preflight: null,
  syncChats: [],
  selectedJids: new Set(),
  activeArchive: "",
  archiveInfo: null,
  activeChatJid: null,
  contactsByJid: new Map(),
  messages: [],
  hasOlder: false,
  hasNewer: false,
  loadingPage: false,
  activeDrawer: null, // "search" | "info" | null
  perspectiveFlipped: false,
  chatMonths: [],
  calYm: "",
  calMinYm: "",
  calMaxYm: "",
  calMinDate: "",
  calMaxDate: "",
  searchType: "",
  searchHits: [],
  searchTotal: 0,
  searchOffset: 0,
  searchLoading: false,
  searchIndex: -1,
  infoTab: "media",
  infoOffset: 0,
  infoTotal: 0,
  infoLoading: false,
  infoLbItems: [],
  lightboxItems: [],
  lightboxIndex: -1,
  modalAction: null,
};

let activeAudio = null;
let activePlayBtn = null;

const $ = (id) => document.getElementById(id);

const AVATAR_COLORS = [
  "#00a884", "#027eb5", "#8e5ea2", "#c87d32", "#b84a62", "#3a8f6c", "#4b7bec", "#a85c3a",
];

function avatarColor(seed) {
  let h = 0;
  const s = String(seed || "?");
  for (let i = 0; i < s.length; i += 1) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  return AVATAR_COLORS[h % AVATAR_COLORS.length];
}

function avatarInitials(name) {
  const cleaned = String(name || "?").replace(/^\+/, "").trim();
  if (!cleaned) return "?";
  const parts = cleaned.split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return cleaned.slice(0, 2).toUpperCase();
}

function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
}

function fmtDate(tsMs) {
  if (!tsMs) return "-";
  const d = new Date(tsMs);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function fmtDayLabel(tsMs) {
  if (!tsMs) return "";
  return new Date(tsMs).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function fmtDateTime(tsMs) {
  if (!tsMs) return "-";
  return `${fmtDate(tsMs)} ${fmtTime(tsMs)}`;
}

function fmtTime(tsMs) {
  if (!tsMs) return "";
  return new Date(tsMs).toTimeString().slice(0, 5);
}

function fmtDuration(ms) {
  if (!ms || ms <= 0) return "0:00";
  const totalSec = Math.round(ms / 1000);
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

function showError(msg) {
  $("bannerErrorText").textContent = msg;
  $("bannerError").classList.remove("hidden");
}

function clearError() {
  $("bannerError").classList.add("hidden");
}

function appendLog(line) {
  const out = $("logOutput");
  const stamp = new Date().toTimeString().slice(0, 8);
  out.textContent += `[${stamp}] ${line}\n`;
  out.scrollTop = out.scrollHeight;
}

function setProgress(label, pct) {
  $("jobProgressLabel").textContent = label;
  $("jobProgressBar").style.width = `${Math.max(0, Math.min(100, pct))}%`;
}

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(body.detail || `Request failed (${res.status})`);
  }
  return body;
}

function fmtEta(sec) {
  if (!sec || sec <= 0) return "";
  if (sec < 60) return `~${sec}s left`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return `~${m}m ${s}s left`;
  const h = Math.floor(m / 60);
  return `~${h}h ${m % 60}m left`;
}

function handleJobEvent(evType, data) {
  if (evType === "log") {
    appendLog(data.message || "");
  } else if (evType === "progress") {
    const pct = data.total ? Math.round((data.current / data.total) * 100) : 0;
    const rateTxt = data.rate ? ` · ${data.rate}/s` : "";
    const etaTxt = data.eta_sec ? ` · ${fmtEta(data.eta_sec)}` : "";
    setProgress(
      `${data.phase}: ${data.current.toLocaleString()}/${data.total.toLocaleString()} (${pct}%)${rateTxt}${etaTxt} ${data.detail || ""}`,
      pct
    );
  }
}

function watchJob(jobId) {
  // Resilient job watcher: uses SSE and automatically falls back to polling /api/jobs/{id}
  // if the screen sleeps or the browser suspends the tab, never losing an active job.
  return new Promise((resolve, reject) => {
    $("logDrawer").classList.remove("collapsed");
    $("btnOpenSyncedArchive").classList.add("hidden");

    let nextIdx = 0;
    let settled = false;
    let es = null;
    let pollTimer = null;

    function finishOk(data) {
      if (settled) return;
      settled = true;
      if (es) es.close();
      if (pollTimer) clearTimeout(pollTimer);
      setProgress("Done", 100);
      resolve(data);
    }

    function finishErr(msg) {
      if (settled) return;
      settled = true;
      if (es) es.close();
      if (pollTimer) clearTimeout(pollTimer);
      appendLog(`ERROR: ${msg}`);
      setProgress("Error", 0);
      reject(new Error(msg));
    }

    async function pollOnce() {
      if (settled) return;
      try {
        const snap = await apiJson(
          `/api/jobs/${encodeURIComponent(jobId)}?after=${nextIdx}`
        );
        for (const item of snap.events || []) {
          handleJobEvent(item.event, item.data);
        }
        nextIdx = snap.next_index ?? nextIdx;
        if (snap.status === "done") {
          finishOk(snap.result || {});
          return;
        }
        if (snap.status === "error") {
          finishErr(snap.error || "Job failed");
          return;
        }
        // Re-open SSE now that the server is reachable again.
        connectSse();
      } catch {
        // Keep retrying quietly while machine wakes up.
        pollTimer = setTimeout(pollOnce, 2000);
      }
    }

    function connectSse() {
      if (settled) return;
      es = new EventSource(
        `/api/jobs/${encodeURIComponent(jobId)}/events?after=${nextIdx}`
      );

      es.addEventListener("log", (ev) => {
        if (ev.lastEventId) nextIdx = Math.max(nextIdx, Number(ev.lastEventId));
        else nextIdx += 1;
        handleJobEvent("log", JSON.parse(ev.data));
      });

      es.addEventListener("progress", (ev) => {
        if (ev.lastEventId) nextIdx = Math.max(nextIdx, Number(ev.lastEventId));
        else nextIdx += 1;
        handleJobEvent("progress", JSON.parse(ev.data));
      });

      es.addEventListener("done", (ev) => {
        finishOk(JSON.parse(ev.data));
      });

      es.addEventListener("error", (ev) => {
        if (es) es.close();
        if (ev.data) {
          const data = JSON.parse(ev.data);
          finishErr(data.message || "Job failed");
          return;
        }
        if (!settled) {
          setProgress("Reconnecting to running job...", 0);
          pollTimer = setTimeout(pollOnce, 1500);
        }
      });
    }

    connectSse();
  });
}

function setMode(mode) {
  state.mode = mode;
  try {
    sessionStorage.setItem("wa_vault_mode", mode);
  } catch {}
  const isSync = mode === "sync";
  $("syncView").classList.toggle("hidden", !isSync);
  $("readerView").classList.toggle("hidden", isSync);
  $("tabSync").classList.toggle("active", isSync);
  $("tabReader").classList.toggle("active", !isSync);
  $("tabSync").setAttribute("aria-selected", String(isSync));
  $("tabReader").setAttribute("aria-selected", String(!isSync));
}

async function refreshPreflight() {
  clearError();
  try {
    const data = await apiJson("/api/preflight");
    state.preflight = data;
    renderPreflight(data);

    if (!state.activeArchive) {
      let savedArch = null;
      let savedMode = null;
      try {
        savedArch = sessionStorage.getItem("wa_vault_archive");
        savedMode = sessionStorage.getItem("wa_vault_mode");
      } catch {}

      const available = data.archives || [];
      const pick =
        data.initial_archive ||
        (savedArch && available.some((a) => a.path === savedArch) ? savedArch : null) ||
        (available.length
          ? [...available].sort((a, b) => (b.size || 0) - (a.size || 0))[0].path
          : null);

      if (pick && !(data.active_jobs && data.active_jobs.some((j) => j.kind === "compact"))) {
        await selectArchive(pick);
        if (data.initial_archive || savedMode === "reader") {
          setMode("reader");
        }
      }
    }
    if (data.active_jobs && data.active_jobs.length && !state.reattachedJob) {
      state.reattachedJob = data.active_jobs[0].job_id;
      appendLog(`Reattached to running job (${data.active_jobs[0].kind})...`);
      watchJob(state.reattachedJob)
        .then(async (res) => {
          state.reattachedJob = null;
          await refreshPreflight();
          if (res && res.archive) {
            await selectArchive(res.archive);
            $("btnOpenSyncedArchive").classList.remove("hidden");
          }
        })
        .catch((err) => {
          state.reattachedJob = null;
          showError(err.message);
        });
    }
  } catch (err) {
    showError(err.message);
  }
}

function renderPreflight(data) {
  const pill = $("adbStatus");
  const text = $("adbStatusText");
  pill.classList.remove("ok", "warn");
  $("btnInstallAdb").classList.toggle("hidden", Boolean(data.adb_available));

  const step1Badge = $("step1Badge");
  const step1Card = $("stepCard1");
  if (data.pulled_db) {
    step1Badge.textContent = `Ready (${fmtBytes(data.pulled_db_size)})`;
    step1Badge.classList.add("ok");
    step1Card.classList.add("done");
    $("btnPullDbText").textContent = "Re-pull from Phone";
  } else {
    step1Badge.textContent = "Step 1";
    step1Badge.classList.remove("ok");
    step1Card.classList.remove("done");
    $("btnPullDbText").textContent = "Pull from Phone";
  }

  const step2Badge = $("step2Badge");
  const step2Card = $("stepCard2");
  if (data.decrypted_ready || state.syncChats.length) {
    step2Badge.textContent = state.syncChats.length ? `${state.syncChats.length} chats` : "Unlocked";
    step2Badge.classList.add("ok");
    step2Card.classList.add("done");
  } else {
    step2Badge.textContent = "Locked";
    step2Badge.classList.remove("ok");
    step2Card.classList.remove("done");
  }

  if (!data.adb_available) {
    text.textContent = "ADB not installed";
    pill.classList.add("warn");
  } else if (!data.devices.length) {
    text.textContent = "ADB: no device";
  } else {
    const auth = data.devices.find((d) => d.state === "device");
    if (auth) {
      pill.classList.add("ok");
      text.textContent = `ADB: ${auth.model || auth.serial}`;
    } else {
      pill.classList.add("warn");
      text.textContent = `ADB: ${data.devices[0].state}`;
    }
  }

  const hasFfmpeg = Boolean(data.ffmpeg_available && data.video_encoder);
  $("btnInstallFfmpeg").classList.toggle("hidden", hasFfmpeg);
  $("checkCompactVideos").disabled = !hasFfmpeg;
  $("inputCompactMinMb").disabled = !hasFfmpeg;
  $("btnCompactArchive").disabled = !hasFfmpeg;
  $("btnInfoCompact").disabled = !hasFfmpeg;
  $("compactLabel").title = hasFfmpeg
    ? `Re-encode videos above threshold (${data.video_encoder})`
    : "Click Install FFmpeg to enable fast video/photo compaction";
  $("btnCompactArchive").title = hasFfmpeg
    ? `Compact Archive (${data.video_encoder})`
    : "Install FFmpeg first to compact archive";

  const select = $("archiveSelect");
  const current = state.activeArchive;
  select.innerHTML = '<option value="">No archive selected</option>';
  for (const arch of data.archives) {
    const opt = document.createElement("option");
    opt.value = arch.path;
    opt.textContent = `${arch.name} (${fmtBytes(arch.size)})`;
    select.appendChild(opt);
  }
  if (current) select.value = current;
}

async function handleInstallAdb() {
  clearError();
  setProgress("Downloading Platform Tools...", 5);
  $("btnInstallAdb").disabled = true;
  try {
    const { job_id } = await apiJson("/api/tools/install-adb", { method: "POST" });
    const res = await watchJob(job_id);
    appendLog(`ADB ready: ${res.adb_path}`);
    await refreshPreflight();
  } catch (err) {
    showError(err.message);
  } finally {
    $("btnInstallAdb").disabled = false;
  }
}

async function handleInstallFfmpeg() {
  clearError();
  setProgress("Downloading FFmpeg...", 5);
  $("btnInstallFfmpeg").disabled = true;
  try {
    const { job_id } = await apiJson("/api/tools/install-ffmpeg", { method: "POST" });
    const res = await watchJob(job_id);
    appendLog(`FFmpeg ready: ${res.ffmpeg_path} (${res.video_encoder || "cpu"})`);
    await refreshPreflight();
  } catch (err) {
    showError(err.message);
  } finally {
    $("btnInstallFfmpeg").disabled = false;
  }
}

// ==================== SYNC MODE ====================

async function handlePullDb() {
  clearError();
  setProgress("Pulling DB...", 10);
  try {
    const { job_id } = await apiJson("/api/sync/pull-db", {
      method: "POST",
      body: JSON.stringify({}),
    });
    const res = await watchJob(job_id);
    $("inputSourcePath").value = res.path;
    appendLog(`Ready to inspect: ${res.path}`);
    await refreshPreflight();
  } catch (err) {
    showError(err.message);
  }
}

async function handleInspectDb() {
  clearError();
  const source_path = $("inputSourcePath").value.trim() || null;
  const hex_key = $("inputHexKey").value.trim() || null;
  try {
    appendLog("Inspecting database...");
    const data = await apiJson("/api/sync/inspect", {
      method: "POST",
      body: JSON.stringify({ source_path, hex_key }),
    });
    $("inputHexKey").value = "";
    state.syncChats = data.chats;
    state.selectedJids.clear();
    renderSyncChats();
    if (state.preflight) renderPreflight({ ...state.preflight, decrypted_ready: true });
    appendLog(`Loaded ${data.chat_count} conversations.`);
  } catch (err) {
    showError(err.message);
  }
}

async function handleCleanupTemp() {
  clearError();
  try {
    await apiJson("/api/sync/cleanup", { method: "POST" });
    appendLog("Cleaned transient decrypted msgstore.db.");
  } catch (err) {
    showError(err.message);
  }
}

function renderSyncChats() {
  const filter = $("syncChatFilter").value.trim().toLowerCase();
  const tbody = $("syncChatRows");
  const visible = state.syncChats.filter((c) => {
    if (!filter) return true;
    return `${c.title} ${c.jid} ${c.phone}`.toLowerCase().includes(filter);
  });

  $("syncChatCount").textContent = `${visible.length} of ${state.syncChats.length} chats`;
  $("btnSyncSelected").disabled = state.selectedJids.size === 0;

  if (!visible.length) {
    tbody.innerHTML = '<tr class="empty-row"><td colspan="7">No matching conversations.</td></tr>';
    return;
  }

  tbody.innerHTML = "";
  for (const chat of visible) {
    const tr = document.createElement("tr");

    const tdCheck = document.createElement("td");
    tdCheck.className = "col-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.selectedJids.has(chat.jid);
    cb.onchange = () => {
      if (cb.checked) state.selectedJids.add(chat.jid);
      else state.selectedJids.delete(chat.jid);
      $("btnSyncSelected").disabled = state.selectedJids.size === 0;
      if (state.selectedJids.size === 1) {
        const only = state.syncChats.find((x) => x.jid === [...state.selectedJids][0]);
        if (only) $("inputArchiveName").value = only.suggested_archive;
      }
    };
    tdCheck.appendChild(cb);

    const tdTitle = document.createElement("td");
    tdTitle.textContent = chat.title + (chat.is_group ? " [group]" : "");

    const tdJid = document.createElement("td");
    tdJid.className = "mono muted";
    tdJid.textContent = chat.phone || chat.jid;
    tdJid.title = chat.jid;

    const tdMsgs = document.createElement("td");
    tdMsgs.className = "num mono";
    tdMsgs.textContent = chat.message_count.toLocaleString();

    const tdDates = document.createElement("td");
    tdDates.className = "mono muted";
    tdDates.textContent = `${fmtDate(chat.first_ts_ms)} .. ${fmtDate(chat.last_ts_ms)}`;

    const tdMedia = document.createElement("td");
    tdMedia.className = "num mono";
    tdMedia.textContent = `${chat.media_count} (${fmtBytes(chat.media_bytes)})`;

    const tdAct = document.createElement("td");
    const btn = document.createElement("button");
    btn.className = "btn btn-sm btn-primary";
    btn.textContent = "Archive";
    btn.onclick = () => {
      $("inputArchiveName").value = chat.suggested_archive;
      runSync([chat.jid], chat.suggested_archive);
    };
    tdAct.appendChild(btn);

    tr.append(tdCheck, tdTitle, tdJid, tdMsgs, tdDates, tdMedia, tdAct);
    tbody.appendChild(tr);
  }
}

async function runSync(jids, fallbackArchiveName = null) {
  clearError();
  const archive_name = $("inputArchiveName").value.trim() || fallbackArchiveName || "whatsapp.waarchive";
  const local_media_dir = $("inputLocalMediaDir").value.trim() || null;
  const compact_videos = $("checkCompactVideos").checked;
  const compact_min_mb = Number($("inputCompactMinMb").value) || 5;

  setProgress("Starting sync...", 5);
  try {
    const { job_id } = await apiJson("/api/sync/run", {
      method: "POST",
      body: JSON.stringify({
        chat_jids: jids,
        archive_name,
        local_media_dir,
        compact_videos,
        compact_min_mb,
      }),
    });
    const result = await watchJob(job_id);
    appendLog(`Archive written: ${result.archive} (${fmtBytes(result.archive_size)})`);
    await refreshPreflight();
    await selectArchive(result.archive);
    $("btnOpenSyncedArchive").classList.remove("hidden");
    if (result.missing_media_count > 0) {
      await loadSyncAudit(result.archive);
    }
  } catch (err) {
    showError(err.message);
  }
}

async function loadSyncAudit(archivePath) {
  const target = archivePath || state.activeArchive;
  if (!target) {
    showError("Select an archive first to audit missing media.");
    return;
  }
  const data = await apiJson(`/api/archive/audit?archive=${encodeURIComponent(target)}`);
  $("syncAuditSection").classList.remove("hidden");
  $("syncAuditCount").textContent = `${data.count} missing`;
  const tbody = $("syncAuditRows");
  if (!data.items.length) {
    tbody.innerHTML = '<tr class="empty-row"><td colspan="5">No missing media recorded in this archive.</td></tr>';
    return;
  }
  tbody.innerHTML = "";
  for (const item of data.items) {
    const tr = document.createElement("tr");
    tr.innerHTML = '<td class="mono muted"></td><td></td><td class="mono"></td><td></td><td class="mono muted"></td>';
    const cells = tr.querySelectorAll("td");
    cells[0].textContent = fmtDateTime(item.timestamp_ms);
    cells[1].textContent = item.chat_title || item.chat_jid;
    cells[2].textContent = item.message_type;
    cells[3].textContent = item.media_caption || "-";
    cells[4].textContent = item.missing_media_path;
    tbody.appendChild(tr);
  }
}

// ==================== WHATSAPP WEB READER MODE ====================

function setRightDrawer(name) {
  state.activeDrawer = state.activeDrawer === name ? null : name;
  const isSearch = state.activeDrawer === "search";
  const isInfo = state.activeDrawer === "info";
  $("searchDrawer").classList.toggle("hidden", !isSearch);
  $("infoDrawer").classList.toggle("hidden", !isInfo);
  $("btnToggleSearchDrawer").classList.toggle("active", isSearch);
  $("btnToggleInfoDrawer").classList.toggle("active", isInfo);

  if (isSearch) {
    $("inputSearch").focus();
  } else if (isInfo) {
    loadInfoDrawer();
  }
}

async function selectArchive(archivePath) {
  if (!archivePath) return;
  clearError();
  try {
    const info = await apiJson(`/api/archive/info?archive=${encodeURIComponent(archivePath)}`);
    state.activeArchive = info.path;
    try {
      sessionStorage.setItem("wa_vault_archive", info.path);
    } catch {}
    state.archiveInfo = info;
    $("archiveSelect").value = info.path;
    state.contactsByJid = new Map(info.contacts.map((c) => [c.jid, c]));
    $("readerArchiveName").textContent = info.filename;
    $("readerArchiveSize").textContent = `${fmtBytes(info.file_size)} · ${info.unique_media_blobs.toLocaleString()} media`;
    renderReaderChats();
    renderContactsEditor();

    if (info.chats.length) {
      const keep = info.chats.find((c) => c.jid === state.activeChatJid);
      await selectReaderChat(keep ? keep.jid : info.chats[0].jid);
    } else {
      state.activeChatJid = null;
      $("timelineMessages").innerHTML = '<div class="wa-empty-note">Archive contains no chats.</div>';
    }
  } catch (err) {
    showError(err.message);
  }
}

function renderReaderChats() {
  const list = $("readerChatList");
  const filter = $("readerChatFilter").value.trim().toLowerCase();
  const chats = (state.archiveInfo?.chats || []).filter((c) => {
    if (!filter) return true;
    return `${c.title} ${c.jid}`.toLowerCase().includes(filter);
  });

  if (!chats.length) {
    list.innerHTML = '<div class="wa-empty-note">No matching chats.</div>';
    return;
  }
  list.innerHTML = "";
  for (const chat of chats) {
    const row = document.createElement("div");
    row.className = "wa-chat-row" + (chat.jid === state.activeChatJid ? " active" : "");

    const av = document.createElement("div");
    av.className = "wa-avatar";
    av.style.background = avatarColor(chat.jid);
    av.textContent = avatarInitials(chat.title);

    const body = document.createElement("div");
    body.className = "wa-chat-row-body";

    const top = document.createElement("div");
    top.className = "wa-chat-row-top";
    const title = document.createElement("span");
    title.className = "wa-chat-row-title";
    title.textContent = chat.title;
    const time = document.createElement("span");
    time.className = "wa-chat-row-time";
    time.textContent = fmtDate(chat.last_message_ts);
    top.append(title, time);

    const sub = document.createElement("div");
    sub.className = "wa-chat-row-sub";
    const counts = document.createElement("span");
    counts.textContent = `${chat.message_count.toLocaleString()} msgs · ${chat.media_count.toLocaleString()} media`;
    sub.appendChild(counts);
    if (chat.missing_media_count > 0) {
      const miss = document.createElement("span");
      miss.className = "wa-badge-warn";
      miss.textContent = `${chat.missing_media_count} missing`;
      sub.appendChild(miss);
    }

    body.append(top, sub);
    row.append(av, body);
    row.onclick = () => selectReaderChat(chat.jid);
    list.appendChild(row);
  }
}

function renderContactsEditor() {
  const list = $("contactEditorList");
  const contacts = state.archiveInfo?.contacts || [];
  list.innerHTML = "";
  for (const c of contacts) {
    const row = document.createElement("div");
    row.className = "contact-row";
    const inp = document.createElement("input");
    inp.className = "input input-sm";
    inp.value = c.display_name || c.phone || c.jid;
    inp.title = c.jid;
    const btn = document.createElement("button");
    btn.className = "btn btn-sm";
    btn.textContent = "Save";
    btn.onclick = async () => {
      try {
        await apiJson("/api/archive/contacts", {
          method: "PATCH",
          body: JSON.stringify({
            archive: state.activeArchive,
            jid: c.jid,
            display_name: inp.value.trim(),
          }),
        });
        await selectArchive(state.activeArchive);
        if (state.activeDrawer === "info") await loadInfoDrawer();
      } catch (err) {
        showError(err.message);
      }
    };
    row.append(inp, btn);
    list.appendChild(row);
  }
}

function effectiveFromMe(rawFromMe) {
  return state.perspectiveFlipped ? !Boolean(rawFromMe) : Boolean(rawFromMe);
}

function updateChatHeaderSubtitle() {
  const chat = state.archiveInfo?.chats.find((c) => c.jid === state.activeChatJid);
  if (!chat) {
    $("readerChatSub").textContent = "";
    return;
  }
  const base = `${chat.jid} · ${chat.message_count.toLocaleString()} messages`;
  $("readerChatSub").textContent = state.perspectiveFlipped
    ? `Viewing as ${chat.title} · ${base}`
    : base;
  $("btnSwapPerspective").classList.toggle("active", state.perspectiveFlipped);
}

async function selectReaderChat(chatJid) {
  state.activeChatJid = chatJid;
  renderReaderChats();
  const chat = state.archiveInfo.chats.find((c) => c.jid === chatJid);
  const title = chat ? chat.title : chatJid;
  $("readerChatTitle").textContent = title;
  updateChatHeaderSubtitle();
  const av = $("readerChatAvatar");
  av.textContent = avatarInitials(title);
  av.style.background = avatarColor(chatJid);

  await Promise.all([
    loadMessagesPage({ mode: "latest" }),
    loadChatMonths(chatJid),
  ]);
  if (state.activeDrawer === "info") await loadInfoDrawer();
  if (state.activeDrawer === "search") await runSearch(false);
}

const MONTH_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function fmtCompactCount(n) {
  if (n >= 10000) return `${(n / 1000).toFixed(1)}k`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function renderMonthPopover() {
  const list = $("waMonthList");
  const countEl = $("monthPopCount");
  list.innerHTML = "";
  if (!state.chatMonths.length) {
    countEl.textContent = "0 months";
    list.innerHTML = '<div class="wa-empty-note">No dated messages in this chat.</div>';
    return;
  }
  countEl.textContent = `${state.chatMonths.length} months`;
  const byYear = new Map();
  for (const item of state.chatMonths) {
    const [yr, mo] = item.ym.split("-");
    if (!byYear.has(yr)) byYear.set(yr, []);
    byYear.get(yr).push({ ...item, moIdx: Number(mo) - 1 });
  }
  for (const [yr, items] of byYear.entries()) {
    const grp = document.createElement("div");
    const hdr = document.createElement("div");
    hdr.className = "wa-month-year-label mono";
    hdr.textContent = yr;
    const grid = document.createElement("div");
    grid.className = "wa-month-grid";
    for (const item of items) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "wa-month-pill";
      btn.title = `${item.ym} · ${item.count.toLocaleString()} messages`;
      const nm = document.createElement("span");
      nm.className = "wa-month-pill-name";
      nm.textContent = MONTH_SHORT[item.moIdx] || item.ym;
      const cnt = document.createElement("span");
      cnt.className = "wa-month-pill-count mono";
      cnt.textContent = `${fmtCompactCount(item.count)} msgs`;
      btn.append(nm, cnt);
      btn.onclick = async () => {
        $("waMonthPopover").classList.add("hidden");
        await loadMessagesPage({ mode: "jump", jumpTs: item.first_ts_ms });
      };
      grid.appendChild(btn);
    }
    grp.append(hdr, grid);
    list.appendChild(grp);
  }
}

async function loadChatMonths(chatJid) {
  state.chatMonths = [];
  $("monthTriggerLabel").textContent = "Months";
  if (!state.activeArchive || !chatJid) return;
  try {
    const data = await apiJson(
      `/api/archive/months?archive=${encodeURIComponent(state.activeArchive)}&chat_jid=${encodeURIComponent(chatJid)}`
    );
    state.chatMonths = data.months || [];
    if (state.chatMonths.length) {
      $("monthTriggerLabel").textContent = `Months (${state.chatMonths.length})`;
      state.calMaxYm = state.chatMonths[0].ym;
      state.calMinYm = state.chatMonths[state.chatMonths.length - 1].ym;
      state.calYm = state.calMaxYm;
      $("calTriggerLabel").textContent = `${state.calMinYm.slice(0, 4)}–${state.calMaxYm.slice(0, 4)}`;
    } else {
      state.calMaxYm = "";
      state.calMinYm = "";
      state.calYm = "";
      $("calTriggerLabel").textContent = "Calendar";
    }
    if (!$("waMonthPopover").classList.contains("hidden")) {
      renderMonthPopover();
    }
  } catch {
    // Non-critical navigation helper.
  }
}

const MONTH_NAMES = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

async function renderCalendarPopover(targetYm = null) {
  if (!state.activeArchive || !state.activeChatJid || !state.chatMonths.length) return;
  let ym = targetYm || state.calYm || state.calMaxYm;
  if (state.calMinYm && ym < state.calMinYm) ym = state.calMinYm;
  if (state.calMaxYm && ym > state.calMaxYm) ym = state.calMaxYm;
  state.calYm = ym;

  const [yStr, mStr] = ym.split("-");
  const year = Number(yStr);
  const month = Number(mStr);

  const minYear = Number(state.calMinYm.slice(0, 4));
  const maxYear = Number(state.calMaxYm.slice(0, 4));

  const ySel = $("calYearSelect");
  ySel.innerHTML = "";
  for (let y = maxYear; y >= minYear; y -= 1) {
    const opt = document.createElement("option");
    opt.value = String(y);
    opt.textContent = String(y);
    if (y === year) opt.selected = true;
    ySel.appendChild(opt);
  }

  const mSel = $("calMonthSelect");
  mSel.innerHTML = "";
  for (let m = 1; m <= 12; m += 1) {
    const candYm = `${year}-${String(m).padStart(2, "0")}`;
    if (candYm < state.calMinYm || candYm > state.calMaxYm) continue;
    const opt = document.createElement("option");
    opt.value = String(m).padStart(2, "0");
    opt.textContent = MONTH_NAMES[m - 1];
    if (m === month) opt.selected = true;
    mSel.appendChild(opt);
  }

  $("btnCalPrev").disabled = ym <= state.calMinYm;
  $("btnCalNext").disabled = ym >= state.calMaxYm;

  const grid = $("waCalGrid");
  grid.innerHTML = '<div class="wa-sub" style="grid-column:1/-1;text-align:center;padding:18px 0">Loading...</div>';

  try {
    const data = await apiJson(
      `/api/archive/days?archive=${encodeURIComponent(state.activeArchive)}&chat_jid=${encodeURIComponent(state.activeChatJid)}&ym=${encodeURIComponent(ym)}`
    );
    state.calMinDate = data.min_date || "";
    state.calMaxDate = data.max_date || "";
    $("calRangeText").textContent =
      state.calMinDate && state.calMaxDate
        ? `${state.calMinDate.slice(0, 7)} .. ${state.calMaxDate.slice(0, 7)}`
        : "";

    const firstWeekday = (new Date(Date.UTC(year, month - 1, 1)).getUTCDay() + 6) % 7;
    const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();

    grid.innerHTML = "";
    for (let pad = 0; pad < firstWeekday; pad += 1) {
      grid.appendChild(document.createElement("div"));
    }

    for (let d = 1; d <= daysInMonth; d += 1) {
      const dayIso = `${ym}-${String(d).padStart(2, "0")}`;
      const info = data.days[dayIso];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "wa-cal-day" + (info ? " has-msgs" : "");
      const num = document.createElement("span");
      num.textContent = String(d);
      btn.appendChild(num);

      if (info) {
        const dot = document.createElement("span");
        dot.className = "wa-cal-dot";
        btn.appendChild(dot);
        btn.title = `${dayIso} · ${info.count.toLocaleString()} messages`;
        btn.onclick = async () => {
          $("waCalendarPopover").classList.add("hidden");
          await loadMessagesPage({ mode: "jump", jumpTs: info.first_ts_ms });
        };
      } else {
        btn.disabled = true;
      }
      grid.appendChild(btn);
    }
  } catch (err) {
    grid.innerHTML = `<div class="wa-sub" style="grid-column:1/-1;text-align:center">${err.message}</div>`;
  }
}

function stepCalendarMonth(delta) {
  if (!state.calYm) return;
  const [y, m] = state.calYm.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1 + delta, 1));
  const nextYm = `${dt.getUTCFullYear()}-${String(dt.getUTCMonth() + 1).padStart(2, "0")}`;
  renderCalendarPopover(nextYm);
}

function blobUrl(sha256, download = false) {
  const base = `/api/archive/blob/${encodeURIComponent(sha256)}?archive=${encodeURIComponent(state.activeArchive)}`;
  return download ? `${base}&download=true` : base;
}

function resolveSenderLabel(jid) {
  if (!jid) return "";
  if (jid === "me") return "You";
  const c = state.contactsByJid.get(jid);
  return c?.display_name || c?.phone || jid;
}

function makeBubbleTail(isOut) {
  const wrap = document.createElement("span");
  wrap.className = `bubble-tail ${isOut ? "out" : "in"}`;
  wrap.innerHTML = isOut
    ? '<svg viewBox="0 0 8 13" width="8" height="13"><path fill="currentColor" d="M5.188 1H0v11.193l6.467-8.625C7.145 2.57 6.64 1 5.188 1z"/></svg>'
    : '<svg viewBox="0 0 8 13" width="8" height="13"><path fill="currentColor" d="M1.533 3.568 8 12.193V1H2.812C1.042 1 .474 2.156 1.533 3.568z"/></svg>';
  return wrap;
}

function makeStarBadge() {
  const span = document.createElement("span");
  span.className = "wa-star-inline";
  span.title = "Starred message";
  span.innerHTML =
    '<svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="m12 3 2.9 5.9 6.5.9-4.7 4.6 1.1 6.5L12 17.8 6.2 20.9l1.1-6.5L2.6 9.8l6.5-.9L12 3z"/></svg>';
  return span;
}

async function toggleMessageStar(msg) {
  const nextVal = !Boolean(msg.is_starred);
  msg.is_starred = nextVal;
  renderTimeline();
  try {
    await apiJson("/api/archive/star", {
      method: "POST",
      body: JSON.stringify({
        archive: state.activeArchive,
        message_id: msg.id,
        starred: nextVal,
      }),
    });
    if (state.activeDrawer === "info" && state.infoTab === "starred") {
      await loadInfoTab("starred", false);
    }
  } catch (err) {
    msg.is_starred = !nextVal;
    renderTimeline();
    showError(err.message);
  }
}

function makeBlueTicks() {
  const span = document.createElement("span");
  span.className = "wa-ticks";
  span.innerHTML =
    '<svg viewBox="0 0 16 11" width="15" height="10"><path fill="#53bdeb" d="M11.07.43 4.57 6.93 1.93 4.29.5 5.72l4.07 4.07L12.5 1.86 11.07.43Zm4 0-1.43 1.43-6.5 6.5-.71-.72L5 9.07l2.14 2.14L16.5 1.86 15.07.43Z"/></svg>';
  return span;
}

function groupReactions(reactions) {
  const map = new Map();
  for (const r of reactions) {
    if (!map.has(r.emoji)) map.set(r.emoji, []);
    map.get(r.emoji).push(resolveSenderLabel(r.sender_jid));
  }
  return [...map.entries()].map(([emoji, senders]) => ({ emoji, count: senders.length, senders }));
}

function appendFormattedText(parent, text) {
  const tokenRe = /(https?:\/\/[^\s<]+)|`([^`\n]+)`|\*([^*\n]+)\*|_([^_\n]+)_|~([^~\n]+)~/g;
  let lastIdx = 0;
  let match;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parent.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
    }
    if (match[1]) {
      const a = document.createElement("a");
      a.href = match[1];
      a.textContent = match[1];
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      parent.appendChild(a);
    } else if (match[2]) {
      const code = document.createElement("code");
      code.textContent = match[2];
      parent.appendChild(code);
    } else if (match[3]) {
      const b = document.createElement("strong");
      b.textContent = match[3];
      parent.appendChild(b);
    } else if (match[4]) {
      const em = document.createElement("em");
      em.textContent = match[4];
      parent.appendChild(em);
    } else if (match[5]) {
      const del = document.createElement("del");
      del.textContent = match[5];
      parent.appendChild(del);
    }
    lastIdx = tokenRe.lastIndex;
  }
  if (lastIdx < text.length) {
    parent.appendChild(document.createTextNode(text.slice(lastIdx)));
  }
}

function buildVoicePlayer(msg, url) {
  const player = document.createElement("div");
  player.className = "wa-voice-player";

  const audio = new Audio();
  audio.preload = "none";
  audio.src = url;

  const playBtn = document.createElement("button");
  playBtn.className = "wa-voice-play";
  playBtn.type = "button";
  const playIcon = '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
  const pauseIcon = '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>';
  playBtn.innerHTML = playIcon;

  const center = document.createElement("div");
  center.className = "wa-voice-center";

  // Deterministic 34-bar waveform seeded from SHA-256
  const wave = document.createElement("div");
  wave.className = "wa-waveform";
  const seed = msg.media_sha256 || "0123456789abcdef";
  const bars = [];
  for (let i = 0; i < 34; i += 1) {
    const hexByte = parseInt(seed.slice((i * 2) % (seed.length - 1), (i * 2) % (seed.length - 1) + 2), 16) || 96;
    const hPct = 20 + (hexByte % 76);
    const bar = document.createElement("span");
    bar.className = "wa-wave-bar";
    bar.style.height = `${hPct}%`;
    wave.appendChild(bar);
    bars.push(bar);
  }

  const meta = document.createElement("div");
  meta.className = "wa-voice-meta mono";
  const timer = document.createElement("span");
  timer.textContent = fmtDuration(msg.media_duration_ms);
  const label = document.createElement("span");
  let isPtt = false;
  if (msg.raw_meta_json) {
    try { isPtt = Boolean(JSON.parse(msg.raw_meta_json).ptt); } catch {}
  }
  label.textContent = isPtt ? "Voice note" : msg.media_original_name || "Audio";
  meta.append(timer, label);
  center.append(wave, meta);

  const speeds = [1, 1.5, 2];
  let speedIdx = 0;
  const speedBtn = document.createElement("button");
  speedBtn.className = "wa-speed-btn";
  speedBtn.type = "button";
  speedBtn.textContent = "1x";
  speedBtn.title = "Playback speed";
  speedBtn.onclick = () => {
    speedIdx = (speedIdx + 1) % speeds.length;
    audio.playbackRate = speeds[speedIdx];
    speedBtn.textContent = `${speeds[speedIdx]}x`;
  };

  function updateBars() {
    const dur = audio.duration && Number.isFinite(audio.duration) ? audio.duration : (msg.media_duration_ms || 0) / 1000;
    const ratio = dur > 0 ? audio.currentTime / dur : 0;
    const lit = Math.round(ratio * bars.length);
    for (let i = 0; i < bars.length; i += 1) {
      bars[i].classList.toggle("played", i < lit);
    }
    if (!audio.paused || audio.currentTime > 0) {
      timer.textContent = fmtDuration(audio.currentTime * 1000);
    } else if (dur > 0) {
      timer.textContent = fmtDuration(dur * 1000);
    }
  }

  wave.onclick = (ev) => {
    const rect = wave.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    if (audio.duration && Number.isFinite(audio.duration)) {
      audio.currentTime = frac * audio.duration;
      updateBars();
    } else {
      audio.load();
      audio.addEventListener(
        "loadedmetadata",
        () => {
          if (audio.duration && Number.isFinite(audio.duration)) {
            audio.currentTime = frac * audio.duration;
            updateBars();
          }
        },
        { once: true }
      );
    }
  };

  playBtn.onclick = () => {
    if (audio.paused) {
      if (activeAudio && activeAudio !== audio) {
        activeAudio.pause();
        if (activePlayBtn) activePlayBtn.innerHTML = playIcon;
      }
      activeAudio = audio;
      activePlayBtn = playBtn;
      audio.play().catch((err) => showError(`Audio playback failed: ${err.message}`));
      playBtn.innerHTML = pauseIcon;
    } else {
      audio.pause();
      playBtn.innerHTML = playIcon;
    }
  };

  audio.addEventListener("timeupdate", updateBars);
  audio.addEventListener("loadedmetadata", updateBars);
  audio.addEventListener("ended", () => {
    playBtn.innerHTML = playIcon;
    audio.currentTime = 0;
    updateBars();
  });

  player.append(playBtn, center, speedBtn);
  return player;
}

async function jumpToMessageId(msgId) {
  const container = $("timelineMessages");
  const existing = container.querySelector(`[data-msg-id="${msgId}"]`);
  if (existing) {
    container.querySelectorAll(".msg.highlight").forEach((n) => n.classList.remove("highlight"));
    existing.classList.add("highlight");
    existing.scrollIntoView({ block: "center", behavior: "smooth" });
    return;
  }
  await loadMessagesPage({ mode: "around", aroundId: msgId });
}

async function loadMessagesPage({ mode = "latest", aroundId = null, jumpTs = null } = {}) {
  if (!state.activeArchive || !state.activeChatJid || state.loadingPage) return;
  state.loadingPage = true;
  const container = $("timelineMessages");
  const prevScrollHeight = container.scrollHeight;
  const prevScrollTop = container.scrollTop;

  try {
    const params = new URLSearchParams({
      archive: state.activeArchive,
      chat_jid: state.activeChatJid,
      limit: "100",
    });

    if (mode === "oldest") {
      params.set("oldest", "true");
    } else if (mode === "older" && state.messages.length) {
      params.set("before_ts", String(state.messages[0].timestamp_ms));
      params.set("before_id", String(state.messages[0].id));
    } else if (mode === "newer" && state.messages.length) {
      const last = state.messages[state.messages.length - 1];
      params.set("after_ts", String(last.timestamp_ms));
      params.set("after_id", String(last.id));
    } else if (mode === "around" && aroundId !== null) {
      params.set("around_id", String(aroundId));
    } else if (mode === "jump" && jumpTs !== null) {
      params.set("jump_ts", String(jumpTs));
    }

    const data = await apiJson(`/api/archive/messages?${params.toString()}`);

    if (mode === "older") {
      state.messages = [...data.messages, ...state.messages];
      state.hasOlder = data.has_older;
    } else if (mode === "newer") {
      state.messages = [...state.messages, ...data.messages];
      state.hasNewer = data.has_newer;
    } else {
      state.messages = data.messages;
      state.hasOlder = data.has_older;
      state.hasNewer = data.has_newer;
    }

    renderTimeline(aroundId);

    if (mode === "latest") {
      container.scrollTop = container.scrollHeight;
    } else if (mode === "oldest" || mode === "jump") {
      container.scrollTop = 0;
    } else if (mode === "older") {
      container.scrollTop = container.scrollHeight - prevScrollHeight + prevScrollTop;
    } else if (mode === "newer") {
      container.scrollTop = prevScrollTop;
    } else if (mode === "around" && aroundId !== null) {
      const el = container.querySelector(`[data-msg-id="${aroundId}"]`);
      if (el) el.scrollIntoView({ block: "center" });
    }
    updateScrollBottomVisibility();
  } catch (err) {
    showError(err.message);
  } finally {
    state.loadingPage = false;
  }
}

function updateScrollBottomVisibility() {
  const el = $("timelineMessages");
  const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
  $("btnScrollBottom").classList.toggle("hidden", !state.hasNewer && distFromBottom < 260);
}

function renderTimeline(highlightId = null) {
  const container = $("timelineMessages");

  if (!state.messages.length) {
    container.innerHTML = '<div class="wa-empty-note">No messages in this conversation.</div>';
    return;
  }

  const chat = state.archiveInfo?.chats.find((c) => c.jid === state.activeChatJid);
  const isGroup = Boolean(chat?.is_group);
  const frag = document.createDocumentFragment();
  let lastDay = "";
  let prevSenderKey = null;

  const pageImageItems = state.messages
    .filter((m) => m.media_sha256 && ((m.media_mime_type || "").startsWith("image/") || m.message_type === "sticker"))
    .map((m) => ({
      sha256: m.media_sha256,
      message_id: m.id,
      sender: effectiveFromMe(m.from_me) ? "You" : resolveSenderLabel(m.sender_jid || state.activeChatJid),
      timestamp_ms: m.timestamp_ms,
      caption: m.media_caption || m.body || "",
      original_name: m.media_original_name || "image",
      byte_size: m.media_byte_size,
    }));

  for (const m of state.messages) {
    const day = fmtDate(m.timestamp_ms);
    if (day !== lastDay) {
      lastDay = day;
      prevSenderKey = null;
      const sep = document.createElement("div");
      sep.className = "day-sep";
      sep.textContent = fmtDayLabel(m.timestamp_ms);
      frag.appendChild(sep);
    }

    const isOut = effectiveFromMe(m.from_me);
    const senderKey = m.message_type === "system" ? "__sys__" : isOut ? "__me__" : m.sender_jid || "__them__";
    const isBurstStart = senderKey !== prevSenderKey;
    prevSenderKey = senderKey;

    const hasReactions = Boolean(m.reactions && m.reactions.length);
    const isStickerOnly = m.message_type === "sticker" && m.media_sha256 && !m.body && !m.quoted_preview;
    const text = m.body || m.media_caption;
    const isVisualMedia =
      m.media_sha256 &&
      !isStickerOnly &&
      ((m.media_mime_type || "").startsWith("image/") ||
        (m.media_mime_type || "").startsWith("video/") ||
        m.message_type === "video" ||
        m.message_type === "gif");

    const row = document.createElement("div");
    row.className =
      "msg-row" +
      (isBurstStart ? " burst-start" : "") +
      (hasReactions ? " has-reactions" : "");

    const card = document.createElement("div");
    card.dataset.msgId = String(m.id);

    if (m.message_type === "system") {
      card.className = "msg system";
    } else {
      card.className =
        "msg" +
        (isOut ? " out" : "") +
        (isBurstStart && !isStickerOnly ? " has-tail" : "") +
        (isStickerOnly ? " sticker-msg" : "") +
        (isVisualMedia ? " media-tight" : "");
      if (isBurstStart && !isStickerOnly) {
        card.appendChild(makeBubbleTail(isOut));
      }
      const starBtn = document.createElement("button");
      starBtn.type = "button";
      starBtn.className = "msg-star-btn" + (m.is_starred ? " starred" : "");
      starBtn.title = m.is_starred ? "Unstar message" : "Star message";
      starBtn.innerHTML = m.is_starred
        ? '<svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor"><path d="m12 3 2.9 5.9 6.5.9-4.7 4.6 1.1 6.5L12 17.8 6.2 20.9l1.1-6.5L2.6 9.8l6.5-.9L12 3z"/></svg>'
        : '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><path d="m12 3 2.9 5.9 6.5.9-4.7 4.6 1.1 6.5L12 17.8 6.2 20.9l1.1-6.5L2.6 9.8l6.5-.9L12 3z"/></svg>';
      starBtn.onclick = (ev) => {
        ev.stopPropagation();
        toggleMessageStar(m);
      };
      card.appendChild(starBtn);
    }
    if (highlightId !== null && m.id === highlightId) {
      card.classList.add("highlight");
    }

    if (isGroup && !isOut && m.sender_jid && m.message_type !== "system" && isBurstStart) {
      const sender = document.createElement("div");
      sender.className = "msg-sender";
      sender.style.color = avatarColor(m.sender_jid);
      sender.textContent = resolveSenderLabel(m.sender_jid);
      card.appendChild(sender);
    }

    if (m.quoted_preview || m.quoted_message_id || m.quoted_wa_key_id) {
      const q = document.createElement("div");
      q.className = "msg-quote" + (m.quoted_message_id ? " clickable" : "");
      if (m.quoted_message_id) {
        q.title = "Jump to quoted message";
        q.onclick = () => jumpToMessageId(m.quoted_message_id);
      }
      const qContent = document.createElement("div");
      qContent.className = "msg-quote-content";
      if (m.quoted_from_me !== null && m.quoted_from_me !== undefined) {
        const qSender = document.createElement("div");
        qSender.className = "msg-quote-sender";
        const qIsOut = effectiveFromMe(m.quoted_from_me);
        qSender.textContent = qIsOut
          ? "You"
          : resolveSenderLabel(m.quoted_sender_jid || state.activeChatJid);
        qContent.appendChild(qSender);
      }
      const qText = document.createElement("div");
      qText.className = "msg-quote-text";
      qText.textContent =
        m.quoted_preview || (m.quoted_message_type ? `[${m.quoted_message_type}]` : "Quoted message");
      qContent.appendChild(qText);
      q.appendChild(qContent);

      if (
        m.quoted_media_sha256 &&
        (m.quoted_message_type === "image" || m.quoted_message_type === "sticker")
      ) {
        const qThumb = document.createElement("img");
        qThumb.className = "msg-quote-thumb";
        qThumb.src = blobUrl(m.quoted_media_sha256);
        qThumb.loading = "lazy";
        q.appendChild(qThumb);
      }
      card.appendChild(q);
    }

    let mediaWrap = null;
    if (m.media_sha256) {
      mediaWrap = document.createElement("div");
      mediaWrap.className = "msg-media";
      const mime = m.media_mime_type || "";
      const url = blobUrl(m.media_sha256);

      if (mime.startsWith("image/") || m.message_type === "sticker") {
        const img = document.createElement("img");
        img.src = url;
        img.loading = "lazy";
        img.alt = m.media_original_name || "image";
        if (m.message_type === "sticker") img.className = "sticker";
        img.onclick = () => {
          const idx = pageImageItems.findIndex((it) => it.message_id === m.id);
          openLightbox(pageImageItems, idx >= 0 ? idx : 0);
        };
        mediaWrap.appendChild(img);
      } else if (mime.startsWith("video/") || m.message_type === "video" || m.message_type === "gif") {
        const vid = document.createElement("video");
        vid.src = url;
        vid.controls = true;
        vid.preload = "metadata";
        if (m.message_type === "gif") {
          vid.loop = true;
          vid.muted = true;
          vid.playsInline = true;
          const gb = document.createElement("span");
          gb.className = "gif-badge";
          gb.textContent = "GIF";
          mediaWrap.appendChild(gb);
        }
        mediaWrap.appendChild(vid);
      } else if (mime.startsWith("audio/") || m.message_type === "audio") {
        mediaWrap.appendChild(buildVoicePlayer(m, url));
      } else {
        const doc = document.createElement("div");
        doc.className = "doc-card";
        const fname = m.media_original_name || m.media_sha256.slice(0, 12);
        const ext = (fname.includes(".") ? fname.split(".").pop() : "FILE").slice(0, 4).toUpperCase();
        const extBox = document.createElement("div");
        extBox.className = "doc-ext";
        extBox.textContent = ext;
        const info = document.createElement("div");
        info.className = "doc-info";
        const nameEl = document.createElement("div");
        nameEl.className = "doc-name";
        nameEl.textContent = fname;
        const sizeEl = document.createElement("div");
        sizeEl.className = "doc-size mono";
        sizeEl.textContent = fmtBytes(m.media_byte_size);
        info.append(nameEl, sizeEl);
        const dl = document.createElement("a");
        dl.className = "doc-dl";
        dl.href = blobUrl(m.media_sha256, true);
        dl.title = "Download document";
        dl.innerHTML =
          '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 4v12m0 0-4-4m4 4 4-4M5 19h14"/></svg>';
        doc.append(extBox, info, dl);
        mediaWrap.appendChild(doc);
      }
      card.appendChild(mediaWrap);
    } else if (m.missing_media_path) {
      const miss = document.createElement("div");
      miss.className = "missing-media-box mono";
      miss.textContent = `Missing media: ${m.missing_media_path}`;
      card.appendChild(miss);
    }

    if (text) {
      const bodyEl = document.createElement("div");
      const isPlaceholder = m.message_type === "deleted" || m.message_type === "view_once";
      bodyEl.className = isPlaceholder ? "msg-body msg-placeholder" : "msg-body";
      if (isPlaceholder) {
        bodyEl.textContent = text;
      } else {
        appendFormattedText(bodyEl, text);
      }
      card.appendChild(bodyEl);
    }

    if (m.message_type !== "system") {
      const foot = document.createElement("div");
      const useOverlay =
        isVisualMedia &&
        !text &&
        !m.media_mime_type?.startsWith("video/") &&
        m.message_type !== "video" &&
        m.message_type !== "gif";
      foot.className = useOverlay ? "msg-foot overlay" : "msg-foot";
      if (m.is_starred) foot.appendChild(makeStarBadge());
      const time = document.createElement("span");
      time.textContent = fmtTime(m.timestamp_ms);
      foot.appendChild(time);
      if (isOut) foot.appendChild(makeBlueTicks());
      if (useOverlay && mediaWrap) mediaWrap.appendChild(foot);
      else card.appendChild(foot);
    }

    if (hasReactions) {
      const rwrap = document.createElement("div");
      rwrap.className = "msg-reactions";
      for (const grp of groupReactions(m.reactions)) {
        const item = document.createElement("span");
        item.className = "reaction-item";
        item.title = grp.senders.join(", ");
        const em = document.createElement("span");
        em.textContent = grp.emoji;
        item.appendChild(em);
        if (grp.count > 1) {
          const cnt = document.createElement("span");
          cnt.className = "reaction-count";
          cnt.textContent = String(grp.count);
          item.appendChild(cnt);
        }
        rwrap.appendChild(item);
      }
      card.appendChild(rwrap);
    }

    row.appendChild(card);
    frag.appendChild(row);
  }

  container.innerHTML = "";
  container.appendChild(frag);
}

// ==================== SEARCH MESSAGES DRAWER ====================

let searchTimer = null;

function appendHighlightedSnippet(parent, snippetText, rawQuery) {
  // Highlight bracketed FTS5 snippets [match] or plain query tokens safely via DOM nodes.
  const qTokens = rawQuery
    .trim()
    .split(/\s+/)
    .filter((t) => t.length >= 2)
    .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const parts = snippetText.split(/(\[[^\]]+\])/g);
  for (const part of parts) {
    if (part.startsWith("[") && part.endsWith("]") && part.length > 2) {
      const mk = document.createElement("mark");
      mk.textContent = part.slice(1, -1);
      parent.appendChild(mk);
    } else if (qTokens.length) {
      const re = new RegExp(`(${qTokens.join("|")})`, "gi");
      let last = 0;
      let m;
      while ((m = re.exec(part)) !== null) {
        if (m.index > last) parent.appendChild(document.createTextNode(part.slice(last, m.index)));
        const mk = document.createElement("mark");
        mk.textContent = m[1];
        parent.appendChild(mk);
        last = re.lastIndex;
      }
      if (last < part.length) parent.appendChild(document.createTextNode(part.slice(last)));
    } else {
      parent.appendChild(document.createTextNode(part));
    }
  }
}

let sidebarSearchTimer = null;

async function runSidebarUnifiedSearch() {
  renderReaderChats();
  const q = $("readerChatFilter").value.trim();
  const box = $("sidebarMsgResults");
  if (!q || !state.activeArchive) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }

  box.classList.remove("hidden");
  box.innerHTML = '<div class="wa-empty-note">Searching messages...</div>';
  try {
    const params = new URLSearchParams({ archive: state.activeArchive, q, limit: "40" });
    const data = await apiJson(`/api/archive/search?${params.toString()}`);
    box.innerHTML = "";

    const hdr = document.createElement("div");
    hdr.className = "wa-sidebar-section-label";
    const lbl = document.createElement("span");
    lbl.textContent = `Messages (${data.total.toLocaleString()})`;
    const openFull = document.createElement("button");
    openFull.className = "btn-link";
    openFull.textContent = "Filters";
    openFull.onclick = () => {
      $("inputSearch").value = q;
      if (state.activeDrawer !== "search") setRightDrawer("search");
      runSearch(false);
    };
    hdr.append(lbl, openFull);
    box.appendChild(hdr);

    if (!data.results.length) {
      const empty = document.createElement("div");
      empty.className = "wa-empty-note";
      empty.textContent = "No matching messages.";
      box.appendChild(empty);
      return;
    }

    for (const hit of data.results) {
      const row = document.createElement("div");
      row.className = "wa-search-hit";
      const top = document.createElement("div");
      top.className = "wa-search-hit-top";
      const who = document.createElement("span");
      who.textContent = effectiveFromMe(hit.from_me)
        ? "You"
        : resolveSenderLabel(hit.sender_jid || hit.chat_jid);
      const when = document.createElement("span");
      when.textContent = fmtDateTime(hit.timestamp_ms);
      top.append(who, when);

      const body = document.createElement("div");
      body.className = "wa-search-hit-body";
      const snip = hit.body_snippet || hit.caption_snippet || hit.body || hit.media_caption || `[${hit.message_type}]`;
      appendHighlightedSnippet(body, snip, q);
      row.append(top, body);
      row.onclick = async () => {
        if (hit.chat_jid !== state.activeChatJid) {
          await selectReaderChat(hit.chat_jid);
        }
        await jumpToMessageId(hit.id);
      };
      box.appendChild(row);
    }
  } catch (err) {
    box.innerHTML = `<div class="wa-empty-note">${err.message}</div>`;
  }
}

const SEARCH_PAGE_SIZE = 60;

async function runSearch(append = false) {
  if (!state.activeArchive) return;
  if (append && (state.searchLoading || state.searchOffset >= state.searchTotal)) return;
  const q = $("inputSearch").value.trim();
  const sender = $("searchSenderFilter").value;
  const sort = $("searchSortFilter").value || "desc";
  const fromVal = $("searchDateFrom").value;
  const toVal = $("searchDateTo").value;

  const hasFilter = Boolean(q || state.searchType || sender || fromVal || toVal);
  const list = $("searchResultsList");
  if (!hasFilter) {
    state.searchHits = [];
    state.searchTotal = 0;
    state.searchOffset = 0;
    state.searchIndex = -1;
    $("searchResultsMeta").textContent = "Type or filter";
    list.innerHTML = "";
    $("btnSearchPrev").disabled = true;
    $("btnSearchNext").disabled = true;
    return;
  }

  state.searchLoading = true;
  if (!append) {
    state.searchHits = [];
    state.searchOffset = 0;
    state.searchTotal = 0;
    state.searchIndex = -1;
    list.scrollTop = 0;
  } else {
    const oldBtn = list.querySelector(".wa-load-more");
    if (oldBtn) {
      oldBtn.disabled = true;
      oldBtn.textContent = "Loading...";
    }
  }

  const params = new URLSearchParams({
    archive: state.activeArchive,
    q,
    sort,
    limit: String(SEARCH_PAGE_SIZE),
    offset: String(state.searchOffset),
  });
  if (state.activeChatJid) params.set("chat_jid", state.activeChatJid);
  if (state.searchType === "starred") params.set("starred", "true");
  else if (state.searchType) params.set("msg_type", state.searchType);
  if (sender) {
    const mapped = state.perspectiveFlipped ? (sender === "me" ? "them" : "me") : sender;
    params.set("sender", mapped);
  }
  if (fromVal) params.set("date_from_ms", String(Date.parse(`${fromVal}T00:00:00Z`)));
  if (toVal) params.set("date_to_ms", String(Date.parse(`${toVal}T23:59:59.999Z`)));

  try {
    const data = await apiJson(`/api/archive/search?${params.toString()}`);
    state.searchTotal = data.total;
    const baseIdx = state.searchHits.length;
    state.searchHits.push(...data.results);
    state.searchOffset += data.results.length;

    $("searchResultsMeta").textContent = `${data.total.toLocaleString()} matches`;
    $("btnSearchPrev").disabled = state.searchHits.length === 0;
    $("btnSearchNext").disabled = state.searchHits.length === 0;

    if (!append) list.innerHTML = "";
    const prevBtn = list.querySelector(".wa-load-more");
    if (prevBtn) prevBtn.remove();

    if (!state.searchHits.length) {
      list.innerHTML = '<div class="wa-empty-note">No messages found.</div>';
      return;
    }

    data.results.forEach((hit, offsetIdx) => {
      const idx = baseIdx + offsetIdx;
      const row = document.createElement("div");
      row.className = "wa-search-hit";
      row.dataset.hitIdx = String(idx);

      const top = document.createElement("div");
      top.className = "wa-search-hit-top";
      const who = document.createElement("span");
      who.textContent = effectiveFromMe(hit.from_me)
        ? "You"
        : resolveSenderLabel(hit.sender_jid || state.activeChatJid);
      const when = document.createElement("span");
      when.textContent = fmtDateTime(hit.timestamp_ms);
      top.append(who, when);

      const body = document.createElement("div");
      body.className = "wa-search-hit-body";
      const snip = hit.body_snippet || hit.caption_snippet || hit.body || hit.media_caption || `[${hit.message_type}]`;
      appendHighlightedSnippet(body, snip, q);

      row.append(top, body);
      row.onclick = () => selectSearchHit(idx);
      list.appendChild(row);
    });

    if (state.searchOffset < state.searchTotal) {
      const more = document.createElement("button");
      more.className = "wa-load-more mono";
      more.textContent = `Load more (${state.searchOffset.toLocaleString()} / ${state.searchTotal.toLocaleString()})`;
      more.onclick = () => runSearch(true);
      list.appendChild(more);
    }
  } catch (err) {
    showError(err.message);
  } finally {
    state.searchLoading = false;
  }
}

async function selectSearchHit(idx) {
  if (!state.searchHits.length) return;
  const wrapped = ((idx % state.searchHits.length) + state.searchHits.length) % state.searchHits.length;
  state.searchIndex = wrapped;
  const hit = state.searchHits[wrapped];
  $("searchResultsList").querySelectorAll(".wa-search-hit").forEach((el, i) => {
    el.classList.toggle("active", i === wrapped);
    if (i === wrapped) el.scrollIntoView({ block: "nearest" });
  });
  $("searchResultsMeta").textContent = `${wrapped + 1} / ${state.searchHits.length}`;
  await jumpToMessageId(hit.id);
}

// ==================== CONTACT INFO & MEDIA/DOCS/LINKS DRAWER ====================

function fmtHoursMins(ms) {
  if (!ms || ms <= 0) return "0m";
  const totalMins = Math.round(ms / 60000);
  const h = Math.floor(totalMins / 60);
  const m = totalMins % 60;
  if (h <= 0) return `${m}m`;
  return m > 0 ? `${h.toLocaleString()}h ${m}m` : `${h.toLocaleString()}h`;
}

async function loadInfoDrawer() {
  if (!state.activeArchive || !state.activeChatJid) return;
  const chat = state.archiveInfo?.chats.find((c) => c.jid === state.activeChatJid);
  const title = chat ? chat.title : state.activeChatJid;
  $("infoAvatar").textContent = avatarInitials(title);
  $("infoAvatar").style.background = avatarColor(state.activeChatJid);
  $("infoTitle").textContent = title;
  $("infoPhone").textContent = state.activeChatJid;

  try {
    const stats = await apiJson(
      `/api/archive/stats?archive=${encodeURIComponent(state.activeArchive)}&chat_jid=${encodeURIComponent(state.activeChatJid)}`
    );
    const grid = $("infoStatsGrid");
    grid.innerHTML = "";
    const activeDays = stats.active_days || 0;
    const spanDays = stats.span_days || activeDays;
    const sent = state.perspectiveFlipped ? stats.received_messages : stats.sent_messages;
    const recv = state.perspectiveFlipped ? stats.sent_messages : stats.received_messages;
    const cards = [
      {
        key: "Messages",
        val: stats.total_messages.toLocaleString(),
        sub: `${sent.toLocaleString()} sent · ${recv.toLocaleString()} recv`,
      },
      {
        key: "Days talked",
        val: `${activeDays.toLocaleString()} / ${spanDays.toLocaleString()} d`,
        sub: `${stats.avg_per_active_day || 0} msgs / active day`,
      },
      {
        key: "Voice notes",
        val: fmtHoursMins(stats.total_audio_ms),
        sub: `${(stats.audio_count || 0).toLocaleString()} audio clips`,
      },
      {
        key: "Photos & Videos",
        val: `${(stats.photo_count || 0).toLocaleString()} / ${(stats.video_count || 0).toLocaleString()}`,
        sub: `${(stats.sticker_count || 0).toLocaleString()} stickers · ${(stats.doc_count || 0).toLocaleString()} docs`,
      },
      {
        key: "Media storage",
        val: fmtBytes(stats.stored_media_bytes),
        sub: `${stats.unique_media_blobs.toLocaleString()} files · ${fmtBytes(stats.dedup_bytes_saved)} dedup`,
      },
      {
        key: "First → Latest",
        val: stats.first_ts_ms ? fmtDate(stats.first_ts_ms) : "-",
        sub: stats.last_ts_ms ? `to ${fmtDate(stats.last_ts_ms)}` : "",
      },
    ];
    if (stats.busiest_day) {
      cards.push({
        key: "Busiest day",
        val: stats.busiest_day.day,
        sub: `${stats.busiest_day.count.toLocaleString()} msgs (click to jump)`,
        onClick: () => loadMessagesPage({ mode: "jump", jumpTs: stats.busiest_day.first_ts_ms }),
      });
    }
    if (stats.starred_count > 0 || stats.missing_media > 0) {
      cards.push({
        key: "Starred / Missing",
        val: `${(stats.starred_count || 0).toLocaleString()} ★ · ${(stats.missing_media || 0).toLocaleString()} miss`,
        sub: "Saved in archive",
      });
    }
    for (const c of cards) {
      const box = document.createElement("div");
      box.className = "wa-stat-item" + (c.onClick ? " clickable" : "");
      const kEl = document.createElement("div");
      kEl.className = "wa-stat-key";
      kEl.textContent = c.key;
      const vEl = document.createElement("div");
      vEl.className = "wa-stat-val";
      vEl.textContent = c.val;
      const sEl = document.createElement("div");
      sEl.className = "wa-stat-sub";
      sEl.textContent = c.sub || "";
      box.append(kEl, vEl, sEl);
      if (c.onClick) box.onclick = c.onClick;
      grid.appendChild(box);
    }
  } catch (err) {
    showError(err.message);
  }

  await loadInfoTab(state.infoTab);
}

const INFO_PAGE_SIZE = 60;
let infoSentinelObserver = null;
let infoVideoObserver = null;

async function loadInfoTab(tab, append = false) {
  if (append && (state.infoLoading || state.infoOffset >= state.infoTotal)) return;
  state.infoTab = tab;
  state.infoLoading = true;
  document.querySelectorAll("[data-info-tab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.infoTab === tab);
  });

  const body = $("infoTabBody");
  const infoScroll = document.querySelector("#infoDrawer .wa-info-scroll");
  if (!append) {
    if (infoSentinelObserver) {
      infoSentinelObserver.disconnect();
      infoSentinelObserver = null;
    }
    if (infoVideoObserver) {
      infoVideoObserver.disconnect();
      infoVideoObserver = null;
    }
    state.infoOffset = 0;
    state.infoTotal = 0;
    state.infoLbItems = [];
    body.innerHTML = '<div class="wa-empty-note">Loading...</div>';
  } else {
    const oldBtn = body.querySelector(".wa-load-more");
    if (oldBtn) {
      oldBtn.disabled = true;
      oldBtn.textContent = "Loading...";
    }
  }

  const baseParams = new URLSearchParams({
    archive: state.activeArchive,
    chat_jid: state.activeChatJid,
    limit: String(INFO_PAGE_SIZE),
    offset: String(state.infoOffset),
  });

  function renderLoadMore() {
    const oldBtn = body.querySelector(".wa-load-more");
    if (oldBtn) oldBtn.remove();
    if (infoSentinelObserver) {
      infoSentinelObserver.disconnect();
      infoSentinelObserver = null;
    }
    if (state.infoOffset < state.infoTotal) {
      const btn = document.createElement("button");
      btn.className = "wa-load-more mono";
      btn.textContent = `Load more (${state.infoOffset.toLocaleString()} / ${state.infoTotal.toLocaleString()})`;
      btn.onclick = () => loadInfoTab(tab, true);
      body.appendChild(btn);
      if (typeof IntersectionObserver === "function") {
        infoSentinelObserver = new IntersectionObserver(
          (entries) => {
            if (entries.some((e) => e.isIntersecting)) {
              loadInfoTab(tab, true);
            }
          },
          { root: infoScroll || null, rootMargin: "320px 0px" }
        );
        infoSentinelObserver.observe(btn);
      }
    }
  }

  try {
    if (tab === "media") {
      const data = await apiJson(`/api/archive/media?${baseParams}&kind=visual`);
      state.infoTotal = data.total;
      if (!append && !data.items.length) {
        body.innerHTML = '<div class="wa-empty-note">No photos or videos in this chat.</div>';
        return;
      }
      let grid = append ? body.querySelector(".wa-media-grid") : null;
      if (!grid) {
        grid = document.createElement("div");
        grid.className = "wa-media-grid";
        body.innerHTML = "";
        body.appendChild(grid);
      }
      if (!infoVideoObserver && typeof IntersectionObserver === "function") {
        infoVideoObserver = new IntersectionObserver(
          (entries) => {
            for (const entry of entries) {
              if (!entry.isIntersecting) continue;
              const el = entry.target;
              if (!el.getAttribute("src") && el.dataset.src) {
                el.src = el.dataset.src;
              }
              infoVideoObserver.unobserve(el);
            }
          },
          { root: infoScroll || null, rootMargin: "400px 0px" }
        );
      }

      const frag = document.createDocumentFragment();
      for (const it of data.items) {
        const isImg = (it.mime_type || "").startsWith("image/") || it.message_type === "image";
        if (isImg) {
          state.infoLbItems.push({
            sha256: it.sha256,
            message_id: it.message_id,
            sender: $("infoTitle").textContent,
            timestamp_ms: it.timestamp_ms,
            caption: it.media_caption || "",
            original_name: it.original_name || "image",
            byte_size: it.byte_size,
          });
        }
        const tile = document.createElement("div");
        tile.className = "wa-media-tile";
        if (isImg) {
          const img = document.createElement("img");
          const imgUrl = blobUrl(it.sha256);
          img.className = "media-loading";
          img.decoding = "async";
          img.onload = () => img.classList.remove("media-loading");
          let retries = 0;
          img.onerror = () => {
            if (retries < 2) {
              retries += 1;
              setTimeout(() => {
                img.src = `${imgUrl}&_r=${retries}`;
              }, retries * 400);
            } else {
              img.classList.remove("media-loading");
            }
          };
          if (infoVideoObserver) {
            img.dataset.src = imgUrl;
            infoVideoObserver.observe(img);
          } else {
            img.src = imgUrl;
          }
          tile.appendChild(img);
          const msgId = it.message_id;
          tile.onclick = () => {
            const idx = state.infoLbItems.findIndex((x) => x.message_id === msgId);
            openLightbox(state.infoLbItems, idx >= 0 ? idx : 0);
          };
        } else {
          const vid = document.createElement("video");
          const vidUrl = `${blobUrl(it.sha256)}#t=0.1`;
          vid.preload = "metadata";
          vid.muted = true;
          vid.playsInline = true;
          if (infoVideoObserver) {
            vid.dataset.src = vidUrl;
            infoVideoObserver.observe(vid);
          } else {
            vid.src = vidUrl;
          }
          const playIcon = document.createElement("span");
          playIcon.className = "wa-media-play-icon";
          playIcon.innerHTML =
            '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
          const badge = document.createElement("span");
          badge.className = "wa-media-tile-badge";
          badge.textContent =
            it.message_type === "gif" ? "GIF" : fmtDuration(it.duration_ms);
          tile.append(vid, playIcon, badge);
          tile.onclick = () => jumpToMessageId(it.message_id);
        }
        frag.appendChild(tile);
      }
      grid.appendChild(frag);
      state.infoOffset += data.items.length;
      if (!data.items.length) state.infoOffset = state.infoTotal;
      renderLoadMore();
    } else if (tab === "starred") {
      const data = await apiJson(`/api/archive/starred?${baseParams}`);
      state.infoTotal = data.total;
      if (!append && !data.items.length) {
        body.innerHTML =
          '<div class="wa-empty-note">No starred messages yet. Hover any message and click the star icon to save favorites.</div>';
        return;
      }
      let list = append ? body.querySelector(".wa-info-list") : null;
      if (!list) {
        list = document.createElement("div");
        list.className = "wa-info-list";
        body.innerHTML = "";
        body.appendChild(list);
      }
      for (const it of data.items) {
        const row = document.createElement("div");
        row.className = "wa-info-list-row";
        const top = document.createElement("div");
        top.className = "wa-search-hit-top";
        const who = document.createElement("span");
        who.textContent = effectiveFromMe(it.from_me)
          ? "You"
          : resolveSenderLabel(it.sender_jid || state.activeChatJid);
        const when = document.createElement("span");
        when.textContent = fmtDateTime(it.timestamp_ms);
        top.append(who, when);
        const textEl = document.createElement("div");
        textEl.className = "wa-search-hit-body";
        textEl.textContent = it.body || it.media_caption || `[${it.message_type}]`;
        row.append(top, textEl);
        row.onclick = () => jumpToMessageId(it.id);
        list.appendChild(row);
      }
      state.infoOffset += data.items.length;
      renderLoadMore();
    } else if (tab === "docs") {
      const data = await apiJson(`/api/archive/media?${baseParams}&kind=document`);
      state.infoTotal = data.total;
      if (!append && !data.items.length) {
        body.innerHTML = '<div class="wa-empty-note">No documents in this chat.</div>';
        return;
      }
      let list = append ? body.querySelector(".wa-info-list") : null;
      if (!list) {
        list = document.createElement("div");
        list.className = "wa-info-list";
        body.innerHTML = "";
        body.appendChild(list);
      }
      for (const it of data.items) {
        const row = document.createElement("div");
        row.className = "wa-info-list-row";
        row.innerHTML = '<div class="doc-name"></div><div class="wa-sub mono"></div>';
        row.children[0].textContent = it.original_name || it.sha256.slice(0, 12);
        row.children[1].textContent = `${fmtBytes(it.byte_size)} · ${fmtDate(it.timestamp_ms)}`;
        row.onclick = () => jumpToMessageId(it.message_id);
        list.appendChild(row);
      }
      state.infoOffset += data.items.length;
      renderLoadMore();
    } else if (tab === "links") {
      const data = await apiJson(`/api/archive/links?${baseParams}`);
      state.infoTotal = data.total;
      if (!append && !data.items.length) {
        body.innerHTML = '<div class="wa-empty-note">No links shared in this chat.</div>';
        return;
      }
      let list = append ? body.querySelector(".wa-info-list") : null;
      if (!list) {
        list = document.createElement("div");
        list.className = "wa-info-list";
        body.innerHTML = "";
        body.appendChild(list);
      }
      for (const it of data.items) {
        const row = document.createElement("div");
        row.className = "wa-info-list-row";
        const a = document.createElement("a");
        a.href = it.url;
        a.textContent = it.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.onclick = (e) => e.stopPropagation();
        const sub = document.createElement("div");
        sub.className = "wa-sub mono";
        sub.textContent = fmtDateTime(it.timestamp_ms);
        row.append(a, sub);
        row.onclick = () => jumpToMessageId(it.message_id);
        list.appendChild(row);
      }
      state.infoOffset += data.items.length;
      renderLoadMore();
    } else if (tab === "audit") {
      const data = await apiJson(
        `/api/archive/audit?archive=${encodeURIComponent(state.activeArchive)}&chat_jid=${encodeURIComponent(state.activeChatJid)}`
      );
      if (!data.items.length) {
        body.innerHTML = '<div class="wa-empty-note">No missing media for this chat.</div>';
        return;
      }
      const list = document.createElement("div");
      list.className = "wa-info-list";
      for (const it of data.items.slice(0, 500)) {
        const row = document.createElement("div");
        row.className = "wa-info-list-row";
        row.innerHTML = '<div class="mono" style="color:#e6a84c"></div><div class="wa-sub mono"></div>';
        row.children[0].textContent = it.missing_media_path;
        row.children[1].textContent = `${it.message_type} · ${fmtDateTime(it.timestamp_ms)}`;
        row.onclick = () => jumpToMessageId(it.id);
        list.appendChild(row);
      }
      body.innerHTML = "";
      body.appendChild(list);
    }
  } catch (err) {
    if (!append) body.innerHTML = `<div class="wa-empty-note">${err.message}</div>`;
  } finally {
    state.infoLoading = false;
  }
}

// ==================== MODAL & FULL-SCREEN LIGHTBOX ====================

function openModal({
  title,
  label,
  placeholder,
  value = "",
  hint = "",
  checkboxLabel = "",
  checkboxChecked = false,
  checkbox2Label = "",
  checkbox2Checked = false,
  onConfirm,
}) {
  $("modalTitle").textContent = title;
  $("modalLabel").textContent = label;
  $("modalInput").placeholder = placeholder;
  $("modalInput").value = value;
  $("modalHint").textContent = hint;
  $("modalCheckboxWrap").classList.toggle("hidden", !checkboxLabel);
  $("modalCheckboxLabel").textContent = checkboxLabel;
  $("modalCheckbox").checked = checkboxChecked;
  $("modalCheckbox2Wrap").classList.toggle("hidden", !checkbox2Label);
  $("modalCheckbox2Label").textContent = checkbox2Label;
  $("modalCheckbox2").checked = checkbox2Checked;
  $("modalError").textContent = "";
  $("modalError").classList.add("hidden");
  state.modalAction = onConfirm;
  $("modalOverlay").classList.remove("hidden");
  $("modalInput").focus();
}

function closeModal() {
  $("modalOverlay").classList.add("hidden");
  state.modalAction = null;
}

function renderLightbox() {
  const item = state.lightboxItems[state.lightboxIndex];
  if (!item) return;
  $("lightboxImg").src = blobUrl(item.sha256);
  $("lightboxDownload").href = blobUrl(item.sha256, true);
  $("lightboxTitle").textContent = item.sender || item.original_name || "Photo";
  $("lightboxMeta").textContent = `${fmtDateTime(item.timestamp_ms)} · ${fmtBytes(item.byte_size)} · ${state.lightboxIndex + 1}/${state.lightboxItems.length}`;
  $("btnLightboxPrev").disabled = state.lightboxIndex <= 0;
  $("btnLightboxNext").disabled = state.lightboxIndex >= state.lightboxItems.length - 1;
  $("lightboxCaption").textContent = item.caption || "";
  $("lightboxCaption").classList.toggle("hidden", !item.caption);
}

function openLightbox(items, index) {
  if (!items.length) return;
  state.lightboxItems = items;
  state.lightboxIndex = Math.max(0, Math.min(index, items.length - 1));
  renderLightbox();
  $("lightbox").classList.remove("hidden");
}

function closeLightbox() {
  $("lightbox").classList.add("hidden");
  $("lightboxImg").src = "";
}

function triggerExportDialog() {
  if (!state.activeArchive) {
    showError("Open an archive before exporting.");
    return;
  }
  const baseName = (state.archiveInfo?.filename || "export").replace(/\.waarchive$/i, "");
  $("exportOutputInput").value = `${baseName}-portable`;
  const canExe = Boolean(state.preflight?.pyinstaller_available);
  $("exportIncludeExe").disabled = !canExe;
  $("exportIncludeExe").checked = canExe;
  $("exportIncludeHtml").checked = true;
  $("exportIncludeExeLabel").textContent = canExe
    ? "Create Windows EXE launcher (Open-Chat.exe — 1-click open + auto-saves media/favorites.json + 1-click unpack)"
    : "Create Windows EXE launcher (install PyInstaller in venv to enable)";
  $("exportModalError").textContent = "";
  $("exportModalError").classList.add("hidden");
  $("exportModalOverlay").classList.remove("hidden");
  $("exportOutputInput").focus();
}

function closeExportModal() {
  $("exportModalOverlay").classList.add("hidden");
}

function triggerCompactDialog() {
  if (!state.activeArchive) {
    showError("Open an archive first.");
    return;
  }
  const enc = state.preflight?.video_encoder || "ffmpeg";
  openModal({
    title: `Compact Archive (${enc})`,
    label: "Minimum video size (MB)",
    placeholder: "5",
    value: "5",
    checkboxLabel:
      "Also optimize large JPEG/PNG photos to WebP (keeps transparency, skips stickers)",
    checkboxChecked: false,
    checkbox2Label:
      "Also convert large MP3/M4A audio to 64 kbps Opus (skips WhatsApp voice notes)",
    checkbox2Checked: false,
    hint: "Replaces media only when size drops meaningfully (>=15% video, >=20% photo/audio) and runs VACUUM to shrink the .waarchive file on disk.",
    onConfirm: async (val, checked, checked2) => {
      const targetArchive = state.activeArchive;
      const { job_id } = await apiJson("/api/archive/compact", {
        method: "POST",
        body: JSON.stringify({
          archive: targetArchive,
          min_mb: Number(val) || 5,
          compact_images: checked,
          compact_audio: checked2,
        }),
      });
      setMode("sync");
      await watchJob(job_id);
      await refreshPreflight();
      await selectArchive(targetArchive);
      setMode("reader");
    },
  });
}

// ==================== EVENT WIRING ====================

function bindEvents() {
  try {
    state.perspectiveFlipped = sessionStorage.getItem("wa_vault_flipped") === "1";
  } catch {}
  $("tabSync").onclick = () => setMode("sync");
  $("tabReader").onclick = () => setMode("reader");
  $("btnInstallAdb").onclick = handleInstallAdb;
  $("btnInstallFfmpeg").onclick = handleInstallFfmpeg;
  $("btnRefreshPreflight").onclick = refreshPreflight;
  $("btnDismissBanner").onclick = clearError;

  $("archiveSelect").onchange = async (ev) => {
    if (ev.target.value) {
      await selectArchive(ev.target.value);
      setMode("reader");
    }
  };

  $("btnOpenArchivePath").onclick = () => {
    openModal({
      title: "Open Archive",
      label: "Path to .waarchive file",
      placeholder: "/path/to/chat.waarchive",
      hint: "Opens an existing .waarchive file directly in read-only mode without extracting.",
      onConfirm: async (val) => {
        const info = await apiJson("/api/archives/open", {
          method: "POST",
          body: JSON.stringify({ path: val }),
        });
        await refreshPreflight();
        await selectArchive(info.path);
        setMode("reader");
      },
    });
  };

  $("btnPullDb").onclick = handlePullDb;
  $("btnInspect").onclick = handleInspectDb;
  $("btnToggleKeyVis").onclick = () => {
    const inp = $("inputHexKey");
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("btnToggleKeyVis").textContent = show ? "Hide" : "Show";
  };
  $("inputHexKey").addEventListener("input", () => {
    const hexOnly = $("inputHexKey").value.replace(/[^0-9a-fA-F]/g, "");
    $("hexKeyCount").textContent = `${hexOnly.length} / 64 hex chars`;
    $("hexKeyCount").style.color = hexOnly.length === 64 ? "var(--wa-green)" : "";
  });
  $("inputHexKey").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      handleInspectDb();
    }
  });
  $("btnCleanupTemp").onclick = handleCleanupTemp;
  $("syncChatFilter").oninput = renderSyncChats;
  $("btnSyncSelected").onclick = () => runSync([...state.selectedJids]);
  $("btnSyncAudit").onclick = () => loadSyncAudit(state.activeArchive);
  $("btnCloseSyncAudit").onclick = () => $("syncAuditSection").classList.add("hidden");

  $("checkAllChats").onchange = (ev) => {
    if (ev.target.checked) {
      for (const c of state.syncChats) state.selectedJids.add(c.jid);
    } else {
      state.selectedJids.clear();
    }
    renderSyncChats();
  };

  $("btnToggleLog").onclick = (ev) => {
    ev.stopPropagation();
    $("logDrawer").classList.toggle("collapsed");
  };
  $("btnOpenSyncedArchive").onclick = (ev) => {
    ev.stopPropagation();
    setMode("reader");
  };
  $("logDrawerToggle").onclick = () => $("logDrawer").classList.toggle("collapsed");

  // Reader wiring
  const sidebarEl = document.querySelector("#readerView .wa-sidebar");
  const applySidebarState = (collapsed) => {
    if (!sidebarEl) return;
    sidebarEl.classList.toggle("collapsed", collapsed);
    $("btnToggleSidebar").classList.toggle("active", collapsed);
    $("btnToggleSidebar").title = collapsed ? "Show chat list sidebar" : "Hide chat list sidebar";
  };
  try {
    applySidebarState(localStorage.getItem("wa_vault_sidebar_collapsed") === "1");
  } catch {}
  $("btnToggleSidebar").onclick = () => {
    if (!sidebarEl) return;
    const next = !sidebarEl.classList.contains("collapsed");
    applySidebarState(next);
    try {
      localStorage.setItem("wa_vault_sidebar_collapsed", next ? "1" : "0");
    } catch {}
  };

  $("readerChatFilter").addEventListener("input", () => {
    clearTimeout(sidebarSearchTimer);
    sidebarSearchTimer = setTimeout(runSidebarUnifiedSearch, 180);
  });
  $("btnSwapPerspective").onclick = () => {
    state.perspectiveFlipped = !state.perspectiveFlipped;
    try {
      sessionStorage.setItem("wa_vault_flipped", state.perspectiveFlipped ? "1" : "0");
    } catch {}
    updateChatHeaderSubtitle();
    renderTimeline();
    if (state.activeDrawer === "search") runSearch(false);
    if (state.activeDrawer === "info") loadInfoDrawer();
  };
  $("btnOpenStarred").onclick = () => {
    state.infoTab = "starred";
    if (state.activeDrawer !== "info") setRightDrawer("info");
    else loadInfoTab("starred", false);
  };
  $("btnToggleSearchDrawer").onclick = () => setRightDrawer("search");
  $("btnDockSearch").onclick = () => {
    if (state.activeDrawer !== "search") setRightDrawer("search");
    else $("inputSearch").focus();
  };
  $("btnToggleInfoDrawer").onclick = () => setRightDrawer("info");
  $("waChatHeaderIdentity").onclick = () => setRightDrawer("info");
  $("btnCloseSearchDrawer").onclick = () => setRightDrawer(null);
  $("btnCloseInfoDrawer").onclick = () => setRightDrawer(null);

  $("btnExportStatic").onclick = triggerExportDialog;
  $("btnInfoExport").onclick = triggerExportDialog;
  $("btnCompactArchive").onclick = triggerCompactDialog;
  $("btnInfoCompact").onclick = triggerCompactDialog;

  $("btnJumpFirst").onclick = () => loadMessagesPage({ mode: "oldest" });
  $("btnJumpLatest").onclick = () => loadMessagesPage({ mode: "latest" });
  $("btnJumpRandom").onclick = async () => {
    if (!state.chatMonths.length) return;
    const pick = state.chatMonths[Math.floor(Math.random() * state.chatMonths.length)];
    const jitter = Math.floor(Math.random() * 25) * 86400 * 1000;
    await loadMessagesPage({ mode: "jump", jumpTs: pick.first_ts_ms + jitter });
  };
  $("btnOpenMonths").onclick = (ev) => {
    ev.stopPropagation();
    $("waCalendarPopover").classList.add("hidden");
    const pop = $("waMonthPopover");
    const willOpen = pop.classList.contains("hidden");
    pop.classList.toggle("hidden", !willOpen);
    if (willOpen) renderMonthPopover();
  };

  $("btnOpenCalendar").onclick = (ev) => {
    ev.stopPropagation();
    $("waMonthPopover").classList.add("hidden");
    const pop = $("waCalendarPopover");
    const willOpen = pop.classList.contains("hidden");
    pop.classList.toggle("hidden", !willOpen);
    if (willOpen) renderCalendarPopover();
  };
  $("btnCalPrev").onclick = () => stepCalendarMonth(-1);
  $("btnCalNext").onclick = () => stepCalendarMonth(1);
  $("calYearSelect").onchange = () => {
    const y = $("calYearSelect").value;
    const m = $("calMonthSelect").value || "01";
    renderCalendarPopover(`${y}-${m}`);
  };
  $("calMonthSelect").onchange = () => {
    const y = $("calYearSelect").value;
    const m = $("calMonthSelect").value;
    renderCalendarPopover(`${y}-${m}`);
  };
  $("btnCalFirst").onclick = async () => {
    $("waCalendarPopover").classList.add("hidden");
    await loadMessagesPage({ mode: "oldest" });
  };
  $("btnCalLast").onclick = async () => {
    $("waCalendarPopover").classList.add("hidden");
    await loadMessagesPage({ mode: "latest" });
  };
  document.addEventListener("click", (ev) => {
    const calPop = $("waCalendarPopover");
    if (!calPop.classList.contains("hidden") && !ev.target.closest(".wa-cal-anchor")) {
      calPop.classList.add("hidden");
    }
    const moPop = $("waMonthPopover");
    if (!moPop.classList.contains("hidden") && !ev.target.closest(".wa-month-anchor")) {
      moPop.classList.add("hidden");
    }
  });

  $("btnScrollBottom").onclick = async () => {
    if (state.hasNewer) {
      await loadMessagesPage({ mode: "latest" });
    } else {
      const el = $("timelineMessages");
      el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    }
  };

  $("timelineMessages").addEventListener("scroll", (ev) => {
    const el = ev.target;
    updateScrollBottomVisibility();
    if (el.scrollTop < 350 && state.hasOlder && !state.loadingPage) {
      loadMessagesPage({ mode: "older" });
    } else if (
      el.scrollHeight - el.scrollTop - el.clientHeight < 350 &&
      state.hasNewer &&
      !state.loadingPage
    ) {
      loadMessagesPage({ mode: "newer" });
    }
  });

  // Search drawer wiring
  $("inputSearch").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => runSearch(false), 180);
  });
  $("inputSearch").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && state.searchHits.length) {
      ev.preventDefault();
      selectSearchHit(state.searchIndex + 1);
    }
  });
  $("searchSenderFilter").onchange = () => runSearch(false);
  $("searchSortFilter").onchange = () => runSearch(false);
  $("searchDateFrom").onchange = () => runSearch(false);
  $("searchDateTo").onchange = () => runSearch(false);
  $("btnToggleSearchDates").onclick = () => $("searchDateFilters").classList.toggle("hidden");
  $("btnSearchPrev").onclick = () => selectSearchHit(state.searchIndex - 1);
  $("btnSearchNext").onclick = () => selectSearchHit(state.searchIndex + 1);
  $("searchResultsList").addEventListener("scroll", (ev) => {
    const el = ev.target;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 240) {
      runSearch(true);
    }
  });

  document.querySelectorAll("[data-stype]").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll("[data-stype]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.searchType = btn.dataset.stype || "";
      runSearch(false);
    };
  });

  document.querySelectorAll("[data-overview-tab]").forEach((btn) => {
    btn.onclick = () => {
      const target = btn.dataset.overviewTab;
      document.querySelectorAll("[data-overview-tab]").forEach((b) => {
        const active = b.dataset.overviewTab === target;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", active ? "true" : "false");
      });
      $("infoOverviewStats").classList.toggle("hidden", target !== "stats");
      $("infoOverviewAliases").classList.toggle("hidden", target !== "aliases");
    };
  });

  document.querySelectorAll("[data-info-tab]").forEach((btn) => {
    btn.onclick = () => loadInfoTab(btn.dataset.infoTab, false);
  });
  const infoScrollEl = document.querySelector("#infoDrawer .wa-info-scroll");
  if (infoScrollEl) {
    infoScrollEl.addEventListener("scroll", (ev) => {
      const el = ev.target;
      if (el.scrollHeight - el.scrollTop - el.clientHeight < 320) {
        if (state.infoTab !== "audit") loadInfoTab(state.infoTab, true);
      }
    });
  }

  // Modal & Lightbox wiring
  $("btnExportModalClose").onclick = closeExportModal;
  $("btnExportModalCancel").onclick = closeExportModal;
  $("exportModalOverlay").onclick = (ev) => {
    if (ev.target === $("exportModalOverlay")) closeExportModal();
  };
  $("exportOutputInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      $("btnExportModalConfirm").click();
    }
  });
  $("btnExportModalConfirm").onclick = async () => {
    const errEl = $("exportModalError");
    errEl.classList.add("hidden");
    const outVal = $("exportOutputInput").value.trim();
    if (!outVal) {
      errEl.textContent = "Please enter an output folder path.";
      errEl.classList.remove("hidden");
      $("exportOutputInput").focus();
      return;
    }
    const modeRadio = document.querySelector('input[name="exportMode"]:checked');
    const packed = modeRadio ? modeRadio.value === "packed" : true;
    const includeHtml = $("exportIncludeHtml").checked;
    const includeExe = $("exportIncludeExe").checked && !$("exportIncludeExe").disabled;
    if (!includeHtml && !includeExe) {
      errEl.textContent = "Select at least one viewer (HTML or Windows EXE).";
      errEl.classList.remove("hidden");
      return;
    }
    closeExportModal();
    try {
      const { job_id } = await apiJson("/api/archive/export", {
        method: "POST",
        body: JSON.stringify({
          archive: state.activeArchive,
          output_dir: outVal,
          packed,
          include_html: includeHtml,
          include_exe: includeExe,
        }),
      });
      setMode("sync");
      const res = await watchJob(job_id);
      appendLog(`Portable export complete (${res.mode}): ${res.output_dir}`);
      $("btnOpenSyncedArchive").classList.remove("hidden");
    } catch (err) {
      showError(err.message);
    }
  };

  $("btnModalClose").onclick = closeModal;
  $("btnModalCancel").onclick = closeModal;
  $("modalOverlay").onclick = (ev) => {
    if (ev.target === $("modalOverlay")) closeModal();
  };
  $("modalInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      $("btnModalConfirm").click();
    }
  });
  $("btnModalConfirm").onclick = async () => {
    const errEl = $("modalError");
    errEl.classList.add("hidden");
    const val = $("modalInput").value.trim();
    const checked = $("modalCheckbox").checked;
    const checked2 = $("modalCheckbox2").checked;
    if (!val) {
      errEl.textContent = "Please enter a value.";
      errEl.classList.remove("hidden");
      $("modalInput").focus();
      return;
    }
    if (!state.modalAction) return;
    const action = state.modalAction;
    closeModal();
    try {
      await action(val, checked, checked2);
    } catch (err) {
      showError(err.message);
    }
  };

  $("btnLightboxClose").onclick = closeLightbox;
  $("btnLightboxPrev").onclick = () => {
    if (state.lightboxIndex > 0) {
      state.lightboxIndex -= 1;
      renderLightbox();
    }
  };
  $("btnLightboxNext").onclick = () => {
    if (state.lightboxIndex < state.lightboxItems.length - 1) {
      state.lightboxIndex += 1;
      renderLightbox();
    }
  };
  $("btnLightboxJump").onclick = async () => {
    const item = state.lightboxItems[state.lightboxIndex];
    closeLightbox();
    if (item) await jumpToMessageId(item.message_id);
  };
  $("lightbox").onclick = (ev) => {
    if (ev.target === $("lightbox") || ev.target.classList.contains("lightbox-stage")) {
      closeLightbox();
    }
  };

  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "f" && state.mode === "reader") {
      ev.preventDefault();
      if (state.activeDrawer !== "search") setRightDrawer("search");
      else $("inputSearch").focus();
      return;
    }
    if (!$("lightbox").classList.contains("hidden")) {
      if (ev.key === "ArrowLeft") $("btnLightboxPrev").click();
      if (ev.key === "ArrowRight") $("btnLightboxNext").click();
      if (ev.key === "Escape") closeLightbox();
      return;
    }
    if (ev.key === "Escape") {
      if (!$("waMonthPopover").classList.contains("hidden")) {
        $("waMonthPopover").classList.add("hidden");
        return;
      }
      if (!$("waCalendarPopover").classList.contains("hidden")) {
        $("waCalendarPopover").classList.add("hidden");
        return;
      }
      if (!$("exportModalOverlay").classList.contains("hidden")) {
        closeExportModal();
        return;
      }
      if (!$("modalOverlay").classList.contains("hidden")) {
        closeModal();
        return;
      }
      if (state.activeDrawer) setRightDrawer(null);
    }
  });
}

bindEvents();
refreshPreflight();
