// MCC 控制台视图。经 AstrBotPluginView bridge 调用插件后端 API：
//   GET  status        -> {status, ws, process, push_sessions}
//   GET  inventory     -> {held_slot, slots:[...]}
//   GET  chatlog       -> {lines:[...]}
//   GET  process_logs  -> {lines:[...]}
//   GET  events        -> SSE 流(桥接事件原样转发)
//   POST chat/command/host/connect/disconnect/action/process

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const state = {
  sneak: false,
  sprint: false,
  sseId: null,
  statusSeq: 0,
  lastStatus: null,
  keywords: [],
  keywordsEnabled: true,
};

function toast(text, kind = "") {
  const box = document.createElement("div");
  box.className = `item ${kind}`;
  box.textContent = text;
  $("toast").appendChild(box);
  setTimeout(() => box.remove(), 4200);
}

async function apiGet(path, params) {
  try {
    return await bridge.apiGet(path, params);
  } catch (e) {
    toast(`请求失败: ${e.message}`, "err");
    throw e;
  }
}

async function apiPost(path, body) {
  try {
    return await bridge.apiPost(path, body || {});
  } catch (e) {
    toast(`操作失败: ${e.message}`, "err");
    throw e;
  }
}

// ================= 状态渲染 =================

function fmtNum(v, digits = 1) {
  return typeof v === "number" ? v.toFixed(digits) : "-";
}

function renderStatus(data) {
  const st = data.status || {};
  const wsOn = !!data.ws;
  const sessionOn = !!st.connected;

  const wsBadge = $("badge-ws");
  wsBadge.textContent = wsOn ? "桥接已连接" : "桥接未连接";
  wsBadge.className = `badge ${wsOn ? "on" : "off"}`;

  const sessBadge = $("badge-session");
  sessBadge.textContent = sessionOn ? `游戏会话: ${st.username || "在线"}` : "未进入服务器";
  sessBadge.className = `badge ${sessionOn ? "on" : "warn"}`;

  // 进程卡固定显示，随时可启动/停止/重启
  const proc = data.process || {};
  const card = $("card-process");
  card.hidden = false;
  const running = !!proc.running || proc.external === true;
  const badge = $("badge-process");
  badge.hidden = false;
  badge.textContent = running ? "MCC 运行中" : "MCC 已停止";
  badge.className = `badge ${running ? "on" : "off"}`;
  $("proc-state").textContent = proc.running
    ? `运行中（自 ${new Date(proc.started_at || 0).toLocaleTimeString()}）`
    : proc.external
      ? "运行中（外部实例）"
      : "未运行";
  $("btn-proc-start").disabled = running;
  $("btn-proc-stop").disabled = !running;
  $("btn-proc-restart").disabled = !running;

  $("status-updated").textContent = `更新于 ${new Date().toLocaleTimeString()}`;

  if (!sessionOn) {
    $("offline-hint").style.display = "";
    $("status-body").style.display = "none";
    if (data.manual_disconnected) {
      $("offline-hint").querySelector(".v").textContent =
        "已手动断开服务器，自动重连已暂停。点「连接」可恢复。";
    } else if (st.disconnect_reason) {
      $("offline-hint").querySelector(".v").textContent = `未连接。上次断开原因: ${st.disconnect_reason}`;
    } else {
      $("offline-hint").querySelector(".v").textContent =
        "当前未连接服务器。可在下方「连接」输入服务器名或 host:port 连接。";
    }
    renderPlayers([]);
    return;
  }

  $("offline-hint").style.display = "none";
  $("status-body").style.display = "";

  const self = st.self || {};
  const server = st.server || {};
  const pos = self.position || {};

  $("bar-hp").style.width = `${(Number(self.health) || 0) * 5}%`;
  $("txt-hp").textContent = `${fmtNum(self.health)}/20`;
  $("bar-food").style.width = `${(Number(self.food) || 0) * 5}%`;
  $("txt-food").textContent = `${self.food ?? "-"}/20`;
  const xpPct = Math.round((Number(self.xp_progress) || 0) * 100);
  $("bar-xp").style.width = `${xpPct}%`;
  $("txt-xp").textContent = `Lv.${self.xp_level ?? "-"}`;
  $("gamemode").textContent = self.gamemode || "-";

  $("st-username").textContent = st.username || "-";
  $("st-server").textContent = server.host
    ? `${server.host}:${server.port}（${server.version || "?"}${server.brand ? " / " + server.brand : ""}）`
    : "-";
  $("st-pos").textContent = `${fmtNum(pos.x)}, ${fmtNum(pos.y)}, ${fmtNum(pos.z)}`;
  $("st-dim").textContent = self.dimension || "-";
  $("st-look").textContent = `yaw ${fmtNum(self.yaw)} / pitch ${fmtNum(self.pitch)}`;
  const flags = [];
  flags.push(self.on_ground ? "在地面" : "在空中");
  if (self.has_spawned === false) flags.push("未出生");
  $("st-flags").textContent = flags.join("，");
  $("st-latency").textContent = server.latency_ms != null ? `${server.latency_ms}ms / ${server.tps ?? "?"}` : "-";
  const players = st.players || [];
  $("st-players-count").textContent = `${players.length} 人`;
  renderPlayers(players);
}

