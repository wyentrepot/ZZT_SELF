// 模块日志/烧录串口独立页面逻辑（ModuleSerialService · 双通道）
// 与侦听台 app.js 完全独立：新标签页运行，800ms 增量轮询两路日志 + 状态。
// 双通道：cco / sta 固定两路，各自独立串口/启动/停止/烧录/日志；
// 底部发送框选择目标通道，回车即发送当前行。
(function () {
  "use strict";

  const $ = (sel) =>
    sel.startsWith(".") || sel.startsWith("#") || sel.startsWith("[")
      ? document.querySelector(sel)
      : document.getElementById(sel);
  const API_BASE = document.body.dataset.apiBase || "/api";
  const api = function (suffix) { return API_BASE + suffix; };
  const REFRESH_SPEED_MS = { fast: 100, medium: 500, slow: 800 };
  const DEFAULT_REFRESH_SPEED = "medium";
  const MAX_LOG_ROWS = 3000;
  const sessionsById = new Map();
  const lastSeqBySessionId = new Map();
  const viewStateBySessionId = new Map();
  let activeSessionId = null;
  let pollTimer = null;
  let portDetails = [];

  async function request(url, options) {
    const response = await fetch(url, options);
    let body = {};
    try { body = await response.json(); } catch (error) {}
    if (!response.ok) throw new Error(body.detail || response.statusText || "请求失败");
    return body;
  }

  function escapeHtml(value) {
    return String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function currentSession() {
    return activeSessionId ? sessionsById.get(activeSessionId) : null;
  }

  function viewState(sessionId) {
    if (!viewStateBySessionId.has(sessionId)) {
      viewStateBySessionId.set(sessionId, {
        lines: [], firmwarePath: "", slot: "0", noReboot: false, autoScroll: true,
        // 用户往上翻历史期间置 true：此时**不许**自动滚到底，否则每来一行新日志
        // 就把人从正在看的位置拽回底部，等于没法读历史（2026-12-04 用户报的就是这个）。
        // 翻回底部附近会自动解除，恢复跟随最新。
        browsing: false,
      });
    }
    return viewStateBySessionId.get(sessionId);
  }

  function isRunning(session) {
    return !!session && (session.state === "running" || session.state === "starting");
  }

  function setSelectValue(id, value) {
    const element = $(id);
    if (!element || value === undefined || value === null) return;
    const expected = String(value);
    for (let index = 0; index < element.options.length; index += 1) {
      if (String(element.options[index].value) === expected) {
        element.value = expected;
        return;
      }
    }
  }

  // 标签条签名：会话集合、标题、状态、当前选中项任意一项变了才重建。
  // 每 500ms 全量重建一次标签条（外加逐个重挂点击事件）是白白浪费的布局开销，
  // 版本稳定时这里直接返回。
  let sessionTabsSignature = null;

  function renderSessionTabs() {
    const signature = Array.from(sessionsById.values())
      .map(function (session) {
        return [
          session.session_id, session.title || "", session.state || "",
          session.session_id === activeSessionId ? "*" : "",
        ].join("|");
      })
      .join("~");
    if (signature === sessionTabsSignature) return;
    sessionTabsSignature = signature;

    const host = $("ms-session-tabs");
    host.replaceChildren();
    sessionsById.forEach(function (session) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ms-session-tab " + session.state;
      if (session.session_id === activeSessionId) button.classList.add("active");
      button.dataset.sessionId = session.session_id;
      const dot = document.createElement("span");
      dot.className = "dot";
      button.appendChild(dot);
      button.appendChild(document.createTextNode(session.title || session.session_id));
      button.addEventListener("click", function () { switchSession(session.session_id); });
      host.appendChild(button);
    });
  }

  // 把一行日志做成 DOM 节点（渲染与增量追加共用同一口径，避免两套写法漂移）
  function buildRow(line) {
    const row = document.createElement("div");
    const direction = line.dir || "EVENT";
    const cls = direction === "RX" ? "rx" : direction === "TX" ? "tx" : "ev";
    const timestamp = document.createElement("span");
    timestamp.className = "t";
    timestamp.textContent = "[" + (line.ts || "") + "] ";
    const body = document.createElement("span");
    body.className = cls;
    body.textContent = "[" + direction + "] " +
      String(line.text || "").split(String.fromCharCode(13)).join("").split(String.fromCharCode(10)).join("");
    row.append(timestamp, body);
    return row;
  }

  function scrollLogToEnd(box) {
    box.scrollTop = box.scrollHeight;
  }

  // 全量重建：只在「换会话 / 清屏 / 首屏」这类视图整体变了的场合调用。
  // 每 500ms 轮询都走 appendLogRows，不碰这里——一轮 3000 行全量重建实测 55–72ms，
  // 是最主要的卡顿来源（REQS-0048 R2）。
  function renderLog() {
    const session = currentSession();
    const box = $("ms-log-box");
    box.replaceChildren();
    if (!session) return;
    const view = viewState(session.session_id);
    const fragment = document.createDocumentFragment();
    view.lines.forEach(function (line) {
      fragment.appendChild(buildRow(line));
    });
    box.appendChild(fragment);
    if (view.autoScroll) scrollLogToEnd(box);
  }

  // 增量追加：只把新到的行插到末尾，并从顶部摘掉超出上限的旧行。
  // 关键点：autoScroll 时才滚到底；不自动滚动时保持用户当前的阅读位置，
  // 且摘除旧行后要补回等价滚动量，否则内容会「往上跳」。
  function appendLogRows(view, incoming) {
    const session = currentSession();
    const box = $("ms-log-box");
    if (!session) return;
    // 护栏：屏幕上的行数与视图持有的行数对不上（刚切过会话、被清过屏、DOM 被外部动过），
    // 增量追加会把上一个会话的行留在屏上「串台」。这种时候一律退回全量重画。
    // 宁可多画一帧，也不能让两个通道的日志混在一屏里。
    if (box.childElementCount !== view.lines.length) {
      pushLines(view, incoming);
      renderLog();
      return;
    }
    // 是否跟随最新：勾了自动滚动、且用户没有在翻历史
    const follow = view.autoScroll && !view.browsing;
    const distanceFromBottom = box.scrollHeight - box.scrollTop;
    const fragment = document.createDocumentFragment();
    incoming.forEach(function (line) {
      fragment.appendChild(buildRow(line));
    });
    box.appendChild(fragment);
    pushLines(view, incoming);
    // 视图已按上限裁过，DOM 跟着从顶部摘到条数相等即可（一次算清，不逐条试）
    let extra = box.childElementCount - view.lines.length;
    while (extra > 0 && box.firstElementChild) {
      box.removeChild(box.firstElementChild);
      extra -= 1;
    }
    if (follow) {
      scrollLogToEnd(box);
    } else {
      // 锚定用户正在看的那一行：追加与裁行都让 scrollHeight 变了，
      // 只补回"距底距离"能保证屏幕内容不跳。
      box.scrollTop = box.scrollHeight - distanceFromBottom;
    }
  }

  // 滚动位置决定「是否在翻历史」：离底部超过一屏就暂停自动跟随，
  // 滚回底部附近自动恢复。用户手动勾/取消自动滚动视为明确意图，直接改开关。
  const BROWSE_THRESHOLD_PX = 40;

  function bindLogScroll() {
    const box = $("ms-log-box");
    if (!box) return;
    box.addEventListener("scroll", function () {
      const session = currentSession();
      if (!session) return;
      const view = viewState(session.session_id);
      const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight <= BROWSE_THRESHOLD_PX;
      view.browsing = !atBottom;
    }, { passive: true });
  }

  // 视图侧入库 + 环形裁剪（与 DOM 侧操作同源，保证两者行数始终一致）
  function pushLines(view, incoming) {
    view.lines.push.apply(view.lines, incoming);
    const overflow = view.lines.length - MAX_LOG_ROWS;
    if (overflow > 0) view.lines.splice(0, overflow);
  }

  // 刷新会话面板（标签、状态、按钮可用态、烧录进度）。
  // 每 500ms 轮询都会调到这里，所以默认**不碰日志区**——日志由 appendLogRows 增量维护，
  // 在这里顺手重画会让「增量」白做（实测：外面改完增量、这行 renderLog() 又把
  // 3000 行重造一遍，长任务照旧）。只有切会话、清屏这类视图整体变化的场合才传
  // repaintLog=true。
  function renderActiveSession(options) {
    const repaintLog = !!(options && options.repaintLog);
    const session = currentSession();
    const panel = $("ms-session-panel");
    const closeButton = $("ms-close-session");
    if (!session) {
      panel.hidden = true;
      closeButton.disabled = true;
      $("ms-session-message").textContent = "正在创建默认页面…";
      renderSessionTabs();
      return;
    }
    panel.hidden = false;
    closeButton.disabled = false;
    renderSessionTabs();

    const config = session.serial_config || {};
    const identity = session.port_identity || {};
    const view = viewState(session.session_id);
    const running = isRunning(session);

    $("ms-title").value = session.title || "";
    $("ms-module").value = session.module || "cco";
    if (session.port) setSelectValue("ms-port", session.port);
    setSelectValue("ms-baud", config.baudrate || session.baudrate || 115200);
    setSelectValue("ms-parity", config.parity || session.parity || "N");
    setSelectValue("ms-bytesize", config.bytesize || session.bytesize || 8);
    setSelectValue("ms-stopbits", config.stopbits || session.stopbits || 1);
    $("ms-bin").value = view.firmwarePath;
    $("ms-slot").value = view.slot;
    $("ms-no-reboot").checked = view.noReboot;
    $("ms-autoscroll").checked = view.autoScroll;
    $("ms-module-badge").textContent = (session.module || "cco").toUpperCase();
    $("ms-module-badge").className = "ms-channel-badge " + (session.module || "cco");
    $("ms-session-title-display").textContent = session.title || "实时日志";
    $("ms-session-status").textContent =
      (session.state || "idle") + " · " + (identity.label || session.port || "未连接") +
      " · " + (config.baudrate || session.baudrate || 115200);
    $("ms-send-target").textContent = "→ " + (session.title || session.session_id);

    $("ms-toggle").textContent = running ? "停止" : "启动";
    $("ms-toggle").className = running ? "secondary-button" : "primary-button";
    ["ms-title", "ms-module", "ms-port", "ms-baud", "ms-parity", "ms-bytesize", "ms-stopbits"].forEach(function (id) {
      $(id).disabled = running;
    });
    $("ms-refresh-ports").disabled = running;
    $("ms-flash").disabled = !running || !!(session.flash && session.flash.flashing);

    const flash = session.flash || {};
    if (flash.flashing && flash.total) {
      const percent = Math.round((flash.packet || 0) * 100 / flash.total);
      $("ms-progress-bar").style.width = percent + "%";
      $("ms-progress-text").textContent = "传输中 " + (flash.packet || 0) + "/" + flash.total + " (" + percent + "%)";
    } else if (flash.phase === "done") {
      $("ms-progress-bar").style.width = "100%";
      $("ms-progress-text").textContent = "烧录完成";
    } else if (flash.phase === "error") {
      $("ms-progress-bar").style.width = "0%";
      $("ms-progress-text").textContent = "烧录失败：" + (flash.message || "");
    } else {
      $("ms-progress-bar").style.width = "0%";
      $("ms-progress-text").textContent = flash.message || "未开始";
    }
    $("ms-log-path").textContent = session.log_file || "尚未生成日志文件";
    $("ms-session-message").textContent = identity.mapping_id
      ? "映射：" + identity.mapping_id + " · " + (identity.label || identity.device || "")
      : "未映射串口按实际设备名独占";
    if (repaintLog) renderLog();
  }

  async function refreshPorts() {
    const selected = $("ms-port").value;
    try {
      const data = await request(api("/module-serial/ports"));
      portDetails = data.port_details || [];
      const ports = portDetails.length ? portDetails : (data.ports || []).map(function (device) {
        return { device: device, label: "", online: true };
      });
      const select = $("ms-port");
      select.replaceChildren();
      if (!ports.length) {
        const option = document.createElement("option");
        option.value = "";
        option.textContent = "（未发现串口）";
        select.appendChild(option);
        return;
      }
      ports.forEach(function (item) {
        const option = document.createElement("option");
        option.value = item.device;
        option.disabled = item.online === false || item.enabled === false;
        // 优先运行时角色标签（role_label），兼容旧 label 字段
        const tag = item.role_label || item.label || "";
        const prefix = tag ? tag + " · " : "";
        const suffix = item.online === false ? "（离线）" : "";
        option.textContent = prefix + item.device + suffix;
        select.appendChild(option);
      });
      const session = currentSession();
      if (session && session.port) setSelectValue("ms-port", session.port);
      else if (selected) setSelectValue("ms-port", selected);
    } catch (error) {
      $("ms-session-message").textContent = "端口列表加载失败：" + error.message;
    }
  }

  async function refreshSessions() {
    try {
      const data = await request(api("/module-serial/sessions"));
      const sessions = data.sessions || [];
      sessionsById.clear();
      sessions.forEach(function (session) {
        sessionsById.set(session.session_id, session);
        viewState(session.session_id);
        if (!lastSeqBySessionId.has(session.session_id)) lastSeqBySessionId.set(session.session_id, -1);
      });
      if (!activeSessionId || !sessionsById.has(activeSessionId)) {
        activeSessionId = sessions.length ? sessions[0].session_id : null;
      }
      renderActiveSession();
      if (typeof cmpRefreshSessions === "function") cmpRefreshSessions();
      return sessions;
    } catch (error) {
      $("ms-server-state").textContent = "连接失败：" + error.message;
      return [];
    }
  }

  async function createSession(title, module) {
    try {
      const session = await request(api("/module-serial/sessions"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: title || "", module: module || "cco" }),
      });
      sessionsById.set(session.session_id, session);
      activeSessionId = session.session_id;
      viewState(session.session_id);
      lastSeqBySessionId.set(session.session_id, -1);
      renderActiveSession({ repaintLog: true });
      await refreshPorts();
      if (typeof cmpRefreshSessions === "function") cmpRefreshSessions();
      return session;
    } catch (error) {
      alert("新增页面失败：" + error.message);
      return null;
    }
  }

  async function ensureDefaultSession() {
    const sessions = await refreshSessions();
    if (!sessions.length) await createSession("", "cco");
  }

  async function switchSession(sessionId) {
    if (!sessionsById.has(sessionId)) return;
    activeSessionId = sessionId;
    // 换了通道，屏幕上的行属于上一个会话，必须整体重画
    renderActiveSession({ repaintLog: true });
    await refreshPorts();
    await pollActiveLogs();
  }

  async function updateCurrentSession(patch) {
    const session = currentSession();
    if (!session) return null;
    try {
      const updated = await request(api("/module-serial/sessions/" + session.session_id), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      sessionsById.set(updated.session_id, updated);
      renderActiveSession();
      if (typeof cmpRefreshSessions === "function") cmpRefreshSessions();
      return updated;
    } catch (error) {
      alert("更新页面失败：" + error.message);
      renderActiveSession();
      return null;
    }
  }

  async function applyMappedPortDefaults() {
    const session = currentSession();
    if (!session || isRunning(session)) return;
    const detail = portDetails.find(function (item) { return item.device === $("ms-port").value; });
    if (!detail) return;
    if (detail.baudrate) setSelectValue("ms-baud", detail.baudrate);
    if (detail.parity) setSelectValue("ms-parity", detail.parity);
    if (detail.bytesize) setSelectValue("ms-bytesize", detail.bytesize);
    if (detail.stopbits) setSelectValue("ms-stopbits", detail.stopbits);

    const patch = {};
    if (detail.module && detail.module !== session.module) patch.module = detail.module;
    if (detail.label && (!session.title || /^实时日志 /.test(session.title))) patch.title = detail.label;
    if (Object.keys(patch).length) await updateCurrentSession(patch);
  }

  async function toggleSerial() {
    const session = currentSession();
    if (!session) return;
    const button = $("ms-toggle");
    button.disabled = true;
    try {
      if (isRunning(session)) {
        await request(api("/module-serial/sessions/" + session.session_id + "/stop"), { method: "POST" });
      } else {
        const port = $("ms-port").value;
        if (!port) throw new Error("请先选择串口");
        await request(api("/module-serial/sessions/" + session.session_id + "/start"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            port: port,
            baudrate: parseInt($("ms-baud").value, 10),
            parity: $("ms-parity").value,
            bytesize: parseInt($("ms-bytesize").value, 10),
            stopbits: parseInt($("ms-stopbits").value, 10),
          }),
        });
        const view = viewState(session.session_id);
        view.lines = [];
        lastSeqBySessionId.set(session.session_id, -1);
      }
      await refreshSessions();
    } catch (error) {
      alert("串口操作失败：" + error.message);
    } finally {
      button.disabled = false;
    }
  }

  /* REQS-0031 P3：推送外壳全局 Dock（跨模块"示波器"）。
     postMessage 交给壳层（app.js 监听 wb-dock-push），独立运行时静默跳过。 */
  function pushDock(message) {
    try {
      if (!window.parent || window.parent === window) return;
      window.parent.postMessage(Object.assign({ type: "wb-dock-push", source: "模块日志" }, message), "*");
    } catch (error) { /* 非嵌套环境静默 */ }
  }

  // 重入保护：轮询定时器与切会话都会调这里，两个并发请求会拿到同一个 after、
  // 各自把同一批行追加一遍 → 屏上出现相隔一两行的完全重复（2026-12-04 实测 180 条）。
  // 用「每个会话一个 in-flight 标记」串行化，晚到的调用直接跳过（下一轮自会补上）。
  const pollingInFlight = new Set();

  async function pollActiveLogs() {
    const session = currentSession();
    if (!session) return;
    if (pollingInFlight.has(session.session_id)) return;
    pollingInFlight.add(session.session_id);
    try {
      await pollActiveLogsOnce(session);
    } finally {
      pollingInFlight.delete(session.session_id);
    }
  }

  async function pollActiveLogsOnce(session) {
    const after = lastSeqBySessionId.get(session.session_id);
    try {
      const data = await request(api("/module-serial/sessions/" + session.session_id + "/logs?after=" + after));
      const view = viewState(session.session_id);
      const incoming = data.lines || [];
      incoming.forEach(function (line) {
        // REQS-0031 P3：增量 RX/TX 行 → 外壳 Dock「日志流」
        if (line.dir === "RX" || line.dir === "TX") {
          pushDock({
            view: "log",
            dir: line.dir === "TX" ? "tx" : "rx",
            tag: session.title || session.module || "会话",
            text: String(line.text || "").split(String.fromCharCode(13)).join("").split(String.fromCharCode(10)).join(""),
          });
        }
      });
      if (typeof data.last_seq === "number") lastSeqBySessionId.set(session.session_id, data.last_seq);
      // 没有新行就什么都不碰：安静期（串口没输出）不再每 500ms 重建一次屏幕
      if (!incoming.length) return;
      // after<0 是首屏全量（换会话/重开），视图整体变了才走重建；其余一律增量追加
      if (after < 0) {
        view.lines = incoming.slice(-MAX_LOG_ROWS);
        renderLog();
      } else {
        appendLogRows(view, incoming);
      }
    } catch (error) {}
  }

  async function chooseFirmware() {
    try {
      const data = await request(api("/fs/pick"));
      if (data.path) {
        $("ms-bin").value = data.path;
        viewState(activeSessionId).firmwarePath = data.path;
      }
    } catch (error) {
      alert("无法打开文件选择器，请手动输入固件路径");
    }
  }

  async function startFlash() {
    const session = currentSession();
    if (!session) return;
    const view = viewState(session.session_id);
    const binPath = $("ms-bin").value.trim();
    if (!binPath) { alert("请先选择固件 .bin 路径"); return; }
    view.firmwarePath = binPath;
    view.slot = $("ms-slot").value;
    view.noReboot = $("ms-no-reboot").checked;
    if (!confirm("确认向当前页面“" + session.title + "”烧录 " + binPath + "？")) return;
    try {
      await request(api("/module-serial/sessions/" + session.session_id + "/flash"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          bin_path: binPath, slot: parseInt(view.slot, 10),
          baud_plan: null, no_reboot_after: view.noReboot,
        }),
      });
      await refreshSessions();
    } catch (error) {
      alert("烧录失败：" + error.message);
    }
  }

  async function sendText(text, appendNewline) {
    const session = currentSession();
    if (!session) return;
    try {
      await request(api("/module-serial/sessions/" + session.session_id + "/write-text"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: text, append_newline: appendNewline }),
      });
      $("ms-send-text").value = "";
    } catch (error) {
      alert("发送失败：" + error.message);
    }
  }

  async function closeActiveSession() {
    const session = currentSession();
    if (!session) return;
    if (isRunning(session)) {
      if (!confirm("当前页面仍在采集。确认后将先停止串口再关闭页面。")) return;
      try {
        await request(api("/module-serial/sessions/" + session.session_id + "/stop"), { method: "POST" });
      } catch (error) {
        alert("停止串口失败：" + error.message);
        return;
      }
    }
    try {
      await request(api("/module-serial/sessions/" + session.session_id), { method: "DELETE" });
      sessionsById.delete(session.session_id);
      viewStateBySessionId.delete(session.session_id);
      lastSeqBySessionId.delete(session.session_id);
      activeSessionId = null;
      await refreshSessions();
      if (!currentSession()) await createSession("", "cco");
    } catch (error) {
      alert("关闭页面失败：" + error.message);
    }
  }

  function bind() {
    $("ms-add-session").addEventListener("click", function () { createSession("", "cco"); });
    $("ms-close-session").addEventListener("click", closeActiveSession);
    $("ms-refresh-ports").addEventListener("click", refreshPorts);
    $("ms-toggle").addEventListener("click", toggleSerial);
    $("ms-port").addEventListener("change", applyMappedPortDefaults);
    $("ms-title").addEventListener("change", function () {
      const value = $("ms-title").value.trim();
      if (value) updateCurrentSession({ title: value });
    });
    $("ms-module").addEventListener("change", function () {
      updateCurrentSession({ module: $("ms-module").value });
    });
    $("ms-pick").addEventListener("click", chooseFirmware);
    $("ms-flash").addEventListener("click", startFlash);
    $("ms-clear").addEventListener("click", function () {
      const session = currentSession();
      if (!session) return;
      viewState(session.session_id).lines = [];
      renderLog();
    });
    $("ms-autoscroll").addEventListener("change", function () {
      const session = currentSession();
      if (session) viewState(session.session_id).autoScroll = $("ms-autoscroll").checked;
    });
    $("ms-send-btn").addEventListener("click", function () {
      sendText($("ms-send-text").value, $("ms-send-append-nl").checked);
    });
    $("ms-send-newline").addEventListener("click", function () { sendText("", true); });
    $("ms-send-clear").addEventListener("click", function () { $("ms-send-text").value = ""; });
    $("ms-send-text").addEventListener("keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        sendText($("ms-send-text").value, $("ms-send-append-nl").checked);
      }
    });
    // 发送框默认收起：它固定占 213 px，把日志区压到 300 px（720p 下 180 px），
    // 等于逼用户在一百多屏里翻。读日志是主用途，发送是偶发用途，所以默认收起、
    // 用按钮唤出；用户的显式选择记在 localStorage，下次沿用。
    const SENDER_KEY = "ms-sender-expanded";
    const applySenderExpanded = function (expanded) {
      $("ms-sender").hidden = !expanded;
      $("ms-sender-showbar").hidden = expanded;
    };
    let senderExpanded = false;
    try { senderExpanded = localStorage.getItem(SENDER_KEY) === "1"; } catch (error) { /* 隐私模式静默 */ }
    applySenderExpanded(senderExpanded);

    $("ms-sender-hide").addEventListener("click", function () {
      applySenderExpanded(false);
      try { localStorage.setItem(SENDER_KEY, "0"); } catch (error) {}
    });
    $("ms-sender-show").addEventListener("click", function () {
      applySenderExpanded(true);
      try { localStorage.setItem(SENDER_KEY, "1"); } catch (error) {}
    });
  }

  function startPolling(interval) {
    if (pollTimer !== null) clearInterval(pollTimer);
    pollTimer = setInterval(function () {
      refreshSessions();
      pollActiveLogs();
    }, interval);
    window.__pollIntervalMs = interval;
  }

  function setRefreshSpeed(speed) {
    const interval = REFRESH_SPEED_MS[speed] || REFRESH_SPEED_MS[DEFAULT_REFRESH_SPEED];
    startPolling(interval);
    return interval;
  }

  async function refreshStatus() { return refreshSessions(); }
  async function pollLogs() { return pollActiveLogs(); }

  // ---------- 对照解析页 ----------
  const cmp = {
    source: "file", module: "cco", sessionId: null, events: [], lines: [],
    selectedEvent: -1, selectedLine: -1, realtimeTimer: null,
  };
  const CMP_ICONS = { join: "🛜", collect: "📊", send: "⬆️", beacon: "📡", state: "⚙️", flash: "⚡", error: "⚠️", other: "🔍" };
  const CMP_LEVELS = { info: "info", warn: "warn", error: "error" };

  function cmpSetMeta(text) { $("cmp-meta").textContent = text || ""; }

  function cmpCurrentSession() {
    return cmp.sessionId ? sessionsById.get(cmp.sessionId) : null;
  }

  function cmpSyncModuleButtons() {
    document.querySelectorAll(".cmp-modseg-btn").forEach(function (button) {
      button.classList.toggle("active", button.dataset.mod === cmp.module);
    });
  }

  function cmpRefreshSessions() {
    const select = $("cmp-session");
    if (!select) return;
    const previous = cmp.sessionId || select.value;
    select.replaceChildren();
    sessionsById.forEach(function (session) {
      const option = document.createElement("option");
      option.value = session.session_id;
      const identity = session.port_identity || {};
      option.textContent = (session.title || session.session_id) + " · " +
        (identity.label || session.port || "未连接");
      select.appendChild(option);
    });
    if (!select.options.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "（暂无实时页面）";
      select.appendChild(option);
    }
    if (previous) setSelectValue("cmp-session", previous);
    cmp.sessionId = select.value || null;
    const session = cmpCurrentSession();
    if (session && session.module && cmp.source === "realtime") {
      cmp.module = session.module;
      cmpSyncModuleButtons();
    }
    cmpRefreshSerialStatus();
  }

  function cmpRealtimeUrl() {
    if (!cmp.sessionId) return "";
    return api("/loghooks/realtime?session_id=" + encodeURIComponent(cmp.sessionId) + "&limit=8000");
  }

  async function cmpScan() {
    const module = cmp.module;
    const runBtn = cmp.source === "file" ? $("cmp-run-file") : $("cmp-run-realtime");
    if (runBtn) runBtn.disabled = true;
    cmpSetMeta("解析中…");
    try {
      let data;
      if (cmp.source === "file") {
        const path = $("cmp-file").value.trim();
        if (!path) { alert("请先选择日志文件或目录"); return; }
        data = await request(api("/loghooks/scan?path=" + encodeURIComponent(path) +
          "&module=" + encodeURIComponent(module) + "&limit=8000"));
      } else {
        const session = cmpCurrentSession();
        if (!session) throw new Error("请先新增并选择一个实时日志页面");
        cmp.module = session.module || "cco";
        const url = cmpRealtimeUrl();
        data = await request(url);
      }
      cmp.events = data.events || [];
      cmp.lines = (data.lines || []).map(function (line) {
        return {
          key: (line.file || "") + ":" + line.line,
          line: line.line,
          file: line.file || "",
          raw: line.raw,
        };
      });
      cmp.events.forEach(function (event, index) {
        event.__i = index;
        event.__key = (event.file || "") + ":" + event.line;
      });
      cmp.selectedEvent = -1;
      cmp.selectedLine = -1;
      cmpRenderEvents();
      cmpRenderLog();
      cmpUpdateStats(data, cmp.module);
      cmpSetMeta(data.module ? cmp.module.toUpperCase() + " 来源" : "");
      if (cmp.source === "realtime") cmpStartRealtime();
    } catch (error) {
      cmpSetMeta("解析失败");
      alert("解析失败：" + error.message);
    } finally {
      if (runBtn) runBtn.disabled = false;
    }
  }

  function cmpUpdateStats(data, module) {
    $("cmp-stats").hidden = false;
    $("cmp-stat-events").textContent = (data.event_count || 0);
    $("cmp-stat-lines").textContent = (data.total_lines || 0);
    const files = (data.files && data.files.length) ? data.files.length : (data.module ? 1 : 0);
    $("cmp-stat-files").textContent = files;
    const drifts = (data.events || []).filter((e) => e.line_drift).length;
    $("cmp-stat-drift").textContent = drifts;
    // 来源文件显示
    const logFile = $("cmp-log-file");
    if (data.files && data.files.length) logFile.textContent = data.files.length === 1 ? data.files[0] : `${data.files.length} 个文件`;
    else logFile.textContent = data.module ? `${module.toUpperCase()} 实时` : "";
  }

  function cmpRenderEvents() {
    const list = $("cmp-event-list");
    list.innerHTML = "";
    if (!cmp.events.length) { list.innerHTML = '<div class="cmp-empty">未解析到事件</div>'; return; }
    cmp.events.forEach((ev) => {
      const bar = document.createElement("div");
      bar.className = "cmp-ev-bar " + (CMP_LEVELS[ev.level] || "info");
      const icon = document.createElement("div");
      icon.className = "cmp-ev-icon";
      icon.textContent = CMP_ICONS[ev.category] || "🔍";
      const label = document.createElement("span");
      label.className = "cmp-ev-label";
      label.textContent = ev.label || ev.type;
      const time = document.createElement("span");
      time.className = "cmp-ev-time";
      time.textContent = ev.time;
      const typeTag = document.createElement("span");
      typeTag.className = "cmp-ev-type";
      typeTag.textContent = ev.type;
      const head = document.createElement("div");
      head.className = "cmp-ev-head";
      head.appendChild(label);
      head.appendChild(typeTag);
      head.appendChild(time);
      const msg = document.createElement("div");
      msg.className = "cmp-ev-msg";
      msg.textContent = ev.message;
      const body = document.createElement("div");
      body.className = "cmp-ev-body";
      body.appendChild(head);
      body.appendChild(msg);
      const card = document.createElement("div");
      card.className = "cmp-ev";
      card.dataset.ev = ev.__i;
      card.appendChild(bar);
      card.appendChild(icon);
      card.appendChild(body);
      card.addEventListener("click", () => cmpSelectEvent(ev.__i));
      list.appendChild(card);
    });
  }

