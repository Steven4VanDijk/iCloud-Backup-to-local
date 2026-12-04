(() => {
  const urlParams = new URLSearchParams(window.location.search);
  const AUTH_TOKEN = urlParams.get("token") || "";
  if (urlParams.has("token") && window.history && window.history.replaceState) {
    window.history.replaceState({}, document.title, window.location.pathname);
  }
  const hasNativeBridge = Boolean(
    window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.native
  );

  const state = {
    settings: {},
    storage: {},
    drives: [],
    accounts: [],
    auth: {},
    telemetry: {},
    runs: [],
    automation: {},
    galleryFilter: "all",
    spacePlan: null,
    modalItemPath: "",
    selectedSmsDeviceId: null,
    addingProfile: false,
    pollTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  const SVG_ICONS = {
    cloud: `<svg class="ico ico-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/></svg>`,
    lock: `<svg class="ico ico-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>`,
    key: `<svg class="ico ico-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/></svg>`,
  };

  function applySidebarCollapsed(_collapsed) {
    // Single-page navigation has no left sidebar
  }

  function applyDashboardWidgets(widgets) {
    const w = Object.assign(
      {
        progress: true,
        net_speed: true,
        disk_speed: true,
        drive_usage: true,
        backup_time: true,
        speed_chart: true,
        current_file: true,
        preflight: true,
        activity_log: true,
      },
      widgets || {}
    );
    document.querySelectorAll("[data-widget]").forEach((cb) => {
      cb.checked = w[cb.dataset.widget] !== false;
    });
    document.querySelectorAll("[data-widget-panel]").forEach((panel) => {
      const key = panel.dataset.widgetPanel;
      if (key === "preflight") return; // preflight also depends on scan presence
      panel.classList.toggle("hidden", w[key] === false);
    });
    const anyKpi = ["net_speed", "disk_speed", "drive_usage", "backup_time"].some((k) => w[k] !== false);
    if ($("kpiGridWrap")) $("kpiGridWrap").classList.toggle("hidden", !anyKpi);
  }

  function applyDashboardOrder(order) {
    const o = order || {};
    const homeFlow = $("homeFlow");
    if (homeFlow && Array.isArray(o.home)) {
      o.home.forEach((id) => {
        const el = homeFlow.querySelector(`:scope > [data-home-id="${CSS.escape(id)}"]`);
        if (el) homeFlow.appendChild(el);
      });
    }
    const kpiWrap = $("kpiGridWrap");
    if (kpiWrap && Array.isArray(o.kpis)) {
      o.kpis.forEach((id) => {
        const el = kpiWrap.querySelector(`:scope > [data-kpi-id="${CSS.escape(id)}"]`);
        if (el) kpiWrap.appendChild(el);
      });
    }
  }

  function readDashboardOrder() {
    const homeFlow = $("homeFlow");
    const kpiWrap = $("kpiGridWrap");
    return {
      home: homeFlow
        ? Array.from(homeFlow.querySelectorAll(":scope > [data-home-id]")).map((el) => el.dataset.homeId)
        : [],
      kpis: kpiWrap
        ? Array.from(kpiWrap.querySelectorAll(":scope > [data-kpi-id]")).map((el) => el.dataset.kpiId)
        : [],
    };
  }
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
    return `${(b / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 2)} ${units[i]}`;
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "--:--:--";
    const total = Math.max(0, Math.floor(Number(sec)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return [h, m, s].map((v) => String(v).padStart(2, "0")).join(":");
  }

  function showToast(msg) {
    const el = $("toastBanner");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (AUTH_TOKEN) headers["X-Vault-Token"] = AUTH_TOKEN;
    if (opts.body && typeof opts.body === "object" && !(opts.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(path, { ...opts, headers });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { raw: text };
    }
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function authedUrl(path) {
    const sep = path.includes("?") ? "&" : "?";
    return AUTH_TOKEN ? `${path}${sep}token=${encodeURIComponent(AUTH_TOKEN)}` : path;
  }

  function postNative(payload) {
    if (hasNativeBridge) {
      window.webkit.messageHandlers.native.postMessage(payload);
      return true;
    }
    return false;
  }

  window.__onNativeFolderPicked = async (chosenPath) => {
    if (!chosenPath) return;
    try {
      const res = await api("/api/settings", {
        method: "POST",
        body: { target_dir: chosenPath },
      });
      state.settings = res.settings;
      state.storage = res.storage;
      $("inputTargetDir").value = chosenPath;
      hydrateSettingsForms();
      renderStorageBar();
      renderDrives();
      if (res.auto_tune) {
        const at = res.auto_tune;
        const spd = at.write_mbytes_s != null ? ` • ${at.write_mbytes_s} MB/s` : "";
        showToast(`Destination set — Auto-tuned for ${at.device_type}${spd} (${at.recommended_concurrency} streams)`);
      } else {
        showToast(`Destination set to ${chosenPath}`);
      }
    } catch (err) {
      showToast(err.message);
    }
  };

  window.__onNativeFileSaved = (res) => {
    if (res && res.ok) showToast(`Report saved to ${res.path}`);
  };

  window.__openSettingsTab = () => openSettings(state.lastSettingsPane || "storage");
  window.__pickDestination = () => pickFolder();

  function pickFolder() {
    if (!postNative({ action: "pickFolder", currentPath: state.settings.target_dir || "/Volumes" })) {
      openSettings("storage");
      $("inputTargetDir").focus();
      showToast("Enter or choose a storage path in Storage settings.");
    }
  }

  function goHome() {
    $("tab-dashboard").classList.add("active");
    $("tab-settings").classList.remove("active");
    if ($("btnOpenSettings")) $("btnOpenSettings").classList.remove("primary");
  }

  function openSettings(paneName = "storage") {
    state.lastSettingsPane = paneName;
    $("tab-dashboard").classList.remove("active");
    $("tab-settings").classList.add("active");
    if ($("btnOpenSettings")) $("btnOpenSettings").classList.add("primary");

    document.querySelectorAll("#settingsSegmentedBar .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.settingsPane === paneName);
    });
    document.querySelectorAll(".settings-pane").forEach((p) => {
      p.classList.toggle("active", p.id === `pane-${paneName}`);
    });
    if (paneName === "gallery") loadGallery();
    if (paneName === "verify") loadVerifyInitial();
    if (paneName === "automation") loadAutomation();
    if (paneName === "storage") refreshDrives();
  }

  // Unified tab router (Home vs Settings panes)
  function switchTab(tabName) {
    if (tabName === "dashboard" || tabName === "home") {
      goHome();
    } else {
      openSettings(tabName || "storage");
    }
  }

  function goToSignIn() {
    switchTab("account");
    setTimeout(() => {
      if (state.auth && state.auth.requires_mfa) {
        $("mfaCodeInput").focus();
      } else if (!$("acctAppleId").value) {
        $("acctAppleId").focus();
      } else {
        $("acctPassword").focus();
      }
    }, 50);
  }

  // Theme
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme || "auto");
    $("themeSelect").value = theme || "auto";
  }

  // Renderers
  function renderStorageBar() {
    const st = state.storage || {};
    const path = state.settings.target_dir || st.target_path || "—";
    $("dashDriveKind").textContent = st.is_internal ? "Internal" : "External";
    $("dashDriveName").textContent = st.volume_name || "Storage";
    $("dashDriveFree").textContent = st.free_bytes ? `${fmtBytes(st.free_bytes)} free` : "";
    $("dashTargetPath").textContent = path;

    const pct = Number(st.used_percent || 0);
    $("kpiDrivePctBadge").textContent = `${pct.toFixed(1)}%`;
    $("kpiDriveFreeVal").textContent = `${fmtBytes(st.free_bytes)} Free`;
    $("kpiDriveSub").textContent = `${fmtBytes(st.used_bytes)} used of ${fmtBytes(st.total_bytes)}`;
    const bar = $("kpiDriveBar");
    bar.style.width = `${Math.min(100, pct)}%`;
    bar.classList.toggle("high", pct >= 80 && pct < 92);
    bar.classList.toggle("full", pct >= 92);
  }

  function renderTelemetry() {
    const t = state.telemetry || {};
    const st = t.state || "idle";
    const pct = Number(t.progress_percent || 0);

    // Sidebar status
    $("sidebarStateText").textContent = st.replace("_", " ").toUpperCase();
    $("sidebarPctText").textContent = `${pct.toFixed(0)}%`;
    $("sidebarDot").className = `dot ${st}`;

    $("sleepGuardText").textContent = state.settings.prevent_sleep ? "Sleep Guard On" : "Sleep Guard Off";

    const busy = ["scanning", "running", "paused", "authenticating"].includes(st);
    const paused = st === "paused";
    $("btnDryRun").disabled = busy;
    $("btnStartBackup").disabled = busy;
    $("btnPauseBackup").classList.toggle("hidden", !busy || paused);
    $("btnResumeBackup").classList.toggle("hidden", !paused);
    $("btnCancelBackup").classList.toggle("hidden", !busy);

    // Ring & hero progress
    const scanning = Boolean(t.streaming_scan_active);
    const circ = 314.159;
    $("heroRingFg").style.strokeDashoffset = String(circ * (1 - Math.min(100, pct) / 100));
    $("heroPct").textContent = `${pct.toFixed(1)}%`;
    if ($("heroRingSub")) $("heroRingSub").textContent = scanning ? "SCANNING" : "COMPLETE";
    $("heroLinearBar").style.width = `${Math.min(100, pct)}%`;
    $("heroItems").textContent = scanning
      ? `${t.completed_items || 0} / ${t.total_items || 0}+ (scanning ${t.scanned_library_assets || 0}/${t.library_total_items || 0})`
      : `${t.completed_items || 0} / ${t.total_items || 0}`;
    $("heroBytes").textContent = scanning
      ? `${fmtBytes(t.downloaded_bytes)} / ${fmtBytes(t.download_target_bytes)}+ (scanning…)`
      : `${fmtBytes(t.downloaded_bytes)} / ${fmtBytes(t.download_target_bytes)}`;
    $("heroBreakdown").textContent = `${t.downloaded_items || 0} / ${t.skipped_items || 0} / ${t.failed_items || 0}`;

    // Network & Disk KPIs
    $("kpiNetSpeed").textContent = `${Number(t.net_mbytes_s || 0).toFixed(2)} MB/s`;
    $("kpiNetSub").textContent = `${Number(t.net_mbps || 0).toFixed(1)} Mbps • Peak ${Number(t.peak_net_mbytes_s || 0).toFixed(2)} MB/s`;
    $("kpiSysNet").textContent = `System RX: ${Number(t.sys_net_mbytes_s || 0).toFixed(2)} MB/s`;

    $("kpiDiskSpeed").textContent = `${Number(t.disk_write_mbytes_s || 0).toFixed(2)} MB/s`;
    $("kpiDiskSub").textContent = `Avg ${Number(t.avg_disk_mbytes_s || 0).toFixed(2)} • Peak ${Number(t.peak_disk_mbytes_s || 0).toFixed(2)} MB/s`;
    if (t.last_drive_benchmark) {
      const b = t.last_drive_benchmark;
      $("kpiBenchNote").textContent = `Bench (${b.volume_name}): W ${b.write_mbytes_s} / R ${b.read_mbytes_s} MB/s`;
    }

    // Time KPIs
    $("kpiElapsed").textContent = fmtDuration(t.elapsed_seconds);
    if (scanning) {
      $("kpiEta").textContent = "Scanning…";
      if ($("kpiEtaSec")) {
        if (t.scan_eta_seconds != null) {
          const sEta = Math.max(0, Math.round(Number(t.scan_eta_seconds))).toLocaleString();
          $("kpiEtaSec").textContent = `Exact ETA in ~${sEta}s (${t.scanned_library_assets || 0}/${t.library_total_items || 0})`;
        } else {
          $("kpiEtaSec").textContent = `Finalizing totals (${t.scanned_library_assets || 0}/${t.library_total_items || 0})…`;
        }
      }
    } else {
      $("kpiEta").textContent = t.eta_seconds != null ? fmtDuration(t.eta_seconds) : (st === "running" ? "Calculating…" : "--:--:--");
      if ($("kpiEtaSec")) {
        if (t.eta_seconds != null) {
          const secs = Math.max(0, Math.round(Number(t.eta_seconds))).toLocaleString();
          $("kpiEtaSec").textContent = `${secs}s left`;
        } else {
          $("kpiEtaSec").textContent = st === "running" ? "Measuring speed…" : "—";
        }
      }
    }
    const bw = Number(state.settings.bandwidth_limit_mbps || 0);
    $("kpiLimitNote").textContent = bw > 0 ? `Bandwidth Cap: ${bw} Mbps` : "Bandwidth: Unlimited";

    // Current file
    $("curFileBadge").textContent = (t.current_file_type || st).toUpperCase();
    $("curFileName").textContent = t.current_file || "Waiting for transfer…";
    if ($("curFilePhaseLine")) {
      const rawPhase = String(t.phase_detail || "").trim();
      const colonIdx = rawPhase.indexOf(": ");
      const phaseSummary =
        colonIdx > 0 && (rawPhase.startsWith("Downloading (") || rawPhase.startsWith("Streaming ("))
          ? rawPhase.slice(0, colonIdx)
          : rawPhase || (st === "idle" ? "Ready" : st);
      $("curFilePhaseLine").textContent = phaseSummary;
    }
    const fpct = Number(t.current_file_percent || 0);
    $("curFileBar").style.width = `${fpct}%`;
    $("curFileBytes").textContent = `${fmtBytes(t.current_file_bytes)} / ${fmtBytes(t.current_file_total)}`;
    $("curFilePct").textContent = `${fpct.toFixed(1)}%`;

    // Error banner
    const errBox = $("errorAlertBox");
    if (t.error_message) {
      errBox.textContent = t.error_message;
      errBox.classList.remove("hidden");
    } else {
      errBox.classList.add("hidden");
    }

    renderSpeedChart(t.history || []);
    renderPreflight(t.preflight_summary);
    renderLiveLogs(t.logs || []);
  }

  function renderSpeedChart(history) {
    const svg = $("speedChartSvg");
    const W = 640;
    const H = 190;
    const padL = 38;
    const padR = 12;
    const padT = 14;
    const padB = 22;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const maxVal = Math.max(
      5,
      ...history.map((h) => Math.max(h.net_mbytes_s || 0, h.disk_mbytes_s || 0))
    );
    const ceilVal = Math.ceil(maxVal * 1.15);

    const gridLines = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
      const y = padT + plotH * (1 - frac);
      const label = (ceilVal * frac).toFixed(0);
      return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.16)" stroke-dasharray="3 3"/>
              <text x="${padL - 6}" y="${y + 4}" text-anchor="end" fill="#94a3b8" font-size="10">${label}</text>`;
    });

    if (history.length < 2) {
      svg.innerHTML = `${gridLines.join("")}<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="#94a3b8" font-size="12">Live speed curve appears while backing up…</text>`;
      return;
    }

    const stepX = plotW / Math.max(1, history.length - 1);
    const pts = (key) =>
      history
        .map((h, i) => {
          const x = padL + i * stepX;
          const y = padT + plotH * (1 - Math.min(1, (h[key] || 0) / ceilVal));
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(" ");

    const netPts = pts("net_mbytes_s");
    const diskPts = pts("disk_mbytes_s");
    const areaNet = `${padL},${padT + plotH} ${netPts} ${(padL + (history.length - 1) * stepX).toFixed(1)},${padT + plotH}`;

    svg.innerHTML = `
      ${gridLines.join("")}
      <polygon points="${areaNet}" fill="rgba(56,189,248,0.14)"/>
      <polyline points="${netPts}" fill="none" stroke="#38bdf8" stroke-width="2.2" stroke-linejoin="round"/>
      <polyline points="${diskPts}" fill="none" stroke="#10b981" stroke-width="2" stroke-linejoin="round" stroke-dasharray="5 3"/>
      <text x="${W - padR}" y="${H - 4}" text-anchor="end" fill="#94a3b8" font-size="10">Last ${history.length}s (MB/s)</text>
    `;
  }

  function renderPreflight(pf) {
    const card = $("preflightCard");
    const w = state.settings.dashboard_widgets || {};
    if (!pf || w.preflight === false) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const badge = $("preflightSpaceBadge");
    badge.className = `badge ${pf.enough_space ? "ok" : "danger"}`;
    badge.textContent = pf.enough_space
      ? `Space OK (Post-Backup ${pf.projected_used_percent}%)`
      : `Short by ${fmtBytes(pf.shortfall_bytes)}`;

    $("preflightStatsGrid").innerHTML = `
      <div class="pf-box"><div class="muted small">Total Scanned</div><strong class="mono-num">${pf.total_assets} items</strong></div>
      <div class="pf-box"><div class="muted small">Photos / Videos / Live</div><strong class="mono-num">${pf.photo_count} / ${pf.video_count} / ${pf.live_photo_count}</strong></div>
      <div class="pf-box"><div class="muted small">Already Backed Up</div><strong class="mono-num">${pf.already_backed_up_count} (${fmtBytes(pf.already_backed_up_bytes)})</strong></div>
      <div class="pf-box"><div class="muted small">To Download</div><strong class="mono-num accent">${pf.to_download_count} (${fmtBytes(pf.to_download_bytes)})</strong></div>
    `;

    const rows = (pf.preview_items || []).slice(0, 80);
    $("preflightPreviewBody").innerHTML = rows.length
      ? rows
          .map(
            (r) =>
              `<tr><td class="mono-text">${esc(r.filename)}</td><td>${esc(r.media_type)}</td><td class="mono-text small">${esc(r.rel_path)}</td><td class="mono-num">${fmtBytes(r.size_bytes)}</td></tr>`
          )
          .join("")
      : `<tr><td colspan="4" class="muted">No missing items — backup is already up to date!</td></tr>`;
  }

  function renderLiveLogs(logs) {
    const box = $("liveLogBox");
    $("logCountLabel").textContent = `${logs.length} entries`;
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    box.innerHTML = logs
      .map((l) => {
        const dt = new Date(l.ts * 1000).toLocaleTimeString();
        return `<div class="log-line ${esc(l.level)}"><span class="muted">[${dt}]</span><span>${esc(l.message)}</span></div>`;
      })
      .join("");
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  function renderDrives() {
    const grid = $("drivesGrid");
    const activeTarget = state.settings.target_dir || "";
    grid.innerHTML = (state.drives || [])
      .map((d) => {
        const selected = activeTarget === d.suggested_path || activeTarget.startsWith(d.mount_point === "/" ? "/Users" : d.mount_point);
        return `
        <div class="card drive-card ${selected ? "selected" : ""}" tabindex="0" role="button" aria-label="Select ${esc(d.volume_name)}" data-path="${esc(d.suggested_path)}">
          <div class="card-head">
            <div>
              <span class="drive-pill">${esc(d.device_type || d.kind)} • ${esc(d.protocol)} • ${esc(d.recommended_concurrency || 4)} streams</span>
              <div class="drive-title mt-sm">${esc(d.volume_name)}</div>
            </div>
            <span class="badge mono-num">${Number(d.used_percent).toFixed(1)}%</span>
          </div>
          <div class="mini-bar-track"><div class="mini-bar-fill" style="width:${Math.min(100, d.used_percent)}%"></div></div>
          <div class="meta-row mt-sm small">
            <span class="muted">${fmtBytes(d.free_bytes)} free of ${fmtBytes(d.total_bytes)}</span>
            <span class="mono-text">${esc(d.filesystem)}</span>
          </div>
          <div class="mono-text small muted mt-sm">${esc(d.suggested_path)}</div>
          <div class="mt-md">
            <button class="btn ${selected ? "primary" : "secondary"} small-btn use-drive-btn" data-path="${esc(d.suggested_path)}">${selected ? "Selected" : "Use This Drive"}</button>
          </div>
        </div>`;
      })
      .join("");

    grid.querySelectorAll(".drive-card").forEach((card) => {
      card.addEventListener("keydown", async (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          await window.__onNativeFolderPicked(card.dataset.path);
        }
      });
    });

    grid.querySelectorAll(".use-drive-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        await window.__onNativeFolderPicked(btn.dataset.path);
      });
    });

    // Populate automation drive selector
    const sel = $("autoDriveSelect");
    const curUuid = state.automation.mount_uuid || "";
    sel.innerHTML = `<option value="">Any mounted destination drive</option>` + (state.drives || [])
      .filter((d) => !d.is_internal)
      .map((d) => `<option value="${esc(d.volume_uuid)}" data-name="${esc(d.volume_name)}" ${d.volume_uuid === curUuid ? "selected" : ""}>${esc(d.volume_name)} (${fmtBytes(d.free_bytes)} free)</option>`)
      .join("");
  }

  function renderAuthAndAccounts() {
    const auth = state.auth || {};
    const acct = auth.account;
    const topBtn = $("authHeaderBadge");
    const topIcon = $("authHeaderIcon");
    const topLabel = $("authHeaderLabel");

    if (auth.requires_mfa) {
      topIcon.innerHTML = SVG_ICONS.key;
      topLabel.textContent = "2FA Required · Enter Code";
      topBtn.className = "badge auth-btn warning";
    } else if (auth.authenticated && acct) {
      const displayName = acct.label || acct.apple_id;
      topIcon.innerHTML = SVG_ICONS.cloud;
      topLabel.textContent = displayName;
      topBtn.className = "badge auth-btn ok";
    } else if (acct) {
      const displayName = acct.label || acct.apple_id;
      topIcon.innerHTML = SVG_ICONS.lock;
      topLabel.textContent = `${displayName} · Sign In`;
      topBtn.className = "badge auth-btn warning";
    } else {
      topIcon.innerHTML = SVG_ICONS.lock;
      topLabel.textContent = "Not Signed In · Sign In";
      topBtn.className = "badge auth-btn warning";
    }

    // MFA card: strictly shown only when required
    const mfaCard = $("mfaCard");
    if (auth.requires_mfa && auth.mfa) {
      mfaCard.classList.remove("hidden");
      $("mfaErrorBox").textContent = auth.mfa.error || "";
      const devs = auth.mfa.devices || [];
      const devSig = JSON.stringify(devs);
      if ($("mfaDevicesBox").dataset.sig !== devSig) {
        $("mfaDevicesBox").dataset.sig = devSig;
        $("mfaDevicesBox").innerHTML = devs.length
          ? `<div class="small muted mb-xs">Or send SMS code to:</div>` +
            devs
              .map(
                (d) =>
                  `<button class="btn secondary small-btn sms-btn" data-id="${esc(d.id)}" style="margin:4px 6px 0 0">SMS ${esc(d.label)}</button>`
              )
              .join("")
          : "";
        $("mfaDevicesBox").querySelectorAll(".sms-btn").forEach((b) => {
          b.addEventListener("click", async () => {
            try {
              const res = await api("/api/accounts/sms", {
                method: "POST",
                body: { account_id: auth.mfa.account_id, device_id: b.dataset.id },
              });
              if (res.ok) {
                state.selectedSmsDeviceId = b.dataset.id;
                showToast("SMS verification code sent.");
              } else {
                showToast(res.error);
              }
            } catch (err) {
              showToast(err.message);
            }
          });
        });
      }
    } else {
      mfaCard.classList.add("hidden");
      $("mfaDevicesBox").dataset.sig = "";
      state.selectedSmsDeviceId = null;
    }

    // Saved profiles card at top when signed in or profiles exist; hide Sign-In card unless adding profile
    const accts = state.accounts || [];
    const showSaved = accts.length > 0;
    $("savedAccountsCard").classList.toggle("hidden", !showSaved);
    const hideSignIn = Boolean(auth.authenticated) && !state.addingProfile;
    $("signInCard").classList.toggle("hidden", hideSignIn);
    $("btnCancelAddProfile").classList.toggle("hidden", !state.addingProfile || !auth.authenticated);
    const acctsSig = JSON.stringify(accts.map((a) => [a.id, a.is_active, a.apple_id, a.label]));
    if ($("accountsListBox").dataset.sig === acctsSig) return;
    $("accountsListBox").dataset.sig = acctsSig;
    $("accountsListBox").innerHTML = accts.length
      ? accts
          .map(
            (a) => `
          <div class="acct-row ${a.is_active ? "active" : ""}">
            <div>
              <strong>${esc(a.label || a.apple_id)}</strong>
              <div class="small muted">${esc(a.apple_id)}</div>
            </div>
            <div class="btn-group">
              ${a.is_active ? `<span class="badge ok">Active</span>` : `<button class="btn secondary small-btn act-btn" data-id="${a.id}">Switch</button>`}
              <button class="btn danger small-btn del-acct-btn" data-id="${a.id}">Remove</button>
            </div>
          </div>`
          )
          .join("")
      : "";

    $("accountsListBox").querySelectorAll(".act-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await api("/api/accounts/activate", { method: "POST", body: { account_id: Number(b.dataset.id) } });
        state.accounts = res.accounts;
        state.auth = res.auth;
        renderAuthAndAccounts();
      });
    });
    $("accountsListBox").querySelectorAll(".del-acct-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await api(`/api/accounts/${b.dataset.id}`, { method: "DELETE" });
        state.accounts = res.accounts;
        state.auth = res.auth;
        renderAuthAndAccounts();
      });
    });
  }

  function hydrateSettingsForms() {
    const s = state.settings || {};
    $("inputTargetDir").value = s.target_dir || "";
    $("fltFolderPreset").value = s.folder_preset || "ymd";
    $("fltFolderStructure").value = s.folder_structure || "{:%Y/%m/%d}";
    $("fltSize").value = s.size || "original";
    $("fltRawPolicy").value = s.raw_policy || "as-is";
    $("fltLpSize").value = s.live_photo_size || "original";
    $("fltLpPolicy").value = s.live_photo_mov_policy || "suffix";
    $("fltPhotos").checked = Boolean(s.include_photos);
    $("fltVideos").checked = Boolean(s.include_videos);
    $("fltLive").checked = Boolean(s.include_live_photos);
    $("fltScreenshots").checked = Boolean(s.include_screenshots);
    $("fltExif").checked = Boolean(s.set_exif_datetime);
    $("fltXmp").checked = Boolean(s.xmp_sidecar);
    $("fltUnicode").checked = Boolean(s.keep_unicode);
    $("fltSleep").checked = Boolean(s.prevent_sleep);
    $("fltRecent").value = s.recent_limit || 0;
    $("fltUntilFound").value = s.until_found || 0;
    $("fltCreatedAfter").value = s.created_after || "";
    $("fltCreatedBefore").value = s.created_before || "";
    $("fltExclude").value = s.exclude_patterns || "";
    const conc = String(s.download_concurrency || 4);
    const autoTune = s.auto_tune_concurrency !== false;
    if ($("fltConcurrency")) $("fltConcurrency").value = conc;
    if ($("dashConcurrencySel")) $("dashConcurrencySel").value = conc;
    if ($("dashAutoTuneChk")) $("dashAutoTuneChk").checked = autoTune;
    if ($("fltAutoTuneChk")) $("fltAutoTuneChk").checked = autoTune;
    if ($("autoTuneBadge")) {
      const st = state.storage || {};
      const devLabel = st.device_type || (st.is_internal ? "Internal SSD" : "External Drive");
      $("autoTuneBadge").textContent = autoTune
        ? `Auto: ${devLabel} -> ${conc} Streams`
        : `Manual: ${conc} Streams`;
    }
    if ($("selLibrary")) $("selLibrary").value = s.library || "__ALL__";
    const bw = Number(s.bandwidth_limit_mbps || 0);
    $("bwSlider").value = bw;
    $("bwLabel").textContent = bw > 0 ? `${bw} Mbps` : "Unlimited";
    updateFolderPreview();
    applyTheme(s.theme || "auto");
    applySidebarCollapsed(s.sidebar_collapsed);
    applyDashboardWidgets(s.dashboard_widgets);
    applyDashboardOrder(s.dashboard_order);
  }

  function updateFolderPreview() {
    const fmt = ($("fltFolderStructure").value || "{:%Y/%m/%d}").trim();
    const album = $("selAlbum").value || "Vacation";
    let rel = "2026/12/04";
    if (fmt.toLowerCase() === "none") rel = "";
    else {
      rel = fmt
        .replace("{album}", album)
        .replace("{:%Y/%m/%d}", "2026/12/04")
        .replace("{:%Y/%m}", "2026/12")
        .replace("{:%Y}", "2026");
    }
    $("folderPreviewPath").textContent = `Preview: ${state.settings.target_dir || "/Volumes/SSD/iCloud Vault"}/${rel ? rel + "/" : ""}IMG_1024.HEIC`;
  }

  function renderRunsHistory() {
    $("runsHistoryBody").innerHTML = (state.runs || []).length
      ? state.runs
          .map(
            (r) => `<tr>
              <td class="small">${new Date(r.started_at * 1000).toLocaleString()}</td>
              <td><span class="badge ${r.status === "completed" ? "ok" : r.status === "error" ? "danger" : ""}">${esc(r.status)}</span></td>
              <td class="mono-num">${r.completed_items} (${fmtBytes(r.downloaded_bytes)})</td>
              <td class="mono-num">${Number(r.avg_net_mbps || 0).toFixed(1)} Mbps</td>
              <td class="mono-num">${fmtDuration(r.elapsed_seconds)}</td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="5" class="muted">No backup runs recorded yet.</td></tr>`;
  }

  async function refreshDrives() {
    const res = await api("/api/storage/drives");
    state.drives = res.drives || [];
    renderDrives();
  }

  async function loadVerifyInitial() {
    const [runsRes, failRes] = await Promise.all([api("/api/runs"), api("/api/verify/failed")]);
    state.runs = runsRes.runs || [];
    renderRunsHistory();
    const failed = failRes.failed_items || [];
    $("audFailed").textContent = String(failed.length);
    if (failed.length) {
      $("auditIssuesBody").innerHTML = failed
        .map((f) => `<tr><td class="mono-text">${esc(f.rel_path)}</td><td class="danger-text">${esc(f.error_msg || "Failed")}</td></tr>`)
        .join("");
    }
  }

  async function loadGallery() {
    const q = $("gallerySearch").value || "";
    const res = await api(`/api/gallery/items?filter=${encodeURIComponent(state.galleryFilter)}&q=${encodeURIComponent(q)}&limit=150`);
    const items = res.items || [];
    $("galleryCountNote").textContent = `Showing ${items.length} of ${res.total} backed-up items in ${res.target_dir}`;
    $("galleryGrid").innerHTML = items.length
      ? items
          .map(
            (it) => `
          <div class="gal-item" tabindex="0" role="button" aria-label="Preview ${esc(it.filename)}" data-rel="${esc(it.rel_path)}" data-full="${esc(it.full_path)}" data-type="${esc(it.media_type)}" data-size="${it.size_bytes}" data-sha="${esc(it.sha256)}">
            <img loading="lazy" src="${authedUrl(`/api/gallery/thumb?path=${encodeURIComponent(it.rel_path)}`)}" alt="${esc(it.filename)}" />
            <span class="gal-badge">${it.media_type === "video" ? "VIDEO" : it.media_type === "live" ? "LIVE" : "IMG"}</span>
            <div class="gal-cap">${esc(it.filename)}</div>
          </div>`
          )
          .join("")
      : `<div class="muted small" style="padding:18px">No backed-up media found in destination yet.</div>`;

    const galleryCards = Array.from($("galleryGrid").querySelectorAll(".gal-item"));
    const openGalleryIndex = (idx) => {
      const card = galleryCards[idx];
      if (!card) return;
      state.modalIndex = idx;
      state.modalItemPath = card.dataset.full;
      const rel = card.dataset.rel;
      const mtype = card.dataset.type;
      const url = authedUrl(`/api/gallery/media?path=${encodeURIComponent(rel)}`);
      $("modalTitle").textContent = rel;
      $("modalMeta").textContent = `${fmtBytes(card.dataset.size)}${card.dataset.sha ? " • SHA-256: " + card.dataset.sha.slice(0, 16) + "…" : ""}`;
      $("modalMediaBody").innerHTML =
        mtype === "photo"
          ? `<img src="${url}" alt="${esc(rel)}" />`
          : `<video src="${url}" controls autoplay playsinline></video>`;
      $("mediaModal").classList.remove("hidden");
    };
    state._openGalleryIndex = openGalleryIndex;
    state._galleryCardsLen = galleryCards.length;

    galleryCards.forEach((card, idx) => {
      card.addEventListener("click", () => openGalleryIndex(idx));
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openGalleryIndex(idx);
        }
      });
    });
  }

  async function loadAutomation() {
    const res = await api("/api/automation");
    state.automation = res;
    $("autoEnabled").checked = Boolean(res.enabled);
    $("autoOnMount").checked = Boolean(res.on_mount);
    $("autoSchedule").value = res.schedule || "daily";
    $("autoHour").value = res.hour ?? 2;
    $("autoMinute").value = res.minute ?? 0;
    $("autoStatusNote").textContent = res.plist_exists
      ? `Active macOS LaunchAgent installed at ${res.plist_path}`
      : "No LaunchAgent currently installed.";
    $("autoLogBox").textContent = res.recent_log || "No background runs logged yet.";
    renderDrives();
  }

  async function exportReport(fmt) {
    if (hasNativeBridge) {
      const data = await api(`/api/report/export?format=${fmt}&raw=1`);
      postNative({ action: "saveFile", filename: data.filename, content: data.content });
    } else {
      window.open(authedUrl(`/api/report/export?format=${fmt}`), "_blank");
    }
  }

  // Event Wiring
  function bindEvents() {
    $("authHeaderBadge").addEventListener("click", goToSignIn);
    $("btnOpenSettings").addEventListener("click", () => openSettings(state.lastSettingsPane || "storage"));
    $("btnBackHome").addEventListener("click", goHome);
    $("btnGoHomeBrand").addEventListener("click", goHome);
    document.querySelectorAll("#settingsSegmentedBar .seg-btn").forEach((btn) =>
      btn.addEventListener("click", () => openSettings(btn.dataset.settingsPane))
    );

    $("btnCustomizeDash").addEventListener("click", () => {
      $("dashCustomizePanel").classList.toggle("hidden");
    });
    $("btnCloseCustomize").addEventListener("click", () => {
      $("dashCustomizePanel").classList.add("hidden");
    });

    // Home page Edit / Drag-and-Drop / Done rearrangement
    let editingHomeLayout = false;
    let draggedEl = null;
    let draggedContainer = null;

    function setupDragContainer(container, selector) {
      if (!container) return;
      container.addEventListener("dragstart", (e) => {
        if (!editingHomeLayout) return;
        const item = e.target.closest(selector);
        if (!item || item.parentElement !== container) return;
        draggedEl = item;
        draggedContainer = container;
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", item.dataset.homeId || item.dataset.kpiId || "");
        e.stopPropagation();
      });
      container.addEventListener("dragover", (e) => {
        if (!editingHomeLayout || !draggedEl || draggedContainer !== container) return;
        const target = e.target.closest(selector);
        if (!target || target === draggedEl || target.parentElement !== container) return;
        e.preventDefault();
        container.querySelectorAll(".drag-over").forEach((el) => el.classList.remove("drag-over"));
        target.classList.add("drag-over");
      });
      container.addEventListener("dragleave", (e) => {
        const target = e.target.closest(selector);
        if (target) target.classList.remove("drag-over");
      });
      container.addEventListener("drop", (e) => {
        if (!editingHomeLayout || !draggedEl || draggedContainer !== container) return;
        const target = e.target.closest(selector);
        container.querySelectorAll(".drag-over").forEach((el) => el.classList.remove("drag-over"));
        if (!target || target === draggedEl || target.parentElement !== container) return;
        e.preventDefault();
        e.stopPropagation();
        const children = Array.from(container.children);
        const dragIdx = children.indexOf(draggedEl);
        const dropIdx = children.indexOf(target);
        if (dragIdx < dropIdx) {
          container.insertBefore(draggedEl, target.nextSibling);
        } else {
          container.insertBefore(draggedEl, target);
        }
      });
      container.addEventListener("dragend", () => {
        container.querySelectorAll(".drag-over").forEach((el) => el.classList.remove("drag-over"));
        draggedEl = null;
        draggedContainer = null;
      });
    }

    setupDragContainer($("homeFlow"), "[data-home-id]");
    setupDragContainer($("kpiGridWrap"), "[data-kpi-id]");

    $("btnEditLayout").addEventListener("click", async () => {
      editingHomeLayout = !editingHomeLayout;
      const dash = $("tab-dashboard");
      dash.classList.toggle("editing-layout", editingHomeLayout);
      document.querySelectorAll("#homeFlow > [data-home-id], #kpiGridWrap > [data-kpi-id]").forEach((el) => {
        el.draggable = editingHomeLayout;
      });
      const btn = $("btnEditLayout");
      const label = btn.querySelector("span");
      btn.classList.toggle("primary", editingHomeLayout);
      btn.classList.toggle("secondary", !editingHomeLayout);
      if (label) label.textContent = editingHomeLayout ? "Done" : "Edit";
      if (!editingHomeLayout) {
        const nextOrder = readDashboardOrder();
        const res = await api("/api/settings", { method: "POST", body: { dashboard_order: nextOrder } });
        state.settings = res.settings;
        showToast("Home layout saved.");
      } else {
        showToast("Drag cards to rearrange, then click Done.");
      }
    });

    document.querySelectorAll("[data-widget]").forEach((cb) => {
      cb.addEventListener("change", async () => {
        const nextWidgets = Object.assign({}, state.settings.dashboard_widgets || {});
        document.querySelectorAll("[data-widget]").forEach((el) => {
          nextWidgets[el.dataset.widget] = el.checked;
        });
        applyDashboardWidgets(nextWidgets);
        const res = await api("/api/settings", { method: "POST", body: { dashboard_widgets: nextWidgets } });
        state.settings = res.settings;
        renderPreflight(state.telemetry.preflight_summary);
      });
    });

    async function runAutoTune(outEl = null) {
      try {
        showToast("Detecting drive type & write speed…");
        const res = await api("/api/storage/auto-tune", { method: "POST", body: { force: true } });
        state.settings = res.settings;
        state.storage = res.storage;
        hydrateSettingsForms();
        const p = res.profile;
        const spd = p.write_mbytes_s != null ? ` (${p.write_mbytes_s} MB/s write)` : "";
        const msg = `${p.volume_name}: ${p.device_type}${spd} -> ${p.recommended_concurrency} parallel streams`;
        if (outEl) outEl.textContent = msg;
        showToast(msg);
      } catch (err) {
        showToast(err.message);
      }
    }

    $("dashConcurrencySel").addEventListener("change", async (e) => {
      const val = Number(e.target.value || 4);
      const res = await api("/api/settings", {
        method: "POST",
        body: { download_concurrency: val, auto_tune_concurrency: false },
      });
      state.settings = res.settings;
      hydrateSettingsForms();
      showToast(`Manual override: ${val} parallel streams.`);
    });

    const onAutoTuneToggle = async (checked) => {
      if (checked) {
        await runAutoTune($("benchResultBox"));
      } else {
        const res = await api("/api/settings", { method: "POST", body: { auto_tune_concurrency: false } });
        state.settings = res.settings;
        hydrateSettingsForms();
        showToast("Auto-detect disabled (manual stream selection).");
      }
    };
    $("dashAutoTuneChk").addEventListener("change", (e) => onAutoTuneToggle(e.target.checked));
    $("fltAutoTuneChk").addEventListener("change", (e) => onAutoTuneToggle(e.target.checked));
    $("btnAutoTuneDash").addEventListener("click", () => runAutoTune($("benchResultBox")));
    $("btnAutoTuneStorage").addEventListener("click", () => runAutoTune($("benchResultBox")));

    $("themeSelect").addEventListener("change", async (e) => {
      applyTheme(e.target.value);
      await api("/api/settings", { method: "POST", body: { theme: e.target.value } });
    });

    $("btnPickFolderDash").addEventListener("click", pickFolder);
    $("btnPickFolderStorage").addEventListener("click", pickFolder);

    $("btnDryRun").addEventListener("click", async () => {
      try {
        await api("/api/backup/dry-run", { method: "POST" });
        showToast("Started Pre-Flight Dry Run scan…");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnStartBackup").addEventListener("click", async () => {
      try {
        await api("/api/backup/start", { method: "POST", body: { use_cached_plan: false } });
        showToast("Backup started!");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnStartFromPreflight").addEventListener("click", async () => {
      try {
        await api("/api/backup/start", { method: "POST", body: { use_cached_plan: true } });
        showToast("Starting verified Pre-Flight queue…");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnPauseBackup").addEventListener("click", () => api("/api/backup/pause", { method: "POST" }));
    $("btnResumeBackup").addEventListener("click", () => api("/api/backup/resume", { method: "POST" }));
    $("btnCancelBackup").addEventListener("click", () => api("/api/backup/cancel", { method: "POST" }));

    const runBench = async (outEl) => {
      try {
        showToast("Running 32 MB drive write/read benchmark…");
        const res = await api("/api/storage/benchmark", { method: "POST", body: { size_mb: 32 } });
        const msg = `${res.volume_name}: Write ${res.write_mbytes_s} MB/s • Read ${res.read_mbytes_s} MB/s`;
        if (outEl) outEl.textContent = msg;
        showToast(msg);
      } catch (err) {
        showToast(err.message);
      }
    };
    $("btnQuickBench").addEventListener("click", () => runBench(null));
    $("btnRunBenchStorage").addEventListener("click", () => runBench($("benchResultBox")));

    $("btnRefreshDrives").addEventListener("click", refreshDrives);
    $("btnSaveTargetDir").addEventListener("click", () => window.__onNativeFolderPicked($("inputTargetDir").value));

    // Account & 2FA
    $("btnShowAddProfile").addEventListener("click", () => {
      state.addingProfile = true;
      $("acctLabel").value = "";
      $("acctAppleId").value = "";
      $("acctPassword").value = "";
      $("authFeedback").textContent = "";
      renderAuthAndAccounts();
      setTimeout(() => $("acctLabel").focus(), 40);
    });

    $("btnCancelAddProfile").addEventListener("click", () => {
      state.addingProfile = false;
      renderAuthAndAccounts();
    });

    $("btnSignIn").addEventListener("click", async () => {
      const fb = $("authFeedback");
      fb.textContent = "Connecting to iCloud…";
      try {
        const res = await api("/api/accounts/auth", {
          method: "POST",
          body: {
            label: $("acctLabel").value,
            apple_id: $("acctAppleId").value,
            password: $("acctPassword").value || null,
            domain: $("acctDomain") ? $("acctDomain").value : "com",
            default_library: state.settings.library || "PrimarySync",
            save_in_keychain: true,
            adp_web_access: $("acctAdp") ? $("acctAdp").checked : false,
          },
        });
        state.accounts = res.accounts || [];
        state.auth = res;
        $("acctPassword").value = "";
        if (res.authenticated) state.addingProfile = false;
        renderAuthAndAccounts();
        fb.textContent = res.authenticated
          ? "Signed in securely!"
          : (res.error || (res.requires_mfa ? "Enter the 6-digit 2FA code below." : "Sign-in paused."));
        if (res.requires_mfa) {
          setTimeout(() => $("mfaCodeInput").focus(), 40);
        }
      } catch (err) {
        fb.textContent = err.message;
      }
    });

    $("btnVerifyMfa").addEventListener("click", async () => {
      try {
        const res = await api("/api/accounts/mfa", {
          method: "POST",
          body: { code: $("mfaCodeInput").value, sms_device_id: state.selectedSmsDeviceId },
        });
        state.accounts = res.accounts || state.accounts;
        state.auth = res;
        if (res.authenticated) {
          state.addingProfile = false;
          $("mfaCodeInput").value = "";
          state.selectedSmsDeviceId = null;
          showToast("Two-Factor Authentication verified!");
        }
        renderAuthAndAccounts();
      } catch (err) {
        $("mfaErrorBox").textContent = err.message;
      }
    });

    $("btnLoadLibraries").addEventListener("click", async () => {
      try {
        const res = await api("/api/icloud/libraries");
        const libs = res.libraries || [];
        $("selLibrary").innerHTML =
          `<option value="__ALL__">All Libraries (Personal + Shared)</option>` +
          libs
            .map((l) => {
              const cnt = l.count != null ? ` — ${Number(l.count).toLocaleString()} items` : "";
              return `<option value="${esc(l.name)}">${esc(l.name)} (${esc(l.type)}${cnt})</option>`;
            })
            .join("");
        const updateAlbums = () => {
          const libName = $("selLibrary").value;
          const albs = (res.albums && (res.albums[libName] || (libName === "__ALL__" ? res.albums["PrimarySync"] : []))) || [];
          $("selAlbum").innerHTML = `<option value="">Whole Library (All Photos &amp; Videos)</option>` +
            albs.map((a) => `<option value="${esc(a)}">${esc(a)}</option>`).join("");
        };
        $("selLibrary").onchange = updateAlbums;
        updateAlbums();
        showToast("Loaded iCloud libraries & albums.");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("bwSlider").addEventListener("input", (e) => {
      const v = Number(e.target.value);
      $("bwLabel").textContent = v > 0 ? `${v} Mbps` : "Unlimited";
    });

    $("btnSaveScope").addEventListener("click", async () => {
      const res = await api("/api/settings", {
        method: "POST",
        body: {
          library: $("selLibrary").value,
          album: $("selAlbum").value,
          bandwidth_limit_mbps: Number($("bwSlider").value),
        },
      });
      state.settings = res.settings;
      showToast("Scope & bandwidth cap saved.");
    });

    // Filters
    const presetMap = {
      ymd: "{:%Y/%m/%d}",
      ym: "{:%Y/%m}",
      y: "{:%Y}",
      album: "{album}/{:%Y/%m}",
      none: "none",
    };
    $("fltFolderPreset").addEventListener("change", (e) => {
      if (presetMap[e.target.value]) $("fltFolderStructure").value = presetMap[e.target.value];
      updateFolderPreview();
    });
    $("fltFolderStructure").addEventListener("input", updateFolderPreview);

    $("fltConcurrency").addEventListener("change", () => {
      if ($("fltAutoTuneChk")) $("fltAutoTuneChk").checked = false;
    });

    $("btnSaveFilters").addEventListener("click", async () => {
      const res = await api("/api/settings", {
        method: "POST",
        body: {
          folder_preset: $("fltFolderPreset").value,
          folder_structure: $("fltFolderStructure").value,
          size: $("fltSize").value,
          raw_policy: $("fltRawPolicy").value,
          live_photo_size: $("fltLpSize").value,
          live_photo_mov_policy: $("fltLpPolicy").value,
          include_photos: $("fltPhotos").checked,
          include_videos: $("fltVideos").checked,
          include_live_photos: $("fltLive").checked,
          include_screenshots: $("fltScreenshots").checked,
          set_exif_datetime: $("fltExif").checked,
          xmp_sidecar: $("fltXmp").checked,
          keep_unicode: $("fltUnicode").checked,
          prevent_sleep: $("fltSleep").checked,
          download_concurrency: Number($("fltConcurrency").value || 4),
          auto_tune_concurrency: $("fltAutoTuneChk") ? $("fltAutoTuneChk").checked : true,
          recent_limit: Number($("fltRecent").value || 0),
          until_found: Number($("fltUntilFound").value || 0),
          created_after: $("fltCreatedAfter").value,
          created_before: $("fltCreatedBefore").value,
          exclude_patterns: $("fltExclude").value,
        },
      });
      state.settings = res.settings;
      hydrateSettingsForms();
      showToast("Backup rules saved.");
    });

    $("btnResetCheckpoint").addEventListener("click", async () => {
      try {
        await api("/api/backup/reset-checkpoint", { method: "POST" });
        showToast("Scan checkpoint cleared — next backup will scan from item #1.");
      } catch (err) {
        showToast(err.message);
      }
    });

    // Verify & Reports
    $("btnRunAudit").addEventListener("click", async () => {
      try {
        showToast("Running SHA-256 & size integrity audit…");
        const res = await api("/api/verify/audit", { method: "POST", body: { compute_hashes: true } });
        $("audTotal").textContent = String(res.total_checked);
        $("audOk").textContent = String(res.verified_ok);
        $("audIssues").textContent = String(res.missing_count + res.size_mismatch_count + res.hash_mismatch_count);
        $("audFailed").textContent = String(res.failed_count);
        const combined = [
          ...(res.issues || []).map((i) => ({ p: i.rel_path, r: i.reason })),
          ...(res.failed_items || []).map((f) => ({ p: f.rel_path, r: f.error_msg || "Download failed" })),
        ];
        $("auditIssuesBody").innerHTML = combined.length
          ? combined.map((x) => `<tr><td class="mono-text">${esc(x.p)}</td><td class="danger-text">${esc(x.r)}</td></tr>`).join("")
          : `<tr><td colspan="2" class="accent">All ${res.verified_ok} files verified intact!</td></tr>`;
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnRetryFailed").addEventListener("click", async () => {
      try {
        await api("/api/backup/retry-failed", { method: "POST" });
        switchTab("dashboard");
        showToast("Retrying failed items…");
      } catch (err) {
        showToast(err.message);
      }
    });
    $("btnExportCsv").addEventListener("click", () => exportReport("csv"));
    $("btnExportJson").addEventListener("click", () => exportReport("json"));

    // Gallery & Space Saver
    document.querySelectorAll("[data-gfilter]").forEach((b) => {
      b.addEventListener("click", () => {
        document.querySelectorAll("[data-gfilter]").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.galleryFilter = b.dataset.gfilter;
        loadGallery();
      });
    });
    $("btnRefreshGallery").addEventListener("click", loadGallery);
    $("gallerySearch").addEventListener("keydown", (e) => {
      if (e.key === "Enter") loadGallery();
    });
    const closeModal = () => {
      $("mediaModal").classList.add("hidden");
      $("modalMediaBody").innerHTML = "";
    };
    $("btnCloseModal").addEventListener("click", closeModal);
    $("mediaModal").addEventListener("click", (e) => {
      if (e.target === $("mediaModal")) closeModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.metaKey && !e.shiftKey && !e.altKey && e.key === ",") {
        e.preventDefault();
        openSettings(state.lastSettingsPane || "storage");
        return;
      }
      if ($("mediaModal").classList.contains("hidden")) return;
      if (e.key === "Escape") {
        closeModal();
      } else if (e.key === "ArrowLeft" && state._openGalleryIndex && state.modalIndex > 0) {
        state._openGalleryIndex(state.modalIndex - 1);
      } else if (e.key === "ArrowRight" && state._openGalleryIndex && state.modalIndex + 1 < (state._galleryCardsLen || 0)) {
        state._openGalleryIndex(state.modalIndex + 1);
      }
    });
    $("btnRevealFinder").addEventListener("click", () => {
      if (!postNative({ action: "revealInFinder", path: state.modalItemPath })) {
        showToast(`Path: ${state.modalItemPath}`);
      }
    });

    $("btnSpacePreview").addEventListener("click", async () => {
      try {
        showToast("Scanning iCloud vs verified local files…");
        const res = await api("/api/space-saver/preview", {
          method: "POST",
          body: { older_than_days: Number($("spaceDays").value || 90), limit: 200 },
        });
        state.spacePlan = res;
        $("spacePreviewBox").classList.remove("hidden");
        $("spaceSummaryBanner").textContent =
          `Dry Run: Found ${res.candidate_count} items safely backed up on disk older than ${res.older_than_days} days (${fmtBytes(res.reclaimable_bytes)} reclaimable). Type "${res.candidate_count}" below to move them to iCloud Recently Deleted.`;
        $("spacePreviewBody").innerHTML = (res.candidates || [])
          .map(
            (c) => `<tr><td class="mono-text">${esc(c.filename)}</td><td class="mono-text small">${esc(c.local_rel_path)}</td><td class="mono-num">${fmtBytes(c.size_bytes)}</td></tr>`
          )
          .join("");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnSpaceExecute").addEventListener("click", async () => {
      if (!state.spacePlan) return;
      try {
        const res = await api("/api/space-saver/execute", {
          method: "POST",
          body: {
            confirmation_token: state.spacePlan.confirmation_token,
            typed_count: $("spaceTypedConfirm").value,
          },
        });
        $("spacePreviewBox").classList.add("hidden");
        $("spaceTypedConfirm").value = "";
        state.spacePlan = null;
        showToast(`Moved ${res.deleted} items to iCloud Recently Deleted.`);
      } catch (err) {
        showToast(err.message);
      }
    });

    // Automation
    $("btnSaveAutomation").addEventListener("click", async () => {
      try {
        const selOpt = $("autoDriveSelect").selectedOptions[0];
        const res = await api("/api/automation", {
          method: "POST",
          body: {
            enabled: $("autoEnabled").checked,
            on_mount: $("autoOnMount").checked,
            mount_uuid: $("autoDriveSelect").value,
            mount_name: selOpt ? (selOpt.dataset.name || "") : "",
            schedule: $("autoSchedule").value,
            hour: Number($("autoHour").value || 2),
            minute: Number($("autoMinute").value || 0),
          },
        });
        state.automation = res;
        await loadAutomation();
        showToast(res.enabled ? "macOS Auto-Backup LaunchAgent installed!" : "Auto-Backup disabled.");
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  function handleNativeUiEvents(events) {
    if (!Array.isArray(events) || !events.length) return;
    for (const ev of events) {
      if (!ev || !ev.action) continue;
      if (ev.action === "openSettings") {
        if (window.__openSettingsTab) window.__openSettingsTab();
      } else if (ev.action === "pickDestination") {
        if (window.__pickDestination) window.__pickDestination();
      } else if (ev.action === "folderPicked") {
        if (window.__onNativeFolderPicked) window.__onNativeFolderPicked(ev.path || "");
      } else if (ev.action === "fileSaved") {
        if (window.__onNativeFileSaved) {
          window.__onNativeFileSaved({ ok: Boolean(ev.ok), path: ev.path || "" });
        }
      }
    }
  }

  async function pollNativeEventsLoop() {
    while (true) {
      try {
        const res = await api("/api/native/ui-events?wait=2.5");
        handleNativeUiEvents(res.events);
      } catch {
        await new Promise((r) => setTimeout(r, 800));
      }
    }
  }

  async function pollTelemetry() {
    try {
      const snap = await api("/api/telemetry");
      state.telemetry = snap;
      if (snap.storage) state.storage = snap.storage;
      if (snap.auth) state.auth = snap.auth;
      handleNativeUiEvents(snap.ui_events);
      renderStorageBar();
      renderTelemetry();
      renderAuthAndAccounts();
    } catch {}
  }

  async function init() {
    bindEvents();
    try {
      const boot = await api("/api/bootstrap");
      state.settings = boot.settings || {};
      state.storage = boot.storage || {};
      state.drives = boot.drives || [];
      state.accounts = boot.accounts || [];
      state.auth = boot.auth || {};
      state.runs = boot.runs || [];
      state.telemetry = boot.telemetry || {};
      state.automation = boot.automation || {};

      hydrateSettingsForms();
      renderStorageBar();
      renderDrives();
      renderAuthAndAccounts();
      renderTelemetry();
      renderRunsHistory();
    } catch (err) {
      showToast(`Startup error: ${err.message}`);
    }
    state.pollTimer = setInterval(pollTelemetry, 900);
    pollNativeEventsLoop();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