function renderPlayers(players) {
  const list = $("player-list");
  list.innerHTML = "";
  if (!players.length) return;
  for (const p of players.slice(0, 50)) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = `${p.name || "?"}${p.gamemode ? "（" + p.gamemode + "）" : ""}`;
    const lat = document.createElement("span");
    lat.className = "lat";
    lat.textContent = p.latency != null ? `${p.latency}ms` : "";
    li.appendChild(name);
    li.appendChild(lat);
    list.appendChild(li);
  }
}

// ================= 背包 =================

const HOTBAR_COUNT = 9;

function renderHotbar(heldSlot) {
  const bar = $("hotbar");
  bar.innerHTML = "";
  for (let i = 0; i < HOTBAR_COUNT; i++) {
    const btn = document.createElement("button");
    btn.textContent = String(i + 1);
    if (i === heldSlot) btn.classList.add("active");
    btn.addEventListener("click", async () => {
      await apiPost("action", { action: "slot", params: { slot: i } });
      toast(`已切换到快捷栏 ${i + 1}`, "ok");
      renderHotbar(i);
    });
    bar.appendChild(btn);
  }
}

function renderInventory(inv) {
  const chips = $("inv-chips");
  chips.innerHTML = "";
  const slots = (inv && inv.slots) || [];
  const items = slots.filter((s) => s && s.item);
  if (!items.length) {
    chips.innerHTML = '<span style="color: var(--muted)">背包是空的（或未连接服务器）</span>';
  } else {
    for (const s of items) {
      const chip = document.createElement("span");
      chip.className = "inv-chip";
      chip.title = `${s.item}${s.name ? " · " + s.name : ""}`;
      const name = document.createElement("span");
      name.textContent = (s.name || s.item.replace("minecraft:", "")) + (s.slot === inv.held_slot ? " [手持]" : "");
      const cnt = document.createElement("span");
      cnt.className = "cnt";
      cnt.textContent = `×${s.count}`;
      chip.appendChild(name);
      chip.appendChild(cnt);
      if (s.max_damage && s.damage) {
        const dur = document.createElement("span");
        dur.className = "dur";
        dur.textContent = `${s.max_damage - s.damage}/${s.max_damage}`;
        chip.appendChild(dur);
      }
      chips.appendChild(chip);
    }
  }
  renderHotbar(inv && inv.held_slot != null ? inv.held_slot : 0);
}

// ================= 聊天与事件 =================

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function keywordHit(text) {
  if (!state.keywordsEnabled || !state.keywords.length) return false;
  const t = String(text ?? "").toLowerCase();
  return state.keywords.some((k) => t.includes(String(k).toLowerCase()));
}

