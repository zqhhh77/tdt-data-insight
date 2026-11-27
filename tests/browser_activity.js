// 在本机工作台上用 Playwright 执行。独立浏览器上下文仅回放受控任务事件。
async (page) => {
  const context = await page.context().browser().newContext();
  const tab = await context.newPage();
  const assert = (ok, text) => { if (!ok) throw new Error(text); };
  const root = "http://127.0.0.1:8000";
  const task = {schemaVersion: 2, taskId: "activity-test", sessionId: "session", status: "running",
    phase: "explore", phaseStartedAtEpoch: 100, phaseStartedAt: "00:01:40", message: "并行查询", history: []};
  const card = id => ({activityId: id, parentActivityId: "batch", kind: "query", title: "同名维度", status: "running", attempt: 1});
  const [a, b] = [card("a"), card("b")];
  let snapshot = {...task, eventId: 5, activities: [a, b], messages: []};
  const event = async (id, payload) => tab.evaluate(data => window.pushEvent(data),
    {taskId: task.taskId, schemaVersion: 2, eventId: id, ...payload});
  try {
    await tab.clock.install();
    await tab.addInitScript(() => {
      sessionStorage.setItem("tdt-task", "activity-test");
      window.EventSource = class {
        addEventListener(name, fn) {
          if (name === "progress") window.pushEvent = data => fn({data: JSON.stringify({code: 200, message: "状态更新", data})});
        }
        close() {}
      };
    });
    await tab.route("**/api/**", async route => {
      const path = new URL(route.request().url()).pathname;
      const body = {code: 200, message: "查询成功"};
      if (path === "/api/identity") body.data = {userId: "tester", canDownload: false};
      else if (path === "/api/report-tasks/activity-test") body.data = snapshot;
      else body.rows = [];
      await route.fulfill({json: body});
    });
    await tab.goto(root);
    await tab.waitForFunction(() => typeof window.pushEvent === "function");
    const cards = tab.locator(".query-activity");
    assert(await cards.count() === 2, "同名活动各有一张卡");
    await tab.evaluate(() => { window.firstCard = document.querySelector(".query-activity"); });
    const done = {...b, status: "succeeded", returnedRows: 6};
    await event(7, {type: "activity.updated", activity: done});
    await event(7, {type: "activity.updated", activity: done});
    const poll = tab.waitForResponse(r => r.url().includes("activity-test?eventVersion=2"));
    await tab.clock.runFor(5100);
    await (await poll).finished();
    assert((await cards.nth(1).innerText()).includes("6 行"), "迟到快照不能覆盖完成结果");
    await event(8, {type: "activity.updated", activity: {...a, status: "failed"}});
    await event(9, {type: "activity.updated", activity: {...a, attempt: 2}});
    assert(await tab.evaluate(() => window.firstCard === document.querySelector(".query-activity")), "重试保留原 DOM");
    assert((await cards.first().innerText()).includes("第 2 次尝试"), "同卡显示重试");
    const question = {id: "q", role: "assistant", kind: "clarification", text: "请选择统计口径"};
    await event(10, {type: "message.upserted", item: question});
    snapshot = {...snapshot, eventId: 11, status: "waiting_input", clarification: question.text,
      activities: [{...a, attempt: 2, status: "succeeded"}, done], messages: [question]};
    await event(11, {...task, type: "task.updated", status: "waiting_input", clarification: question.text});
    await tab.reload();
    await tab.locator("#clarify").waitFor({state: "visible"});
    assert(await tab.locator("#task-messages p").count() === 1 && await cards.count() === 2,
      "刷新后恢复两项活动和一条追问");
    return {passed: ["同名活动", "重复事件", "过期轮询", "同卡重试", "刷新恢复追问"]};
  } finally { await context.close(); }
}
