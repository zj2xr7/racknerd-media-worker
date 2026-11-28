const state = {
  authenticated: false,
  sse: null,
  previewActress: "",
  previewWorks: [],
  previewTotalWorks: null,
  previewTotalPages: null,
  selectedCodes: new Set(),
  tasks: [],
  logs: [],
  taskFilter: "all",
  queuePaused: false,
};

const STATUS_META = {
  PENDING: { label: "排队中", cls: "badge-muted" },
  WAITING_DISK: { label: "等待磁盘释放", cls: "badge-warn" },
  FETCHING_PREVIEWS: { label: "抓取预览图", cls: "badge-info" },
  DOWNLOADING: { label: "aria2 下载中", cls: "badge-info" },
  UPLOADING: { label: "rclone 上传中", cls: "badge-info" },
  COMPLETED: { label: "已传 OneDrive", cls: "badge-ok" },
  PAUSED: { label: "已暂停", cls: "badge-muted" },
  CANCELLED: { label: "已取消", cls: "badge-muted" },
  SKIPPED_TOO_LARGE: { label: "超空间已跳过", cls: "badge-err" },
  FAILED_DOWNLOAD: { label: "下载失败", cls: "badge-err" },
  FAILED_UPLOAD: { label: "上传失败(可续传)", cls: "badge-err" },
  FAILED_STALLED: { label: "无速度超时", cls: "badge-warn" },
};