function renderChat(lines) {
  const box = $("chat-log");
  if (!lines || !lines.length) {
    box.innerHTML = '<span class="placeholder" style="color: var(--muted)">暂无聊天记录</span>';
    return;
  }
  box.innerHTML = lines
    .map((l) => {
      const t = l.ts ? new Date(l.ts).toLocaleTimeString() : "";
      const hit = keywordHit(l.text) ? " hit" : "";
      const kind = (l.kind === "System" ? "sys" : "chat") + hit;
      return `<div class="${kind}"><span class="t">${t}</span>${esc(l.text)}</div>`;
    })
    .join("");
  box.scrollTop = box.scrollHeight;
}

function pushChatLine(line) {
  const box = $("chat-log");
  if (box.querySelector(".placeholder")) box.innerHTML = "";
  const div = document.createElement("div");
  div.className = (line.kind === "System" ? "sys" : "chat") + (keywordHit(line.text) ? " hit" : "");
  const t = document.createElement("span");
  t.className = "t";
  t.textContent = new Date(line.ts || Date.now()).toLocaleTimeString();
  div.appendChild(t);
  div.appendChild(document.createTextNode(line.text || ""));
  box.appendChild(div);
  while (box.childElementCount > 200) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

function fmtEvent(ev) {
  const t = ev.ts ? new Date(ev.ts).toLocaleTimeString() : "";
  let text = ev.type;
  if (ev.type === "session_ended") text = `离开服务器${ev.reason ? "（" + ev.reason + "）" : ""}`;
  else if (ev.type === "session_started") text = `进入服务器${ev.username ? "（" + ev.username + "）" : ""}`;
  else if (ev.type === "client_status") text = `MCC 状态 → ${ev.status}`;
  else if (ev.type === "gamemode") text = `游戏模式 → ${ev.gamemode}`;
  else if (ev.type === "death") text = "机器人死亡了";
  else if (ev.type === "respawned") text = "机器人重生了";
  else if (ev.type === "keyword_hit")
    text = `关键词「${ev.keyword}」命中：${ev.sender ? ev.sender + "：" : ""}${ev.text}`;
  return { t, text };
}

function pushEvent(ev) {
  const list = $("event-list");
  const li = document.createElement("li");
  if (ev.type === "keyword_hit") li.className = "kw";
  const info = fmtEvent(ev);
  const time = document.createElement("time");
  time.textContent = info.t;
  li.appendChild(time);
  li.appendChild(document.createTextNode(info.text));
  list.appendChild(li);
  while (list.childElementCount > 100) list.removeChild(list.firstChild);
  list.scrollTop = list.scrollHeight;
}

function renderProcessLogs(lines) {
  const box = $("proc-log");
  if (!lines || !lines.length) {
    box.innerHTML = '<span style="color: var(--muted)">暂无日志</span>';
    return;
  }
  box.innerHTML = lines
    .map((l) => `<div class="${l.kind === "system" ? "sys" : "mcc"}">${esc(l.text)}</div>`)
    .join("");
  box.scrollTop = box.scrollHeight;
}

// ================= 操作 =================

function readVec(prefix) {
  const x = $(`${prefix}-x`).value;
  const y = $(`${prefix}-y`).value;
  const z = $(`${prefix}-z`).value;
  if (x === "" || y === "" || z === "") {
    toast("请填写完整坐标", "err");
    return null;
  }
  return { x: Number(x), y: Number(y), z: Number(z) };
}

function bindAction(buttonId, makeRequest) {
  $(buttonId).addEventListener("click", async () => {
    const btn = $(buttonId);
    btn.disabled = true;
    try {
      await makeRequest();
    } finally {
      btn.disabled = false;
    }
  });
}

function bindUi() {
  bindAction("btn-connect", async () => {
    const r = await apiPost("connect", { server: $("in-server").value.trim() });
    const msg = r.result && r.result.message ? r.result.message : "已发起连接";
    toast(msg, "ok");
  });
  bindAction("btn-disconnect", async () => {
    await apiPost("disconnect");
    toast("已断开连接（自动重连已暂停）", "ok");
  });
  bindAction("btn-respawn", async () => {
    await apiPost("action", { action: "respawn" });
    toast("已请求重生", "ok");
  });
  bindAction("btn-look", async () => {
    const v = readVec("look");
    if (!v) return;
    await apiPost("action", { action: "look", params: v });
    toast("已转向目标点", "ok");
  });
  bindAction("btn-nav", async () => {
    const v = readVec("nav");
    if (!v) return;
    await apiPost("action", { action: "nav", params: { ...v, range: 1 } });
    toast("正在寻路…", "ok");
  });
  bindAction("btn-move", async () => {
    const v = readVec("nav");
    if (!v) return;
    await apiPost("action", { action: "move", params: v });
    toast("开始直线移动", "ok");
  });
  bindAction("btn-dig", async () => {
    const v = readVec("dig");
    if (!v) return;
    await apiPost("action", { action: "dig", params: v });
    toast("挖掘完成（或已尝试）", "ok");
  });
  bindAction("btn-use", async () => {
    const v = readVec("use");
    if (!v) return;
    await apiPost("action", { action: "use", params: v });
    toast("已使用/放置", "ok");
  });
  bindAction("btn-attack", async () => {
    const radius = Number($("atk-radius").value) || 4;
    await apiPost("action", { action: "attack", params: { radius } });
    toast("已攻击附近目标", "ok");
  });
  bindAction("btn-swing", async () => {
    await apiPost("action", { action: "swing" });
    toast("已挥手", "ok");
  });
  bindAction("btn-sneak", async () => {
    state.sneak = !state.sneak;
    await apiPost("action", { action: "sneak", params: { on: state.sneak } });
    $("btn-sneak").textContent = `潜行: ${state.sneak ? "开" : "关"}`;
  });
  bindAction("btn-sprint", async () => {
    state.sprint = !state.sprint;
    await apiPost("action", { action: "sprint", params: { on: state.sprint } });
    $("btn-sprint").textContent = `疾跑: ${state.sprint ? "开" : "关"}`;
  });
  bindAction("btn-refresh-inv", async () => {
    renderInventory(await apiGet("inventory"));
    toast("背包已刷新", "ok");
  });

  const sendOnEnter = (inputId, buttonId) => {
    $(inputId).addEventListener("keydown", (e) => {
      if (e.key === "Enter") $(buttonId).click();
    });
  };

  bindAction("btn-chat", async () => {
    const message = $("in-chat").value.trim();
    if (!message) return;
    await apiPost("chat", { message });
    $("in-chat").value = "";
    toast("已发送", "ok");
  });
  bindAction("btn-cmd", async () => {
    const command = $("in-cmd").value.trim();
    if (!command) return;
    await apiPost("command", { command });
    $("in-cmd").value = "";
    toast("命令已执行", "ok");
  });
  bindAction("btn-host", async () => {
    const input = $("in-host").value.trim();
    if (!input) return;
    const r = await apiPost("host", { input });
    const res = r.result || {};
    toast(`MCC: ${res.action || ""}${res.message ? " · " + res.message : ""}`, res.status === "Failure" ? "err" : "ok");
    $("in-host").value = "";
  });
  sendOnEnter("in-chat", "btn-chat");
  sendOnEnter("in-cmd", "btn-cmd");
  sendOnEnter("in-host", "btn-host");

  bindAction("btn-proc-start", async () => {
    const r = await apiPost("process", { action: "start" });
    if (r.ok) toast(r.message || `MCC 已启动${r.pid ? " (pid " + r.pid + ")" : ""}`, "ok");
    else toast(r.error || "启动失败", "err");
  });
  bindAction("btn-proc-stop", async () => {
    const r = await apiPost("process", { action: "stop" });
    toast(r.ok ? "MCC 已停止" : r.error || "停止失败", r.ok ? "ok" : "err");
  });
  bindAction("btn-proc-restart", async () => {
    const r = await apiPost("process", { action: "restart" });
    toast(r.ok ? "MCC 已重启" : r.error || "重启失败", r.ok ? "ok" : "err");
  });
}

// ================= SSE =================

async function startSse() {
  if (!bridge.subscribeSSE) return;
  try {
    state.sseId = await bridge.subscribeSSE(
      "events",
      {
        onMessage(event) {
          const data = event.parsed;
          if (!data || typeof data !== "object") return;
          if (data.type === "status") {
            renderStatus({ status: data, ws: true, process: procStateCache || {} });
          } else if (data.type === "chat") {
            pushChatLine(data);
          } else if (data.type !== "hello") {
            pushEvent(data);
          }
        },
        onError() {
          const badge = $("badge-ws");
          badge.textContent = "SSE 中断，重连中…";
          badge.className = "badge warn";
        },
      },
    );
  } catch (e) {
    console.warn("SSE subscribe failed", e);
  }
}

// ================= 微软正版登录 =================

let msaPollTimer = null;

async function copyText(text, tip) {
  try {
    await navigator.clipboard.writeText(text);
    toast(tip, "ok");
  } catch (e) {
    toast("复制失败，请手动选择复制", "err");
  }
}

function renderMsa(msa, accountKind, username) {
  const card = $("card-msa");
  const state = msa && msa.state;
  if (!accountKind || accountKind === "offline") {
    // 离线模式默认收起，但设备码出现时（用户临时切了配置）仍然展示
    card.hidden = !(state === "pending" || state === "error");
  } else {
    card.hidden = false;
  }
  $("msa-kind").value = accountKind || "offline";
  if (!$("msa-username").value) $("msa-username").placeholder = username || "AstrBot";

  const banner = $("msa-banner");
  const ok = $("msa-ok");
  const err = $("msa-error");
  if (state === "pending" && msa.url && msa.code) {
    banner.hidden = false;
    ok.hidden = true;
    err.hidden = true;
    $("msa-url").textContent = msa.url;
    $("msa-url").href = msa.url;
    $("msa-code").textContent = msa.code;
    $("msa-hint").textContent =
      "等待授权完成… 授权成功后令牌将以角色名 " +
      (username || "AstrBot") +
      " 自动缓存，之后免登录。设备码 15 分钟内有效。" +
      "注意：等待期间请勿重复点「连接」或「应用并重启 MCC」，否则本次授权会被取消、设备码刷新，令牌无法保存。";
  } else if (state === "ok") {
    banner.hidden = true;
    ok.hidden = false;
    err.hidden = true;
  } else if (state === "error") {
    banner.hidden = true;
    ok.hidden = true;
    err.hidden = false;
    err.textContent = "MCC 报告授权异常：" + (msa.error || msa.last_line || "未知错误") +
      "。请检查服务器到 microsoft.com 的网络连通性，或点击「重新授权」重试。";
  } else {
    banner.hidden = true;
    ok.hidden = true;
    err.hidden = true;
  }
}

async function pollMsa() {
  try {
    const data = await apiGet("msa");
    renderMsa(data.msa, data.account_kind, data.username);
    // 有待授权设备码或微软模式时保持 3 秒轮询；否则降频。
    const active = (data.msa && data.msa.state === "pending") || data.account_kind === "microsoft";
    scheduleMsaPoll(active ? 3000 : 8000);
    // 微软正版但没填服务器地址：连接不会发生，设备码也不会出现
    const hint = $("msa-apply-hint");
    if (data.account_kind === "microsoft" && !(data.server || "").trim() && !state.msaBusy) {
      hint.style.display = "";
      hint.textContent = "已选择微软正版：请在插件配置或下方填写服务器地址（host:port）并应用，连接时将自动弹出设备码。";
    } else if (hint.textContent.startsWith("已选择微软正版")) {
      hint.style.display = "none";
    }
  } catch (e) {
    scheduleMsaPoll(8000);
  }
}

function scheduleMsaPoll(delay) {
  if (msaPollTimer) clearTimeout(msaPollTimer);
  msaPollTimer = setTimeout(pollMsa, delay);
}

function bindMsaUi() {
  $("btn-msa-copy-url").addEventListener("click", () => {
    const url = $("msa-url").textContent.trim();
    if (url) copyText(url, "链接已复制");
  });
  $("btn-msa-copy-code").addEventListener("click", () => {
    const code = $("msa-code").textContent.trim();
    if (code && code !== "--------") copyText(code, "代码已复制");
  });
  $("btn-msa-apply").addEventListener("click", async () => {
    const kind = $("msa-kind").value;
    const username = $("msa-username").value.trim();
    if (!username) {
      toast("请填写角色名/账号名", "err");
      return;
    }
    const hint = $("msa-apply-hint");
    hint.style.display = "";
    hint.textContent = "正在写入配置并重启 MCC…";
    try {
      const r = await apiPost("account", { kind, username });
      hint.textContent = r.restarted
        ? "已应用并重启 MCC。"
        : "已写入配置。MCC 未由插件托管，重启 MCC 后生效。";
      toast("登录方式已应用", "ok");
    } catch (e) {
      hint.textContent = "";
    }
  });
  $("btn-msa-reauth").addEventListener("click", async () => {
    if (!confirm("清除已缓存的登录令牌并重启 MCC？下次连接将重新弹出设备码授权。")) return;
    const hint = $("msa-apply-hint");
    hint.style.display = "";
    try {
      const r = await apiPost("msa_logout", {});
      hint.textContent = r.message || "已清除令牌缓存";
      toast(r.message || "已清除", r.cleared ? "ok" : "");
    } catch (e) {
      toast("清除失败", "err");
    }
  });
}

// ================= 关键词监控 =================

function renderKeywords(snap) {
  state.keywordsEnabled = !!(snap && snap.enabled);
  state.keywords = (snap && snap.keywords) || [];
  $("kw-enabled").checked = state.keywordsEnabled;
  const chips = $("kw-chips");
  chips.innerHTML = "";
  if (!state.keywords.length) {
    chips.innerHTML = '<span style="color: var(--muted)">未设置关键词</span>';
    return;
  }
  for (const kw of state.keywords) {
    const chip = document.createElement("span");
    chip.className = "kw-chip";
    const name = document.createElement("span");
    name.textContent = kw;
    const del = document.createElement("button");
    del.className = "small";
    del.textContent = "删除";
    del.title = "删除该关键词";
    del.addEventListener("click", async () => {
      const r = await apiPost("keywords", { action: "remove", keyword: kw });
      if (r && r.ok === false) toast(r.error || "删除失败", "err");
      await refreshKeywords();
    });
    chip.appendChild(name);
    chip.appendChild(del);
    chips.appendChild(chip);
  }
}

async function refreshKeywords() {
  // 关键词变更频率低，仅页面加载与本地修改后拉取
  try {
    renderKeywords(await bridge.apiGet("keywords"));
  } catch (e) { /* 轮询失败静默 */ }
}

function bindKeywordsUi() {
  $("btn-kw-add").addEventListener("click", async () => {
    const keyword = $("in-keyword").value.trim();
    if (!keyword) {
      toast("请输入关键词", "err");
      return;
    }
    const r = await apiPost("keywords", { action: "add", keyword });
    if (r && r.ok === false) toast(r.error || "添加失败", "err");
    else {
      $("in-keyword").value = "";
      toast("关键词已添加", "ok");
    }
    await refreshKeywords();
  });
  $("in-keyword").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("btn-kw-add").click();
  });
  $("kw-enabled").addEventListener("change", async (e) => {
    await apiPost("keywords", { action: "set_enabled", enabled: e.target.checked });
    toast(e.target.checked ? "关键词监控已开启" : "关键词监控已暂停", "ok");
    await refreshKeywords();
  });
}

