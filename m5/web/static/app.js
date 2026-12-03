/* MYVU Studio 前端应用逻辑（零外部依赖，SSE 实时推送） */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const qsa = (sel) => Array.from(document.querySelectorAll(sel));

  const App = {
    state: null,
    presets: {},
    prompterDraft: false,
    resetPrompterLine: false,
    activeTab: "stream",
    previewStyle: "waveguide",
    lastFrameVer: -1,
    imgLoading: false,
    imgPending: false,
    editingIds: new Set(),
    debounceTimers: {},
    sse: null,
    exportsList: [],
    modalItem: null,
  };

  // -------------------------------------------------------------------------
  // 通用工具：API 请求 / 防抖 / Toast
  // -------------------------------------------------------------------------
  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    return await res.json();
  }

  async function apiPost(url, body = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
    if (data && data.ok === false && data.error) {
      throw new Error(data.error);
    }
    return data;
  }

  function debounce(key, fn, ms = 120) {
    clearTimeout(App.debounceTimers[key]);
    App.debounceTimers[key] = setTimeout(fn, ms);
  }

  const CAN_SHARE_SCREEN = !!(navigator.mediaDevices && navigator.mediaDevices.getDisplayMedia);
  const recentToasts = new Map();

  function toast(msg, type = "ok") {
    // 同一条提示 4 秒内只显示一次，避免连点刷屏
    const now = Date.now();
    if (recentToasts.has(msg) && now - recentToasts.get(msg) < 4000) return;
    recentToasts.set(msg, now);
    const host = $("toastHost");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    host.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, 2800);
  }

  function formatBytes(b) {
    b = Number(b) || 0;
    if (b >= 1048576) return `${(b / 1048576).toFixed(2)} MB`;
    if (b >= 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${b} B`;
  }

  function setIfIdle(el, val, isCheckbox = false) {
    if (!el || App.editingIds.has(el.id) || document.activeElement === el) return;
    if (isCheckbox) {
      el.checked = Boolean(val);
    } else if (String(el.value) !== String(val)) {
      el.value = String(val);
    }
  }

  // 注册所有可能被用户交互的输入控件，避免 SSE 同步打断拖动/输入
  function bindEditGuards() {
    document.addEventListener("pointerdown", (e) => {
      if (e.target && e.target.id && /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) {
        App.editingIds.add(e.target.id);
      }
    });
    const clearEdit = () => {
      setTimeout(() => App.editingIds.clear(), 180);
    };
    window.addEventListener("pointerup", clearEdit);
    window.addEventListener("pointercancel", clearEdit);
  }

  // -------------------------------------------------------------------------
  // 导航与标签页切换
  // -------------------------------------------------------------------------
  function switchTab(tab) {
    if (!["stream", "draw", "prompter", "files", "device"].includes(tab)) tab = "stream";
    App.activeTab = tab;
    qsa(".nav-item").forEach((button) => {
      const selected = button.dataset.tab === tab;
      button.classList.toggle("active", selected);
      if (selected) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
    qsa(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    window.scrollTo(0, 0);
    if (location.hash !== `#${tab}`) {
      history.replaceState(null, "", `#${tab}`);
    }
    if (tab === "device") {
      loadExports();
    }
  }

  // -------------------------------------------------------------------------
  // 镜片监视器预览刷新（防闪烁预加载，仅按需拉取）
  // -------------------------------------------------------------------------
  function refreshPreview(force = false) {
    if (App.imgLoading) {
      App.imgPending = true;
      return;
    }
    App.imgLoading = true;
    App.imgPending = false;
    const style = App.previewStyle;
    const ver = App.state ? App.state.frame_version : Date.now();
    const url = `/api/preview.png?style=${encodeURIComponent(style)}&v=${ver}&t=${Date.now()}`;
    const loader = new Image();
    loader.onload = () => {
      $("lensImg").src = url;
      App.imgLoading = false;
      if (App.imgPending) refreshPreview();
    };
    loader.onerror = () => {
      App.imgLoading = false;
    };
    loader.src = url;
  }

  // -------------------------------------------------------------------------
  // 实时走势 Sparkline（点亮率 % + 吞吐 KB/s）
  // -------------------------------------------------------------------------
  function drawSparkline(history) {
    const canvas = $("sparkCanvas");
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const cw = Math.max(200, Math.round(rect.width || 310));
    const ch = Math.max(60, Math.round(rect.height || 74));
    if (canvas.width !== cw * dpr || canvas.height !== ch * dpr) {
      canvas.width = cw * dpr;
      canvas.height = ch * dpr;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cw, ch);

    // 淡网格线
    ctx.strokeStyle = "rgba(0,0,0,0.08)";
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      const y = (ch / 4) * i;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(cw, y);
      ctx.stroke();
    }

    if (!history || history.length < 2) return;
    const n = history.length;
    const maxKbps = Math.max(30, ...history.map((d) => Number(d.kbps) || 0));

    function drawLine(getter, maxVal, color, fillColor) {
      ctx.beginPath();
      for (let i = 0; i < n; i++) {
        const x = (i / Math.max(1, n - 1)) * cw;
        const v = Math.max(0, Math.min(maxVal, Number(getter(history[i])) || 0));
        const y = ch - 4 - (v / maxVal) * (ch - 10);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.6;
      ctx.stroke();

      if (fillColor) {
        ctx.lineTo(cw, ch);
        ctx.lineTo(0, ch);
        ctx.closePath();
        ctx.fillStyle = fillColor;
        ctx.fill();
      }
    }

    drawLine((d) => d.kbps, maxKbps, "#42434a", "rgba(66,67,74,0.09)");
    drawLine((d) => d.lit, 100, "#bc3542", "rgba(188,53,66,0.08)");
  }

  // -------------------------------------------------------------------------
  // 状态同步 -> UI
  // -------------------------------------------------------------------------
  const MODE_NAMES = {
    idle: "待机",
    stream: "实时投屏",
    draw: "你画我猜",
    prompter: "黑底提词",
    hud: "HUD 看板",
    blackout: "黑屏休眠",
  };

  // -------------------------------------------------------------------------
  // 浏览器原生屏幕 / 窗口共享采集引擎（绕开后台进程 GDI 权限限制，零黑屏）
  // -------------------------------------------------------------------------
  const BrowserCast = {
    stream: null,
    video: null,
    canvas: null,
    ctx: null,
    active: false,
    timer: null,
    inFlight: false,

    async start(repick = false) {
      if (!App.state || !App.state.connected) {
        toast("请先在顶部栏连接眼镜（或切到模拟眼镜）", "err");
        return false;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
        toast("当前浏览器不支持屏幕共享 API，请双击 m5/web/start_studio.bat 启动本地直抓", "err");
        return false;
      }
      if (this.active && !repick) return true;
      if (repick) this._releaseStream();

      let mediaStream;
      try {
        mediaStream = await navigator.mediaDevices.getDisplayMedia({
          video: { frameRate: { ideal: 12, max: 24 } },
          audio: false,
        });
      } catch (err) {
        if (err && err.name !== "NotAllowedError") {
          toast(`无法开启屏幕共享：${err.message}`, "err");
        }
        return false;
      }

      this.stream = mediaStream;
      const track = mediaStream.getVideoTracks()[0];
      if (track) {
        track.addEventListener("ended", () => {
          if (this.active) this.stop(true);
        });
      }

      if (!this.video) {
        this.video = document.createElement("video");
        this.video.muted = true;
        this.video.playsInline = true;
      }
      this.video.srcObject = mediaStream;
      await this.video.play();

      if (!this.canvas) {
        this.canvas = document.createElement("canvas");
        this.ctx = this.canvas.getContext("2d", { alpha: false });
      }

      this.active = true;
      await apiPost("/api/stream/browser_state", { active: true });
      $("btnPickScreen").style.display = "";
      this._scheduleNext(10);
      return true;
    },

    _releaseStream() {
      if (this.timer) {
        clearTimeout(this.timer);
        this.timer = null;
      }
      if (this.stream) {
        this.stream.getTracks().forEach((t) => {
          try { t.stop(); } catch (_) {}
        });
        this.stream = null;
      }
      if (this.video) {
        this.video.srcObject = null;
      }
    },

    async stop(notifyBackend = true) {
      const wasActive = this.active;
      this.active = false;
      this.inFlight = false;
      this._releaseStream();
      $("btnPickScreen").style.display = "none";
      if (notifyBackend && wasActive) {
        await apiPost("/api/stream/browser_state", { active: false }).catch(() => {});
      }
    },

    _scheduleNext(delayMs) {
      if (!this.active) return;
      clearTimeout(this.timer);
      this.timer = setTimeout(() => this._tick(), Math.max(15, delayMs));
    },

    async _tick() {
      if (!this.active || this.inFlight) return;
      if (!this.video || this.video.readyState < 2 || !this.video.videoWidth) {
        this._scheduleNext(80);
        return;
      }

      this.inFlight = true;
      const t0 = performance.now();
      try {
        const vw = this.video.videoWidth;
        const vh = this.video.videoHeight;
        // 限制上传分辨率不超过 960px 宽，兼顾清晰度与 127.0.0.1 毫秒级传输
        const scale = Math.min(1, 960 / Math.max(vw, vh));
        const cw = Math.max(64, Math.round(vw * scale));
        const ch = Math.max(48, Math.round(vh * scale));
        if (this.canvas.width !== cw || this.canvas.height !== ch) {
          this.canvas.width = cw;
          this.canvas.height = ch;
        }
        this.ctx.drawImage(this.video, 0, 0, cw, ch);

        const blob = await new Promise((resolve) =>
          this.canvas.toBlob(resolve, "image/jpeg", 0.85)
        );
        const capMs = (performance.now() - t0).toFixed(1);
        if (!blob || !this.active) return;

        const resp = await fetch(`/api/stream/push_frame?cap_ms=${capMs}`, {
          method: "POST",
          headers: { "Content-Type": "image/jpeg" },
          body: blob,
        });
        const data = await resp.json().catch(() => ({}));
        if (data && data.ok === false && data.error) {
          toast(data.error, "err");
          await this.stop(true);
          return;
        }
      } catch (err) {
        if (this.active) {
          toast(`推流中断：${err.message}`, "err");
          await this.stop(true);
          return;
        }
      } finally {
        this.inFlight = false;
      }

      if (this.active) {
        const fps = Math.max(0.5, Math.min(12, Number($("p_fps").value) || 4));
        const targetMs = 1000 / fps;
        const spent = performance.now() - t0;
        this._scheduleNext(Math.max(15, targetMs - spent));
      }
    },
  };

  function syncState(st) {
    if (!st) return;
    App.state = st;

    // 1) 顶部栏连接状态与模式
    const pill = $("connPill");
    const cText = $("connText");
    pill.classList.remove("connected", "connecting");
    if (st.connecting) {
      pill.classList.add("connecting");
      cText.textContent = "正在连接…";
    } else if (st.connected) {
      pill.classList.add("connected");
      if (st.backend === "simulator") cText.textContent = "模拟眼镜已连接";
      else if (st.rfcomm_active) cText.textContent = "实机已连接 (双通道)";
      else cText.textContent = "实机已连接 (BLE)";
    } else {
      cText.textContent = "未连接";
    }

    qsa("#backendSeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.backend === st.backend)
    );
    const isSim = st.backend === "simulator";
    $("simBwSelect").style.display = isSim ? "" : "none";
    $("macInput").style.display = isSim ? "none" : "";
    setIfIdle($("simBwSelect"), st.sim_bandwidth);
    setIfIdle($("macInput"), st.address);

    $("btnConnect").style.display = st.connected ? "none" : "";
    $("btnConnect").disabled = !!st.connecting;
    $("btnDisconnect").style.display = st.connected ? "" : "none";

    // 2) 左侧栏状态 & 设备卡
    $("streamDot").classList.toggle("show", !!st.running);
    const info = st.device_info || {};
    $("miniDevName").textContent = info.name || "MYVU Glasses";
    $("miniDevBat").textContent = info.battery !== undefined && info.battery !== "--" ? `${info.battery}%` : "--%";
    $("miniDevTransport").textContent = isSim ? "模拟通道" : (st.display_transport ? "投屏 · " + st.display_transport : (st.rfcomm_active ? "RFCOMM" : "BLE"));

    // 3) 投屏运行按钮与参数
    const isStreaming = !!(st.running || BrowserCast.active);
    if (!st.running && BrowserCast.active && st.active_mode !== "stream") {
      BrowserCast.stop(false);
    }
    $("btnStreamStart").style.display = isStreaming ? "none" : "";
    $("btnStreamStop").style.display = isStreaming ? "" : "none";
    $("btnPickScreen").style.display = BrowserCast.active ? "" : "none";

    const p = st.params || {};
    qsa(".preset-card").forEach((c) => c.classList.toggle("active", c.dataset.preset === p.preset));

    setIfIdle($("p_source"), p.source);
    updateSourceWidgets(p.source, st.desktop_capture_ok);
    setIfIdle($("p_window_title"), p.window_title || "");
    setIfIdle($("p_monitor_index"), p.monitor_index ?? 0);
    $("roiSummary").textContent =
      p.roi_w === 100 && p.roi_h === 100 && !p.roi_x && !p.roi_y
        ? "全区域 100% × 100%"
        : `起点 (${p.roi_x}%, ${p.roi_y}%) · 尺寸 ${p.roi_w}% × ${p.roi_h}%`;

    setIfIdle($("p_dither"), p.dither);
    setIfIdle($("p_fit"), p.fit);
    setIfIdle($("p_eco_pattern"), p.eco_pattern);
    setIfIdle($("p_safe_scale"), p.safe_scale);
    setIfIdle($("p_lit_cap_pct"), p.lit_cap_pct);
    setIfIdle($("p_gamma"), p.gamma);
    setIfIdle($("p_threshold"), p.threshold);
    setIfIdle($("p_auto_dark"), p.auto_dark, true);
    setIfIdle($("p_invert"), p.invert, true);
    setIfIdle($("p_thermal_guard"), p.thermal_guard, true);

    setIfIdle($("p_mode"), p.mode);
    setIfIdle($("p_fps"), p.fps);
    setIfIdle($("p_noise_px_threshold"), p.noise_px_threshold);
    setIfIdle($("p_max_gap_bands"), p.max_gap_bands);
    setIfIdle($("p_chunk_delay_ms"), p.chunk_delay_ms);
    setIfIdle($("p_full_every"), p.full_every);
    setIfIdle($("p_coalesce_bands"), p.coalesce_bands, true);
    setIfIdle($("p_idle_throttle"), p.idle_throttle, true);
    setIfIdle($("p_idle_blackout_s"), p.idle_blackout_s);
    updateStreamParamLabels();

    // 4) 设备参数同步
    const d = st.device || {};
    setIfIdle($("quickBright"), d.brightness);
    setIfIdle($("dev_brightness"), d.brightness);
    $("quickBrightVal").textContent = d.brightness;
    $("v_dev_brightness").textContent = d.brightness;

    setIfIdle($("dev_volume"), d.volume);
    $("v_dev_volume").textContent = d.volume;
    setIfIdle($("dev_screen_off_time"), d.screen_off_time);
    setIfIdle($("dev_standby_position"), d.standby_position);
    setIfIdle($("dev_zen_mode"), d.zen_mode, true);
    setIfIdle($("dev_wear_detection"), d.wear_detection, true);
    setIfIdle($("dev_air_mode"), d.air_mode, true);
    setIfIdle($("dev_wifi"), d.wifi, true);

    // 5) 提词器状态
    const pr = st.prompter || {};
    if (!App.prompterDraft) setIfIdle($("pr_title"), pr.title || "");
    if (!$("pr_text").dataset.inited && pr.text) {
      $("pr_text").value = pr.text;
      $("pr_text").dataset.inited = "1";
    }
    setIfIdle($("pr_align"), pr.align || "left");
    setIfIdle($("pr_font_size"), pr.font_size || 32);
    $("v_pr_font").textContent = `${$("pr_font_size").value} px`;
    setIfIdle($("pr_interval"), pr.scroll_interval_s || 2.5);
    $("v_pr_interval").textContent = `${Number($("pr_interval").value).toFixed(1)} s`;
    const curL = (pr.scroll_line || 0) + 1;
    const totL = pr.total_lines || 1;
    $("prompterPageInfo").textContent = `第 ${curL} / ${totL} 行`;
    const btnAuto = $("btnPrAuto");
    btnAuto.textContent = pr.auto_scroll ? "停止自动滚动" : "开启自动滚动";
    btnAuto.classList.toggle("danger", !!pr.auto_scroll);

    // 6) 右侧监视器 & 性能遥测
    if (st.preview_style && st.preview_style !== App.previewStyle) {
      App.previewStyle = st.preview_style;
      qsa("#previewStyleSeg button").forEach((b) =>
        b.classList.toggle("active", b.dataset.style === App.previewStyle)
      );
      refreshPreview(true);
    }
    if (st.frame_version !== App.lastFrameVer) {
      App.lastFrameVer = st.frame_version;
      refreshPreview();
    }

    const s = st.stats || {};
    $("lensModeBadge").textContent = `640×480 · ${MODE_NAMES[st.active_mode] || st.active_mode}`;
    const tags = [];
    if (s.auto_inverted) tags.push('<span class="tag-chip">自动暗底</span>');
    if (s.cap_triggered) tags.push('<span class="tag-chip warn">点亮限幅</span>');
    if (st.thermal_throttled) tags.push('<span class="tag-chip warn">控温降亮</span>');
    $("lensTags").innerHTML = tags.join("");

    const litPct = Number(s.lit_ratio || 0);
    $("litRatioText").textContent = `${litPct.toFixed(1)}%`;
    $("thermalEstText").textContent = `估算 ~${Number(s.est_temp_c || 28).toFixed(1)}°C`;

    const fill = $("litMeterFill");
    fill.style.width = `${Math.min(100, litPct)}%`;
    fill.classList.remove("warm", "hot");
    const badge = $("thermalLevelBadge");
    badge.classList.remove("warn");
    if (s.thermal_level === "hot" || litPct >= 45) {
      fill.classList.add("hot");
      badge.classList.add("warn");
      badge.textContent = "发热较高";
    } else if (s.thermal_level === "warm" || litPct >= 22) {
      fill.classList.add("warm");
      badge.classList.add("warn");
      badge.textContent = "中等负载";
    } else {
      badge.textContent = "低温省电";
    }

    $("kpiFps").textContent = `${Number(s.fps || 0).toFixed(1)} FPS`;
    $("kpiSeq").textContent = `Seq #${s.seq || 0} · 跳过 ${s.skipped_frames || 0}`;
    $("kpiKbps").textContent = `${Number(s.kbps || 0).toFixed(1)} KB/s`;
    $("kpiBytes").textContent = `本帧 ${formatBytes(s.bytes || 0)}${s.is_full ? " (整帧)" : ""}`;
    $("kpiSaved").textContent = `${Number(s.saved_pct || 0).toFixed(1)}%`;
    $("kpiBands").textContent = `${s.bands || 0} 消息 / ${s.dirty_bands || 0} 脏带`;
    $("kpiLatency").textContent = `${s.capture_ms || 0} / ${s.encode_ms || 0} / ${s.send_ms || 0}`;
    $("totalSavedText").textContent = `累计省 ${formatBytes(s.total_bytes_saved || 0)}`;

    const errEl = $("errorBanner");
    if (s.last_error) {
      errEl.style.display = "";
      errEl.textContent = `错误：${s.last_error}`;
    } else {
      errEl.style.display = "none";
    }

    drawSparkline(st.history || []);

    // 通知记录
    if (Array.isArray(st.notifications)) {
      const box = $("notifyHistory");
      if (!st.notifications.length) {
        box.innerHTML = '<div class="card-hint">暂无已发送通知。</div>';
      } else {
        box.innerHTML = st.notifications
          .slice(0, 6)
          .map(
            (n) =>
              `<div class="list-item"><div style="min-width:0"><strong style="font-size:12px">${escapeHtml(
                n.title
              )}</strong> <span class="card-hint">${escapeHtml(n.content)}</span></div><span class="mini-dev-meta">${
                n.time
              }</span></div>`
          )
          .join("");
      }
    }

    // 扫描设备结果
    if (Array.isArray(st.scan_results) && st.scan_results.length) {
      renderScanList(st.scan_results);
    }

    // 日志（仅在 init 时整段替换，增量由 log 事件追加）
    if (Array.isArray(st.log)) {
      const term = $("logTerminal");
      term.textContent = st.log.join("\n");
      term.scrollTop = term.scrollHeight;
    }
  }

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function updateSourceWidgets(src, desktopOk) {
    $("browserSourceHint").style.display = src === "browser" ? "" : "none";
    $("windowSelectWrap").style.display = src === "window" ? "" : "none";
    $("monitorSelectWrap").style.display = src === "monitor" ? "" : "none";
    if (src === "browser") {
      $("browserHintText").textContent =
        desktopOk === false
          ? "当前服务运行在后台会话，已自动选用浏览器共享屏幕：点“开始投屏”可直接挑选整个桌面、软件窗口或标签页。"
          : "点右上角“开始投屏”弹出系统窗口选择器，可任选整个桌面、单个软件窗口或网页标签，硬件加速窗口不黑屏。";
    }
  }

  function updateStreamParamLabels() {
    $("v_safe_scale").textContent = `${$("p_safe_scale").value}%`;
    const cap = Number($("p_lit_cap_pct").value);
    $("v_lit_cap_pct").textContent = cap <= 0 ? "关闭" : `${cap}%`;
    $("v_gamma").textContent = Number($("p_gamma").value).toFixed(2);
    $("v_threshold").textContent = $("p_threshold").value;
    $("v_fps").textContent = Number($("p_fps").value).toFixed(1);
    $("v_noise_px_threshold").textContent = `${$("p_noise_px_threshold").value} px`;
    $("v_max_gap_bands").textContent = `${$("p_max_gap_bands").value} 带`;
    $("v_chunk_delay_ms").textContent = `${$("p_chunk_delay_ms").value} ms`;
    const fe = Number($("p_full_every").value);
    $("v_full_every").textContent = fe <= 0 ? "关闭" : `${fe} 帧`;
    const ib = Number($("p_idle_blackout_s").value);
    $("v_idle_blackout_s").textContent = ib <= 0 ? "关闭" : `${ib} s`;
  }

  // -------------------------------------------------------------------------
  // SSE 实时连接
  // -------------------------------------------------------------------------
  function startSSE() {
    if (App.sse) {
      try { App.sse.close(); } catch (_) {}
    }
    const es = new EventSource("/api/events");
    App.sse = es;
    es.addEventListener("init", (e) => {
      try { syncState(JSON.parse(e.data)); } catch (_) {}
    });
    es.addEventListener("state", (e) => {
      try { syncState(JSON.parse(e.data)); } catch (_) {}
    });
    es.addEventListener("frame", (e) => {
      try {
        const d = JSON.parse(e.data);
        if (d.version !== App.lastFrameVer) {
          App.lastFrameVer = d.version;
          refreshPreview();
        }
      } catch (_) {}
    });
    es.addEventListener("log", (e) => {
      try {
        const d = JSON.parse(e.data);
        const term = $("logTerminal");
        if (term) {
          term.textContent += (term.textContent ? "\n" : "") + d.line;
          if (term.textContent.length > 24000) {
            term.textContent = term.textContent.slice(-16000);
          }
          term.scrollTop = term.scrollHeight;
        }
      } catch (_) {}
    });
    es.onerror = () => {
      // 浏览器会自动重连，这里不刷屏报错
    };
  }

  // -------------------------------------------------------------------------
  // 加载预设 / 窗口与显示器 / 历史截屏归档
  // -------------------------------------------------------------------------
  const presetViews = {
    eco_dark: ["智能暗底", "反色省电", '<path d="M20 15.3A8.5 8.5 0 0 1 8.7 4a8.5 8.5 0 1 0 11.3 11.3Z"/>'],
    ultra_cool: ["降温线稿", "低点亮率", '<path d="M4 16 9 6l4 12 4-9 3 5"/>'],
    fast_stream: ["流畅投屏", "快速刷新", '<path d="m13 3-8 11h6l-1 7 9-12h-7z"/>'],
    cinema_detail: ["细腻灰阶", "分带抖动", '<circle cx="12" cy="12" r="8"/><path d="M12 4v16m3-14v12m3-10v8"/>'],
    sharp_code: ["文档阅读", "高对比文字", '<path d="M3 5c3-1 6-.5 9 1.5C15 4.5 18 4 21 5v14c-3-1-6-.5-9 1.5C9 18.5 6 18 3 19zM12 6.5v14"/>'],
    classic_wow: ["经典惊艳", "细腻灰阶 · 高发热", '<path d="m12 3 2.1 6.8L21 12l-6.9 2.2L12 21l-2.2-6.8L3 12l6.8-2.2Z"/>'],
  };

  async function loadPresets() {
    const data = await apiGet("/api/presets");
    App.presets = data.presets || {};
    const grid = $("presetGrid");
    grid.innerHTML = "";
    Object.entries(App.presets).forEach(([id, item]) => {
      const btn = document.createElement("button");
      btn.className = "preset-card";
      btn.dataset.preset = id;
      const view = presetViews[id];
      const glyph = view ? '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">' + view[2] + '</svg>' : "";
      btn.title = item.desc;
      btn.innerHTML = glyph + '<div class="preset-name">' + escapeHtml(view ? view[0] : item.label) +
        '</div><div class="preset-desc">' + escapeHtml(view ? view[1] : item.desc) + '</div>';
      btn.onclick = async () => {
        try {
          await apiPost("/api/preset", { id });
          toast(`已切换预设：${item.label}`);
        } catch (err) {
          toast(err.message, "err");
        }
      };
      grid.appendChild(btn);
    });
  }

  async function loadSources() {
    try {
      const [wins, mons] = await Promise.all([apiGet("/api/windows"), apiGet("/api/monitors")]);
      const wSel = $("p_window_title");
      const curW = wSel.value;
      wSel.innerHTML = '<option value="">(选择目标窗口)</option>';
      if (Array.isArray(wins)) {
        wins.forEach((w) => {
          const opt = document.createElement("option");
          opt.value = w.title;
          opt.textContent = `${w.title} (${w.width}×${w.height})`;
          wSel.appendChild(opt);
        });
      }
      wSel.value = curW;

      const mSel = $("p_monitor_index");
      const curM = mSel.value;
      mSel.innerHTML = "";
      if (Array.isArray(mons)) {
        mons.forEach((m) => {
          const opt = document.createElement("option");
          opt.value = String(m.index);
          opt.textContent = `显示器 ${m.index + 1}${m.primary ? "（主屏）" : ""} · ${m.width}×${m.height}`;
          mSel.appendChild(opt);
        });
      }
      if (curM) mSel.value = curM;
    } catch (_) {}
  }

  function renderScanList(devices) {
    const box = $("scanList");
    if (!devices.length) {
      box.innerHTML = '<div class="card-hint">未发现 MYVU 广播。请确认眼镜已开机且已断开手机连接。</div>';
      return;
    }
    box.innerHTML = "";
    devices.forEach((d) => {
      const row = document.createElement("div");
      row.className = "list-item";
      row.innerHTML = `<div><strong>${escapeHtml(d.name)}</strong><div class="mini-dev-meta">${escapeHtml(
        d.address
      )} · RSSI ${d.rssi ?? "--"} dBm</div></div><button class="btn sm">选用</button>`;
      row.querySelector("button").onclick = async () => {
        $("macInput").value = d.address;
        try {
          await apiPost("/api/backend", { backend: App.state?.backend === "rfcomm" ? "rfcomm" : "ble", address: d.address });
          toast(`已选中设备：${d.address}`);
        } catch (err) {
          toast(err.message, "err");
        }
      };
      box.appendChild(row);
    });
  }

  async function loadExports() {
    try {
      const data = await apiGet("/api/exports");
      const items = data.items || [];
      App.exportsList = items;
      const grid = $("exportGrid");
      if (!items.length) {
        grid.innerHTML = '<div class="card-hint">暂无截屏归档。点击“立即截取镜片画面”即可保存。</div>';
        return;
      }
      grid.innerHTML = "";
      items.forEach((item) => {
        const card = document.createElement("div");
        card.className = "export-card";
        card.innerHTML = `<img src="${item.preview_url || ""}" alt="${escapeHtml(
          item.id
        )}" loading="lazy"><div class="export-meta"><div>${escapeHtml(item.id)}</div><div>${formatBytes(
          item.bytes
        )} · ${item.complete ? "完整" : "未完成"}</div></div>`;
        card.onclick = () => openExportModal(item);
        grid.appendChild(card);
      });
    } catch (_) {}
  }

  function openExportModal(item) {
    App.modalItem = item;
    $("modalTitle").textContent = item.id;
    $("modalMeta").textContent = `类型：${item.kind} · 大小：${formatBytes(item.bytes)} · MD5：${item.md5 || "--"}`;
    const sw = $("modalSwitch");
    sw.innerHTML = "";
    const views = [];
    if (item.mirrored_url) views.push(["人眼正向", item.mirrored_url]);
    if (item.native_url) views.push(["显存原生", item.native_url]);
    if (item.waveguide_url) views.push(["光波导仿真", item.waveguide_url]);
    if (!views.length && item.preview_url) views.push(["预览", item.preview_url]);

    views.forEach(([label, url], idx) => {
      const btn = document.createElement("button");
      btn.textContent = label;
      if (idx === 0) {
        btn.classList.add("active");
        $("modalImg").src = url;
      }
      btn.onclick = () => {
        qsa("#modalSwitch button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        $("modalImg").src = url;
      };
      sw.appendChild(btn);
    });
    $("exportModal").classList.add("show");
  }

  // -------------------------------------------------------------------------
  // 幕布画板引擎（支持自由绘制、直线/矩形/圆形橡皮筋、中文文字、粘贴/导入图片）
  // -------------------------------------------------------------------------
  const Draw = {
    tool: "pen",
    drawing: false,
    startX: 0,
    startY: 0,
    lastX: 0,
    lastY: 0,
    undoStack: [],
    redoStack: [],
    textPos: [80, 120],
    sendTimer: null,
  };

  function initBoard() {
    const board = $("board");
    const overlay = $("boardOverlay");
    const ctx = board.getContext("2d", { willReadFrequently: true });
    const octx = overlay.getContext("2d");

    function fillBlack() {
      ctx.fillStyle = "#000000";
      ctx.fillRect(0, 0, 640, 480);
    }
    fillBlack();

    function pushUndo() {
      if (Draw.undoStack.length >= 30) Draw.undoStack.shift();
      Draw.undoStack.push(ctx.getImageData(0, 0, 640, 480));
      Draw.redoStack.length = 0;
    }

    function getPos(ev) {
      const r = board.getBoundingClientRect();
      return [
        Math.max(0, Math.min(640, ((ev.clientX - r.left) * 640) / r.width)),
        Math.max(0, Math.min(480, ((ev.clientY - r.top) * 480) / r.height)),
      ];
    }

    function drawShape(targetCtx, tool, x0, y0, x1, y1, size) {
      targetCtx.strokeStyle = tool === "eraser" ? "#000000" : "#ffffff";
      targetCtx.lineWidth = size;
      targetCtx.lineCap = "round";
      targetCtx.lineJoin = "round";
      targetCtx.beginPath();
      if (tool === "line") {
        targetCtx.moveTo(x0, y0);
        targetCtx.lineTo(x1, y1);
      } else if (tool === "rect") {
        targetCtx.strokeRect(Math.min(x0, x1), Math.min(y0, y1), Math.abs(x1 - x0), Math.abs(y1 - y0));
        return;
      } else if (tool === "ellipse") {
        const cx = (x0 + x1) / 2;
        const cy = (y0 + y1) / 2;
        const rx = Math.max(1, Math.abs(x1 - x0) / 2);
        const ry = Math.max(1, Math.abs(y1 - y0) / 2);
        targetCtx.ellipse(cx, cy, rx, ry, 0, 0, Math.PI * 2);
      }
      targetCtx.stroke();
    }

    let sending = false;
    let pending = false;
    let pendingFull = false;
    let pendingManual = false;

    function scheduleSend() {
      if (!$("drawAutoSend").checked || Draw.sendTimer !== null) return;
      Draw.sendTimer = setTimeout(() => {
        Draw.sendTimer = null;
        if ($("drawAutoSend").checked && App.activeTab === "draw") sendBoard(false, false);
      }, 24);
    }

    async function sendBoard(full = false, manual = true) {
      clearTimeout(Draw.sendTimer);
      Draw.sendTimer = null;
      if (!App.state?.connected) {
        if (manual) toast("设备未连接，请先连接眼镜", "err");
        return;
      }
      if (sending) {
        pending = true;
        pendingFull ||= full;
        pendingManual ||= manual;
        return;
      }
      sending = true;
      try {
        if (BrowserCast.active) await BrowserCast.stop(false);
        const png = board.toDataURL("image/png");
        $("drawTxStat").textContent = "推送中…";
        const res = await apiPost("/api/draw", { png, full: !!full });
        if (res.skipped) {
          $("drawTxStat").textContent = "画面无变化，跳过发送";
        } else {
          $("drawTxStat").textContent = `已推送 · ${res.bands} 消息 / ${formatBytes(res.bytes)} / ${res.ms}ms · 点亮 ${res.lit_ratio}%`;
        }
      } catch (err) {
        $("drawTxStat").textContent = `失败：${err.message}`;
        toast(err.message, "err");
      } finally {
        sending = false;
        const again = pending && App.activeTab === "draw" && (pendingManual || $("drawAutoSend").checked);
        const fullNext = pendingFull, manualNext = pendingManual;
        pending = pendingFull = pendingManual = false;
        if (again) sendBoard(fullNext, manualNext);
      }
    }

    function setTool(tool) {
      Draw.tool = tool;
      qsa("[data-tool]").forEach((b) => b.classList.toggle("active-tool", b.dataset.tool === tool));
      $("textFloat").classList.remove("show");
    }

    board.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      const [x, y] = getPos(ev);
      if (Draw.tool === "text") {
        Draw.textPos = [x, y];
        const stage = $("boardStage").getBoundingClientRect();
        const fl = $("textFloat");
        fl.style.left = `${Math.max(8, Math.min(stage.width - 280, ev.clientX - stage.left))}px`;
        fl.style.top = `${Math.max(8, Math.min(stage.height - 52, ev.clientY - stage.top))}px`;
        fl.classList.add("show");
        $("textFloatInput").value = "";
        $("textFloatInput").focus();
        return;
      }
      pushUndo();
      Draw.drawing = true;
      Draw.startX = Draw.lastX = x;
      Draw.startY = Draw.lastY = y;
      board.setPointerCapture(ev.pointerId);

      if (Draw.tool === "pen" || Draw.tool === "eraser") {
        const size = Number($("brushSize").value);
        ctx.fillStyle = Draw.tool === "eraser" ? "#000000" : "#ffffff";
        ctx.beginPath();
        ctx.arc(x, y, size / 2, 0, Math.PI * 2);
        ctx.fill();
        scheduleSend();
      }
    });

    board.addEventListener("pointermove", (ev) => {
      if (!Draw.drawing) return;
      ev.preventDefault();
      const [x, y] = getPos(ev);
      const size = Number($("brushSize").value);
      if (Draw.tool === "pen" || Draw.tool === "eraser") {
        ctx.strokeStyle = Draw.tool === "eraser" ? "#000000" : "#ffffff";
        ctx.lineWidth = size;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        ctx.moveTo(Draw.lastX, Draw.lastY);
        ctx.lineTo(x, y);
        ctx.stroke();
        Draw.lastX = x;
        Draw.lastY = y;
        scheduleSend();
      } else {
        octx.clearRect(0, 0, 640, 480);
        drawShape(octx, Draw.tool, Draw.startX, Draw.startY, x, y, size);
      }
    });

    function endDraw(ev) {
      if (!Draw.drawing) return;
      Draw.drawing = false;
      const [x, y] = getPos(ev);
      const size = Number($("brushSize").value);
      if (Draw.tool === "line" || Draw.tool === "rect" || Draw.tool === "ellipse") {
        octx.clearRect(0, 0, 640, 480);
        drawShape(ctx, Draw.tool, Draw.startX, Draw.startY, x, y, size);
      }
      scheduleSend();
    }

    board.addEventListener("pointerup", endDraw);
    board.addEventListener("pointercancel", endDraw);

    // 文字写入确认
    function commitText() {
      const txt = $("textFloatInput").value.trim();
      $("textFloat").classList.remove("show");
      if (!txt) return;
      pushUndo();
      const fontSize = Math.max(18, Number($("brushSize").value) * 4 + 14);
      ctx.fillStyle = "#ffffff";
      ctx.font = `600 ${fontSize}px "Microsoft YaHei UI", "Segoe UI", sans-serif`;
      ctx.textBaseline = "top";
      ctx.fillText(txt, Draw.textPos[0], Draw.textPos[1]);
      scheduleSend();
    }
    $("textFloatOk").onclick = commitText;
    $("textFloatCancel").onclick = () => $("textFloat").classList.remove("show");
    $("textFloatInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") commitText();
      else if (e.key === "Escape") $("textFloat").classList.remove("show");
    });

    qsa("[data-tool]").forEach((b) => (b.onclick = () => setTool(b.dataset.tool)));
    $("brushSize").addEventListener("input", () => ($("brushVal").textContent = $("brushSize").value));

    function doUndo() {
      if (!Draw.undoStack.length) return;
      Draw.redoStack.push(ctx.getImageData(0, 0, 640, 480));
      ctx.putImageData(Draw.undoStack.pop(), 0, 0);
      scheduleSend();
    }
    function doRedo() {
      if (!Draw.redoStack.length) return;
      Draw.undoStack.push(ctx.getImageData(0, 0, 640, 480));
      ctx.putImageData(Draw.redoStack.pop(), 0, 0);
      scheduleSend();
    }
    function doClear() {
      pushUndo();
      fillBlack();
      scheduleSend();
    }

    $("btnUndo").onclick = doUndo;
    $("btnRedo").onclick = doRedo;
    $("btnDrawClear").onclick = doClear;
    $("btnGrid").onclick = () => {
      const on = $("boardGrid").classList.toggle("show");
      $("btnGrid").classList.toggle("active-tool", on);
    };
    $("btnDrawPush").onclick = () => sendBoard(false);
    $("btnDrawFull").onclick = () => sendBoard(true);
    $("btnDrawSave").onclick = () => {
      const a = document.createElement("a");
      a.download = `myvu-guess-${Date.now()}.png`;
      a.href = board.toDataURL("image/png");
      a.click();
    };

    // 图片导入与粘贴（通过后端 OpenCV 转为黑底省电 1bpp）
    async function importDataUrl(dataUrl) {
      try {
        const mode = $("importMode").value;
        const res = await apiPost("/api/draw/import", { image: dataUrl, mode, push: false });
        const img = new Image();
        img.onload = () => {
          pushUndo();
          fillBlack();
          ctx.drawImage(img, 0, 0, 640, 480);
          toast(`图片已转换为低发热 1bpp（点亮率 ${res.lit_ratio}%）`);
          scheduleSend();
        };
        img.src = res.preview;
      } catch (err) {
        toast(`图片导入失败：${err.message}`, "err");
      }
    }

    $("btnImportImg").onclick = () => $("fileImportImg").click();
    $("fileImportImg").addEventListener("change", (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => importDataUrl(reader.result);
      reader.readAsDataURL(f);
      e.target.value = "";
    });

    window.addEventListener("paste", (e) => {
      if (App.activeTab !== "draw") return;
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      for (const item of items) {
        if (item.type.startsWith("image/")) {
          const blob = item.getAsFile();
          const reader = new FileReader();
          reader.onload = () => importDataUrl(reader.result);
          reader.readAsDataURL(blob);
          e.preventDefault();
          return;
        }
      }
    });

    // 画板快捷键
    Draw.setTool = setTool;
    Draw.doUndo = doUndo;
    Draw.doRedo = doRedo;
    Draw.doClear = doClear;
  }

  // -------------------------------------------------------------------------
  // 事件绑定：顶部栏 / 投屏参数 / 提词器 / 设备控制 / 全局快捷键
  // -------------------------------------------------------------------------
  function bindFiles() {
    const picker = $("docFile"), drop = $("fileDrop"), editor = $("importBody");
    const status = $("importStatus"), select = $("filePart"), open = $("openPrompter");
    let filename = "", parts = [], revision = 0;

    function refreshEditor() {
      const value = editor.value;
      const selected = select.selectedIndex;
      parts = StudioDocuments.passages(value);
      select.replaceChildren(...parts.map((_, i) =>
        new Option("第 " + (i + 1) + " / " + parts.length + " 段", String(i))));
      select.selectedIndex = Math.max(0, Math.min(selected, parts.length - 1));
      $("chunkLabel").hidden = parts.length < 2;
      $("importCount").textContent = value.length.toLocaleString() + " 字符";
      open.disabled = !value.trim();
    }

    async function importFile(files) {
      if (!files.length) return;
      const ticket = ++revision;
      status.classList.remove("error");
      if (files.length !== 1) {
        status.classList.add("error");
        status.textContent = "请一次选择一份文稿。";
        return;
      }
      const file = files[0];
      status.textContent = "正在读取 " + file.name + "…";
      try {
        const text = await StudioDocuments.read(file);
        if (ticket !== revision) return;
        filename = file.name;
        $("importName").textContent = filename;
        editor.value = text;
        select.selectedIndex = 0;
        refreshEditor();
        $("fileEditor").hidden = false;
        status.textContent = "已导入，可在下方编辑正文。";
      } catch (error) {
        if (ticket !== revision) return;
        status.classList.add("error");
        status.textContent = error.message || "读取失败，请重新选择文件。";
      }
    }

    $("importShortcut").onclick = () => switchTab("files");
    $("chooseFile").onclick = () => picker.click();
    picker.onchange = () => { const files = Array.from(picker.files); picker.value = ""; importFile(files); };
    for (const event of ["dragenter", "dragover"]) {
      drop.addEventListener(event, e => { e.preventDefault(); drop.classList.add("dragging"); });
    }
    drop.addEventListener("dragleave", e => { if (!drop.contains(e.relatedTarget)) drop.classList.remove("dragging"); });
    drop.addEventListener("drop", e => {
      e.preventDefault();
      drop.classList.remove("dragging");
      importFile(Array.from(e.dataTransfer.files));
    });
    editor.addEventListener("input", refreshEditor);
    open.onclick = () => {
      const index = Math.max(0, select.selectedIndex);
      const title = filename.replace(/\.[^.]+$/, "");
      $("pr_title").value = parts.length > 1 ? title + " · " + (index + 1) + "/" + parts.length : title;
      $("pr_text").value = parts[index] || "";
      $("pr_text").dataset.inited = "1";
      App.prompterDraft = true;
      App.resetPrompterLine = true;
      switchTab("prompter");
      $("pr_text").focus({preventScroll:true});
      toast("文稿已放入提词器");
    };
  }

  function bindEvents() {
    // 导航
    qsa(".nav-item").forEach((b) => (b.onclick = () => switchTab(b.dataset.tab)));

    // 后端模式切换
    qsa("#backendSeg button").forEach((b) => {
      b.onclick = async () => {
        try {
          await apiPost("/api/backend", {
            backend: b.dataset.backend,
            address: $("macInput").value.trim(),
            sim_bandwidth: $("simBwSelect").value,
          });
          toast(`已切换至：${b.textContent}`);
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    $("simBwSelect").addEventListener("change", async () => {
      try {
        await apiPost("/api/backend", { backend: "simulator", sim_bandwidth: $("simBwSelect").value });
        toast(`模拟带宽：${$("simBwSelect").selectedOptions[0].textContent}`);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("macInput").addEventListener("change", async () => {
      if (!App.state) return;
      try {
        await apiPost("/api/backend", { backend: App.state.backend, address: $("macInput").value.trim() });
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("btnConnect").onclick = async () => {
      try {
        await apiPost("/api/connect");
        toast("正在建立连接…");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnDisconnect").onclick = async () => {
      try {
        if (BrowserCast.active) await BrowserCast.stop(false);
        await apiPost("/api/disconnect");
        toast("连接已断开");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnBlackout").onclick = async () => {
      try {
        if (BrowserCast.active) await BrowserCast.stop(true);
        await apiPost("/api/blackout");
        toast("已执行黑屏降温（光波导 0% 点亮）");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnRefreshFrame").onclick = async () => {
      try {
        await apiPost("/api/refresh");
        toast("已整屏同步刷新");
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // 右侧监视器视图切换
    qsa("#previewStyleSeg button").forEach((b) => {
      b.onclick = async () => {
        App.previewStyle = b.dataset.style;
        qsa("#previewStyleSeg button").forEach((x) => x.classList.toggle("active", x === b));
        refreshPreview(true);
        await apiPost("/api/preview_style", { style: App.previewStyle }).catch(() => {});
      };
    });

    // 实时投屏启停 & 参数绑定
    $("btnStreamStart").onclick = async () => {
      try {
        let src = $("p_source").value;
        const desktopOk = !App.state || App.state.desktop_capture_ok !== false;
        const isDesktopSrc = src === "screen" || src === "monitor" || src === "window";

        // 浏览器不支持屏幕共享时，若服务能直接抓桌面就自动改用本机直抓
        if (src === "browser" && !CAN_SHARE_SCREEN && desktopOk) {
          src = "screen";
          $("p_source").value = "screen";
          updateSourceWidgets("screen", true);
          await apiPost("/api/params", { source: "screen" });
        }
        // 服务没有桌面权限、浏览器又支持共享时，改用浏览器共享
        if (isDesktopSrc && !desktopOk && CAN_SHARE_SCREEN) {
          src = "browser";
          $("p_source").value = "browser";
          updateSourceWidgets("browser", false);
          await apiPost("/api/params", { source: "browser" });
        }
        // 两条路都走不通：明确告诉用户怎么做
        if ((src === "browser" && !CAN_SHARE_SCREEN) || (isDesktopSrc && !desktopOk && !CAN_SHARE_SCREEN)) {
          toast("当前服务无法读取你的桌面：请关闭本页，双击 m5\\web\\start_studio.bat 启动后再投屏", "err");
          return;
        }

        if (src === "browser") {
          await BrowserCast.start(false);
        } else {
          await apiPost("/api/start");
        }
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnStreamStop").onclick = async () => {
      try {
        if (BrowserCast.active) {
          await BrowserCast.stop(true);
        }
        await apiPost("/api/stop");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnPickScreen").onclick = async () => {
      await BrowserCast.start(true);
    };
    $("btnReloadSources").onclick = () => {
      loadSources();
      toast("已刷新窗口与显示器列表");
    };

    function sendParam(patch) {
      apiPost("/api/params", patch).catch((err) => toast(err.message, "err"));
    }

    const selectParams = ["source", "window_title", "fit", "dither", "eco_pattern", "mode"];
    selectParams.forEach((k) => {
      $(`p_${k}`).addEventListener("change", () => {
        const val = $(`p_${k}`).value;
        if (k === "source") {
          updateSourceWidgets(val, App.state ? App.state.desktop_capture_ok : true);
          if (val !== "browser" && BrowserCast.active) {
            BrowserCast.stop(true);
          }
        }
        sendParam({ [k]: val });
      });
    });
    $("p_monitor_index").addEventListener("change", () =>
      sendParam({ monitor_index: Number($("p_monitor_index").value) })
    );

    const rangeParams = [
      ["safe_scale", Number],
      ["lit_cap_pct", Number],
      ["gamma", parseFloat],
      ["threshold", Number],
      ["fps", parseFloat],
      ["noise_px_threshold", Number],
      ["max_gap_bands", Number],
      ["chunk_delay_ms", Number],
      ["full_every", Number],
      ["idle_blackout_s", Number],
    ];
    rangeParams.forEach(([k, cast]) => {
      $(`p_${k}`).addEventListener("input", () => {
        updateStreamParamLabels();
        debounce(`param_${k}`, () => sendParam({ [k]: cast($(`p_${k}`).value) }), 120);
      });
    });

    ["auto_dark", "invert", "thermal_guard", "coalesce_bands", "idle_throttle"].forEach((k) => {
      $(`p_${k}`).addEventListener("change", () => sendParam({ [k]: $(`p_${k}`).checked }));
    });

    qsa("[data-roi]").forEach((c) => {
      c.onclick = () => {
        const [x, y, w, h] = c.dataset.roi.split(",").map(Number);
        sendParam({ roi_x: x, roi_y: y, roi_w: w, roi_h: h });
        toast(`采集区域：${c.textContent}`);
      };
    });

    // 提词器与看板
    $("pr_title").addEventListener("input", () => { App.prompterDraft = true; });
    $("pr_text").addEventListener("input", () => {
      App.prompterDraft = true;
      $("pr_text").dataset.inited = "1";
    });
    async function renderPrompter(extra = {}) {
      const title = $("pr_title").value, text = $("pr_text").value;
      try {
        const result = await apiPost("/api/prompter/render", {
          title, text,
          align: $("pr_align").value,
          font_size: Number($("pr_font_size").value),
          scroll_interval_s: parseFloat($("pr_interval").value),
          push: true,
          ...(App.resetPrompterLine ? { scroll_line: 0 } : {}),
          ...extra,
        });
        if (title === $("pr_title").value && text === $("pr_text").value) {
          App.prompterDraft = false;
          App.resetPrompterLine = false;
        }
        return result;
      } catch (err) {
        toast(err.message, "err");
      }
    }

    $("btnPrPush").onclick = async () => {
      const result = await renderPrompter();
      if (result) toast(result.tx ? "已推送到镜片" : "未连接眼镜，已更新本机预览");
    };
    $("btnPrPrev").onclick = () => renderPrompter({ delta_lines: -1 });
    $("btnPrNext").onclick = () => renderPrompter({ delta_lines: 1 });
    $("btnPrPageDown").onclick = () => {
      const vis = (App.state && App.state.prompter && App.state.prompter.visible_lines) || 5;
      renderPrompter({ delta_lines: Math.max(2, vis - 1) });
    };
    $("btnPrReset").onclick = () => renderPrompter({ scroll_line: 0 });
    $("pr_font_size").addEventListener("input", () => {
      $("v_pr_font").textContent = `${$("pr_font_size").value} px`;
      debounce("pr_font", () => renderPrompter(), 180);
    });
    $("pr_align").addEventListener("change", () => renderPrompter());
    $("pr_interval").addEventListener("input", () => {
      $("v_pr_interval").textContent = `${Number($("pr_interval").value).toFixed(1)} s`;
      debounce("pr_int", () => {
        if (App.state?.prompter?.auto_scroll) {
          apiPost("/api/prompter/autoscroll", { enabled: true, interval_s: parseFloat($("pr_interval").value) }).catch(() => {});
        }
      }, 200);
    });
    $("btnPrAuto").onclick = async () => {
      const next = !(App.state && App.state.prompter && App.state.prompter.auto_scroll);
      try {
        if (next && !(await renderPrompter())) return;
        await apiPost("/api/prompter/autoscroll", { enabled: next, interval_s: parseFloat($("pr_interval").value) });
        toast(next ? "自动滚动已开启" : "自动滚动已停止");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnPrNative").onclick = async () => {
      try {
        await apiPost("/api/prompter/native", { title: $("pr_title").value, text: $("pr_text").value });
        toast("已发送至眼镜原生提词器");
      } catch (err) {
        toast(err.message, "err");
      }
    };

    $("btnHudCard").onclick = async () => {
      try {
        const res = await apiPost("/api/hud", {
          headline: $("hud_head").value.trim() || "MYVU 备忘看板",
          subtext: $("hud_sub").value.trim(),
          big_clock: false,
        });
        toast(`便签看板已推送（点亮率 ${res.lit_ratio}%）`);
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnHudClock").onclick = async () => {
      try {
        const res = await apiPost("/api/hud", {
          headline: $("hud_head").value.trim() || "专注模式",
          subtext: $("hud_sub").value.trim(),
          big_clock: true,
        });
        toast(`大字时钟已推送（点亮率 ${res.lit_ratio}%）`);
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnSendNotify").onclick = async () => {
      const content = $("nt_content").value.trim();
      if (!content) {
        toast("请输入通知内容", "err");
        return;
      }
      try {
        await apiPost("/api/notify", {
          app_name: $("nt_app").value.trim() || "MYVU Studio",
          title: $("nt_title").value.trim() || "系统提醒",
          content,
        });
        $("nt_content").value = "";
        toast("原生通知卡片已发送");
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // 设备硬件控制
    function sendDevice(patch) {
      apiPost("/api/device/settings", patch).catch((err) => toast(err.message, "err"));
    }

    const bindBright = (el) => {
      el.addEventListener("input", () => {
        const v = Number(el.value);
        $("quickBright").value = v;
        $("dev_brightness").value = v;
        $("quickBrightVal").textContent = v;
        $("v_dev_brightness").textContent = v;
        debounce("dev_brightness", () => sendDevice({ brightness: v }), 150);
      });
    };
    bindBright($("quickBright"));
    bindBright($("dev_brightness"));

    $("dev_volume").addEventListener("input", () => {
      const v = Number($("dev_volume").value);
      $("v_dev_volume").textContent = v;
      debounce("dev_volume", () => sendDevice({ volume: v }), 150);
    });
    $("dev_screen_off_time").addEventListener("change", () =>
      sendDevice({ screen_off_time: Number($("dev_screen_off_time").value) })
    );
    $("dev_standby_position").addEventListener("change", () =>
      sendDevice({ standby_position: Number($("dev_standby_position").value) })
    );
    ["zen_mode", "wear_detection", "air_mode", "wifi"].forEach((k) => {
      $(`dev_${k}`).addEventListener("change", () => sendDevice({ [k]: $(`dev_${k}`).checked }));
    });

    $("btnSyncTime").onclick = async () => {
      try {
        await apiPost("/api/device/sync_time");
        toast("系统时间已同步");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnBtOn").onclick = async () => {
      try {
        await apiPost("/api/bluetooth/on");
        toast("系统蓝牙已确认开启");
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btnBleScan").onclick = async () => {
      const btn = $("btnBleScan");
      btn.disabled = true;
      btn.textContent = "扫描中…";
      try {
        const res = await apiPost("/api/bluetooth/scan", { timeout: 6 });
        renderScanList(res.devices || []);
        toast(`扫描完成，匹配 ${(res.devices || []).length} 台设备`);
      } catch (err) {
        toast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "扫描附近眼镜";
      }
    };
    $("btnReloadExports").onclick = () => {
      loadExports();
      toast("已刷新截屏归档");
    };
    $("btnCaptureGlass").onclick = async () => {
      const btn = $("btnCaptureGlass");
      btn.disabled = true;
      btn.textContent = "截取中…";
      try {
        const res = await apiPost("/api/exports/capture");
        await loadExports();
        toast(res.ok ? `截屏已保存：${res.id}` : "截屏未完成，请查看日志", res.ok ? "ok" : "err");
      } catch (err) {
        toast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "立即截取镜片画面";
      }
    };
    $("btnClearLogs").onclick = () => {
      apiPost("/api/logs/clear").then(() => ($("logTerminal").textContent = "")).catch(() => {});
    };

    // 截屏弹窗关闭
    $("modalClose").onclick = () => $("exportModal").classList.remove("show");
    $("exportModal").addEventListener("click", (e) => {
      if (e.target === $("exportModal")) $("exportModal").classList.remove("show");
    });

    // 全局键盘快捷键
    document.addEventListener("keydown", (ev) => {
      if (/^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName)) return;
      if (App.activeTab === "draw") {
        const k = ev.key.toLowerCase();
        if ((ev.ctrlKey || ev.metaKey) && k === "z") { ev.preventDefault(); Draw.doUndo(); }
        else if ((ev.ctrlKey || ev.metaKey) && k === "y") { ev.preventDefault(); Draw.doRedo(); }
        else if (k === "b") Draw.setTool("pen");
        else if (k === "l") Draw.setTool("line");
        else if (k === "r") Draw.setTool("rect");
        else if (k === "o") Draw.setTool("ellipse");
        else if (k === "t") Draw.setTool("text");
        else if (k === "e") Draw.setTool("eraser");
        else if (ev.key === "Delete") Draw.doClear();
      } else if (App.activeTab === "prompter") {
        if (ev.key === "ArrowUp") { ev.preventDefault(); $("btnPrPrev").click(); }
        else if (ev.key === "ArrowDown") { ev.preventDefault(); $("btnPrNext").click(); }
        else if (ev.key === " ") { ev.preventDefault(); $("btnPrAuto").click(); }
      }
    });
  }

  // -------------------------------------------------------------------------
  // 启动入口
  // -------------------------------------------------------------------------
  async function boot() {
    if (!CAN_SHARE_SCREEN) {
      // 当前浏览器（如内嵌预览窗）不支持屏幕共享，直接隐藏该选项
      const opt = document.querySelector('#p_source option[value="browser"]');
      if (opt) opt.remove();
    }
    bindEditGuards();
    bindFiles();
    initBoard();
    bindEvents();
    const initialTab = (location.hash || "#stream").replace("#", "");
    switchTab(initialTab);
    await Promise.all([loadPresets(), loadSources(), loadExports()]);
    startSSE();
  }

  window.addEventListener("DOMContentLoaded", boot);
})();
