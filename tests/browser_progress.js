// Serve web/ on 127.0.0.1:18083, then run with Playwright browser_run_code's filename argument.
// APIs and EventSource are simulated; no database or model is used.
async (page) => {
  const assert = {
    ok(value, message = "Expected truthy value") { if (!value) throw new Error(message); },
    equal(actual, expected, message = "Values differ") { if (actual !== expected) throw new Error(`${message}: ${actual} !== ${expected}`); },
    match(actual, pattern) { if (!pattern.test(actual)) throw new Error(`Missing ${pattern}: ${actual}`); },
    doesNotMatch(actual, pattern) { if (pattern.test(actual)) throw new Error(`Unexpected ${pattern}: ${actual}`); },
  };
  const root = "http://127.0.0.1:18083";
  await page.unrouteAll();
  await page.clock.install();
  await page.addInitScript(() => {
    window.testStreams = [];
    window.EventSource = class {
      constructor(url) {
        this.url = url; this.listeners = {}; this.closed = false;
        window.testStreams.push(this);
        queueMicrotask(() => this.onopen?.());
      }
      addEventListener(name, fn) { this.listeners[name] = fn; }
      close() { this.closed = true; }
      emit(name, data) { if (!this.closed) this.listeners[name]?.({data: JSON.stringify({code: 200, message: "状态更新", data})}); }
    };
  });
  let state, records = [], seq = 0, taskNumber = 0, reads = 0, failedReads = false, forbidden = false;
  const labels = {queued: "已受理，正在排队", prepare: "已开始处理任务", analysis: "正在分析需求", metadata: "正在读取可用的数据结构", planning: "正在准备查询方案", validate: "正在检查查询范围与权限", plan: "正在检查查询开销", query: "正在查询数据", reading: "正在读取查询结果", check: "查询结果已返回", layout: "正在整理报表展示方案", waiting_input: "请补充关键口径", cancelling: "已请求取消，正在停止任务", cancelled: "任务已取消", render: "正在生成图表", publish: "正在保存报表版本", completed: "报表已完成"};
  const transition = (phase, status = "running", extra = {}) => {
    const epoch = state?.serverTimeEpoch || Date.now() / 1000;
    const item = {taskId: `task-${taskNumber}`, eventId: ++seq, phase, status, message: labels[phase], detail: "此状态由实际步骤触发。", phaseStartedAt: new Date(epoch * 1000).toISOString(), phaseStartedAtEpoch: epoch, ...extra};
    records.push(item);
    state = {...state, ...item, history: records.slice(-20)};
    return item;
  };
  const send = async (phase, status, extra) => {
    state.serverTimeEpoch = await page.evaluate(() => Date.now() / 1000);
    const item = transition(phase, status, extra);
    await page.evaluate(item => window.testStreams.at(-1).emit("progress", item), item);
    return item;
  };
  const envelope = data => ({code: 200, message: "操作成功", data});
  await page.route(`${root}/**`, async route => {
    const url = new URL(route.request().url()), method = route.request().method();
    let body;
    if (url.pathname === "/") return route.continue();
    if (url.pathname.startsWith("/assets/")) return route.fulfill({response: await route.fetch({url: root + url.pathname.replace("/assets/", "/")})});
    if (url.pathname === "/api/identity") body = envelope({userId: "测试用户", canDownload: true});
    else if (url.pathname === "/api/report-categories") body = {code: 200, message: "查询成功", rows: [{name: "测试", categoryId: "c".repeat(32)}]};
    else if (url.pathname.endsWith("/view")) {
      const version = Number(url.searchParams.get("v"));
      const port = version === 1 ? "东港" : "西港";
      body = envelope({schemaVersion: 1, reportId: "demo", version, blocks: [], datasets: {},
        filters: {timeRange: "fixed", datasets: ["detail", "summary"].map(id => ({
          datasetId: id + version, labels: {port: "港区"}, parameters: {port}, timeBounds: [], choiceParameters: []
        }))}});
    }
    else if (url.pathname === "/api/reports") body = {code: 200, message: "查询成功", rows: []};
    else if (url.pathname === "/api/report-tasks" && method === "POST") {
      taskNumber++; records = []; state = {createdAt: new Date().toISOString(), serverTime: new Date().toISOString(), createdAtEpoch: Date.now() / 1000, serverTimeEpoch: Date.now() / 1000, cancelRequested: false};
      transition("queued", "queued"); body = envelope(state);
    } else if (url.pathname.endsWith("/refresh")) {
      const request = route.request().postDataJSON();
      assert.equal(request.baseVersion, 1);
      assert.equal(request.filters.detail1.port, "西港");
      assert.equal(request.filters.summary1.port, "西港");
      taskNumber++; records = [];
      transition("queued", "queued"); body = envelope(state);
    } else if (url.pathname.endsWith("/cancel")) {
      transition("cancelling", "running", {cancelRequested: true}); body = envelope(state);
    } else if (url.pathname.endsWith("/answer")) {
      transition("queued", "queued", {cancelRequested: false, clarification: null}); body = envelope(state);
    } else if (url.pathname.startsWith("/api/report-tasks/")) {
      reads++;
      if (failedReads || forbidden) return route.fulfill({status: forbidden ? 500 : 503, json: {code: forbidden ? 500 : 503, message: forbidden ? "任务不存在或当前权限不可访问" : "测试服务暂不可用", data: null}});
      state.serverTimeEpoch = await page.evaluate(() => Date.now() / 1000);
      body = envelope(state);
    } else if (url.pathname.startsWith("/reports/")) return route.fulfill({contentType: "text/html", body: "<p>测试报表</p>"});
    else return route.fulfill({status: 404, body: "missing"});
    return route.fulfill({json: body});
  });
  await page.goto(root);
  await page.evaluate(() => sessionStorage.clear());
  await page.reload();
  await page.locator("#workspace").waitFor({state: "visible"});
  await page.locator("#question").fill("统计地区完成率");
  await page.locator("#ask button").click();
  await page.waitForFunction(() => document.querySelector("#phase").textContent === "已受理，正在排队");
  assert.equal(await page.locator("#timeline li").count(), 1);
  await send("queued", "queued", {queueReason: "capacity", message: "等待可用的处理名额", detail: "当前运行任务数已达到全局并发上限。"});
  assert.equal(await page.locator("#phase").innerText(), "等待可用的处理名额");
  await send("queued", "queued", {queueReason: "ready", message: "已受理，等待执行服务领取", detail: "任务已保存，执行服务尚未领取。"});
  assert.equal(await page.locator("#phase-detail").innerText(), "任务已保存，执行服务尚未领取。");
  for (const phase of ["prepare", "analysis", "metadata", "planning", "validate", "plan", "query"]) await send(phase);
  const old = await send("reading");
  await send("check", "running", {returnedRows: 6, truncated: false});
  await send("layout");
  assert.match(await page.locator("#timeline").innerText(), /本次查询返回 6 行/);
  const count = await page.locator("#timeline li").count();
  await page.evaluate(item => window.testStreams.at(-1).emit("progress", item), old);
  assert.equal(await page.locator("#phase").innerText(), labels.layout);
  assert.equal(await page.locator("#timeline li").count(), count);

  failedReads = true;
  await page.evaluate(() => window.testStreams.at(-1).onerror());
  await page.clock.runFor(5100);
  await page.waitForFunction(() => document.querySelector("#connection").textContent.includes("暂时无法确认"));
  const failedCount = reads;
  failedReads = false;
  await page.clock.runFor(5100);
  await page.waitForFunction(() => document.querySelector("#connection").textContent.includes("定期核对"));
  assert.ok(reads > failedCount, "Polling must recover after a transient failure");
  await page.clock.runFor(21000);
  assert.match(await page.locator("#wait-hint").innerText(), /尚未收到这个步骤的后续进展/);
  const cursor = new URL(await page.evaluate(() => window.testStreams.at(-1).url), root).searchParams.get("cursor");
  assert.equal(Number(cursor), state.eventId);

  await send("waiting_input", "waiting_input", {clarification: "请明确时间范围"});
  assert.equal(await page.locator("#clarify").isVisible(), true);
  assert.equal(await page.locator("#cancel").isVisible(), true);
  assert.doesNotMatch(await page.locator("#elapsed").innerText(), /任务已结束/);
  const waitingReads = reads;
  await page.clock.runFor(5100);
  await page.waitForFunction(() => document.querySelector("#connection").textContent.includes("等待你的补充"));
  assert.ok(reads > waitingReads, "Clarification still polls for expiry/cancellation");
  await page.locator("#answer").fill("本年度");
  await page.locator("#clarify button").click();
  await page.waitForFunction(() => document.querySelector("#phase").textContent === "已受理，正在排队");
  assert.ok(await page.locator("#timeline li").count() > 1, "Resume preserves history");
  await send("analysis");
  await page.locator("#cancel").click();
  await page.waitForFunction(() => document.querySelector("#cancel").textContent === "正在停止…");
  assert.equal(await page.locator("#cancel").isDisabled(), true);
  assert.match(await page.locator("#elapsed").innerText(), /当前步骤/);
  await send("cancelled", "cancelled", {cancelRequested: true});
  assert.equal(await page.locator("#cancel").isVisible(), false);
  const ended = await page.locator("#elapsed").innerText();
  await page.clock.runFor(10000);
  assert.equal(await page.locator("#elapsed").innerText(), ended);

  await page.locator("#ask button").click();
  await page.waitForFunction(() => document.querySelector("#phase").textContent === "已受理，正在排队");
  for (let i = 0; i < 22; i++) await send(i % 2 ? "planning" : "analysis");
  assert.equal(await page.locator("#timeline li").count(), 20);
  await send("render"); await send("publish");
  await send("completed", "completed", {reportId: "demo", version: 1});
  await page.locator('#report-view input[type="text"]').waitFor();
  await page.reload();
  await page.waitForFunction(() => document.querySelector("#phase").textContent === "报表已完成");
  assert.equal(await page.locator("#timeline li").count(), 20);
  await page.setViewportSize({width: 390, height: 844});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth), false);

  await page.locator('#report-view input[type="text"]').fill("西港");
  await page.getByRole("button", {name: "应用筛选"}).click();
  await page.waitForFunction(() => document.querySelector("#phase").textContent.includes("排队"));
  assert.equal(await page.locator("#version").innerText(), "版本 1");
  await send("completed", "completed", {reportId: "demo", version: 2});
  await page.waitForFunction(() => document.querySelector('#report-view input[type="text"]')?.value === "西港");
  assert.equal(await page.locator("#version").innerText(), "版本 2");
  assert.equal(new URL(await page.locator("#download").getAttribute("href")).pathname, "/api/reports/demo/download");

  forbidden = true;
  await page.reload();
  await page.waitForFunction(() => document.querySelector("#connection").textContent.includes("状态追踪已停止"));
  const forbiddenReads = reads;
  await page.clock.runFor(31000);
  assert.equal(reads, forbiddenReads, "Permission failures stop tracking");
  return {passed: ["actual events", "rows", "stale event ordering", "transient polling recovery", "cursor reconnect", "long wait", "clarification/resume", "cancel acknowledgement", "terminal timer", "bounded history", "reload recovery", "mobile layout", "permission stop"]};
}