// ================= MCC 安装进度 =================

let setupPollTimer = null;
let setupHideTimer = null;
let prevSetupPhase = "idle";
let setupDoneHandled = false; // 完成态是否已处理：展示后收起 / 打开页面即收起
const SETUP_DONE_VISIBLE_MS = 10000; // 完成后短暂展示结果再自动收起

function fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

function fmtSpeed(bps) {
  const mb = (Number(bps) || 0) / (1024 * 1024);
  if (mb >= 0.1) return `${mb.toFixed(1)} MB/s`;
  return `${Math.max(1, Math.round((Number(bps) || 0) / 1024))} KB/s`;
}

const STEP_STATE_TEXT = { pending: "等待", active: "进行中", done: "完成", error: "失败" };

function cancelSetupHide() {
  if (setupHideTimer) {
    clearTimeout(setupHideTimer);
    setupHideTimer = null;
  }
}

function scheduleSetupHide() {
  cancelSetupHide();
  setupHideTimer = setTimeout(() => {
    setupHideTimer = null;
    $("card-setup").hidden = true;
  }, SETUP_DONE_VISIBLE_MS);
}

function renderSetup(data) {
  const card = $("card-setup");
  const info = (data && data.setup) || null;
  if (!info || info.phase === "idle") {
    cancelSetupHide();
    setupDoneHandled = false;
    prevSetupPhase = "idle";
    card.hidden = true;
    return;
  }
  const phase = info.phase;

  // 完成且无误：只在「本页面亲眼看到运行中→完成」时短暂展示结果再自动收起；
  // 打开页面时就已是完成态（历史状态）的直接收起，为页面腾出空间。
  // 失败态不收起，保持原因可见。
  if (phase === "done") {
    const watchedComplete = prevSetupPhase === "running"; // 本页面内运行中→完成
    prevSetupPhase = "done";
    if (setupDoneHandled) return; // 展示期/已收起：保持现状，不重复处理
    setupDoneHandled = true;
    if (watchedComplete) {
      toast("MCC 安装完成", "ok");
      card.hidden = false;
      renderSetupBody(info);
      scheduleSetupHide();
    } else {
      card.hidden = true;
    }
    return;
  }

  // running / error：完整展示；error 保持可见直到下一轮安装
  cancelSetupHide();
  if (phase !== prevSetupPhase && prevSetupPhase === "running" && phase === "error") {
    toast("MCC 安装失败，详情见安装进度卡", "err");
  }
  prevSetupPhase = phase;
  setupDoneHandled = false;
  card.hidden = false;
  renderSetupBody(info);
}

