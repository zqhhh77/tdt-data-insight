"use strict";
const $ = id => document.getElementById(id);
const serviceRoot = new URL("../", document.currentScript.src);
const serviceUrl = path => new URL(path.slice(1), serviceRoot).href;
let taskId = null, reportId = null, version = null, source = null, poll = null, timer = null, generation = 0;
let current = null, eventId = 0, started = 0, clockOffset = 0, lastHeartbeat = 0, lastConfirmed = 0;
let streamConnected = false, pollFailed = false;
const history = new Map();
const activityCards = new Map(), activityGroups = new Map(), messageItems = new Map();
let renderedReport = null, reportSelection = 0;
let pendingRefresh;
const terminal = new Set(["completed", "failed", "cancelled"]);

async function api(path, body) {
  let response;
  try {
    response = await fetch(serviceUrl(path), {method: body === undefined ? "GET" : "POST", credentials: "same-origin", signal: AbortSignal.timeout(15000), headers: {"Content-Type": "application/json"}, body: body === undefined ? undefined : JSON.stringify(body)});
  } catch { throw new Error("暂时无法连接服务，请检查网络后重试"); }
  let result;
  try { result = await response.json(); } catch { throw new Error("暂时无法读取服务响应，请稍后重试"); }
  if (!response.ok) throw Object.assign(new Error(result.message || "请求失败，请稍后重试"), {status: response.status});
  return result;
}
function error(err) { $("error").textContent = err.message; }
async function submit(path, body) {
  const fingerprint = JSON.stringify([path, body]);
  const previous = JSON.parse(sessionStorage.getItem("tdt-pending-request") || "null");
  const key = previous && previous.fingerprint === fingerprint ? previous.key : crypto.randomUUID();
  sessionStorage.setItem("tdt-pending-request", JSON.stringify({fingerprint, key}));
  const result = await api(path, {...body, idempotencyKey: key});
  sessionStorage.removeItem("tdt-pending-request");
  return result;
}
function stop() {
  if (source) source.close(); source = null;
  clearInterval(poll); clearInterval(timer); poll = null; timer = null;
}
async function listReports() {
  const result = await api("/api/reports"); $("reports").replaceChildren();
  for (const row of result.rows) {
    const button = document.createElement("button"); button.textContent = `报表 · 版本 ${row.version} · ${row.updated}`;
    button.onclick = () => showReport(row.reportId, row.version); $("reports").append(button);
  }
  if (!result.rows.length) $("reports").textContent = "还没有报表，提交一个分析问题开始。";
  return result.rows;
}
async function showReport(id, rev, snapshot, refreshCurrent = false) {
  const selection = ++reportSelection;
  reportId = id; version = rev;
  $("report-panel").hidden = false;
  $("version").textContent = `版本 ${rev}`;
  $("screen").href = serviceUrl("/assets/preview.html?" + new URLSearchParams({reportId: id, v: rev, screen: "1"}));
  $("download").href = serviceUrl(`/api/reports/${encodeURIComponent(id)}/download?v=${rev}`);
  const root = $("report-view");
  pendingRefresh?.reject(new Error("已切换报表版本"));
  pendingRefresh = null;
  if (!refreshCurrent) {
    renderedReport?.unmount();
    renderedReport = null;
  }
  const path = `/api/reports/${encodeURIComponent(id)}`;
  const adapters = {
    async choices(datasetId, parameter, search) {
      const params = new URLSearchParams({v: rev, datasetId, parameter, search});
      return (await api(`${path}/filter-choices?${params}`)).rows;
    },
    refresh(changes) {
      if (pendingRefresh) return Promise.reject(new Error("报表正在刷新"));
      return new Promise((resolve, reject) => {
        const pending = {resolve, reject};
        pendingRefresh = pending;
        submit(`${path}/refresh`, {...changes, baseVersion: rev}).then(result => {
          if (selection !== reportSelection) return;
          pending.taskId = result.data.taskId;
          return track(pending.taskId, result.data, {reportId: id, version: rev});
        }).catch(err => { if (pendingRefresh === pending) pendingRefresh = null; reject(err); });
      });
    }
  };
  try {
    const report = snapshot || (await api(`${path}/view?v=${rev}`)).data;
    if (selection !== reportSelection) return;
    if (renderedReport) renderedReport.updateReport(report, adapters);
    else renderedReport = mountReport(root, report, adapters);
  } catch (err) { if (selection === reportSelection) error(err); }
}
function duration(milliseconds) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
}
function resultNote(data) {
  if (!Number.isInteger(data.returnedRows)) return "";
  if (data.truncated) return `已接收 ${data.returnedRows} 行，结果达到限制，不能作为全量统计。`;
  return data.returnedRows === 0 ? "本次查询返回 0 行，报表会保留空结果说明。" : `本次查询返回 ${data.returnedRows} 行。`;
}
const activityStatus = {queued: "等待执行", running: "执行中", succeeded: "已完成", failed: "未完成", cancelled: "已取消"};