// 虚拟滚动：右侧日志全量渲染但只画可视行
  const CMP_ROW_H = 18; // 固定行高（与 CSS .cmp-log-line 一致）

  function cmpLineKey(line) { return line.key; }

  function cmpBuildLineHTML(raw) {
    const m = raw.match(/^\[([^\]]*)\]\s*\[(RX|TX|EVENT)\]\s*(.*)$/);
    if (m) {
      const dir = m[2];
      const cls = dir === "RX" ? "rx" : dir === "TX" ? "tx" : "ev";
      return `<span class="t">[${escapeHtml(m[1])}]</span> [${dir}] <span class="${cls}">${escapeHtml(m[3])}</span>`;
    }
    return escapeHtml(raw);
  }

  function cmpRenderLog() {
    const list = $("cmp-log-list");
    const spacer = $("cmp-log-spacer");
    const window = $("cmp-log-window");
    cmp.virtStart = -1; cmp.virtEnd = -1; // 强制重绘
    list.innerHTML = "";
    list.appendChild(spacer);
    list.appendChild(window);
    if (!cmp.lines.length) {
      window.innerHTML = '<div class="cmp-empty">暂无日志行</div>';
      spacer.style.height = "0px";
      return;
    }
    // 撑起总高（虚拟滚动必需）
    spacer.style.height = (cmp.lines.length * CMP_ROW_H) + "px";
    // 移除旧滚动监听，绑定新的一次
    if (list.__virtBound) list.removeEventListener("scroll", cmpVirtUpdate);
    list.addEventListener("scroll", cmpVirtUpdate);
    list.__virtBound = true;
    cmpVirtUpdate();
  }

  function cmpVirtUpdate() {
    const list = $("cmp-log-list");
    const window = $("cmp-log-window");
    if (!cmp.lines.length) return;
    const scrollTop = list.scrollTop;
    const viewH = list.clientHeight;
    // 可视范围（含缓冲 10 行）
    let start = Math.max(0, Math.floor(scrollTop / CMP_ROW_H) - 10);
    let end = Math.min(cmp.lines.length, Math.ceil((scrollTop + viewH) / CMP_ROW_H) + 10);
    // 只重绘当范围变化时
    if (cmp.virtStart === start && cmp.virtEnd === end) return;
    cmp.virtStart = start; cmp.virtEnd = end;
    const frag = document.createDocumentFragment();
    for (let i = start; i < end; i++) {
      const ln = cmp.lines[i];
      const div = document.createElement("div");
      div.className = "cmp-log-line";
      div.style.top = (i * CMP_ROW_H) + "px";
      div.dataset.key = ln.key;
      div.dataset.line = i;
      div.innerHTML = cmpBuildLineHTML(ln.raw);
      if (cmp.selectedLine >= 0 && cmp.selectedLine === i && cmp.lines[i].file === (cmp.selectedFile || "")) {
        div.classList.add("selected");
      }
      div.addEventListener("click", () => cmpSelectLine(ln.key));
      frag.appendChild(div);
    }
    window.innerHTML = "";
    window.appendChild(frag);
  }

  // 定位到某行（file:line）——事件点击入口
  function cmpScrollToLine(key, select) {
    // key 形如 "file:line"，找到对应行索引
    const idx = cmp.lines.findIndex((ln) => ln.key === key);
    if (idx < 0) return;
    const list = $("cmp-log-list");
    // 记录选中（按行索引 + file）
    const ln = cmp.lines[idx];
    cmp.selectedLine = idx;
    cmp.selectedFile = ln.file || "";
    // 滚动容器到目标行位置（居中）
    const targetScroll = idx * CMP_ROW_H - (list.clientHeight - CMP_ROW_H) / 2;
    list.scrollTop = Math.max(0, targetScroll);
    cmpVirtUpdate();
    // 高亮该行（重新标记）
    $("cmp-log-window").querySelectorAll(".cmp-log-line").forEach((el) => {
      el.classList.toggle("selected", parseInt(el.dataset.line, 10) === idx);
    });
  }

  // 点击左侧事件卡片：高亮左栏 + 跳转右侧对应日志行
  function cmpSelectEvent(i) {
    cmp.selectedEvent = i;
    const ev = cmp.events[i];
    // 左栏高亮
    $("cmp-event-list").querySelectorAll(".cmp-ev").forEach((el) => {
      el.classList.toggle("selected", parseInt(el.dataset.ev, 10) === i);
    });
    if (ev) {
      cmpScrollToLine(ev.__key, true);
      cmp.selectedLine = ev.line;
    }
  }

  function cmpSelectLine(key) {
    const idx = cmp.lines.findIndex((ln) => ln.key === key);
    if (idx >= 0) {
      const ln = cmp.lines[idx];
      cmp.selectedLine = idx;
      cmp.selectedFile = ln.file || "";
      cmpVirtUpdate();
    }
    // 联动左栏事件
    const evIdx = cmp.events.findIndex((e) => e.__key === key);
    if (evIdx >= 0) {
      cmp.selectedEvent = evIdx;
      const evEl = $("cmp-event-list").querySelector(`.cmp-ev[data-ev="${evIdx}"]`);
      if (evEl) {
        $("cmp-event-list").querySelectorAll(".cmp-ev").forEach((el) => el.classList.remove("selected"));
        evEl.classList.add("selected");
        evEl.scrollIntoView({ block: "nearest" });
      }
    }
  }

  function cmpStartRealtime() {
    cmpStopRealtime();
    if (!cmpCurrentSession()) return;
    cmp.realtimeTimer = setInterval(function () {
      const url = cmpRealtimeUrl();
      if (!url) return;
      request(url)
        .then(function (data) {
          cmp.events = data.events || [];
          cmpRenderEvents();
          cmp.lines = (data.lines || []).map(function (line) {
            return {
              key: (line.file || "") + ":" + line.line,
              line: line.line,
              file: line.file || "",
              raw: line.raw,
            };
          });
          cmpRenderLog();
          cmpUpdateStats(data, cmp.module);
          cmpSetMeta(cmp.module.toUpperCase() + " 实时");
        })
        .catch(function () {});
    }, 2000);
  }
  function cmpStopRealtime() {
    if (cmp.realtimeTimer) { clearInterval(cmp.realtimeTimer); cmp.realtimeTimer = null; }
  }

  function cmpSetSource(src) {
    cmp.source = src;
    cmpStopRealtime();
    document.querySelectorAll(".cmp-srccard").forEach((c) => {
      c.classList.toggle("active", c.dataset.src === src);
    });
    $("cmp-cfg-file").hidden = src !== "file";
    $("cmp-cfg-realtime").hidden = src !== "realtime";
    $("cmp-stats").hidden = true;
    cmpSetMeta("");
  }

  async function cmpPickFile() {
    try {
      const data = await request(api("/fs/pick"));
      if (data && data.path) { $("cmp-file").value = data.path; }
    } catch (_) { alert("无法打开文件选择器，请手动输入路径"); }
  }

  async function cmpPickDir() {
    // 打开目录：复用 fs/pick 选一个文件，取其所在目录；或提示手动输入目录
    try {
      const data = await request(api("/fs/pick"));
      if (data && data.path) {
        const idx = data.path.lastIndexOf(/[\/]/.source);
        const dir = idx > 0 ? data.path.slice(0, idx) : data.path;
        $("cmp-file").value = dir;
      }
    } catch (_) { alert("无法打开目录选择器，请手动输入目录路径"); }
  }

  async function cmpRefreshSerialStatus() {
    const session = cmpCurrentSession();
    const el = $("cmp-rt-status");
    if (!session) {
      el.textContent = "请选择实时页面";
      el.classList.remove("on");
      $("cmp-src-realtime-status").textContent = "无页面";
      $("cmp-run-realtime").textContent = "开始解析";
      return;
    }
    const running = session.state === "running" || session.state === "starting";
    const identity = session.port_identity || {};
    if (running) {
      el.textContent = (session.module || "cco").toUpperCase() + " · " +
        (identity.label || session.port || "-") + " · " +
        ((session.serial_config || {}).baudrate || session.baudrate || "-") + " · 采集中";
      el.classList.add("on");
      $("cmp-src-realtime-status").textContent = "运行中";
      $("cmp-run-realtime").textContent = "重新解析";
    } else {
      el.textContent = (session.module || "cco").toUpperCase() + " 页面串口未运行";
      el.classList.remove("on");
      $("cmp-src-realtime-status").textContent = "空闲";
      $("cmp-run-realtime").textContent = "开始解析";
    }
  }

  function cmpBind() {
    document.querySelectorAll(".ms-tab").forEach(function (tab) {
      tab.addEventListener("click", function () {
        document.querySelectorAll(".ms-tab").forEach(function (item) {
          item.classList.toggle("active", item === tab);
        });
        const name = tab.dataset.tab;
        $("ms-tab-live").hidden = name !== "live";
        $("ms-tab-compare").hidden = name !== "compare";
        if (name === "live") cmpStopRealtime();
        if (name === "compare") {
          cmpRefreshSessions();
          cmpRefreshSerialStatus();
        }
      });
    });

    document.querySelectorAll(".cmp-srccard").forEach(function (card) {
      card.addEventListener("click", function () {
        cmpSetSource(card.dataset.src);
        if (card.dataset.src === "realtime") cmpRefreshSerialStatus();
      });
      card.addEventListener("keydown", function (event) {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          cmpSetSource(card.dataset.src);
        }
      });
    });

    document.querySelectorAll(".cmp-modseg-btn").forEach(function (button) {
      button.addEventListener("click", function () {
        if (cmp.source === "realtime") return;
        cmp.module = button.dataset.mod;
        cmpSyncModuleButtons();
      });
    });

    $("cmp-session").addEventListener("change", function () {
      cmp.sessionId = $("cmp-session").value || null;
      const session = cmpCurrentSession();
      if (session && session.module && cmp.source === "realtime") {
        cmp.module = session.module;
        cmpSyncModuleButtons();
      }
      cmpRefreshSerialStatus();
      if (cmp.source === "realtime" && cmp.realtimeTimer) cmpScan();
    });

    $("cmp-pick-file").addEventListener("click", cmpPickFile);
    $("cmp-pick-dir").addEventListener("click", cmpPickDir);
    $("cmp-run-file").addEventListener("click", cmpScan);
    $("cmp-file").addEventListener("keydown", function (event) {
      if (event.key === "Enter") cmpScan();
    });
    $("cmp-run-realtime").addEventListener("click", cmpScan);

    cmp.source = "realtime";
    cmpSetSource("realtime");
    cmpRefreshSessions();
  }
  function boot() {
    bind();
    bindLogScroll();
    cmpBind();
    refreshPorts().then(ensureDefaultSession);
    setRefreshSpeed(DEFAULT_REFRESH_SPEED);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();