const $ = (id) => document.getElementById(id);

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const idx = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  return `${(n / 1024 ** idx).toFixed(idx >= 2 ? 2 : 0)} ${units[idx]}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (resp.status === 401) {
    handleUnauthenticated();
    throw new Error("未登录或会话已过期");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `请求失败 (${resp.status})`);
  }
  return data;
}

function handleUnauthenticated() {
  state.authenticated = false;
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  $("app-shell").classList.add("hidden");
  $("login-overlay").classList.remove("hidden");
}

function showApp() {
  state.authenticated = true;
  $("login-overlay").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  loadSettings();
  connectSSE();
}

function connectSSE() {
  if (state.sse) state.sse.close();
  const dot = $("sse-dot");
  const statusText = $("sse-status-text");
  dot.classList.remove("online");
  statusText.textContent = "SSE 连接中...";

  const es = new EventSource("/api/events");
  state.sse = es;

  es.onopen = () => {
    dot.classList.add("online");
    statusText.textContent = "实时同步中";
  };

  es.onmessage = (event) => {
    try {
      const snap = JSON.parse(event.data);
      if (snap.status) renderSystemStatus(snap.status);
      if (snap.tasks) {
        state.tasks = snap.tasks;
        renderTasks();
      }
      if (snap.logs) {
        state.logs = snap.logs;
        renderLogs();
      }
    } catch (err) {
      console.error("SSE parse error", err);
    }
  };

  es.onerror = () => {
    dot.classList.remove("online");
    statusText.textContent = "连接断开，自动重连...";
  };
}

function renderSystemStatus(status) {
  state.queuePaused = Boolean(status.queue_paused);
  $("btn-toggle-queue").textContent = state.queuePaused ? "恢复队列" : "暂停队列";
  const qBadge = $("queue-badge");
  qBadge.textContent = state.queuePaused ? "已暂停" : "运行中";
  qBadge.className = `badge ${state.queuePaused ? "badge-warn" : "badge-ok"}`;

  const d = status.disk;
  const freeGb = d.free_bytes / 1024 ** 3;
  const minGb = d.min_free_bytes / 1024 ** 3;
  const usedPct = d.total_bytes > 0 ? Math.min(100, (d.used_bytes / d.total_bytes) * 100) : 0;

  $("disk-free-text").textContent = `${freeGb.toFixed(2)} GB 可用`;
  $("disk-detail").textContent = `单任务上限 ${formatBytes(d.usable_bytes)}（安全余量 ${minGb.toFixed(1)} GB）`;
  $("disk-local-used").textContent = `临时目录 ${formatBytes(d.local_download_dir_bytes)}`;

  const bar = $("disk-bar");
  bar.style.width = `${usedPct.toFixed(1)}%`;
  bar.className = "progress-fill";
  if (freeGb <= minGb) bar.classList.add("danger");
  else if (freeGb <= minGb + 2.0) bar.classList.add("warn");

  $("speed-dl").textContent = `${formatBytes(status.active_download_speed)}/s`;
  $("speed-ul").textContent = `${formatBytes(status.active_upload_speed)}/s`;

  const bw = status.bandwidth;
  const todayTotal = (bw.today_downloaded_bytes || 0) + (bw.today_uploaded_bytes || 0);
  const monthTotal = (bw.month_downloaded_bytes || 0) + (bw.month_uploaded_bytes || 0);
  $("bw-today").textContent = formatBytes(todayTotal);
  $("bw-month").textContent = formatBytes(monthTotal);

  const c = status.counts || {};
  const active = (c.FETCHING_PREVIEWS || 0) + (c.DOWNLOADING || 0) + (c.UPLOADING || 0);
  const pending = (c.PENDING || 0) + (c.WAITING_DISK || 0);
  const done = c.COMPLETED || 0;
  const failed = (c.FAILED_DOWNLOAD || 0) + (c.FAILED_UPLOAD || 0) + (c.FAILED_STALLED || 0) + (c.SKIPPED_TOO_LARGE || 0);

  $("cnt-active").textContent = active;
  $("cnt-pending").textContent = pending;
  $("cnt-done").textContent = done;
  $("cnt-failed").textContent = failed;
}

function getFilteredPreviewWorks() {
  const onlyTorrent = $("flt-has-torrent").checked;
  const onlyFits = $("flt-fits-disk").checked;
  const hideDone = $("flt-hide-done").checked;
  const sortMode = $("preview-sort") ? $("preview-sort").value : "page";

  const list = state.previewWorks.filter((w) => {
    if (hideDone && w.already_completed) return false;
    const sel = w.selected_torrent_index !== null ? w.torrents[w.selected_torrent_index] : null;
    if (onlyTorrent && !sel) return false;
    if (onlyFits && sel && !sel.fits_disk_limit) return false;
    return true;
  });

  if (sortMode === "date_desc") {
    return [...list].sort((a, b) => (b.release_date || "").localeCompare(a.release_date || ""));
  }
  if (sortMode === "date_asc") {
    return [...list].sort((a, b) => (a.release_date || "9999").localeCompare(b.release_date || "9999"));
  }
  if (sortMode === "seeders_desc") {
    return [...list].sort((a, b) => {
      const sa = a.selected_torrent_index !== null && a.torrents[a.selected_torrent_index] ? a.torrents[a.selected_torrent_index].seeders : -1;
      const sb = b.selected_torrent_index !== null && b.torrents[b.selected_torrent_index] ? b.torrents[b.selected_torrent_index].seeders : -1;
      return sb - sa;
    });
  }
  return list;
}

function buildProxyImageUrl(rawUrl) {
  if (!rawUrl) return "";
  return `/api/search/image-proxy?url=${encodeURIComponent(rawUrl)}`;
}

function renderPreviewTable() {
  const section = $("preview-section");
  if (!state.previewWorks.length) {
    section.classList.add("hidden");
    return;
  }
  section.classList.remove("hidden");

  const filtered = getFilteredPreviewWorks();
  const totalInfo =
    state.previewTotalWorks && state.previewTotalPages
      ? `（Netflav 共 ${state.previewTotalWorks} 部 / ${state.previewTotalPages} 页）`
      : state.previewTotalWorks
      ? `（Netflav 共 ${state.previewTotalWorks} 部）`
      : "";
  $("preview-summary").textContent = `${state.previewActress}：本次抓到 ${state.previewWorks.length} 部${totalInfo}，当前显示 ${filtered.length} 部`;
  $("selected-count").textContent = state.selectedCodes.size;

  const tbody = $("preview-tbody");
  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-state">当前筛选条件下没有匹配作品，可取消勾选上方过滤条件查看全部。</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered
    .map((w) => {
      const selIdx = w.selected_torrent_index;
      const sel = selIdx !== null && w.torrents[selIdx] ? w.torrents[selIdx] : null;
      const checked = state.selectedCodes.has(w.code) ? "checked" : "";
      const disabled = !sel ? "disabled" : "";

      const thumb = w.cover_url
        ? `<img class="cover-thumb" src="${escapeHtml(buildProxyImageUrl(w.cover_url))}" loading="lazy" alt="${escapeHtml(w.code)}" />`
        : `<div class="cover-placeholder">无封面</div>`;

      let torrentCell = `<span class="badge badge-muted">未找到 offkab 种子</span>`;
      if (w.torrents.length) {
        const opts = w.torrents
          .map((t, i) => {
            const subTag = t.has_chinese_sub ? "[中字] " : "";
            const limitTag = t.fits_disk_limit ? "" : "[超磁盘上限] ";
            const sizeDisp = t.size_text || (t.size_bytes > 0 ? formatBytes(t.size_bytes) : "体积未知");
            return `<option value="${i}" ${i === selIdx ? "selected" : ""}>${escapeHtml(
              `${limitTag}${subTag}${t.title} (${sizeDisp}, S:${t.seeders})`
            )}</option>`;
          })
          .join("");
        torrentCell = `<select class="torrent-select" data-code="${escapeHtml(w.code)}">${opts}</select>`;
      }

      const selSizeDisp = sel ? (sel.size_text || (sel.size_bytes > 0 ? formatBytes(sel.size_bytes) : "体积未知")) : "";
      const sizeCell = sel
        ? `<div><strong class="mono ${sel.fits_disk_limit ? "" : "accent-red"}">${escapeHtml(
            selSizeDisp
          )}</strong></div><div class="small muted">做种: ${sel.seeders}</div>${
            sel.fits_disk_limit ? "" : '<span class="badge badge-err">超空间</span>'
          }`
        : `<span class="muted">--</span>`;

      const statusBadges = [
        w.source_page ? `<span class="badge badge-muted">P${w.source_page}</span>` : "",
        w.already_completed ? '<span class="badge badge-ok">已下载</span>' : "",
        w.preview_urls?.length ? `<span class="badge badge-info">${w.preview_urls.length} 张预览图</span>` : "",
      ].join(" ");

      return `
        <tr>
          <td><input type="checkbox" class="work-chk" data-code="${escapeHtml(w.code)}" ${checked} ${disabled} /></td>
          <td>${thumb}</td>
          <td>
            <div><strong class="mono">${escapeHtml(w.code)}</strong> ${statusBadges}</div>
            <div class="small muted">${escapeHtml(w.title || "无标题")}</div>
            <div class="small muted">${escapeHtml(w.release_date || "")}</div>
          </td>
          <td>${torrentCell}</td>
          <td>${sizeCell}</td>
          <td>
            <button type="button" class="btn btn-secondary btn-sm btn-all-uploaders" data-code="${escapeHtml(w.code)}" title="不限发布者重新检索该番号">搜全站</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderTasks() {
  const container = $("tasks-list");
  const filtered = state.tasks.filter((t) => {
    if (state.taskFilter === "all") return true;
    if (state.taskFilter === "active") return ["FETCHING_PREVIEWS", "DOWNLOADING", "UPLOADING"].includes(t.status);
    if (state.taskFilter === "pending") return ["PENDING", "WAITING_DISK", "PAUSED"].includes(t.status);
    if (state.taskFilter === "completed") return t.status === "COMPLETED";
    if (state.taskFilter === "failed") {
      return ["FAILED_DOWNLOAD", "FAILED_UPLOAD", "FAILED_STALLED", "SKIPPED_TOO_LARGE", "CANCELLED"].includes(t.status);
    }
    return true;
  });

  if (!filtered.length) {
    container.innerHTML = `<div class="empty-state">当前分类下暂无任务。</div>`;
    return;
  }

  container.innerHTML = filtered
    .map((t) => {
      const meta = STATUS_META[t.status] || { label: t.status, cls: "badge-muted" };
      const isActive = ["FETCHING_PREVIEWS", "DOWNLOADING", "UPLOADING", "PENDING", "WAITING_DISK"].includes(t.status);
      const canRetry = ["FAILED_DOWNLOAD", "FAILED_UPLOAD", "FAILED_STALLED", "CANCELLED", "SKIPPED_TOO_LARGE"].includes(t.status);

      return `
        <div class="task-card">
          <div class="task-head">
            <div class="task-title-group">
              <strong class="mono">${escapeHtml(t.code)}</strong>
              <span class="badge badge-muted">${escapeHtml(t.actress_name)}</span>
              <span class="badge ${meta.cls}">${meta.label}</span>
              <span class="small muted mono">${formatBytes(t.expected_size_bytes)}</span>
            </div>
            <div class="action-group">
              ${canRetry ? `<button class="btn btn-secondary btn-sm btn-task-retry" data-id="${t.id}">${t.status === "FAILED_UPLOAD" ? "续传 OneDrive" : "重试"}</button>` : ""}
              ${isActive ? `<button class="btn btn-danger btn-sm btn-task-cancel" data-id="${t.id}">取消</button>` : ""}
              ${!isActive ? `<button class="btn btn-ghost btn-sm btn-task-delete" data-id="${t.id}">删除记录</button>` : ""}
            </div>
          </div>

          <div class="small muted">${escapeHtml(t.torrent_title || t.title || "")}</div>

          <div class="task-bars">
            <div class="bar-block">
              <div class="bar-label">
                <span>aria2 下载：${Number(t.download_progress || 0).toFixed(1)}%</span>
                <span class="mono">${formatBytes(t.download_speed)}/s ${t.seeders ? `· S:${t.seeders}` : ""}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width: ${Math.min(100, t.download_progress || 0)}%"></div>
              </div>
            </div>

            <div class="bar-block">
              <div class="bar-label">
                <span>rclone 上传 OneDrive：${Number(t.upload_progress || 0).toFixed(1)}%</span>
                <span class="mono">${formatBytes(t.upload_speed)}/s</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width: ${Math.min(100, t.upload_progress || 0)}%"></div>
              </div>
            </div>
          </div>

          ${t.remote_path ? `<div class="small muted mono">OneDrive: ${escapeHtml(t.remote_path)}</div>` : ""}
          ${t.error_message ? `<div class="error-text">${escapeHtml(t.error_message)}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderLogs() {
  const box = $("logs-container");
  if (!state.logs.length) {
    box.innerHTML = `<div class="muted">暂无日志</div>`;
    return;
  }
  box.innerHTML = state.logs
    .map(
      (l) =>
        `<div class="log-line log-${escapeHtml(l.level)}">[${escapeHtml(
          l.created_at.replace("T", " ").replace("+00:00", "Z")
        )}] [${escapeHtml(l.level)}] ${escapeHtml(l.message)}</div>`
    )
    .join("");
}

async function loadSettings() {
  try {
    const s = await api("/api/settings");
    $("set-remote").value = s.rclone_remote;
    $("set-base-path").value = s.rclone_base_path;
    $("set-min-free").value = s.min_free_disk_gb;
    $("set-max-size").value = s.max_torrent_size_gb;
    $("set-stall").value = s.stall_timeout_minutes;
    $("set-uploader").value = s.sukebei_uploader;
    $("set-prefer-sub").checked = Boolean(s.prefer_chinese_sub);
    $("search-uploader").value = s.sukebei_uploader;
    $("import-uploader").value = s.sukebei_uploader;
  } catch (err) {
    console.error(err);
  }
}

function handleSearchResult(res) {
  const alertEl = $("search-alert");
  if (res.warning) {
    alertEl.textContent = res.warning;
    alertEl.classList.remove("hidden");
  } else {
    alertEl.classList.add("hidden");
  }

  if (res.blocked) {
    $("import-drawer").classList.remove("hidden");
    $("import-actress").value = res.actress_name || "";
  }

  state.previewActress = res.actress_name;
  state.previewWorks = res.works || [];
  state.previewTotalWorks = res.total_works ?? null;
  state.previewTotalPages = res.total_pages ?? null;
  state.selectedCodes = new Set();

  // Auto-select valid downloadable items
  for (const w of state.previewWorks) {
    const sel = w.selected_torrent_index !== null ? w.torrents[w.selected_torrent_index] : null;
    if (!w.already_completed && sel && sel.fits_disk_limit && sel.seeders > 0) {
      state.selectedCodes.add(w.code);
    }
  }
  renderPreviewTable();
}

function bindEvents() {
  // Login
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("login-error");
    errEl.classList.add("hidden");
    try {
      await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password: $("login-password").value }),
      });
      $("login-password").value = "";
      showApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("btn-logout").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    handleUnauthenticated();
  });

  // Tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  // Queue Pause/Resume & Cleanup
  $("btn-toggle-queue").addEventListener("click", async () => {
    const endpoint = state.queuePaused ? "/api/queue/resume" : "/api/queue/pause";
    await api(endpoint, { method: "POST" });
    showToast(state.queuePaused ? "队列已恢复" : "队列已暂停");
  });

  $("btn-cleanup").addEventListener("click", async () => {
    const res = await api("/api/system/cleanup", { method: "POST" });
    showToast(`已清理 ${res.removed_items} 项残留，释放 ${formatBytes(res.freed_bytes)}`);
  });

  // Auto-sync page range when pasting a Netflav URL containing ?page=N
  $("search-query").addEventListener("input", () => {
    const val = $("search-query").value.trim();
    if (!val.startsWith("http")) return;
    try {
      const u = new URL(val);
      const p = Number(u.searchParams.get("page"));
      if (Number.isInteger(p) && p >= 1 && p <= 200) {
        $("search-page-start").value = p;
        $("search-page-end").value = p;
      }
    } catch {
      // ignore partial URL
    }
  });

  // Actress Search
  $("search-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const startPage = Math.max(1, Number($("search-page-start").value) || 1);
    let endPage = Math.max(startPage, Number($("search-page-end").value) || startPage);
    if (endPage - startPage + 1 > 20) {
      endPage = startPage + 19;
      showToast("单次最多连续抓取 20 页，已自动截断结束页");
    }
    $("search-page-start").value = startPage;
    $("search-page-end").value = endPage;

    const btn = $("btn-search");
    btn.disabled = true;
    btn.textContent = `抓取第 ${startPage}-${endPage} 页...`;
    try {
      const res = await api("/api/search/actress", {
        method: "POST",
        body: JSON.stringify({
          query: $("search-query").value.trim(),
          start_page: startPage,
          end_page: endPage,
          uploader: $("search-uploader").value.trim(),
          fetch_torrents: true,
        }),
      });
      handleSearchResult(res);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "抓取作品并匹配种子";
    }
  });

  $("btn-toggle-import").addEventListener("click", () => {
    $("import-drawer").classList.toggle("hidden");
  });

  $("btn-run-import").addEventListener("click", async () => {
    const actress = $("import-actress").value.trim();
    const raw = $("import-content").value.trim();
    if (!actress || !raw) {
      showToast("请填写女优名称和导入内容");
      return;
    }
    const btn = $("btn-run-import");
    btn.disabled = true;
    btn.textContent = "解析匹配中...";
    try {
      const res = await api("/api/search/import", {
        method: "POST",
        body: JSON.stringify({
          actress_name: actress,
          raw_content: raw,
          uploader: $("import-uploader").value.trim(),
          fetch_torrents: true,
        }),
      });
      handleSearchResult(res);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "解析并匹配 offkab 种子";
    }
  });

  // Preview Filters, Sort & Image Fallback
  ["flt-has-torrent", "flt-fits-disk", "flt-hide-done", "preview-sort"].forEach((id) => {
    $(id).addEventListener("change", renderPreviewTable);
  });

  $("preview-tbody").addEventListener(
    "error",
    (e) => {
      const img = e.target;
      if (img && img.tagName === "IMG" && img.classList.contains("cover-thumb")) {
        const placeholder = document.createElement("div");
        placeholder.className = "cover-placeholder";
        placeholder.textContent = "无预览";
        img.replaceWith(placeholder);
      }
    },
    true
  );

  $("chk-all-visible").addEventListener("change", (e) => {
    const visible = getFilteredPreviewWorks();
    for (const w of visible) {
      const sel = w.selected_torrent_index !== null ? w.torrents[w.selected_torrent_index] : null;
      if (!sel) continue;
      if (e.target.checked) state.selectedCodes.add(w.code);
      else state.selectedCodes.delete(w.code);
    }
    renderPreviewTable();
  });

  $("btn-select-valid").addEventListener("click", () => {
    for (const w of getFilteredPreviewWorks()) {
      const sel = w.selected_torrent_index !== null ? w.torrents[w.selected_torrent_index] : null;
      if (sel && sel.fits_disk_limit && !w.already_completed) {
        state.selectedCodes.add(w.code);
      }
    }
    renderPreviewTable();
  });

  $("btn-deselect-all").addEventListener("click", () => {
    state.selectedCodes.clear();
    renderPreviewTable();
  });

  $("preview-tbody").addEventListener("change", (e) => {
    if (e.target.classList.contains("work-chk")) {
      const code = e.target.dataset.code;
      if (e.target.checked) state.selectedCodes.add(code);
      else state.selectedCodes.delete(code);
      $("selected-count").textContent = state.selectedCodes.size;
    } else if (e.target.classList.contains("torrent-select")) {
      const code = e.target.dataset.code;
      const work = state.previewWorks.find((w) => w.code === code);
      if (work) {
        work.selected_torrent_index = Number(e.target.value);
        renderPreviewTable();
      }
    }
  });

  $("preview-tbody").addEventListener("click", async (e) => {
    const btn = e.target.closest(".btn-all-uploaders");
    if (!btn) return;
    const code = btn.dataset.code;
    btn.disabled = true;
    btn.textContent = "检索中";
    try {
      const list = await api("/api/search/torrents", {
        method: "POST",
        body: JSON.stringify({ code, uploader: "" }),
      });
      const work = state.previewWorks.find((w) => w.code === code);
      if (work) {
        work.torrents = list;
        work.selected_torrent_index = list.length ? 0 : null;
        renderPreviewTable();
      }
      showToast(`${code} 找到 ${list.length} 个全站种子`);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "搜全站";
    }
  });

  // Enqueue Selected
  $("btn-enqueue").addEventListener("click", async () => {
    const items = [];
    for (const w of state.previewWorks) {
      if (!state.selectedCodes.has(w.code)) continue;
      const sel = w.selected_torrent_index !== null ? w.torrents[w.selected_torrent_index] : null;
      if (!sel) continue;
      items.push({
        actress_name: w.actress_name || state.previewActress,
        code: w.code,
        title: w.title,
        release_date: w.release_date,
        cover_url: w.cover_url,
        preview_urls: w.preview_urls || [],
        source_url: w.source_url,
        torrent_title: sel.title,
        torrent_url: sel.torrent_url,
        magnet_uri: sel.magnet_uri,
        info_hash: sel.info_hash,
        expected_size_bytes: sel.size_bytes,
      });
    }
    if (!items.length) {
      showToast("请先勾选至少一个有种子的作品");
      return;
    }
    try {
      const created = await api("/api/tasks/enqueue", {
        method: "POST",
        body: JSON.stringify({ items }),
      });
      showToast(`已成功将 ${created.length} 个任务加入队列`);
      state.selectedCodes.clear();
      renderPreviewTable();
      // Switch to Queue tab
      document.querySelector('.tab[data-tab="queue"]').click();
    } catch (err) {
      showToast(err.message);
    }
  });

  // Task Filters & Actions
  $("task-filter-pills").addEventListener("click", (e) => {
    const pill = e.target.closest(".pill");
    if (!pill) return;
    document.querySelectorAll("#task-filter-pills .pill").forEach((p) => p.classList.remove("active"));
    pill.classList.add("active");
    state.taskFilter = pill.dataset.filter;
    renderTasks();
  });

  $("tasks-list").addEventListener("click", async (e) => {
    const cancelBtn = e.target.closest(".btn-task-cancel");
    const retryBtn = e.target.closest(".btn-task-retry");
    const delBtn = e.target.closest(".btn-task-delete");
    try {
      if (cancelBtn) {
        await api(`/api/tasks/${cancelBtn.dataset.id}/cancel`, { method: "POST" });
        showToast("任务已取消并清理本地临时文件");
      } else if (retryBtn) {
        await api(`/api/tasks/${retryBtn.dataset.id}/retry`, { method: "POST" });
        showToast("任务已重新加入执行队列");
      } else if (delBtn) {
        await api(`/api/tasks/${delBtn.dataset.id}`, { method: "DELETE" });
        showToast("记录已删除");
      }
    } catch (err) {
      showToast(err.message);
    }
  });

  // Settings & Health Check
  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({
          rclone_remote: $("set-remote").value.trim(),
          rclone_base_path: $("set-base-path").value.trim(),
          min_free_disk_gb: Number($("set-min-free").value),
          max_torrent_size_gb: Number($("set-max-size").value),
          stall_timeout_minutes: Number($("set-stall").value),
          sukebei_uploader: $("set-uploader").value.trim(),
          prefer_chinese_sub: $("set-prefer-sub").checked,
        }),
      });
      showToast("运行参数已保存并立即生效");
    } catch (err) {
      showToast(err.message);
    }
  });

  $("btn-health-check").addEventListener("click", async () => {
    const box = $("health-result");
    box.classList.remove("hidden");
    box.textContent = "正在检测 aria2 RPC 与 rclone OneDrive 连通性...";
    try {
      const res = await api("/api/system/health-check");
      const a = res.aria2;
      const r = res.rclone;
      const ariaHtml = a.ok
        ? `<div class="accent-green">✓ aria2 正常（版本 ${escapeHtml(a.version)}）</div>`
        : `<div class="accent-red">✗ aria2 异常：${escapeHtml(a.error)}</div>`;
      const quota = r.quota || {};
      const rcloneHtml = r.ok
        ? `<div class="accent-green">✓ rclone (${escapeHtml(r.remote)}:) 正常（OneDrive 剩余 ${formatBytes(quota.free)} / 总计 ${formatBytes(quota.total)}）</div>`
        : `<div class="accent-red">✗ rclone 异常：${escapeHtml(r.error)}</div>`;
      box.innerHTML = ariaHtml + rcloneHtml;
    } catch (err) {
      box.innerHTML = `<div class="accent-red">检测失败：${escapeHtml(err.message)}</div>`;
    }
  });
}

async function init() {
  bindEvents();
  try {
    const res = await fetch("/api/auth/me").then((r) => r.json());
    if (res.authenticated) {
      showApp();
    } else {
      handleUnauthenticated();
    }
  } catch {
    handleUnauthenticated();
  }
}

init();
