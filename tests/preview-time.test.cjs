const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("大屏首次打开和跨日按相对规则查数，固定起止后停止跨日查询", async () => {
  const rule = {kind: "rolling", count: 3, unit: "day"};
  const snapshot = mode => ({version: 2, filters: {datasets: [
    {datasetId: "a", timeRange: mode, timeBounds: ["lo", "hi"]}
  ]}});
  const requests = [], node = {setAttribute() {}, removeAttribute() {}};
  let timer, controls, updates = 0;
  const context = {
    URLSearchParams, structuredClone, location: {search: "?reportId=r&screen=1&v=2"},
    document: {getElementById: () => node, body: {classList: {add() {}}}},
    setTimeout(fn) { timer = fn; return 1; }, clearTimeout() { timer = undefined; },
    fetch: async (url, options) => {
      let data = url.includes("identity") ? {} : snapshot(rule);
      if (options?.method === "POST") {
        const body = JSON.parse(options.body);
        requests.push(body);
        data = body.timeRange === "fixed" ? snapshot("fixed") : {...snapshot(rule), nextDayRefreshSeconds: 60};
      }
      return {ok: true, json: async () => ({data})};
    },
    mountReport(root, report, adapters) {
      assert.equal(report.nextDayRefreshSeconds, 60);
      controls = adapters;
      return {updateReport() { updates++; }};
    }
  };
  await vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../web/preview.mjs"), "utf8"), context);
  assert.deepEqual(requests, [{baseVersion: 2}]);
  await controls.refresh({filters: {a: {port: "东港"}}});
  await timer();
  assert.deepEqual(requests.at(-1), {baseVersion: 2, filters: {a: {port: "东港"}}});
  await controls.refresh({timeRange: "fixed", filters: {a: {lo: "2026-11-01", hi: "2026-11-04"}}});
  assert.equal(updates, 3);
  assert.equal(timer, undefined);
});