function updateActivity(activity) {
  let card = activityCards.get(activity.activityId);
  if (!card) {
    let host = $("task-activities");
    if (activity.parentActivityId) {
      let group = activityGroups.get(activity.parentActivityId);
      if (!group) {
        const details = document.createElement("details"), summary = document.createElement("summary");
        const body = document.createElement("div");
        details.open = true;
        details.append(summary, body); host.append(details);
        group = {summary, body, statuses: new Map()};
        activityGroups.set(activity.parentActivityId, group);
      }
      host = group.body;
    }
    const node = document.createElement("div"), title = document.createElement("span"), state = document.createElement("span");
    node.className = "query-activity";
    node.append(title, state); host.append(node);
    card = {node, title, state}; activityCards.set(activity.activityId, card);
  }
  const text = [activity.attempt > 1 && "第 " + activity.attempt + " 次尝试",
    activityStatus[activity.status] || activity.status,
    Number.isInteger(activity.returnedRows) && activity.returnedRows + " 行",
    activity.truncated && "结果已截断", activity.detail].filter(Boolean).join(" · ");
  if (card.title.textContent !== activity.title) card.title.textContent = activity.title;
  if (card.state.textContent !== text) card.state.textContent = text;
  card.node.dataset.state = activity.status;
  const group = activityGroups.get(activity.parentActivityId);
  if (group && group.statuses.get(activity.activityId) !== activity.status) {
    group.statuses.set(activity.activityId, activity.status);
    const states = [...group.statuses.values()];
    group.summary.textContent = "本批查询 · 已完成 " + states.filter(s => s === "succeeded").length + "/" + states.length;
  }
}

