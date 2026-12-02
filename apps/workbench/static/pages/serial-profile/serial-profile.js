// P6 串口配置页：四槽运行 Profile 保存 / 一键应用 / 刷新状态（纯静态，零构建）
(function () {
  "use strict";

  var API_BASE = document.body.dataset.apiBase || "/api";
  function api(suffix) { return API_BASE + suffix; }

  // 四槽定义：slot id / 显示名 / 说明
  var SLOTS = [
    { slot: "module_log.cco", label: "CCO 日志槽", hint: "CCO 主模块日志口" },
    { slot: "module_log.sta", label: "STA 日志槽", hint: "STA 主模块日志口" },
    { slot: "listener.main", label: "侦听台槽", hint: "侦听台采集口" },
    { slot: "simcon.main", label: "模拟集中器槽", hint: "模拟集中器交互口" },
  ];

  var profiles = null;   // GET /api/serial-profile -> {profiles:{slot:{...}}}
  var portDetails = [];  // GET /api/module-serial/ports -> port_details
  var applyResult = {};  // 上次 apply 逐槽结果
  var statesBySlot = {}; // GET /api/serial-profile/status -> {slot:{state,owner}}
  var busy = false;

  // 后端状态枚举 -> 中文显示
  var STATE_TEXT = {
    running: "运行中",
    starting: "启动中",
    stopped: "已停止",
    idle: "空闲",
    open: "已打开",
    closed: "已关闭",
    error: "错误",
    unknown: "未知",
  };

  var gridEl = document.getElementById("slotGrid");
  var summaryEl = document.getElementById("errorSummary");
  var hintEl = document.getElementById("saveHint");

  // ---- 串口角色标签（P6b）----
  var tagGridEl = document.getElementById("tagGrid");
  var tagHintEl = document.getElementById("tagHint");
  var tagBtn = document.getElementById("btnTagSave");
  var tagRoles = [];   // [{role, label}]
  var tagTags = {};    // {role: com}
  var tagPorts = [];   // 当前在线端口（含标签）
  var tagBusy = false;

  function $(id) { return document.getElementById(id); }

  async function request(url, options) {
    var response = await fetch(url, options);
    var body = {};
    try { body = await response.json(); } catch (err) {}
    if (!response.ok) {
      var detail = (body && (body.detail || body.message)) || response.statusText || "请求失败";
      throw new Error(detail);
    }
    return body;
  }

  function escapeHtml(value) {
    return String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function showSummary(text) {
    if (!summaryEl) return;
    summaryEl.textContent = text;
    summaryEl.hidden = !text;
    if (text) {
      try { summaryEl.focus(); } catch (err) {}
    }
  }

  function inlineError(container, message) {
    var err = container && container.querySelector(".error");
    if (err) err.textContent = message || "";
  }

  // ---------- 数据加载 ----------
  async function loadProfiles() {
    profiles = await request(api("/serial-profile"));
    return profiles;
  }

  async function loadPorts() {
    try {
      var data = await request(api("/module-serial/ports"));
      portDetails = data.port_details || data.ports || [];
    } catch (err) {
      portDetails = [];
    }
    return portDetails;
  }

  // 四槽实时状态与占用（只读快照；applier 未配置时后端返回 503，此处降级为空）
  async function loadStates() {
    try {
      var data = await request(api("/serial-profile/status"));
      statesBySlot = {};
      (data.slots || []).forEach(function (s) {
        statesBySlot[s.slot] = s;
      });
    } catch (err) {
      statesBySlot = {};   // 状态不可用时留空，各槽显示「未知」，不阻断页面
    }
    return statesBySlot;
  }

  // 从 port_details 提取可选项（映射 + 未映射设备）
  function mappingOptions() {
    var seen = new Set();
    var options = [];
    portDetails.forEach(function (item) {
      var mid = item.mapping_id || "";
      var device = item.device || item.com || item.port || "";
      var label = item.label || mid || device;
      if (mid && !seen.has(mid)) {
        seen.add(mid);
        options.push({ value: mid, text: mid + " · " + label + (item.online ? "（在线）" : "（离线）") });
      }
    });
    return options;
  }

  // ---------- 渲染 ----------
  function renderSlots() {
    if (!gridEl) return;
    gridEl.innerHTML = "";
    SLOTS.forEach(function (def) {
      var entry = profiles && profiles.profiles ? (profiles.profiles[def.slot] || {}) : {};
      var res = applyResult[def.slot] || {};

      var card = document.createElement("section");
      card.className = "slot-card";
      card.dataset.slot = def.slot;

      var head = document.createElement("h2");
      head.textContent = def.label;
      var hint = document.createElement("span");
      hint.className = "slot-id";
      hint.textContent = def.hint + " · " + def.slot;
      head.appendChild(hint);
      card.appendChild(head);

      // 启用
      var enabledRow = document.createElement("div");
      enabledRow.className = "enabled-row";
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.id = "enabled-" + def.slot;
      cb.checked = !!entry.enabled;
      cb.dataset.slot = def.slot;
      var cbLabel = document.createElement("label");
      cbLabel.htmlFor = cb.id;
      cbLabel.textContent = "启用该槽";
      enabledRow.appendChild(cb);
      enabledRow.appendChild(cbLabel);
      card.appendChild(enabledRow);

      // 映射下拉
      var mapField = field("映射串口");
      var sel = document.createElement("select");
      sel.id = "mapping-" + def.slot;
      sel.dataset.slot = def.slot;
      var optNone = document.createElement("option");
      optNone.value = "";
      optNone.textContent = def.slot === "simcon.main" ? "（自动选择可用串口）" : "（未选择）";
      sel.appendChild(optNone);
      mappingOptions().forEach(function (opt) {
        var o = document.createElement("option");
        o.value = opt.value;
        o.textContent = opt.text;
        if (opt.value === entry.mapping_id) o.selected = true;
        sel.appendChild(o);
      });
      mapField.appendChild(sel);
      mapField.appendChild(errorSpan());
      card.appendChild(mapField);

      // 串口参数
      var baudField = field("波特率");
      var baud = document.createElement("input");
      baud.type = "number";
      baud.value = entry.baudrate != null ? entry.baudrate : "";
      baud.dataset.slot = def.slot;
      baud.id = "baud-" + def.slot;
      baudField.appendChild(baud);
      card.appendChild(baudField);

      var parField = field("校验位");
      var parity = document.createElement("select");
      parity.id = "parity-" + def.slot;
      parity.dataset.slot = def.slot;
      ["N", "E", "O", "M", "S"].forEach(function (p) {
        var o = document.createElement("option");
        o.value = p; o.textContent = p;
        if (p === (entry.parity || "N")) o.selected = true;
        parity.appendChild(o);
      });
      parField.appendChild(parity);
      card.appendChild(parField);

      // 状态 / 占用（数据源：GET /api/serial-profile/status，ADR-35 要求项）
      var st = statesBySlot[def.slot] || {};
      var stateKey = st.state || "";
      var status = document.createElement("div");
      status.className = "slot-status";
      status.id = "status-" + def.slot;
      status.innerHTML =
        "<dl>" +
        "<dt>状态</dt><dd id='st-" + def.slot + "'>" +
        escapeHtml(STATE_TEXT[stateKey] || stateKey || "未知") + "</dd>" +
        "<dt>占用</dt><dd id='own-" + def.slot + "'>" +
        escapeHtml(st.owner || "—") + "</dd>" +
        "</dl>";
      card.appendChild(status);

      // 应用结果（重建卡片后仍需保留上次 apply 的逐槽结果）
      var result = document.createElement("div");
      result.className = "result" + (res.status === "failed" ? " fail" : (res.status ? " ok" : ""));
      result.id = "result-" + def.slot;
      if (res.status) {
        result.textContent = res.status + (res.reason ? "：" + res.reason : "");
      }
      card.appendChild(result);

      gridEl.appendChild(card);

      cb.addEventListener("change", function () { onSlotChange(def.slot); });
      sel.addEventListener("change", function () { onSlotChange(def.slot); });
    });
  }

  function field(labelText) {
    var wrapper = document.createElement("div");
    wrapper.className = "field";
    var label = document.createElement("label");
    label.textContent = labelText;
    wrapper.appendChild(label);
    return wrapper;
  }

  function errorSpan() {
    var span = document.createElement("span");
    span.className = "error";
    return span;
  }

  function onSlotChange(slot) {
    // 清除该槽错误
    var card = gridEl.querySelector('[data-slot="' + slot + '"]');
    if (card) inlineError(card, "");
    showSummary("");
  }

  // ---------- 校验 ----------
  function collectProfiles() {
    var out = {};
    var errors = [];
    var usedMapping = new Set();
    SLOTS.forEach(function (def) {
      var cb = $("enabled-" + def.slot);
      var sel = $("mapping-" + def.slot);
      var baud = $("baud-" + def.slot);
      var parity = $("parity-" + def.slot);
      var enabled = !!(cb && cb.checked);
      var mappingId = (sel && sel.value) || "";
      var card = gridEl.querySelector('[data-slot="' + def.slot + '"]');

      if (enabled && !mappingId) {
        errors.push(def.label + "：启用但未选择串口");
        if (card) inlineError(card, "启用该槽必须选择串口");
        return;
      }
      if (enabled && mappingId) {
        if (usedMapping.has(mappingId)) {
          errors.push(def.label + "：映射 " + mappingId + " 与其他槽重复");
          if (card) inlineError(card, "映射与其他槽重复");
          return;
        }
        usedMapping.add(mappingId);
      }
      out[def.slot] = {
        mapping_id: mappingId,
        enabled: enabled,
        baudrate: baud && baud.value ? Number(baud.value) : null,
        parity: parity ? parity.value : "N",
      };
    });
    return { profiles: out, errors: errors };
  }

  // ---------- 动作 ----------
  async function doSave() {
    if (busy) return;
    var collected = collectProfiles();
    if (collected.errors.length) {
      showSummary("无法保存：" + collected.errors.join("；"));
      return;
    }
    busy = true; setBusy(true);
    try {
      var body = await request(api("/serial-profile"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collected),
      });
      profiles = body;
      if (hintEl) hintEl.textContent = "已保存 ✓";
      showSummary("");
      renderSlots();
    } catch (err) {
      showSummary("保存失败：" + err.message);
    } finally {
      busy = false; setBusy(false);
    }
  }

  async function doApply() {
    if (busy) return;
    var collected = collectProfiles();
    if (collected.errors.length) {
      showSummary("请先修正：" + collected.errors.join("；"));
      return;
    }
    busy = true; setBusy(true);
    try {
      var body = await request(api("/serial-profile/apply"), { method: "POST" });
      applyResult = {};
      (body.slots || []).forEach(function (s) {
        applyResult[s.slot] = s;
        var card = gridEl.querySelector('[data-slot="' + s.slot + '"]');
        var resEl = card && card.querySelector(".result");
        if (resEl) {
          resEl.className = "result " + (s.status === "failed" ? "fail" : "ok");
          resEl.textContent = s.status + (s.reason ? "：" + s.reason : "");
        }
      });
      if (hintEl) hintEl.textContent = "一键应用完成 ✓";
      if (body.overall === "ok") showSummary("");
      else showSummary("部分槽未成功：详见各槽应用结果");
      await loadStates();   // 应用后立刻反映各槽真实状态
      renderSlots();
    } catch (err) {
      showSummary("一键应用失败：" + err.message);
    } finally {
      busy = false; setBusy(false);
    }
  }

  async function doRefresh() {
    busy = true; setBusy(true);
    try {
      // 「刷新状态」名副其实：连同角色标签与各槽实时状态一并刷新
      await Promise.all([loadProfiles(), loadPorts(), loadTags(), loadStates()]);
      renderSlots();
      if (hintEl) hintEl.textContent = "已刷新状态 ✓";
      showSummary("");
    } catch (err) {
      showSummary("刷新失败：" + err.message);
    } finally {
      busy = false; setBusy(false);
    }
  }

  function setBusy(value) {
    ["btnSave", "btnApply", "btnRefresh"].forEach(function (id) {
      var btn = $(id);
      if (btn) btn.disabled = value;
    });
  }

  // ---------- 串口角色标签（P6b）----------
  async function loadTags() {
    var data = await request(api("/serial-tags"));
    tagRoles = data.roles ? Object.keys(data.roles).map(function (r) {
      return { role: r, label: data.roles[r] };
    }) : [];
    tagTags = data.tags || {};
    tagPorts = data.port_details || [];
    renderTags();
    return data;
  }

  function renderTags() {
    if (!tagGridEl) return;
    tagGridEl.innerHTML = "";
    // 端口选项：在线真实端口 + 离线映射项，去重，附描述
    var portOptions = [];
    var seenPort = new Set();
    tagPorts.forEach(function (p) {
      var device = p.device || "";
      if (!device || seenPort.has(device)) return;
      seenPort.add(device);
      var existing = p.role_label ? "（" + p.role_label + "）" : "";
      var offline = p.online === false ? "（离线）" : "";
      portOptions.push({ value: device, text: device + (existing ? " " + existing : "") + (offline ? " " + offline : "") });
    });
    // 已绑定但当前未枚举到的 COM 也保留选项（避免保存后丢失绑定）
    Object.keys(tagTags).forEach(function (role) {
      var com = tagTags[role];
      if (com && !seenPort.has(com)) {
        seenPort.add(com);
        portOptions.push({ value: com, text: com + "（已绑定，当前未枚举）" });
      }
    });

    tagRoles.forEach(function (def) {
      var row = document.createElement("div");
      row.className = "tag-item";

      var roleEl = document.createElement("span");
      roleEl.className = "tag-role";
      roleEl.textContent = def.label;
      row.appendChild(roleEl);

      var sel = document.createElement("select");
      sel.dataset.role = def.role;
      var optNone = document.createElement("option");
      optNone.value = "";
      optNone.textContent = "（未绑定）";
      sel.appendChild(optNone);
      portOptions.forEach(function (opt) {
        var o = document.createElement("option");
        o.value = opt.value;
        o.textContent = opt.text;
        if (opt.value === (tagTags[def.role] || "")) o.selected = true;
        sel.appendChild(o);
      });
      row.appendChild(sel);
      tagGridEl.appendChild(row);
    });
  }

  function collectTags() {
    var out = {};
    if (!tagGridEl) return out;
    tagGridEl.querySelectorAll("select[data-role]").forEach(function (sel) {
      out[sel.dataset.role] = sel.value || "";
    });
    return out;
  }

  async function doTagSave() {
    if (tagBusy) return;
    tagBusy = true;
    if (tagBtn) tagBtn.disabled = true;
    try {
      var body = await request(api("/serial-tags"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tags: collectTags() }),
      });
      tagTags = body.tags || {};
      if (tagHintEl) tagHintEl.textContent = "标签已保存 ✓（各页面端口列表将显示角色）";
    } catch (err) {
      if (tagHintEl) tagHintEl.textContent = "标签保存失败：" + err.message;
    } finally {
      tagBusy = false;
      if (tagBtn) tagBtn.disabled = false;
    }
  }

  // ---------- 模拟电表串口（换线/换口，2026-12-02）----------
  // 口径：进入页面即读当前值并回填，不留给用户猜；保存后提示桥约 1 秒重开该口。
  var smBusy = false;
  var smLoaded = null;

  function smEl(id) { return document.getElementById(id); }

  function smFillPortOptions(data) {
    var list = smEl("smComList");
    if (!list) return;
    list.innerHTML = "";
    var seen = {};
    // 在线枚举到的真实端口（来自 /module-serial/ports）
    (portDetails || []).forEach(function (p) {
      var device = String(p.device || p.com || "").trim();
      if (!device || seen[device]) return;
      seen[device] = true;
      var opt = document.createElement("option");
      opt.value = device;
      opt.label = String(p.description || p.label || device);
      list.appendChild(opt);
    });
    // 已绑定的 COM 即便当前没枚举到也要留住，否则保存后会丢
    var bound = data && data.windows_com ? String(data.windows_com) : "";
    if (bound && !seen[bound]) {
      var keep = document.createElement("option");
      keep.value = bound;
      keep.label = "已绑定（当前未枚举）";
      list.appendChild(keep);
    }
  }

  function smFillBaudOptions(data) {
    var list = smEl("smBaudList");
    if (!list) return;
    list.innerHTML = "";
    (data && data.common_baudrates ? data.common_baudrates : []).forEach(function (rate) {
      var opt = document.createElement("option");
      opt.value = String(rate);
      list.appendChild(opt);
    });
  }

  function smRender(data) {
    smLoaded = data;
    if (smEl("smCom")) smEl("smCom").value = data.windows_com || "";
    if (smEl("smBaud")) smEl("smBaud").value = data.baudrate != null ? String(data.baudrate) : "";
    if (smEl("smParity")) smEl("smParity").value = (data.parity || "E").toUpperCase();
    if (smEl("smBytesize")) smEl("smBytesize").value = String(data.bytesize || 8);
    if (smEl("smStopbits")) smEl("smStopbits").value = String(data.stopbits || 1);
    if (smEl("smEnabled")) smEl("smEnabled").value = data.enabled === false ? "false" : "true";
    smFillPortOptions(data);
    smFillBaudOptions(data);
    var sourceText = {
      bridge: "桥配置（config/serial_bridge.json）",
      mapping: "工作台映射（config/serial_ports.json）",
      "default": "默认值（两处都没有该口，请先保存一次）",
    }[data.source] || String(data.source || "—");
    if (smEl("smSource")) {
      smEl("smSource").textContent = sourceText +
        (data.mapping_configured === false ? "；映射文件里没有该口，保存时不同步" : "");
    }
    if (smEl("smBridgePath")) smEl("smBridgePath").textContent = data.bridge_config || "—";
    ["smCom", "smBaud", "smParity", "smBytesize", "smStopbits", "smEnabled"].forEach(function (id) {
      var err = smEl(id + "Error");
      if (err) err.textContent = "";
    });
  }

  async function loadSimeter() {
    try {
      var data = await request(api("/simeter-port"));
      smRender(data);
      return data;
    } catch (err) {
      if (smEl("smHint")) smEl("smHint").textContent = "读取模拟电表串口失败：" + err.message;
      return null;
    }
  }

  function smCollect() {
    var body = {};
    var com = (smEl("smCom") ? smEl("smCom").value : "").trim();
    if (com) body.windows_com = com;
    var baud = (smEl("smBaud") ? smEl("smBaud").value : "").trim();
    if (baud) body.baudrate = Number(baud);
    if (smEl("smParity")) body.parity = smEl("smParity").value;
    if (smEl("smBytesize")) body.bytesize = Number(smEl("smBytesize").value);
    if (smEl("smStopbits")) body.stopbits = Number(smEl("smStopbits").value);
    if (smEl("smEnabled")) body.enabled = smEl("smEnabled").value === "true";
    return body;
  }

  async function doSimeterSave() {
    if (smBusy) return;
    var body = smCollect();
    if (!body.windows_com && smLoaded && !smLoaded.windows_com) {
      if (smEl("smHint")) smEl("smHint").textContent = "请先填 Windows 串口（如 COM20）";
      return;
    }
    smBusy = true;
    var btn = smEl("btnSmSave");
    if (btn) btn.disabled = true;
    if (smEl("smHint")) smEl("smHint").textContent = "保存中…";
    try {
      var data = await request(api("/simeter-port"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      smRender(data);
      var note = data.mapping_note ? "；映射：" + data.mapping_note : "";
      if (smEl("smHint")) {
        smEl("smHint").textContent = "已保存（" + (data.changed || []).join("、") + "）" + note + "。桥约 1 秒后按新参数重开该口";
      }
    } catch (err) {
      if (smEl("smHint")) smEl("smHint").textContent = "保存失败：" + err.message;
    } finally {
      smBusy = false;
      if (btn) btn.disabled = false;
    }
  }

  // ---------- 绑定 ----------
  var saveBtn = $("btnSave");
  var applyBtn = $("btnApply");
  var refreshBtn = $("btnRefresh");
  if (saveBtn) saveBtn.addEventListener("click", doSave);
  if (applyBtn) applyBtn.addEventListener("click", doApply);
  if (refreshBtn) refreshBtn.addEventListener("click", doRefresh);
  if (tagBtn) tagBtn.addEventListener("click", doTagSave);
  if (smEl("btnSmSave")) smEl("btnSmSave").addEventListener("click", doSimeterSave);
  if (smEl("btnSmReload")) {
    smEl("btnSmReload").addEventListener("click", function () {
      if (smEl("smHint")) smEl("smHint").textContent = "";
      loadSimeter();
    });
  }

  // 初始加载
  (async function init() {
    try {
      await Promise.all([loadProfiles(), loadPorts(), loadTags(), loadStates(), loadSimeter()]);
      renderSlots();
    } catch (err) {
      showSummary("加载失败：" + err.message);
    }
  })();
})();