function renderSetupBody(info) {
  const phase = info.phase;
  const steps = info.steps || [];
  const list = $("setup-steps");
  list.innerHTML = "";
  for (const s of steps) {
    const li = document.createElement("li");
    li.className = `step ${s.state}`;
    const tag = document.createElement("span");
    tag.className = "step-state";
    tag.textContent = STEP_STATE_TEXT[s.state] || s.state;
    const name = document.createElement("span");
    name.className = "step-name";
    name.textContent = s.label;
    const detail = document.createElement("span");
    detail.className = "step-detail";
    detail.textContent = s.detail || "";
    li.appendChild(tag);
    li.appendChild(name);
    li.appendChild(detail);
    list.appendChild(li);
  }

  // 进度条：下载阶段显示字节进度，解压阶段显示文件数进度，其余阶段隐藏
  const row = $("setup-progress");
  const detailBox = $("setup-detail");
  const dl = info.download || {};
  const ex = info.extract || {};
  let percent = null;
  let detailText = "";
  if (phase === "running" && info.current === "download") {
    percent = dl.percent;
    detailText = dl.total
      ? `${fmtBytes(dl.done)} / ${fmtBytes(dl.total)} · ${fmtSpeed(dl.speed_bps)} · ${dl.source || ""}`
      : `已下载 ${fmtBytes(dl.done)} · ${dl.source || ""}`;
  } else if (phase === "running" && info.current === "extract") {
    percent = ex.total ? Math.round((ex.done * 100) / ex.total) : null;
    detailText = `解压 ${ex.done}/${ex.total} 个文件`;
  }

  const bar = $("setup-bar");
  if (phase === "running" && (percent != null || info.current === "download" || info.current === "extract")) {
    row.hidden = false;
    if (percent == null) {
      bar.classList.add("indeterminate");
      bar.style.width = "100%";
      $("setup-pct").textContent = "…";
    } else {
      bar.classList.remove("indeterminate");
      bar.style.width = `${Math.max(2, Math.min(100, percent))}%`;
      $("setup-pct").textContent = `${percent}%`;
    }
    detailBox.hidden = false;
    detailBox.textContent = detailText;
  } else {
    row.hidden = true;
    detailBox.hidden = !info.message;
    detailBox.textContent = info.message || "";
  }

  const errBox = $("setup-error");
  if (phase === "error") {
    errBox.hidden = false;
    errBox.textContent =
      "安装失败：" + (info.error || "未知错误") +
      "。请检查服务器到 GitHub 的网络连通性；也可在插件配置里填写镜像直链后点「启动」重试。";
  } else {
    errBox.hidden = true;
  }
}

