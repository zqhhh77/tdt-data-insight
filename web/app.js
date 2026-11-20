"use strict";
const $ = id => document.getElementById(id);
let taskId = null, reportId = null, version = null, source = null, poll = null, timer = null, generation = 0;
let current = null, eventId = 0, started = 0, clockOffset = 0, lastHeartbeat = 0, lastConfirmed = 0;
let streamConnected = false, pollFailed = false;
const history = new Map();
let refreshOptions = null, reportSelection = 0;
let reportPort, frameRefresh;
const terminal = new Set(["completed", "failed", "cancelled"]);

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, {method: body === undefined ? "GET" : "POST", credentials: "same-origin", signal: AbortSignal.timeout(15000), headers: {"Content-Type": "application/json"}, body: body === undefined ? undefined : JSON.stringify(body)});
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
async function showReport(id, rev) {
  const selection = ++reportSelection;
  reportId = id; version = rev; $("report-panel").hidden = false; $("version").textContent = `版本 ${rev}`;
  reportPort?.close();
  frameRefresh = null;
  $("refresh-form").hidden = false;
  $("preview").onload = () => {
    if (selection !== reportSelection) return;
    const channel = new MessageChannel();
    reportPort = channel.port1;
    reportPort.onmessage = async ({data}) => {
      if (selection !== reportSelection || !data) return;
      if (data.type === "ready") { $("refresh-form").hidden = true; return; }
      try {
        if (data.type === "choices") {
          const params = new URLSearchParams({v: rev, datasetId: data.datasetId, parameter: data.parameter, search: data.search});
          const result = await api(`/api/reports/${encodeURIComponent(id)}/filter-choices?${params}`);
          channel.port1.postMessage({type: "choicesResult", requestId: data.requestId, rows: result.rows});
        } else if (data.type === "refresh" && !frameRefresh) {
          frameRefresh = {requestId: data.requestId};
          const {filters, timeRange, dateFormat} = data.changes;
          const result = await submit(`/api/reports/${encodeURIComponent(id)}/refresh`, {baseVersion: rev, filters, timeRange, dateFormat});
          if (selection !== reportSelection) return;
          frameRefresh.taskId = result.data.taskId;
          await track(result.data.taskId, result.data);
        }
      } catch (err) {
        if (selection === reportSelection && data.type === "refresh") frameRefresh = null;
        channel.port1.postMessage({type: "error", requestId: data.requestId, message: err.message});
      }
    };
    $("preview").contentWindow.postMessage({type: "tdt.report.connect.v1", reportId: id, version: rev}, "*", [channel.port2]);
  };
  $("preview").src = `/reports/${encodeURIComponent(id)}?v=${rev}`;
  $("download").href = `/api/reports/${encodeURIComponent(id)}/download?v=${rev}`;
  refreshOptions = null;
  $("filters").replaceChildren();
  $("refresh").disabled = true;
  try {
    const result = await api(`/api/reports/${encodeURIComponent(id)}/refresh-options?v=${rev}`);
    if (selection !== reportSelection) return;
    drawFilters(result.data);
    refreshOptions = result.data;
    $("refresh").disabled = false;
  } catch (err) {
    if (selection === reportSelection) error(err);
  }
}
function addControl(text, element) {
  const label = document.createElement("label");
  label.append(text, element);
  $("filters").append(label);
}
function drawFilters(options) {
  const shared = new Map();
  for (const dataset of options.datasets) {
    for (const [name, original] of Object.entries(dataset.parameters)) {
      const title = dataset.labels?.[name];
      const bound = dataset.timeBounds.indexOf(name);
      // Only explicitly labelled conditions with the same initial value and time role are shared.
      const uniqueLabel = title && Object.values(dataset.labels).filter(label => label === title).length === 1;
      const key = JSON.stringify(uniqueLabel ? [title, original, bound] : [dataset.datasetId, name]);
      let field = shared.get(key);
      if (!field) {
        const input = document.createElement(typeof original === "boolean" ? "select" : "input");
        if (typeof original === "boolean") {
          input.add(new Option("是", "true"));
          input.add(new Option("否", "false"));
        }
        if (typeof original === "number") { input.type = "number"; input.step = "any"; input.required = true; }
        input.value = String(original);
        field = {input, original, bound, bindings: []};
        shared.set(key, field);
        addControl(title || name, input);
      }
      field.bindings.push([dataset.datasetId, name]);
    }
  }
  options.fields = [...shared.values()];
  if (options.fields.some(field => field.bound >= 0)) {
    const mode = document.createElement("select");
    mode.add(new Option("固定时间", "fixed")); mode.add(new Option("近七天", "last7Days"));
    mode.value = options.timeRange;
    const toggle = () => {
      for (const field of options.fields) field.input.disabled = field.bound >= 0 && mode.value === "last7Days";
    };
    toggle(); mode.onchange = toggle; options.mode = mode;
    addControl("时间范围", mode);
  }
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
function updateHistory(data) {
  let changed = false;
  for (const item of [...(data.history || []), data]) {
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
    text.textContent = [item.message, resultNote(item)].filter(Boolean).join(" · ");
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
  updateHistory(data);
  if (data.eventId < eventId || current && terminal.has(current.status)) return;
  const same = current && data.eventId === eventId;
  eventId = data.eventId || eventId; current = {...current, ...data};
  if (data.createdAt) {
    started = data.createdAtEpoch * 1000;
    if (data.serverTime) clockOffset = data.serverTimeEpoch * 1000 - Date.now();
  }
  if (!same) {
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
    if (frameRefresh?.taskId === id && data.status !== "completed") {
      reportPort.postMessage({type: "error", requestId: frameRefresh.requestId, message: data.message});
      frameRefresh = null;
    }
    if (data.status === "completed" && data.reportId) {
      showReport(data.reportId, data.version);
      try { await listReports(); } catch { if (generation === epoch) error(new Error("报表已完成，最近报表列表暂时未能更新")); }
    }
  }
}
async function track(id, initial) {
  stop(); taskId = id; const epoch = ++generation; sessionStorage.setItem("tdt-task", id);
  current = null; eventId = 0; started = 0; clockOffset = 0; history.clear();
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
      const result = await api(`/api/report-tasks/${id}`);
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
    const connection = new EventSource(`/api/report-tasks/${id}/events?cursor=${eventId}`);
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
  if (initial) { lastConfirmed = Date.now(); await status(initial, id, epoch); }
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
  const requested = new URLSearchParams(location.search).get("reportId");
  if (requested) {
    const report = reports.find(row => row.reportId === requested)
      || (await api(`/api/reports/${encodeURIComponent(requested)}/refresh-options`)).data;
    await showReport(requested, report.version);
    $("report-panel").scrollIntoView({block: "start"});
    return;
  }
  const previous = sessionStorage.getItem("tdt-task"); if (previous) await track(previous);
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
form("revise", async () => { const result = await submit(`/api/reports/${reportId}/revisions`, {instruction: $("instruction").value, baseVersion: version}); await track(result.data.taskId, result.data); });
form("clarify", async () => { const result = await api(`/api/report-tasks/${taskId}/answer`, {answer: $("answer").value}); $("answer").value = ""; await track(taskId, result.data); });
form("refresh-form", async () => {
  if (refreshOptions?.version !== version) throw new Error("请重新打开报表后刷新");
  const payload = {baseVersion: version, filters: Object.create(null)};
  for (const {input, original, bindings} of refreshOptions.fields) {
    if (input.disabled || input.value === String(original)) continue;
    const value = typeof original === "boolean" ? input.value === "true" :
      typeof original === "number" ? input.valueAsNumber : input.value;
    for (const [id, name] of bindings) (payload.filters[id] ??= Object.create(null))[name] = value;
  }
  if (refreshOptions.mode) payload.timeRange = refreshOptions.mode.value;
  const result = await submit(`/api/reports/${reportId}/refresh`, payload);
  await track(result.data.taskId, result.data);
});
$("cancel").onclick = async () => {
  const id = taskId, epoch = generation;
  $("cancel").disabled = true; $("cancel").textContent = "正在发送取消请求…";
  try { const result = await api(`/api/report-tasks/${id}/cancel`, {}); await status(result.data, id, epoch); }
  catch (err) { if (generation === epoch) { $("cancel").disabled = false; $("cancel").textContent = "取消任务"; error(err); } }
};
window.addEventListener("pagehide", stop);
enter().catch(error);