function updateMessage(item) {
  if (!item?.id) return;
  let node = messageItems.get(item.id);
  if (!node) {
    node = document.createElement("p");
    $("task-messages").append(node); messageItems.set(item.id, node);
  }
  const text = (item.role === "user" ? "你：" : "助手：") + item.text;
  if (node.textContent !== text) node.textContent = text;
}
function updateHistory(data) {
  let changed = false;
  for (const item of data.schemaVersion === 2 && data.history ? data.history : [...(data.history || []), data]) {
    if (!item.eventId || history.has(item.eventId)) continue;
    history.set(item.eventId, item); changed = true;
  }
  if (!changed) return;
  const entries = [...history.values()].sort((a, b) => a.eventId - b.eventId);
  for (const item of entries.slice(0, -20)) history.delete(item.eventId);
  const timeline = $("timeline");
  const nearBottom = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 40;
  timeline.replaceChildren();
  for (const item of entries.slice(-20)) {
    const li = document.createElement("li"), time = document.createElement("time"), text = document.createElement("span");
    time.dateTime = new Date(item.phaseStartedAtEpoch * 1000).toISOString();
    time.textContent = item.phaseStartedAt;
    const exploration = ["scope_analysis", "explore", "choose_visuals"].includes(item.phase);
    text.textContent = [item.message, exploration && item.detail, resultNote(item)].filter(Boolean).join(" · ");
    li.append(time, text); timeline.append(li);
  }
  if (nearBottom) timeline.scrollTop = timeline.scrollHeight;
}
function updateClock() {
  if (!current) { $("elapsed").textContent = "正在获取服务端记录的任务时间…"; return; }
  const done = terminal.has(current.status);
  const now = done ? current.phaseStartedAtEpoch * 1000 : Date.now() + clockOffset;
  const total = started ? `提交至今 ${duration(now - started)}（含排队与补充等待）` : "";
  const stage = duration(now - current.phaseStartedAtEpoch * 1000);
  $("elapsed").textContent = done ? `${total} · 状态已保存` : `${total} · ${current.status === "waiting_input" ? "等待补充" : "当前步骤"} ${stage}`;
  $("wait-hint").textContent = "";
  if (!done && current.status !== "waiting_input" && now - current.phaseStartedAtEpoch * 1000 >= 20000) {
    $("wait-hint").textContent = current.cancelRequested || current.phase === "cancelling"
      ? "仍在等待操作停止，收到确认后会更新为已取消。"
      : current.status === "queued" ? "任务尚未开始执行，等待原因更新后会自动显示。"
        : "尚未收到这个步骤的后续进展。完成时间暂时无法确定，你可以继续等待或取消。";
  }
}
function updateConnection() {
  if (current && terminal.has(current.status)) { $("connection").textContent = ""; return; }
  const recentStream = streamConnected && Date.now() - lastHeartbeat < 30000;
  const recentPoll = !pollFailed && lastConfirmed && Date.now() - lastConfirmed < 20000;
  $("connection").textContent = recentStream ? "实时进度已连接" : recentPoll
    ? (current?.status === "waiting_input" ? "等待你的补充，任务状态仍在定期核对" : "实时连接恢复中，正在定期核对任务状态")
    : "暂时无法确认最新状态，正在自动重试。连接中断不会自动取消任务。";
}
async function status(data, id, epoch) {
  if (taskId !== id || generation !== epoch || data.taskId !== id) return;
  if (data.eventId < eventId || current && terminal.has(current.status)) return;
  if (data.schemaVersion === 2) {
    for (const activity of data.activities || []) updateActivity(activity);
    for (const item of data.messages || []) updateMessage(item);
    if (data.type === "activity.updated" || data.type === "message.upserted") {
      if (data.type === "activity.updated") updateActivity(data.activity);
      else updateMessage(data.item);
      eventId = data.eventId;
      return;
    }
    updateMessage(data.conversationMessage);
  }
  updateHistory(data);
  const same = current && data.eventId === eventId;
  eventId = data.eventId || eventId; current = data;
  if (data.createdAt) {
    started = data.createdAtEpoch * 1000;
    if (data.serverTime) clockOffset = data.serverTimeEpoch * 1000 - Date.now();
  }
  if (!same || data.schemaVersion === 2) {
    $("phase").textContent = data.message;
    $("phase-detail").textContent = [data.detail, resultNote(data)].filter(Boolean).join(" ");
  }
  const cancelling = data.cancelRequested || data.phase === "cancelling";
  $("cancel").hidden = terminal.has(data.status); $("cancel").disabled = Boolean(cancelling);
  $("cancel").textContent = cancelling ? "正在停止…" : "取消任务";
  $("activity").dataset.state = terminal.has(data.status) ? data.status : data.status === "waiting_input" ? "paused" : "active";
  $("clarify").hidden = data.status !== "waiting_input";
  if (data.status === "waiting_input") {
    $("clarify-label").textContent = data.clarification || "请补充关键口径";
    if (source) source.close(); source = null; streamConnected = false;
  }
  updateClock(); updateConnection();
  if (terminal.has(data.status)) {
    stop();
    sessionStorage.removeItem("tdt-task-base");
    const refreshCurrent = pendingRefresh?.taskId === id && reportId === data.reportId;
    if (pendingRefresh?.taskId === id) {
      if (data.status === "completed") pendingRefresh.resolve();
      else pendingRefresh.reject(new Error(data.message));
      pendingRefresh = null;
    }
    if (data.status === "completed" && data.reportId) {
      const url = new URL(location.href);
      if (url.searchParams.get("reportId") === data.reportId) {
        url.searchParams.set("v", data.version);
        window.history.replaceState(null, "", url);
      }
      showReport(data.reportId, data.version, data.report, refreshCurrent);
      try { await listReports(); } catch { if (generation === epoch) error(new Error("报表已完成，最近报表列表暂时未能更新")); }
    }
  }
}
async function track(id, initial, base) {
  if (base) sessionStorage.setItem("tdt-task-base", JSON.stringify({...base, taskId: id}));
  else if (sessionStorage.getItem("tdt-task") !== id) sessionStorage.removeItem("tdt-task-base");
  stop(); taskId = id; const epoch = ++generation; sessionStorage.setItem("tdt-task", id);
  current = null; eventId = 0; started = 0; clockOffset = 0; history.clear();
  activityCards.clear(); activityGroups.clear(); messageItems.clear();
  $("task-activities").replaceChildren(); $("task-messages").replaceChildren();
  lastHeartbeat = 0; lastConfirmed = 0; streamConnected = false; pollFailed = false;
  $("timeline").replaceChildren(); $("phase-detail").textContent = ""; $("connection").textContent = "";
  $("phase").textContent = "正在获取任务状态"; $("cancel").hidden = true; $("clarify").hidden = true;
  $("progress-panel").hidden = false; $("error").textContent = ""; $("wait-hint").textContent = "";
  $("activity").dataset.state = "active"; updateClock();
  let checking = false, accessLost = false;
  const check = async () => {
    if (checking || generation !== epoch || accessLost) return;
    checking = true;
    try {
      const result = await api(`/api/report-tasks/${id}?eventVersion=2`);
      if (generation !== epoch) return;
      lastConfirmed = Date.now(); pollFailed = false;
      await status(result.data, id, epoch);
    } catch (err) {
      if (generation !== epoch) return;
      pollFailed = true;
      if ([401, 403, 404].includes(err.status) ||
          (err.status === 500 && err.message === "任务不存在或当前权限不可访问")) {
        accessLost = true; stop(); sessionStorage.removeItem("tdt-task"); $("activity").dataset.state = "paused"; $("cancel").disabled = true;
        $("connection").textContent = "状态追踪已停止，请确认宿主传入的用户身份或任务访问权限。"; error(err);
        return;
      }
    } finally { checking = false; }
    if (generation === epoch) updateConnection();
  };
  const connect = () => {
    if (generation !== epoch || accessLost || current && (terminal.has(current.status) || current.status === "waiting_input")) return;
    if (source) source.close();
    const connection = new EventSource(serviceUrl(`/api/report-tasks/${id}/events?eventVersion=2` + (current ? `&cursor=${eventId}` : "")));
    source = connection; lastHeartbeat = Date.now(); streamConnected = false;
    const valid = () => generation === epoch && source === connection;
    const receive = event => {
      if (!valid()) return;
      lastHeartbeat = Date.now(); streamConnected = true;
      try { status(JSON.parse(event.data).data, id, epoch).catch(error); } catch { error(new Error("进度消息暂时无法读取，正在核对任务状态")); }
    };
    connection.addEventListener("progress", receive); connection.addEventListener("snapshot", receive);
    connection.addEventListener("heartbeat", () => { if (valid()) { lastHeartbeat = Date.now(); streamConnected = true; updateConnection(); } });
    connection.addEventListener("unavailable", () => { if (valid()) { connection.close(); source = null; streamConnected = false; check(); } });
    connection.onopen = () => { if (valid()) { lastHeartbeat = Date.now(); streamConnected = true; updateConnection(); } };
    connection.onerror = () => { if (valid()) { streamConnected = false; updateConnection(); } };
  };
  if (initial?.schemaVersion === 2) { lastConfirmed = Date.now(); await status(initial, id, epoch); }
  else await check();
  if (generation !== epoch || accessLost || current && terminal.has(current.status)) return;
  connect(); poll = setInterval(check, 5000);
  timer = setInterval(() => {
    updateClock(); updateConnection();
    if (Date.now() - lastHeartbeat > 30000) connect();
  }, 1000);
}
function form(id, fn) {
  $(id).addEventListener("submit", async event => {
    event.preventDefault(); const button = event.target.querySelector("button"); const label = button.textContent;
    button.disabled = true; button.textContent = "正在提交…"; $("error").textContent = "";
    try { await fn(event.target); } catch (err) { error(err); } finally { button.disabled = false; button.textContent = label; }
  });
}
async function enter() {
  const result = await api("/api/identity"); $("account").textContent = result.data.userId;
  $("workspace").hidden = false; $("download").hidden = !result.data.canDownload;
  const categories = await api("/api/report-categories");
  for (const row of categories.rows) $("category").add(new Option(row.name, row.categoryId));
  $("category").disabled = $("category").hidden = !categories.rows.length;
  $("new-category").hidden = Boolean(categories.rows.length);
  $("new-category").required = !categories.rows.length;
  const reports = await listReports();
  const previous = sessionStorage.getItem("tdt-task");
  const requested = new URLSearchParams(location.search).get("reportId");
  if (requested) {
    const report = reports.find(row => row.reportId === requested)
      || (await api(`/api/reports/${encodeURIComponent(requested)}/refresh-options`)).data;
    const selected = Number(new URLSearchParams(location.search).get("v"));
    await showReport(requested, Number.isSafeInteger(selected) && selected > 0 ? selected : report.version);
    const base = JSON.parse(sessionStorage.getItem("tdt-task-base") || "null");
    if (previous && base?.taskId === previous && base.reportId === requested &&
        (!(selected > 0) || base.version === version)) await track(previous);
    $("report-panel").scrollIntoView({block: "start"});
    return;
  }
  if (previous) await track(previous);
}
form("ask", async () => {
  if ($("category").disabled) {
    const {data} = await api("/api/report-categories", {name: $("new-category").value.trim()});
    $("category").add(new Option(data.name, data.categoryId));
    $("category").disabled = $("category").hidden = false;
    $("new-category").hidden = true; $("new-category").required = false;
  }
  const result = await submit("/api/report-tasks", {instruction: $("question").value, categoryId: $("category").value});
  await track(result.data.taskId, result.data);
});
form("revise", async () => {
  const base = {reportId, version};
  const result = await submit(`/api/reports/${reportId}/revisions`, {instruction: $("instruction").value, baseVersion: version});
  await track(result.data.taskId, result.data, base);
});
form("clarify", async () => { const result = await api(`/api/report-tasks/${taskId}/answer`, {answer: $("answer").value}); $("answer").value = ""; await track(taskId, result.data); });
$("cancel").onclick = async () => {
  const id = taskId, epoch = generation;
  $("cancel").disabled = true; $("cancel").textContent = "正在发送取消请求…";
  try { await api(`/api/report-tasks/${id}/cancel`, {}); await status((await api(`/api/report-tasks/${id}?eventVersion=2`)).data, id, epoch); }
  catch (err) { if (generation === epoch) { $("cancel").disabled = false; $("cancel").textContent = "取消任务"; error(err); } }
};
window.addEventListener("pagehide", stop);
enter().catch(error);
