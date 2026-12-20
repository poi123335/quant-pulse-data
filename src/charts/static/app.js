/* ==========================================================================
   Live Stock Technical Analysis Dashboard — Synchronized Multi-Pane Canvas Engine
   Supports Intraday / Daily / Weekly / Monthly / Yearly K-Lines,
   Linear & Logarithmic Y-Axis / Fibonacci, Diagonal Fib Anchor,
   and Strict Elliott Wave Iron Rules Visualization.
   ========================================================================== */

(() => {
  "use strict";

  const state = {
    symbol: "NVDA",
    timeframe: "daily",
    waveSensitivity: "standard",
    fibMode: "swing",
    logScale: false,
    logScaleManual: false,
    data: null,
    refreshSeconds: 15,
    refreshTimer: null,
    isLoading: false,
    layers: {
      ma: true,
      elliott: true,
      channel: true,
      fibonacci: true,
      volume: true,
      macd: true,
      rsi: true,
    },
    viewStart: 0,
    viewEnd: 100,
    customZoom: false,
    hoverIndex: null,
    mouseX: null,
    mouseY: null,
    isDragging: false,
    dragStartX: 0,
    dragStartViewStart: 0,
    dragStartViewEnd: 0,
  };

  const $ = (id) => document.getElementById(id);
  const canvas = $("stock-canvas");
  const ctx = canvas.getContext("2d");
  const canvasWrapper = $("canvas-wrapper");

  let searchDebounce = null;
  let stockReqSeq = 0;
  let stockAbort = null;
  let searchReqSeq = 0;
  let activePinchDist = null;

  function escHtml(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // ---------- Helpers ----------

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function isLightTheme() {
    return document.documentElement.getAttribute("data-theme") === "light";
  }

  function fmtPrice(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const num = Number(v);
    if (Math.abs(num) >= 1000) return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (Math.abs(num) >= 1) return num.toFixed(2);
    return num.toFixed(4);
  }

  function fmtNum(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    return Number(v).toFixed(digits);
  }

  function fmtVolume(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  }

  function fmtDate(candleOrTs, interval, full = false) {
    if (interval === "1yr") {
      const yr =
        typeof candleOrTs === "object" && candleOrTs.year
          ? candleOrTs.year
          : new Date((typeof candleOrTs === "object" ? candleOrTs.time : candleOrTs) * 1000).getUTCFullYear();
      return full ? `${yr} 年 (年線)` : `${yr}`;
    }
    const ts = typeof candleOrTs === "object" ? candleOrTs.time : candleOrTs;
    const d = new Date(ts * 1000);
    const yyyy = d.getFullYear();
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");

    if (interval === "1mo") {
      return full ? `${yyyy} 年 ${mm} 月 (月線)` : `${yyyy}/${mm}`;
    }
    if (interval === "1wk") {
      return full ? `${yyyy}-${mm}-${dd} (週線)` : `${yyyy}/${mm}`;
    }
    const isIntraday = interval && (interval.endsWith("m") || interval.endsWith("h"));
    if (full) {
      return isIntraday ? `${yyyy}-${mm}-${dd} ${hh}:${mi}` : `${yyyy}-${mm}-${dd}`;
    }
    return isIntraday ? `${hh}:${mi}` : `${mm}/${dd}`;
  }

  function showError(msg) {
    const el = $("error-banner");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
    } else {
      el.textContent = msg;
      el.classList.remove("hidden");
    }
  }

  function setLoading(flag) {
    state.isLoading = flag;
    $("loading-overlay").classList.toggle("hidden", !flag);
    const refreshIcon = $("btn-refresh").querySelector("svg");
    if (refreshIcon) refreshIcon.classList.toggle("spinning", flag);
  }

  function syncLogScaleButton() {
    const btn = $("btn-log-scale");
    if (!btn) return;
    btn.classList.toggle("active", state.logScale);
    btn.textContent = state.logScale ? "對數座標 ✓" : "對數座標";
  }

  // ---------- Data Fetching & Auto-Refresh ----------

  async function loadStock({ symbol = state.symbol, silent = false, forceRefresh = false } = {}) {
    const cleanSym = (symbol || "").trim().toUpperCase();
    if (!cleanSym) return;

    state.symbol = cleanSym;
    $("symbol-input").value = cleanSym;
    updateActiveWatchlist(cleanSym);
    showError(null);

    if (!silent) setLoading(true);

    const fibScaleParam = state.logScaleManual ? (state.logScale ? "log" : "linear") : "auto";
    const params = new URLSearchParams({
      timeframe: state.timeframe,
      wave_sensitivity: state.waveSensitivity,
      fib_mode: state.fibMode,
      fib_scale: fibScaleParam,
      refresh: forceRefresh ? "true" : "false",
    });

    const reqSeq = ++stockReqSeq;
    if (stockAbort) stockAbort.abort();
    stockAbort = new AbortController();

    try {
      const resp = await fetch(`/api/stock/${encodeURIComponent(cleanSym)}?${params.toString()}`, {
        signal: stockAbort.signal,
      });
      if (reqSeq !== stockReqSeq) return;
      const contentType = resp.headers.get("content-type") || "";
      let payload = null;
      if (contentType.includes("application/json")) {
        payload = await resp.json();
      } else {
        const text = await resp.text();
        if (!resp.ok) throw new Error(`無法載入 ${cleanSym} (HTTP ${resp.status}): ${text.slice(0, 120)}`);
        payload = JSON.parse(text);
      }
      if (!resp.ok) {
        throw new Error((payload && payload.detail) || `無法載入 ${cleanSym} (HTTP ${resp.status})`);
      }

      const prevPrice = state.data && state.data.symbol === payload.symbol ? state.data.price : null;
      const symbolOrTfChanged =
        !state.data || state.data.symbol !== payload.symbol || state.data.timeframe !== payload.timeframe;

      state.data = payload;
      state.symbol = payload.symbol;
      $("symbol-input").value = payload.symbol;
      updateActiveWatchlist(payload.symbol);

      // Auto-sync Log Y-axis for multi-year large-span charts unless user toggled manually
      if (!state.logScaleManual) {
        const fibScaleUsed = payload.indicators && payload.indicators.fibonacci && payload.indicators.fibonacci.scale_used;
        const lows = payload.candles.map((c) => c.low).filter((v) => v > 0);
        const highs = payload.candles.map((c) => c.high);
        const ratio = lows.length ? Math.max(...highs) / Math.min(...lows) : 1;
        state.logScale = fibScaleUsed === "log" || ((payload.interval === "1yr" || payload.interval === "1mo") && ratio >= 3.0);
        syncLogScaleButton();
      }

      if (symbolOrTfChanged || !state.customZoom) {
        resetViewport();
      } else {
        const maxEnd = payload.candles.length + 12;
        if (state.viewEnd > maxEnd) state.viewEnd = maxEnd;
      }

      renderQuoteAndPanels(payload, prevPrice);
      updateHud(state.hoverIndex !== null ? state.hoverIndex : payload.candles.length - 1);
      drawChart();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (reqSeq !== stockReqSeq) return;
      showError(err.message || "取得股票數據失敗，請確認代號是否正確。");
    } finally {
      if (!silent && reqSeq === stockReqSeq) setLoading(false);
    }
  }

  function resetViewport() {
    if (!state.data || !state.data.candles.length) return;
    const n = state.data.candles.length;
    const rightPad = Math.max(2, Math.min(14, Math.round(n * 0.08)));
    state.viewStart = -0.5;
    state.viewEnd = n - 1 + rightPad;
    state.customZoom = false;
  }

  function setupAutoRefresh() {
    if (state.refreshTimer) {
      clearInterval(state.refreshTimer);
      state.refreshTimer = null;
    }
    const pill = $("live-indicator");
    const statusText = $("live-status-text");
    if (state.refreshSeconds > 0) {
      pill.classList.remove("paused");
      statusText.textContent = `即時 ${state.refreshSeconds}s`;
      state.refreshTimer = setInterval(() => {
        if (!document.hidden && !state.isLoading) {
          loadStock({ symbol: state.symbol, silent: true, forceRefresh: true });
        }
      }, state.refreshSeconds * 1000);
    } else {
      pill.classList.add("paused");
      statusText.textContent = "手動";
    }
  }

  function updateActiveWatchlist(sym) {
    document.querySelectorAll("#watchlist-pills .ticker-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.symbol.toUpperCase() === sym.toUpperCase());
    });
  }

  // ---------- Render Quote Strip & Side Analysis Panels ----------

  function renderQuoteAndPanels(d, prevPrice) {
    const isUp = d.change >= 0;
    const dirClass = isUp ? "is-up" : "is-down";
    const sign = isUp ? "+" : "";

    $("q-symbol").textContent = d.symbol;
    $("q-exchange").textContent = d.exchange || "MARKET";
    $("q-currency").textContent = d.currency || "USD";
    $("q-name").textContent = d.name || d.symbol;

    const priceEl = $("q-price");
    priceEl.textContent = fmtPrice(d.price);
    priceEl.classList.remove("flash-up", "flash-down");
    if (prevPrice !== null && d.price !== prevPrice) {
      priceEl.classList.add(d.price > prevPrice ? "flash-up" : "flash-down");
      setTimeout(() => priceEl.classList.remove("flash-up", "flash-down"), 800);
    }

    const chgEl = $("q-change");
    chgEl.textContent = `${sign}${fmtPrice(d.change)} (${sign}${fmtNum(d.change_pct)}%)`;
    chgEl.className = `q-change ${dirClass}`;

    const pSign = d.period_change_pct >= 0 ? "+" : "";
    const pEl = $("q-period-change");
    pEl.textContent = `${d.timeframe_label} ${pSign}${fmtNum(d.period_change_pct)}%`;
    pEl.className = `q-period ${d.period_change_pct >= 0 ? "is-up" : "is-down"}`;

    $("q-day-range").textContent = `${fmtPrice(d.day_high)} / ${fmtPrice(d.day_low)}`;
    const volLatest = d.indicators.volume.latest;
    $("q-volume").textContent = `${fmtVolume(d.day_volume)} (${fmtNum(volLatest.ratio)}x)`;
    const fetchDate = new Date(d.fetched_at * 1000);
    $("q-updated").textContent = fetchDate.toLocaleTimeString("zh-Hant", { hour12: false });

    const ind = d.indicators;
    const ew = ind.elliott_wave;
    const ma = ind.ma.latest;
    const ch = ind.channel;
    const rsi = ind.rsi.latest;
    const macd = ind.macd.latest;
    const fib = ind.fibonacci;

    // Top Signal Strip
    const sigWave = $("sig-wave");
    sigWave.textContent = ew.available ? `${ew.wave_label_short} (${ew.confidence}%)` : "判別中";
    sigWave.className = `signal-val ${ew.trend && ew.trend.includes("up") ? "is-up" : ew.trend && ew.trend.includes("down") ? "is-down" : ""}`;

    const sigMa = $("sig-ma");
    sigMa.textContent = ma.signal;
    sigMa.className = `signal-val ${ma.bias === "bullish" ? "is-up" : ma.bias === "bearish" ? "is-down" : ""}`;

    const sigCh = $("sig-channel");
    sigCh.textContent = ch.available ? `${ch.direction} · ${ch.position_pct}%` : "—";
    sigCh.className = `signal-val ${ch.direction_code === "up" ? "is-up" : ch.direction_code === "down" ? "is-down" : ""}`;

    const sigRsi = $("sig-rsi");
    sigRsi.textContent = rsi.rsi14 !== null ? `${fmtNum(rsi.rsi14)} · ${rsi.signal.split(" ")[0]}` : "—";
    sigRsi.className = `signal-val ${rsi.bias === "bullish" ? "is-up" : rsi.bias === "bearish" ? "is-down" : ""}`;

    const sigMacd = $("sig-macd");
    sigMacd.textContent = macd.status;
    sigMacd.className = `signal-val ${(macd.hist || 0) > 0 ? "is-up" : (macd.hist || 0) < 0 ? "is-down" : ""}`;

    const ss = ind.short_selling || {};
    const sigShort = $("sig-short");
    if (sigShort) {
      sigShort.textContent = ss.available ? (ss.summary_short || "已載入") : "不適用";
      sigShort.className = `signal-val ${ss.pressure_bias === "bearish" ? "is-down" : ss.pressure_bias === "bullish" ? "is-up" : ""}`;
    }
    renderShortSelling(ss);

    // Side Card 1: Elliott Wave (with Iron Rules Checklist!)
    const ewConf = $("ew-confidence");
    ewConf.textContent = ew.available ? `信心度 ${ew.confidence}%` : "數據不足";
    ewConf.className = `pill-metric ${ew.is_diagonal ? "" : ew.trend && ew.trend.includes("up") ? "bullish" : ew.trend && ew.trend.includes("down") ? "bearish" : ""}`;
    $("ew-current").textContent = ew.current_wave || "—";
    const scaleTag = ew.scale_used === "log" ? " · 對數比率" : " · 線性比率";
    $("ew-trend").textContent = (ew.trend_label || "—") + (ew.available ? scaleTag : "");
    $("ew-target").textContent = ew.available ? fmtPrice(ew.target_price) : "—";
    $("ew-invalid").textContent = ew.available ? fmtPrice(ew.invalidation) : "—";
    $("ew-outlook").textContent = ew.next_outlook || "";

    const rulesEl = $("ew-rules");
    rulesEl.innerHTML = "";
    (ew.rules_check || []).forEach((r) => {
      const div = document.createElement("div");
      div.className = `rule-item ${r.passed ? "pass" : "warn"}`;
      div.innerHTML = `<span class="rule-mark">${r.passed ? "✓" : "⚠"}</span><span>${escHtml(r.rule)}</span>`;
      rulesEl.appendChild(div);
    });

    const notesEl = $("ew-notes");
    notesEl.innerHTML = "";
    (ew.notes || []).forEach((n) => {
      const li = document.createElement("li");
      li.textContent = n;
      notesEl.appendChild(li);
    });

    const pivotsEl = $("ew-pivots");
    pivotsEl.innerHTML = "";
    (ew.pivots || []).forEach((pt) => {
      const chip = document.createElement("span");
      chip.className = "pivot-chip";
      chip.innerHTML = `<b>(${escHtml(pt.label)})</b> ${fmtPrice(pt.price)}`;
      pivotsEl.appendChild(chip);
    });

    // Side Card 2: Channel & Fibonacci
    const chDir = $("ch-direction");
    chDir.textContent = ch.available ? ch.direction : "—";
    chDir.className = `pill-metric ${ch.direction_code === "up" ? "bullish" : ch.direction_code === "down" ? "bearish" : ""}`;

    if (ch.available) {
      $("ch-note").textContent = `${ch.position_note} (${ch.position_pct}%)`;
      $("ch-r2").textContent = `擬合度 R² ${ch.r_squared}`;
      const clamped = Math.max(0, Math.min(100, ch.position_pct));
      $("ch-meter-fill").style.width = `${clamped}%`;
      $("ch-meter-dot").style.left = `${clamped}%`;
      $("ch-lower").textContent = fmtPrice(ch.lower.end);
      $("ch-mid").textContent = fmtPrice(ch.mid.end);
      $("ch-upper").textContent = fmtPrice(ch.upper.end);
    }

    $("fib-dir").textContent = fib.available ? `${fib.direction} · ${fib.scale_label}` : "—";
    const fibTable = $("fib-table");
    fibTable.innerHTML = "";
    if (fib.available) {
      const supRatio = fib.nearest_support ? fib.nearest_support.ratio : null;
      const resRatio = fib.nearest_resistance ? fib.nearest_resistance.ratio : null;

      const retTitle = document.createElement("div");
      retTitle.className = "fib-section-label";
      retTitle.textContent = `回調支撐 / 壓力 (0% = ${fmtPrice(fib.anchor_b.price)}，100% = ${fmtPrice(fib.anchor_a.price)})`;
      fibTable.appendChild(retTitle);

      (fib.retracements || []).forEach((lv) => {
        const row = document.createElement("div");
        row.className = `fib-row${lv.ratio === 0.618 || lv.ratio === 0.382 ? " is-golden" : ""}`;
        let tag = "";
        if (lv.ratio === supRatio) tag = `<span class="fib-row-tag sup">最近支撐</span>`;
        else if (lv.ratio === resRatio) tag = `<span class="fib-row-tag res">最近壓力</span>`;
        row.innerHTML = `<span>${lv.label}</span>${tag}<b>${fmtPrice(lv.price)}</b>`;
        fibTable.appendChild(row);
      });

      if (fib.extensions && fib.extensions.length) {
        const extTitle = document.createElement("div");
        extTitle.className = "fib-section-label";
        extTitle.textContent = fib.uptrend_anchor ? "突破前高延伸目標" : "跌破前低延伸目標";
        fibTable.appendChild(extTitle);

        fib.extensions.forEach((lv) => {
          const row = document.createElement("div");
          row.className = "fib-row is-ext";
          row.innerHTML = `<span>${lv.label}</span><span class="muted text-xs">目標</span><b>${fmtPrice(lv.price)}</b>`;
          fibTable.appendChild(row);
        });
      }
    }

    // Side Card 3: MA System
    const maBadge = $("ma-signal-badge");
    maBadge.textContent = ma.signal;
    maBadge.className = `pill-metric ${ma.bias === "bullish" ? "bullish" : ma.bias === "bearish" ? "bearish" : ""}`;

    const unitMap = { "1yr": "年", "1mo": "月", "1wk": "週", "1d": "日", "5m": "根" };
    const u = unitMap[d.interval] || "期";
    const maSpecs = [
      { key: "ma5", label: `MA5 (5${u})`, color: "var(--ma5)" },
      { key: "ma10", label: `MA10 (10${u})`, color: "var(--ma10)" },
      { key: "ma20", label: `MA20 (20${u})`, color: "var(--ma20)" },
      { key: "ma60", label: `MA60 (60${u})`, color: "var(--ma60)" },
      { key: "ma120", label: `MA120 (120${u})`, color: "var(--text-muted)" },
    ];
    const maList = $("ma-list");
    maList.innerHTML = "";
    maSpecs.forEach((spec) => {
      const val = ma[spec.key];
      let diffHtml = `<span class="muted">—</span>`;
      const numVal = Number(val);
      if (val !== null && val !== undefined && Number.isFinite(numVal) && numVal > 0 && d.price) {
        const pct = ((d.price - numVal) / numVal) * 100;
        const cls = pct >= 0 ? "is-up" : "is-down";
        diffHtml = `<span class="${cls}">${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%</span>`;
      }
      const item = document.createElement("div");
      item.className = "ma-item";
      item.innerHTML = `
        <span class="ma-item-left">
          <span class="ma-swatch" style="background:${spec.color}"></span>
          <span>${spec.label}</span>
        </span>
        <span><b>${fmtPrice(val)}</b> &nbsp;${diffHtml}</span>
      `;
      maList.appendChild(item);
    });

    // Side Card 4: RSI, MACD & Volume
    const volBadge = $("vol-signal-badge");
    volBadge.textContent = volLatest.signal;
    volBadge.className = `pill-metric ${volLatest.ratio >= 1.2 ? "bullish" : ""}`;

    $("osc-rsi-val").textContent = `${fmtNum(rsi.rsi14)} / ${fmtNum(rsi.rsi6)}`;
    const rsiPos = rsi.rsi14 !== null ? Math.max(0, Math.min(100, rsi.rsi14)) : 50;
    $("rsi-pointer").style.left = `${rsiPos}%`;

    const macdStatusEl = $("osc-macd-status");
    macdStatusEl.textContent = macd.status;
    macdStatusEl.className = `osc-status ${(macd.hist || 0) > 0 ? "is-up" : (macd.hist || 0) < 0 ? "is-down" : ""}`;

    $("osc-dif").textContent = fmtNum(macd.dif, 3);
    $("osc-dea").textContent = fmtNum(macd.dea, 3);
    const oscHist = $("osc-hist");
    oscHist.textContent = fmtNum(macd.hist, 3);
    oscHist.className = `kv-value ${(macd.hist || 0) >= 0 ? "is-up" : "is-down"}`;

    $("osc-vol").textContent = fmtVolume(volLatest.volume);
    $("osc-vol-ma20").textContent = fmtVolume(volLatest.ma20);
    $("osc-vol-ratio").textContent = `${fmtNum(volLatest.ratio)}x`;
  }

  function fmtMoneyHK(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (n >= 1e8) return `HK$${(n / 1e8).toFixed(2)}億`;
    if (n >= 1e4) return `HK$${(n / 1e4).toFixed(0)}萬`;
    return `HK$${n.toLocaleString("en-US")}`;
  }

  function renderShortSelling(ss) {
    const badge = $("short-pressure-badge");
    const srcEl = $("short-source");
    const dateEl = $("short-date");
    const body = $("short-body");
    if (!badge || !body) return;

    if (!ss || !ss.available) {
      badge.textContent = "無數據";
      badge.className = "pill-metric";
      srcEl.textContent = (ss && ss.source) || "官方交易所沽空";
      dateEl.textContent = (ss && ss.date) || "—";
      body.innerHTML = `<p class="short-note">${escHtml((ss && ss.message) || "此標的暫無公開沽空數據。")}</p>`;
      return;
    }

    badge.textContent = ss.pressure_label || "已載入";
    badge.className = `pill-metric ${ss.pressure_bias === "bearish" ? "bearish" : ss.pressure_bias === "bullish" ? "bullish" : ""}`;
    srcEl.textContent = ss.source || "官方數據";
    dateEl.textContent = ss.date || "—";

    if (ss.market === "HK") {
      const ratio = ss.short_ratio_pct;
      const ratioPctBar = ratio !== null && ratio !== undefined ? Math.min(100, (ratio / 40) * 100) : 0;
      const fillCls = ratio >= 25 ? "high" : ratio >= 15 ? "mid" : "low";
      const vsHtml =
        ss.vs_price_pct !== null && ss.vs_price_pct !== undefined
          ? `<span class="${ss.vs_price_pct >= 0 ? "is-up" : "is-down"}" style="font-size:11px;margin-left:4px">${ss.vs_price_pct >= 0 ? "+" : ""}${ss.vs_price_pct}%</span>`
          : "";

      body.innerHTML = `
        <div class="kv-grid two-col">
          <div class="kv-box">
            <span class="kv-label">當日沽空比率</span>
            <span class="kv-value">${ratio !== null && ratio !== undefined ? ratio.toFixed(2) + "%" : "—"}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">當日沽空金額</span>
            <span class="kv-value">${fmtMoneyHK(ss.short_turnover)}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">當日沽空股數</span>
            <span class="kv-value">${fmtVolume(ss.short_shares)}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">當日沽空均價</span>
            <span class="kv-value">${fmtPrice(ss.avg_short_price)}${vsHtml}</span>
          </div>
        </div>
        <div class="short-ratio-track" title="沽空比率 (0% – 40%+)">
          <div class="short-ratio-fill ${fillCls}" style="width:${ratioPctBar.toFixed(1)}%"></div>
        </div>
        ${ss.squeeze_note ? `<p class="short-note">${escHtml(ss.squeeze_note)}</p>` : ""}
      `;
      return;
    }

    if (ss.market === "US") {
      const momHtml =
        ss.mom_change_pct !== null && ss.mom_change_pct !== undefined
          ? `<span class="${ss.mom_change_pct > 0 ? "is-down" : "is-up"}" style="font-size:11px;margin-left:4px">${ss.mom_change_pct >= 0 ? "+" : ""}${ss.mom_change_pct}%</span>`
          : "";

      let histHtml = "";
      if (ss.history && ss.history.length) {
        const maxR = Math.max(50, ...ss.history.map((h) => h.short_ratio_pct || 0));
        const bars = ss.history
          .slice(-5)
          .map((h, idx, arr) => {
            const pctH = Math.max(8, Math.round((h.short_ratio_pct / maxR) * 44));
            const shortDate = (h.date || "").slice(5).replace("-", "/");
            const isLatest = idx === arr.length - 1;
            return `
              <div class="sh-bar-col${isLatest ? " latest" : ""}" title="${h.date}: 沽空 ${fmtVolume(h.short_volume)} / 總量 ${fmtVolume(h.total_volume)} (${h.short_ratio_pct}%)">
                <span class="sh-bar-val">${h.short_ratio_pct.toFixed(1)}%</span>
                <div class="sh-bar-rect" style="height:${pctH}px"></div>
                <span class="sh-bar-date">${shortDate}</span>
              </div>
            `;
          })
          .join("");
        histHtml = `
          <div class="short-history-wrap">
            <div class="osc-row">
              <span class="text-xs muted">FINRA 近 5 日每日沽空比率</span>
              <span class="text-xs font-mono muted">5日均 ${ss.avg_5d_ratio_pct !== null ? ss.avg_5d_ratio_pct + "%" : "—"}</span>
            </div>
            <div class="short-history-bars">${bars}</div>
          </div>
        `;
      }

      body.innerHTML = `
        <div class="kv-grid two-col">
          <div class="kv-box">
            <span class="kv-label">當日沽空比率 (FINRA)</span>
            <span class="kv-value">${ss.short_ratio_pct !== null && ss.short_ratio_pct !== undefined ? ss.short_ratio_pct.toFixed(2) + "%" : "—"}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">當日沽空股數</span>
            <span class="kv-value">${fmtVolume(ss.short_shares)}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">累計未平倉空單</span>
            <span class="kv-value">${fmtVolume(ss.shares_short_interest)}${momHtml}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">佔流通股 / 回補天數</span>
            <span class="kv-value">${ss.short_pct_of_float !== null && ss.short_pct_of_float !== undefined ? ss.short_pct_of_float + "%" : "—"} · ${ss.days_to_cover !== null && ss.days_to_cover !== undefined ? ss.days_to_cover + "天" : "—"}</span>
          </div>
        </div>
        ${histHtml}
        ${ss.short_interest_date ? `<div class="text-xs muted">交易所半月空單統計日：${escHtml(ss.short_interest_date)}</div>` : ""}
      `;
      return;
    }

    if (ss.market === "TW") {
      body.innerHTML = `
        <div class="kv-grid two-col">
          <div class="kv-box">
            <span class="kv-label">當日放空合計 (佔比)</span>
            <span class="kv-value">${fmtVolume(ss.short_shares)} (${ss.short_ratio_pct !== null ? ss.short_ratio_pct + "%" : "—"})</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">空單總餘額</span>
            <span class="kv-value">${fmtVolume(ss.total_short_balance)}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">融券賣出 / 餘額</span>
            <span class="kv-value">${fmtVolume(ss.margin_short_sell)} / ${fmtVolume(ss.margin_short_balance)}</span>
          </div>
          <div class="kv-box">
            <span class="kv-label">借券賣出 / 餘額</span>
            <span class="kv-value">${fmtVolume(ss.sbl_short_sell)} / ${fmtVolume(ss.sbl_short_balance)}</span>
          </div>
        </div>
      `;
    }
  }

  function updateHud(idx) {
    if (!state.data || !state.data.candles.length) return;
    const candles = state.data.candles;
    const safeIdx = Math.max(0, Math.min(candles.length - 1, idx));
    const c = candles[safeIdx];
    const prevClose = safeIdx > 0 ? candles[safeIdx - 1].close : c.open;
    const chgPct = prevClose ? ((c.close - prevClose) / prevClose) * 100 : 0;

    $("hud-date").textContent = fmtDate(c, state.data.interval, true);
    $("hud-o").textContent = fmtPrice(c.open);
    $("hud-h").textContent = fmtPrice(c.high);
    $("hud-l").textContent = fmtPrice(c.low);
    $("hud-c").textContent = fmtPrice(c.close);

    const chgEl = $("hud-chg");
    chgEl.textContent = `${chgPct >= 0 ? "+" : ""}${chgPct.toFixed(2)}%`;
    chgEl.className = chgPct >= 0 ? "is-up" : "is-down";

    const ma = state.data.indicators.ma;
    $("hud-ma5").textContent = fmtPrice(ma.ma5[safeIdx]);
    $("hud-ma10").textContent = fmtPrice(ma.ma10[safeIdx]);
    $("hud-ma20").textContent = fmtPrice(ma.ma20[safeIdx]);
    $("hud-ma60").textContent = fmtPrice(ma.ma60[safeIdx]);
  }

  // ---------- High-DPI Multi-Pane Chart Renderer ----------

  function computePaneRects(width, height) {
    const axisRight = 76;
    const axisBottom = 26;
    const plotLeft = 10;
    const plotWidth = Math.max(120, width - plotLeft - axisRight);
    const totalH = Math.max(240, height - axisBottom);

    const activeSubs = [];
    if (state.layers.volume) activeSubs.push({ id: "volume", weight: 0.14 });
    if (state.layers.macd) activeSubs.push({ id: "macd", weight: 0.17 });
    if (state.layers.rsi) activeSubs.push({ id: "rsi", weight: 0.16 });

    const subWeightSum = activeSubs.reduce((acc, s) => acc + s.weight, 0);
    const mainWeight = Math.max(0.45, 1.0 - subWeightSum);
    const norm = mainWeight + subWeightSum;

    const panes = {};
    let y = 0;

    const mainH = Math.floor((totalH * mainWeight) / norm);
    panes.price = { x: plotLeft, y, w: plotWidth, h: mainH };
    y += mainH;

    activeSubs.forEach((sub, idx) => {
      const h = idx === activeSubs.length - 1 ? totalH - y : Math.floor((totalH * sub.weight) / norm);
      panes[sub.id] = { x: plotLeft, y, w: plotWidth, h };
      y += h;
    });

    return { panes, axisRight, axisBottom, plotLeft, plotWidth, totalH };
  }

  function niceTicks(minVal, maxVal, count = 5, useLog = false) {
    if (useLog && minVal > 0 && maxVal > minVal) {
      const logMin = Math.log10(minVal);
      const logMax = Math.log10(maxVal);
      const ticks = [];
      const minPow = Math.floor(logMin);
      const maxPow = Math.ceil(logMax);
      const bases = (maxPow - minPow) > 2 ? [1, 2, 5] : [1, 1.5, 2, 3, 5, 7];
      for (let p = minPow; p <= maxPow; p++) {
        const mult = Math.pow(10, p);
        for (const b of bases) {
          const v = b * mult;
          if (v >= minVal * 0.99 && v <= maxVal * 1.01) ticks.push(v);
        }
      }
      if (ticks.length >= 3) return ticks;
    }
    const span = maxVal - minVal;
    if (span <= 0 || !Number.isFinite(span)) return [minVal];
    const rough = span / count;
    const pow10 = Math.pow(10, Math.floor(Math.log10(rough)));
    const norm = rough / pow10;
    let step;
    if (norm <= 1.5) step = 1 * pow10;
    else if (norm <= 3) step = 2 * pow10;
    else if (norm <= 7) step = 5 * pow10;
    else step = 10 * pow10;

    const start = Math.ceil(minVal / step) * step;
    const ticks = [];
    for (let v = start; v <= maxVal + step * 0.001; v += step) {
      ticks.push(v);
      if (ticks.length > 14) break;
    }
    return ticks;
  }

  function drawChart() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = canvasWrapper.getBoundingClientRect();
    const width = Math.max(300, Math.floor(rect.width));
    const height = Math.max(320, Math.floor(rect.height));

    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
    }

    ctx.save();
    ctx.scale(dpr, dpr);

    const bg = cssVar("--surface");
    const gridColor = isLightTheme() ? "rgba(15, 23, 42, 0.07)" : "rgba(148, 163, 184, 0.08)";
    const borderColor = cssVar("--border");
    const textMuted = cssVar("--text-muted");
    const textPrimary = cssVar("--text");
    const upColor = cssVar("--up");
    const downColor = cssVar("--down");
    const accentColor = cssVar("--accent");
    const channelColor = cssVar("--channel");
    const fibColor = cssVar("--fib");
    const waveColor = cssVar("--wave");

    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, width, height);

    if (!state.data || !state.data.candles.length) {
      ctx.restore();
      return;
    }

    const candles = state.data.candles;
    const n = candles.length;
    const ind = state.data.indicators;
    const layout = computePaneRects(width, height);
    const { panes, plotLeft, plotWidth, totalH, axisBottom } = layout;

    const vStart = state.viewStart;
    const vEnd = state.viewEnd;
    const vSpan = Math.max(3, vEnd - vStart);

    const xOf = (idx) => plotLeft + ((idx - vStart) / vSpan) * plotWidth;
    const idxOf = (px) => vStart + ((px - plotLeft) / plotWidth) * vSpan;
    const stepPx = plotWidth / vSpan;
    const barW = Math.max(2, Math.min(22, Math.floor(stepPx * 0.64)));

    const iStart = Math.max(0, Math.floor(vStart));
    const iEnd = Math.min(n - 1, Math.ceil(vEnd));

    const activeIdx = state.hoverIndex !== null ? Math.max(0, Math.min(n - 1, state.hoverIndex)) : n - 1;

    // =========================================================================
    // PANE 1: PRIMARY PRICE CHART
    // =========================================================================
    const pRect = panes.price;
    let pMin = Infinity;
    let pMax = -Infinity;

    for (let i = iStart; i <= iEnd; i++) {
      if (candles[i].low < pMin) pMin = candles[i].low;
      if (candles[i].high > pMax) pMax = candles[i].high;
      if (state.layers.ma) {
        ["ma5", "ma10", "ma20", "ma60"].forEach((k) => {
          const mv = ind.ma[k][i];
          if (mv !== null && mv !== undefined && mv > 0) {
            if (mv < pMin) pMin = mv;
            if (mv > pMax) pMax = mv;
          }
        });
      }
    }

    if (state.layers.channel && ind.channel && ind.channel.available && (!state.logScale || ind.channel.scale_used === "log")) {
      const ch = ind.channel;
      if (ch.end_index >= iStart && ch.start_index <= iEnd) {
        pMin = Math.min(pMin, ch.lower.start, ch.lower.end);
        pMax = Math.max(pMax, ch.upper.start, ch.upper.end);
      }
    }

    if (state.layers.elliott && ind.elliott_wave && ind.elliott_wave.available) {
      const ew = ind.elliott_wave;
      const baseRange = Math.max(pMax - pMin, 1e-4);
      if (ew.projection && ew.projection.to_price > 0) {
        const tp = ew.projection.to_price;
        if (tp > pMax && tp - pMax < baseRange * 0.55) pMax = tp;
        if (tp < pMin && pMin - tp < baseRange * 0.55) pMin = tp;
      }
    }

    if (!Number.isFinite(pMin) || !Number.isFinite(pMax) || pMax <= pMin) {
      pMin = Math.max(0.01, candles[0].low * 0.98);
      pMax = candles[0].high * 1.02;
    }

    const useLogY = state.logScale && pMin > 0;
    let yOfPrice, priceOfY;
    if (useLogY) {
      const lMin = Math.log(pMin);
      const lMax = Math.log(pMax);
      const lPad = (lMax - lMin) * 0.1;
      const effMin = lMin - lPad;
      const effMax = lMax + lPad;
      pMin = Math.exp(effMin);
      pMax = Math.exp(effMax);
      yOfPrice = (price) => {
        const safe = Math.max(pMin * 0.5, price);
        return pRect.y + 14 + ((effMax - Math.log(safe)) / (effMax - effMin)) * (pRect.h - 24);
      };
      priceOfY = (yy) => {
        const t = (yy - (pRect.y + 14)) / (pRect.h - 24);
        return Math.exp(effMax - t * (effMax - effMin));
      };
    } else {
      const pPad = (pMax - pMin) * 0.1;
      pMin = Math.max(0.0001, pMin - pPad);
      pMax += pPad;
      yOfPrice = (price) => pRect.y + 14 + ((pMax - price) / (pMax - pMin)) * (pRect.h - 24);
      priceOfY = (yy) => pMax - ((yy - (pRect.y + 14)) / (pRect.h - 24)) * (pMax - pMin);
    }

    ctx.save();
    ctx.beginPath();
    ctx.rect(pRect.x, pRect.y, pRect.w, pRect.h);
    ctx.clip();

    // Gridlines (Price)
    const priceTicks = niceTicks(pMin, pMax, 6, useLogY);
    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    priceTicks.forEach((tv) => {
      const yy = Math.round(yOfPrice(tv)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(pRect.x, yy);
      ctx.lineTo(pRect.x + pRect.w, yy);
      ctx.stroke();
    });

    // Vertical Gridlines (Time)
    const timeTickStep = Math.max(1, Math.round(vSpan / Math.max(4, Math.floor(plotWidth / 100))));
    const firstTickIdx = Math.max(0, Math.ceil(vStart / timeTickStep) * timeTickStep);
    for (let i = firstTickIdx; i <= Math.min(n - 1, Math.floor(vEnd)); i += timeTickStep) {
      const xx = Math.round(xOf(i)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(xx, pRect.y);
      ctx.lineTo(xx, totalH);
      ctx.stroke();
    }

    // 1A) Fibonacci Retracement & Extensions + Diagonal Anchor Line
    if (state.layers.fibonacci && ind.fibonacci && ind.fibonacci.available) {
      const fib = ind.fibonacci;
      const fx1 = Math.max(pRect.x, xOf(fib.start_index));
      const fx2 = pRect.x + pRect.w;

      // Highlight Golden Zone (38.2% - 61.8%)
      const lv382 = (fib.retracements || []).find((l) => l.ratio === 0.382);
      const lv618 = (fib.retracements || []).find((l) => l.ratio === 0.618);
      if (lv382 && lv618) {
        const y1 = yOfPrice(lv382.price);
        const y2 = yOfPrice(lv618.price);
        ctx.fillStyle = isLightTheme() ? "rgba(180, 83, 9, 0.06)" : "rgba(234, 179, 8, 0.065)";
        ctx.fillRect(fx1, Math.min(y1, y2), fx2 - fx1, Math.abs(y2 - y1));
      }

      // Diagonal Anchor Trendline (Swing Low <-> Swing High)
      if (fib.anchor_a && fib.anchor_b) {
        const ax = xOf(fib.anchor_a.index);
        const ay = yOfPrice(fib.anchor_a.price);
        const bx = xOf(fib.anchor_b.index);
        const by = yOfPrice(fib.anchor_b.price);
        ctx.save();
        ctx.strokeStyle = isLightTheme() ? "rgba(180, 83, 9, 0.6)" : "rgba(234, 179, 8, 0.55)";
        ctx.lineWidth = 1.2;
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(ax, ay);
        ctx.lineTo(bx, by);
        ctx.stroke();
        ctx.setLineDash([]);
        // Anchor diamond markers
        [
          [ax, ay],
          [bx, by],
        ].forEach(([px, py]) => {
          ctx.fillStyle = fibColor;
          ctx.beginPath();
          ctx.moveTo(px, py - 4);
          ctx.lineTo(px + 4, py);
          ctx.lineTo(px, py + 4);
          ctx.lineTo(px - 4, py);
          ctx.closePath();
          ctx.fill();
        });
        ctx.restore();
      }

      const drawnLabelYs = [];
      ctx.font = `11px ${cssVar("--font-mono")}`;
      (fib.levels || []).forEach((lv) => {
        const yy = yOfPrice(lv.price);
        if (yy < pRect.y + 8 || yy > pRect.y + pRect.h - 6) return;

        const isExt = lv.kind === "extension";
        ctx.save();
        ctx.beginPath();
        if (isExt) {
          ctx.strokeStyle = isLightTheme() ? "rgba(29, 99, 220, 0.45)" : "rgba(56, 139, 253, 0.48)";
          ctx.lineWidth = 1.1;
          ctx.setLineDash([6, 4]);
        } else if (lv.ratio === 0.618) {
          ctx.strokeStyle = isLightTheme() ? "rgba(180, 83, 9, 0.8)" : "rgba(234, 179, 8, 0.8)";
          ctx.lineWidth = 1.3;
          ctx.setLineDash([5, 3]);
        } else {
          ctx.strokeStyle = isLightTheme() ? "rgba(180, 83, 9, 0.36)" : "rgba(234, 179, 8, 0.34)";
          ctx.lineWidth = 1;
          ctx.setLineDash([3, 4]);
        }
        ctx.moveTo(fx1, Math.round(yy) + 0.5);
        ctx.lineTo(fx2, Math.round(yy) + 0.5);
        ctx.stroke();
        ctx.restore();

        if (drawnLabelYs.every((prevY) => Math.abs(prevY - yy) > 15)) {
          drawnLabelYs.push(yy);
          const lbl = `Fib ${lv.label} · ${fmtPrice(lv.price)}`;
          const tw = ctx.measureText(lbl).width + 8;
          const lx = pRect.x + 6;
          ctx.fillStyle = isLightTheme() ? "rgba(255,255,255,0.88)" : "rgba(17,23,32,0.86)";
          roundRect(ctx, lx, yy - 13, tw, 14, 3);
          ctx.fill();
          ctx.fillStyle = isExt ? accentColor : lv.ratio === 0.618 ? fibColor : textMuted;
          ctx.fillText(lbl, lx + 4, yy - 3);
        }
      });
    }

    // 1B) Parallel Regression Channel Lines
    if (state.layers.channel && ind.channel && ind.channel.available) {
      const ch = ind.channel;
      const x1 = xOf(ch.start_index);
      const x2 = xOf(ch.end_index);
      const yu1 = yOfPrice(ch.upper.start);
      const yu2 = yOfPrice(ch.upper.end);
      const ym1 = yOfPrice(ch.mid.start);
      const ym2 = yOfPrice(ch.mid.end);
      const yl1 = yOfPrice(Math.max(0.0001, ch.lower.start));
      const yl2 = yOfPrice(Math.max(0.0001, ch.lower.end));

      ctx.beginPath();
      ctx.moveTo(x1, yu1);
      ctx.lineTo(x2, yu2);
      ctx.lineTo(x2, yl2);
      ctx.lineTo(x1, yl1);
      ctx.closePath();
      ctx.fillStyle = isLightTheme() ? "rgba(37, 99, 235, 0.065)" : "rgba(96, 165, 250, 0.075)";
      ctx.fill();

      ctx.strokeStyle = channelColor;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(x1, yu1);
      ctx.lineTo(x2, yu2);
      ctx.moveTo(x1, yl1);
      ctx.lineTo(x2, yl2);
      ctx.stroke();

      ctx.save();
      ctx.strokeStyle = channelColor;
      ctx.globalAlpha = 0.65;
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(x1, ym1);
      ctx.lineTo(x2, ym2);
      ctx.stroke();
      ctx.restore();

      ctx.font = `600 10px ${cssVar("--font-sans")}`;
      ctx.fillStyle = channelColor;
      const lblX = Math.max(pRect.x + 128, Math.min(x1 + 4, pRect.x + pRect.w - 46));
      if (x2 > pRect.x + 128) {
        ctx.fillText("通道上軌", lblX, Math.max(pRect.y + 12, yu1 - 5));
        ctx.fillText("通道下軌", lblX, Math.min(pRect.y + pRect.h - 4, yl1 + 12));
      }
    }

    // 1C) Candlesticks
    for (let i = iStart; i <= iEnd; i++) {
      const c = candles[i];
      const cx = Math.round(xOf(i));
      const isCandleUp = c.close >= c.open;
      const col = isCandleUp ? upColor : downColor;

      const yH = yOfPrice(c.high);
      const yL = yOfPrice(c.low);
      const yO = yOfPrice(c.open);
      const yC = yOfPrice(c.close);

      ctx.strokeStyle = col;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx + 0.5, yH);
      ctx.lineTo(cx + 0.5, yL);
      ctx.stroke();

      const top = Math.min(yO, yC);
      const bodyH = Math.max(1.5, Math.abs(yC - yO));
      ctx.fillStyle = col;
      ctx.fillRect(Math.round(cx - barW / 2), top, barW, bodyH);
    }

    // 1D) Moving Averages
    if (state.layers.ma) {
      const maLines = [
        { data: ind.ma.ma5, color: cssVar("--ma5") },
        { data: ind.ma.ma10, color: cssVar("--ma10") },
        { data: ind.ma.ma20, color: cssVar("--ma20") },
        { data: ind.ma.ma60, color: cssVar("--ma60") },
      ];
      maLines.forEach(({ data, color }) => {
        ctx.beginPath();
        let started = false;
        for (let i = iStart; i <= iEnd; i++) {
          const val = data[i];
          if (val === null || val === undefined || val <= 0) continue;
          const xx = xOf(i);
          const yy = yOfPrice(val);
          if (!started) {
            ctx.moveTo(xx, yy);
            started = true;
          } else {
            ctx.lineTo(xx, yy);
          }
        }
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.4;
        ctx.stroke();
      });
    }

    // 1E) Elliott Wave Lines, Badges & Projection
    if (state.layers.elliott && ind.elliott_wave && ind.elliott_wave.available) {
      const ew = ind.elliott_wave;
      const pivots = ew.pivots || [];

      if (pivots.length >= 2) {
        ctx.save();
        ctx.strokeStyle = waveColor;
        ctx.lineWidth = 2;
        ctx.lineJoin = "round";
        ctx.beginPath();
        pivots.forEach((pt, idx) => {
          const xx = xOf(pt.index);
          const yy = yOfPrice(pt.price);
          if (idx === 0) ctx.moveTo(xx, yy);
          else ctx.lineTo(xx, yy);
        });
        ctx.stroke();

        if (ew.projection && ew.projection.to_price > 0) {
          const fx = xOf(ew.projection.from_index);
          const fy = yOfPrice(ew.projection.from_price);
          const tx = Math.min(pRect.x + pRect.w - 14, xOf(ew.projection.to_index));
          const ty = Math.max(pRect.y + 18, Math.min(pRect.y + pRect.h - 18, yOfPrice(ew.projection.to_price)));

          ctx.strokeStyle = accentColor;
          ctx.lineWidth = 1.8;
          ctx.setLineDash([5, 4]);
          ctx.beginPath();
          ctx.moveTo(fx, fy);
          ctx.lineTo(tx, ty);
          ctx.stroke();
          ctx.setLineDash([]);

          ctx.fillStyle = accentColor;
          ctx.beginPath();
          ctx.arc(tx, ty, 3.5, 0, Math.PI * 2);
          ctx.fill();

          const targetTag = `目標 ${fmtPrice(ew.projection.to_price)}`;
          ctx.font = `600 10px ${cssVar("--font-mono")}`;
          const tw = ctx.measureText(targetTag).width + 8;
          const bx = Math.min(pRect.x + pRect.w - tw - 4, tx - tw / 2);
          const by = ty < fy ? Math.max(pRect.y + 4, ty - 20) : Math.min(pRect.y + pRect.h - 18, ty + 8);
          ctx.fillStyle = accentColor;
          roundRect(ctx, bx, by, tw, 15, 3);
          ctx.fill();
          ctx.fillStyle = "#ffffff";
          ctx.fillText(targetTag, bx + 4, by + 11);
        }

        ctx.font = `700 11px ${cssVar("--font-mono")}`;
        pivots.forEach((pt, idx) => {
          const xx = xOf(pt.index);
          const yy = yOfPrice(pt.price);
          if (xx < pRect.x - 10 || xx > pRect.x + pRect.w + 10) return;

          ctx.fillStyle = waveColor;
          ctx.beginPath();
          ctx.arc(xx, yy, 3.2, 0, Math.PI * 2);
          ctx.fill();

          const isLatest = idx === pivots.length - 1;
          const labelText = `(${pt.label})`;
          const badgeW = ctx.measureText(labelText).width + 10;
          const badgeH = 18;
          const offsetY = pt.type === "high" ? -badgeH - 6 : 7;
          const bx = Math.max(pRect.x + 2, Math.min(pRect.x + pRect.w - badgeW - 2, xx - badgeW / 2));
          const by = Math.max(pRect.y + 3, Math.min(pRect.y + pRect.h - badgeH - 3, yy + offsetY));

          ctx.fillStyle = isLatest ? accentColor : isLightTheme() ? "#0f172a" : "#e6edf3";
          roundRect(ctx, bx, by, badgeW, badgeH, 4);
          ctx.fill();

          ctx.fillStyle = isLatest ? "#ffffff" : isLightTheme() ? "#ffffff" : "#0b0f14";
          ctx.fillText(labelText, bx + 5, by + 13);
        });
        ctx.restore();
      }
    }

    // 1F) Current Live Price Reference Line
    const liveY = yOfPrice(state.data.price);
    if (liveY >= pRect.y && liveY <= pRect.y + pRect.h) {
      ctx.save();
      ctx.strokeStyle = state.data.change >= 0 ? upColor : downColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(pRect.x, Math.round(liveY) + 0.5);
      ctx.lineTo(pRect.x + pRect.w, Math.round(liveY) + 0.5);
      ctx.stroke();
      ctx.restore();
    }

    ctx.restore(); // End Price Pane Clip

    // Price Y-Axis Labels (skip any tick too close to live price badge)
    ctx.font = `11px ${cssVar("--font-mono")}`;
    ctx.fillStyle = textMuted;
    ctx.textAlign = "left";
    let lastTickY = -999;
    priceTicks.forEach((tv) => {
      const yy = yOfPrice(tv);
      if (yy > pRect.y + 10 && yy < pRect.y + pRect.h - 6 && Math.abs(yy - liveY) > 15 && Math.abs(yy - lastTickY) > 16) {
        ctx.fillText(fmtPrice(tv), pRect.x + pRect.w + 6, yy + 4);
        lastTickY = yy;
      }
    });

    if (liveY >= pRect.y + 8 && liveY <= pRect.y + pRect.h - 8) {
      const pillCol = state.data.change >= 0 ? upColor : downColor;
      const pTxt = fmtPrice(state.data.price);
      ctx.font = `600 11px ${cssVar("--font-mono")}`;
      const pW = Math.min(73, Math.max(54, ctx.measureText(pTxt).width + 10));
      ctx.fillStyle = pillCol;
      roundRect(ctx, pRect.x + pRect.w + 2, liveY - 9, pW, 18, 3);
      ctx.fill();
      ctx.fillStyle = "#ffffff";
      ctx.fillText(pTxt, pRect.x + pRect.w + 6, liveY + 4);
    }

    // =========================================================================
    // PANE 2: VOLUME
    // =========================================================================
    if (panes.volume) {
      const r = panes.volume;
      drawPaneSeparator(ctx, r, width, borderColor);

      let vMax = 0;
      for (let i = iStart; i <= iEnd; i++) {
        if (candles[i].volume > vMax) vMax = candles[i].volume;
      }
      vMax = Math.max(vMax * 1.15, 1);
      const yOfVol = (v) => r.y + r.h - 4 - (v / vMax) * (r.h - 22);

      ctx.save();
      ctx.beginPath();
      ctx.rect(r.x, r.y, r.w, r.h);
      ctx.clip();

      for (let i = iStart; i <= iEnd; i++) {
        const c = candles[i];
        const cx = Math.round(xOf(i));
        const yv = yOfVol(c.volume);
        ctx.fillStyle = c.close >= c.open ? upColor : downColor;
        ctx.globalAlpha = 0.62;
        ctx.fillRect(Math.round(cx - barW / 2), yv, barW, Math.max(1, r.y + r.h - 4 - yv));
      }
      ctx.globalAlpha = 1;

      drawSeriesLine(ctx, ind.volume.ma5, iStart, iEnd, xOf, yOfVol, cssVar("--ma5"), 1.2);
      drawSeriesLine(ctx, ind.volume.ma20, iStart, iEnd, xOf, yOfVol, cssVar("--ma10"), 1.2);
      ctx.restore();

      drawPaneTitle(ctx, r.x + 6, r.y + 13, [
        { text: "成交量 ", color: textMuted },
        { text: fmtVolume(candles[activeIdx].volume) + "  ", color: textPrimary },
        { text: `MA5: ${fmtVolume(ind.volume.ma5[activeIdx])}  `, color: cssVar("--ma5") },
        { text: `MA20: ${fmtVolume(ind.volume.ma20[activeIdx])}`, color: cssVar("--ma10") },
      ]);
      ctx.font = `10px ${cssVar("--font-mono")}`;
      ctx.fillStyle = textMuted;
      ctx.fillText(fmtVolume(vMax), r.x + r.w + 6, r.y + 22);
    }

    // =========================================================================
    // PANE 3: MACD (12, 26, 9)
    // =========================================================================
    if (panes.macd) {
      const r = panes.macd;
      drawPaneSeparator(ctx, r, width, borderColor);

      const { dif, dea, hist } = ind.macd;
      let mAbs = 0;
      for (let i = iStart; i <= iEnd; i++) {
        if (dif[i] !== null) mAbs = Math.max(mAbs, Math.abs(dif[i]));
        if (dea[i] !== null) mAbs = Math.max(mAbs, Math.abs(dea[i]));
        if (hist[i] !== null) mAbs = Math.max(mAbs, Math.abs(hist[i]));
      }
      mAbs = Math.max(mAbs * 1.18, 0.01);
      const yOfMacd = (val) => r.y + 18 + ((mAbs - val) / (2 * mAbs)) * (r.h - 24);
      const yZero = yOfMacd(0);

      ctx.save();
      ctx.beginPath();
      ctx.rect(r.x, r.y, r.w, r.h);
      ctx.clip();

      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(r.x, Math.round(yZero) + 0.5);
      ctx.lineTo(r.x + r.w, Math.round(yZero) + 0.5);
      ctx.stroke();

      for (let i = iStart; i <= iEnd; i++) {
        const hv = hist[i];
        if (hv === null || hv === undefined) continue;
        const prevHv = i > 0 ? hist[i - 1] : 0;
        const expanding = Math.abs(hv) >= Math.abs(prevHv || 0);
        const cx = Math.round(xOf(i));
        const yh = yOfMacd(hv);
        ctx.fillStyle = hv >= 0 ? upColor : downColor;
        ctx.globalAlpha = expanding ? 0.82 : 0.4;
        const top = Math.min(yZero, yh);
        const bh = Math.max(1, Math.abs(yh - yZero));
        ctx.fillRect(Math.round(cx - barW / 2), top, barW, bh);
      }
      ctx.globalAlpha = 1;

      drawSeriesLine(ctx, dif, iStart, iEnd, xOf, yOfMacd, cssVar("--macd-dif"), 1.4);
      drawSeriesLine(ctx, dea, iStart, iEnd, xOf, yOfMacd, cssVar("--macd-dea"), 1.4);
      ctx.restore();

      drawPaneTitle(ctx, r.x + 6, r.y + 13, [
        { text: "MACD(12,26,9)  ", color: textMuted },
        { text: `DIF: ${fmtNum(dif[activeIdx], 3)}  `, color: cssVar("--macd-dif") },
        { text: `DEA: ${fmtNum(dea[activeIdx], 3)}  `, color: cssVar("--macd-dea") },
        { text: `OSC: ${fmtNum(hist[activeIdx], 3)}`, color: (hist[activeIdx] || 0) >= 0 ? upColor : downColor },
      ]);

      ctx.font = `10px ${cssVar("--font-mono")}`;
      ctx.fillStyle = textMuted;
      ctx.fillText(fmtNum(mAbs, 2), r.x + r.w + 6, r.y + 22);
      ctx.fillText("0.00", r.x + r.w + 6, yZero + 3);
      ctx.fillText(fmtNum(-mAbs, 2), r.x + r.w + 6, r.y + r.h - 4);
    }

    // =========================================================================
    // PANE 4: RSI (14 & 6)
    // =========================================================================
    if (panes.rsi) {
      const r = panes.rsi;
      drawPaneSeparator(ctx, r, width, borderColor);

      const { rsi14, rsi6 } = ind.rsi;
      const yOfRsi = (val) => r.y + 18 + ((100 - val) / 100) * (r.h - 24);
      const y70 = yOfRsi(70);
      const y50 = yOfRsi(50);
      const y30 = yOfRsi(30);

      ctx.save();
      ctx.beginPath();
      ctx.rect(r.x, r.y, r.w, r.h);
      ctx.clip();

      ctx.fillStyle = isLightTheme() ? "rgba(220, 38, 38, 0.05)" : "rgba(234, 57, 67, 0.07)";
      ctx.fillRect(r.x, r.y + 18, r.w, y70 - (r.y + 18));
      ctx.fillStyle = isLightTheme() ? "rgba(13, 159, 103, 0.05)" : "rgba(22, 199, 132, 0.07)";
      ctx.fillRect(r.x, y30, r.w, r.y + r.h - 6 - y30);

      [y70, y50, y30].forEach((yy, idx) => {
        ctx.strokeStyle = idx === 1 ? gridColor : borderColor;
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(r.x, Math.round(yy) + 0.5);
        ctx.lineTo(r.x + r.w, Math.round(yy) + 0.5);
        ctx.stroke();
      });
      ctx.setLineDash([]);

      drawSeriesLine(ctx, rsi6, iStart, iEnd, xOf, yOfRsi, cssVar("--ma5"), 1.1);
      drawSeriesLine(ctx, rsi14, iStart, iEnd, xOf, yOfRsi, cssVar("--rsi"), 1.6);
      ctx.restore();

      drawPaneTitle(ctx, r.x + 6, r.y + 13, [
        { text: "RSI  ", color: textMuted },
        { text: `RSI(14): ${fmtNum(rsi14[activeIdx])}  `, color: cssVar("--rsi") },
        { text: `RSI(6): ${fmtNum(rsi6[activeIdx])}`, color: cssVar("--ma5") },
      ]);

      ctx.font = `10px ${cssVar("--font-mono")}`;
      ctx.fillStyle = textMuted;
      ctx.fillText("70", r.x + r.w + 6, y70 + 3);
      ctx.fillText("50", r.x + r.w + 6, y50 + 3);
      ctx.fillText("30", r.x + r.w + 6, y30 + 3);
    }

    // =========================================================================
    // RIGHT Y-AXIS DIVIDER & BOTTOM TIME AXIS
    // =========================================================================
    ctx.strokeStyle = borderColor;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(Math.round(plotLeft + plotWidth) + 0.5, 0);
    ctx.lineTo(Math.round(plotLeft + plotWidth) + 0.5, totalH);
    ctx.moveTo(0, Math.round(totalH) + 0.5);
    ctx.lineTo(width, Math.round(totalH) + 0.5);
    ctx.stroke();

    ctx.font = `11px ${cssVar("--font-mono")}`;
    ctx.fillStyle = textMuted;
    ctx.textAlign = "center";
    for (let i = firstTickIdx; i <= Math.min(n - 1, Math.floor(vEnd)); i += timeTickStep) {
      const xx = xOf(i);
      if (xx > plotLeft + 26 && xx < plotLeft + plotWidth - 26) {
        ctx.fillText(fmtDate(candles[i], state.data.interval, false), xx, totalH + 17);
      }
    }
    ctx.textAlign = "left";

    // =========================================================================
    // SYNCHRONIZED CROSSHAIR
    // =========================================================================
    if (
      state.mouseX !== null &&
      state.mouseY !== null &&
      state.mouseX >= plotLeft &&
      state.mouseX <= plotLeft + plotWidth &&
      state.mouseY <= totalH
    ) {
      const snapIdx = Math.max(0, Math.min(n - 1, Math.round(idxOf(state.mouseX))));
      const sx = Math.round(xOf(snapIdx)) + 0.5;
      const sy = Math.round(state.mouseY) + 0.5;

      ctx.save();
      ctx.strokeStyle = isLightTheme() ? "rgba(15, 23, 42, 0.35)" : "rgba(230, 237, 243, 0.32)";
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(sx, 0);
      ctx.lineTo(sx, totalH);
      ctx.moveTo(plotLeft, sy);
      ctx.lineTo(plotLeft + plotWidth, sy);
      ctx.stroke();
      ctx.restore();

      const dateLbl = fmtDate(candles[snapIdx], state.data.interval, true);
      ctx.font = `600 10px ${cssVar("--font-mono")}`;
      const dw = ctx.measureText(dateLbl).width + 12;
      const dx = Math.max(4, Math.min(plotLeft + plotWidth - dw, sx - dw / 2));
      ctx.fillStyle = isLightTheme() ? "#0f172a" : "#314056";
      roundRect(ctx, dx, totalH + 3, dw, axisBottom - 6, 3);
      ctx.fill();
      ctx.fillStyle = "#ffffff";
      ctx.fillText(dateLbl, dx + 6, totalH + 16);

      if (state.mouseY >= pRect.y && state.mouseY <= pRect.y + pRect.h) {
        const hoverPrice = priceOfY(state.mouseY);
        const hTxt = fmtPrice(hoverPrice);
        ctx.font = `600 10px ${cssVar("--font-mono")}`;
        const hW = Math.min(73, Math.max(54, ctx.measureText(hTxt).width + 10));
        ctx.fillStyle = isLightTheme() ? "#0f172a" : "#314056";
        roundRect(ctx, plotLeft + plotWidth + 2, sy - 9, hW, 18, 3);
        ctx.fill();
        ctx.fillStyle = "#ffffff";
        ctx.fillText(hTxt, plotLeft + plotWidth + 6, sy + 4);
      }
    }

    ctx.restore();
  }

  function drawPaneSeparator(c, rect, width, color) {
    c.strokeStyle = color;
    c.lineWidth = 1;
    c.beginPath();
    c.moveTo(0, Math.round(rect.y) + 0.5);
    c.lineTo(width, Math.round(rect.y) + 0.5);
    c.stroke();
  }

  function drawSeriesLine(c, arr, iStart, iEnd, xOf, yOf, color, lineWidth) {
    if (!arr) return;
    c.beginPath();
    let started = false;
    for (let i = iStart; i <= iEnd; i++) {
      const v = arr[i];
      if (v === null || v === undefined) continue;
      const xx = xOf(i);
      const yy = yOf(v);
      if (!started) {
        c.moveTo(xx, yy);
        started = true;
      } else {
        c.lineTo(xx, yy);
      }
    }
    c.strokeStyle = color;
    c.lineWidth = lineWidth;
    c.stroke();
  }

  function drawPaneTitle(c, x, y, segments) {
    c.font = `600 11px ${cssVar("--font-mono")}`;
    let curX = x;
    segments.forEach((seg) => {
      c.fillStyle = seg.color;
      c.fillText(seg.text, curX, y);
      curX += c.measureText(seg.text).width;
    });
  }

  function roundRect(c, x, y, w, h, r) {
    c.beginPath();
    c.moveTo(x + r, y);
    c.lineTo(x + w - r, y);
    c.quadraticCurveTo(x + w, y, x + w, y + r);
    c.lineTo(x + w, y + h - r);
    c.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    c.lineTo(x + r, y + h);
    c.quadraticCurveTo(x, y + h, x, y + h - r);
    c.lineTo(x, y + r);
    c.quadraticCurveTo(x, y, x + r, y);
    c.closePath();
  }

  // ---------- Interactive Pan, Zoom & Crosshair ----------

  function clampViewport() {
    if (!state.data) return;
    const n = state.data.candles.length;
    const minBars = Math.min(8, n);
    const maxRight = n + Math.max(4, Math.round(n * 0.16));
    const span = Math.max(minBars, Math.min(n + 24, state.viewEnd - state.viewStart));
    if (state.viewStart < -2) {
      state.viewStart = -2;
      state.viewEnd = state.viewStart + span;
    }
    if (state.viewEnd > maxRight) {
      state.viewEnd = maxRight;
      state.viewStart = Math.max(-2, state.viewEnd - span);
    }
  }

  canvas.addEventListener(
    "wheel",
    (e) => {
      if (!state.data || !state.data.candles.length) return;
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const plotLeft = 10;
      const plotWidth = Math.max(120, rect.width - plotLeft - 76);
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left - plotLeft) / plotWidth));
      const span = state.viewEnd - state.viewStart;
      const anchor = state.viewStart + ratio * span;
      const factor = e.deltaY > 0 ? 1.14 : 0.87;
      const minBars = Math.min(8, state.data.candles.length);
      const nextSpan = Math.max(minBars, Math.min(state.data.candles.length + 24, span * factor));

      state.viewStart = anchor - ratio * nextSpan;
      state.viewEnd = state.viewStart + nextSpan;
      state.customZoom = true;
      clampViewport();
      drawChart();
    },
    { passive: false }
  );

  canvas.addEventListener("pointerdown", (e) => {
    if (!state.data) return;
    state.isDragging = true;
    state.dragStartX = e.clientX;
    state.dragStartViewStart = state.viewStart;
    state.dragStartViewEnd = state.viewEnd;
    canvas.setPointerCapture(e.pointerId);
  });

  canvas.addEventListener("pointermove", (e) => {
    if (!state.data || !state.data.candles.length) return;
    const rect = canvas.getBoundingClientRect();
    const plotLeft = 10;
    const plotWidth = Math.max(120, rect.width - plotLeft - 76);

    if (state.isDragging) {
      const dx = e.clientX - state.dragStartX;
      const span = state.dragStartViewEnd - state.dragStartViewStart;
      const shift = (-dx / plotWidth) * span;
      state.viewStart = state.dragStartViewStart + shift;
      state.viewEnd = state.dragStartViewEnd + shift;
      state.customZoom = true;
      clampViewport();
    }

    state.mouseX = e.clientX - rect.left;
    state.mouseY = e.clientY - rect.top;
    const idx = Math.round(
      state.viewStart + ((state.mouseX - plotLeft) / plotWidth) * (state.viewEnd - state.viewStart)
    );
    state.hoverIndex = Math.max(0, Math.min(state.data.candles.length - 1, idx));
    updateHud(state.hoverIndex);
    drawChart();
  });

  canvas.addEventListener("pointerup", (e) => {
    if (state.isDragging) {
      state.isDragging = false;
      try {
        canvas.releasePointerCapture(e.pointerId);
      } catch (_) {}
    }
  });

  canvas.addEventListener("pointerleave", () => {
    if (!state.isDragging) {
      state.mouseX = null;
      state.mouseY = null;
      state.hoverIndex = null;
      if (state.data) updateHud(state.data.candles.length - 1);
      drawChart();
    }
  });

  canvas.addEventListener("touchmove", (e) => {
    if (e.touches.length !== 2 || !state.data || !state.data.candles.length) return;
    e.preventDefault();
    const dx = e.touches[0].clientX - e.touches[1].clientX;
    const dy = e.touches[0].clientY - e.touches[1].clientY;
    const dist = Math.hypot(dx, dy);
    if (activePinchDist && dist > 10) {
      const factor = activePinchDist / dist;
      const span = state.viewEnd - state.viewStart;
      const mid = (state.viewStart + state.viewEnd) / 2;
      const minBars = Math.min(8, state.data.candles.length);
      const nextSpan = Math.max(minBars, Math.min(state.data.candles.length + 24, span * factor));
      state.viewStart = mid - nextSpan / 2;
      state.viewEnd = mid + nextSpan / 2;
      state.customZoom = true;
      clampViewport();
      drawChart();
    }
    activePinchDist = dist;
  }, { passive: false });
  canvas.addEventListener("touchend", () => { activePinchDist = null; });

  // ---------- Search Autocomplete ----------

  function closeDropdown() {
    $("search-dropdown").classList.add("hidden");
  }

  async function runAutocomplete(q) {
    const dd = $("search-dropdown");
    if (!q || q.length < 1) {
      closeDropdown();
      return;
    }
    const reqSeq = ++searchReqSeq;
    try {
      const resp = await fetch(`/api/search?q=${encodeURIComponent(q)}`);
      if (!resp.ok || reqSeq !== searchReqSeq) return;
      const data = await resp.json();
      if (reqSeq !== searchReqSeq) return;
      const items = data.results || [];
      if (!items.length) {
        closeDropdown();
        return;
      }
      dd.innerHTML = "";
      items.forEach((item) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "search-option";
        btn.innerHTML = `
          <span class="search-opt-sym">${escHtml(item.symbol)}</span>
          <span class="search-opt-name">${escHtml(item.name || "")}</span>
          <span class="search-opt-exch">${escHtml(item.exchange || "")}</span>
        `;
        btn.addEventListener("click", () => {
          closeDropdown();
          loadStock({ symbol: item.symbol });
        });
        dd.appendChild(btn);
      });
      dd.classList.remove("hidden");
    } catch (_) {
      if (reqSeq === searchReqSeq) closeDropdown();
    }
  }

  // ---------- Event Wiring ----------

  $("symbol-form").addEventListener("submit", (e) => {
    e.preventDefault();
    closeDropdown();
    const val = $("symbol-input").value.trim();
    if (val) loadStock({ symbol: val, forceRefresh: true });
  });

  $("symbol-input").addEventListener("input", (e) => {
    const q = e.target.value.trim();
    clearTimeout(searchDebounce);
    if (!q) {
      closeDropdown();
      return;
    }
    searchDebounce = setTimeout(() => runAutocomplete(q), 280);
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".search-wrap")) closeDropdown();
  });

  $("watchlist-pills").addEventListener("click", (e) => {
    const btn = e.target.closest(".ticker-chip");
    if (!btn) return;
    loadStock({ symbol: btn.dataset.symbol });
  });

  $("timeframe-group").addEventListener("click", (e) => {
    const btn = e.target.closest(".tf-btn");
    if (!btn) return;
    document.querySelectorAll("#timeframe-group .tf-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.timeframe = btn.dataset.tf;
    state.logScaleManual = false; // Re-evaluate optimal linear/log scale on period change
    state.customZoom = false;
    loadStock({ symbol: state.symbol });
  });

  $("layer-toggles").addEventListener("click", (e) => {
    const btn = e.target.closest(".layer-btn");
    if (!btn) return;
    const layer = btn.dataset.layer;
    state.layers[layer] = !state.layers[layer];
    btn.classList.toggle("active", state.layers[layer]);
    drawChart();
  });

  $("wave-sensitivity").addEventListener("change", (e) => {
    state.waveSensitivity = e.target.value;
    loadStock({ symbol: state.symbol });
  });

  $("fib-mode").addEventListener("change", (e) => {
    state.fibMode = e.target.value;
    loadStock({ symbol: state.symbol });
  });

  $("btn-log-scale").addEventListener("click", () => {
    state.logScaleManual = true;
    state.logScale = !state.logScale;
    syncLogScaleButton();
    loadStock({ symbol: state.symbol });
  });

  $("refresh-interval").addEventListener("change", (e) => {
    state.refreshSeconds = Number(e.target.value);
    setupAutoRefresh();
  });

  $("btn-refresh").addEventListener("click", () => {
    loadStock({ symbol: state.symbol, forceRefresh: true });
  });

  $("btn-reset-zoom").addEventListener("click", () => {
    resetViewport();
    drawChart();
  });

  $("btn-color-mode").addEventListener("click", () => {
    const html = document.documentElement;
    const next = html.getAttribute("data-color-mode") === "intl" ? "asia" : "intl";
    html.setAttribute("data-color-mode", next);
    $("color-mode-label").textContent = next === "intl" ? "綠升紅跌" : "紅升綠跌";
    drawChart();
  });

  $("btn-theme").addEventListener("click", () => {
    const html = document.documentElement;
    const next = html.getAttribute("data-theme") === "dark" ? "light" : "dark";
    html.setAttribute("data-theme", next);
    $("theme-label").textContent = next === "dark" ? "淺色" : "深色";
    drawChart();
  });

  const ro = new ResizeObserver(() => drawChart());
  ro.observe(canvasWrapper);

  setupAutoRefresh();
  loadStock({ symbol: state.symbol });
})();