async function pollSetup() {
  // 轮询失败不打扰用户（用裸 bridge 调用，避免 apiGet 的 toast 刷屏）
  try {
    const data = await bridge.apiGet("setup");
    renderSetup(data);
    scheduleSetupPoll(data && data.setup && data.setup.phase === "running" ? 1000 : 5000);
  } catch (e) {
    scheduleSetupPoll(8000);
  }
}

function scheduleSetupPoll(delay) {
  if (setupPollTimer) clearTimeout(setupPollTimer);
  setupPollTimer = setTimeout(pollSetup, delay);
}

// ================= 初始化 =================

let procStateCache = {};

// SSE 只推桥接事件；进程状态随 REST 轮询轻刷新。
async function pollOnce() {
  const data = await apiGet("status");
  procStateCache = data.process || {};
  renderStatus(data);
  renderProcessLogs((await apiGet("process_logs", { limit: 80 })).lines || []);
}

async function init() {
  await bridge.ready();
  bindUi();
  bindMsaUi();
  bindKeywordsUi();
  renderHotbar(0);

  // 首次全量加载
  try {
    const data = await apiGet("status");
    procStateCache = data.process || {};
    renderStatus(data);
    renderChat((await apiGet("chatlog", { limit: 50 })).lines || []);
    renderInventory(await apiGet("inventory"));
    renderProcessLogs((await apiGet("process_logs", { limit: 80 })).lines || []);
    await refreshKeywords();
  } catch (e) {
    // apiGet 已 toast；保持界面可用
  }

  await startSse();
  pollMsa();
  pollSetup();
  setInterval(async () => {
    try {
      const data = await apiGet("status");
      procStateCache = data.process || {};
      renderStatus(data);
      renderProcessLogs((await apiGet("process_logs", { limit: 80 })).lines || []);
    } catch (e) {
      /* 网络抖动忽略 */
    }
  }, 4000);

  // 背包 20 秒刷新一次（游戏内变化时点「刷新背包」立即更新）
  setInterval(async () => {
    try {
      renderInventory(await apiGet("inventory"));
    } catch (e) { /* ignore */ }
  }, 20000);
}

init().catch((e) => console.error(e));
