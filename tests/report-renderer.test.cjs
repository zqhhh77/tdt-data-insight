const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function loadRenderer() {
  const ctx = vm.createContext({URL, location: {href: "https://example.test/"},
    amisRequire: () => ({embed: (root, schema, props, env) => ({schema, props, env,
      updateSchema(schema, props) { Object.assign(this, {schema, props}); }
    })})});
  vm.runInContext(readFileSync(require.resolve("../web/report-renderer.js"), "utf8"), ctx);
  return ctx.mountReport;
}

test("screen features a comparison chart, separates metric units and shows detail tables", () => {
  const mount = loadRenderer();
  const dataset = {columns: {n: "integer"}, rows: [{n: 1024}]};
  const table = {kind: "table", title: "明细", datasetId: "d"};
  const report = {version: 1, datasets: {d: dataset}, columnLabels: {n: "数量"}, filters: {datasets: []},
    blocks: [table, {kind: "bar", datasetId: "d", y: "n", option: {series: []}},
      {kind: "metric", y: "n", datasetId: "d", value: "1024.00", unit: "处"},
      {kind: "bar", y: "n", datasetId: "d", seriesField: "group", title: "分组对比", option: {series: []}}]};
  const screenPage = {};
  const host = {querySelector: selector => selector === ".screen-dashboard" ? screenPage : null};
  const {schema, props, env} = mount(host, report, {screen: true});
  assert.equal(schema.className, ":AMISCSSWrapper screen-dashboard");
  assert.equal(env.getModalContainer(), screenPage);
  assert.deepEqual(Array.from(schema.body.slice(0, 2), s => s.className), ["screen-heading", "screen-metrics"]);
  assert.equal(schema.body[2].title, "分组对比");
  assert.match(schema.body[2].className, /screen-lead/);
  assert.equal(schema.body.at(-1).className, "screen-charts");
  assert.equal(props.data.block2, "1,024.00");
  assert.equal(props.data.block2unit, "处");
  assert.equal(schema.body[3].body[0].type, "table");
  assert.equal(mount(null, {...report, blocks: [table]}, {screen: true}).schema.body.at(-1).body[0].type, "table");
  const normalReport = mount(host, report, {});
  assert.equal(normalReport.env.getModalContainer, undefined);
  const normal = normalReport.schema.body[0];
  assert.equal(normal.className, "report-grid");
  assert.equal(normal.body[0].title, table.title);
});

test("no filter row when there are no visible parameters, even with a date column", () => {
  const mountReport = loadRenderer();
  const group = {datasetId: "detail", parameters: {port: null}};
  for (const filters of [{datasets: []}, {datasets: [group], onlyControls: true},
    {datasets: [group], controls: [{datasetId: "detail", parameter: "port", widget: "hidden"}]}]) {
    const report = {filters, datasets: {detail: {columns: {day: "date"}}}, blocks: [], summary: "港区概况"};
    const {schema, props} = mountReport(null, report, {});
    assert.deepEqual(Array.from(schema.body, item => item.name), ["summary"]);
    assert.equal(props.data.summary, report.summary);
  }
});

test("refresh updates the mounted view and uses the latest applied filters and dataset IDs", async () => {
  function report(datasetId, port, rows) {
    return {datasets: {[datasetId]: {columns: {port: "string"}, rows}}, columnLabels: {port: "Port"},
      blocks: [{kind: "table", datasetId}],
      filters: {datasets: [{datasetId, parameters: {port}, labels: {}, choiceParameters: ["port"], timeBounds: []}]}};
  }
  const view = loadRenderer()(null, report("old", null, []), {});
  const fetcher = view.env.fetcher;
  assert.match(view.schema.body[1].body[0].body[0].text, /没有数据/);
  let submitted;
  view.updateReport(report("new", "东港", [{port: "东港"}]), {
    refresh: changes => { submitted = JSON.parse(JSON.stringify(changes)); },
    choices: async id => [{label: id, value: 1}]
  });
  assert.equal(view.schema.body[1].body[0].body[0].type, "table");
  assert.equal(view.props.data.block0[0].c0, "东港");
  assert.equal((await fetcher({method: "get", url: "/report-choices/filter0"})).data.data.options[0].label, "new");
  await fetcher({method: "post", url: "/report-refresh", data: {filter0: null}});
  assert.deepEqual(submitted, {filters: {new: {port: null}}});
});

test("amis controls preserve shared, typed filters and resolve the correct dropdown query", async () => {
  const parameters = {ports: [1], start: "2026-11-01", end: "2026-11-30 00:00:00", minimum: null, keyword: null};
  const group = {datasetId: "detail", parameters, labels: {ports: "港区", start: "开始日期", end: "结束时间",
    minimum: "最低数量", keyword: "名称"}, choiceParameters: ["ports"], timeBounds: ["start", "end"], timeRange: "fixed",
    fields: {ports: {multiple: true, type: "integer"}, start: {type: "date"}, end: {type: "date"},
      minimum: {type: "integer"}, keyword: {type: "string"}}};
  const report = {datasets: {}, blocks: [], filters: {dateFormat: "original", timeRange: "fixed", datasets: [
    group, {...group, datasetId: "summary", parameters: {ports: [1]}, timeBounds: []}],
    controls: [{parameter: "ports", datasetId: "detail", targets: ["detail", "summary"], widget: "searchSelect"}]}};
  let submitted, requested;
  const {schema, props, env} = loadRenderer()(null, report, {
    choices: async (...args) => { requested = args; return [{label: "东港", value: 2}]; },
    refresh: async changes => { submitted = JSON.parse(JSON.stringify(changes)); }
  });
  const form = schema.body[0];
  assert.equal(form.type, "form");
  assert.deepEqual(Array.from(form.body.slice(0, 5), f => f.type),
    ["select", "input-date", "input-datetime", "input-number", "input-text"]);
  const dropdown = form.body[0];
  assert.equal(dropdown.multiple, true);
  assert.equal(dropdown.joinValues, false);
  assert.equal(dropdown.extractValue, true);
  assert.equal(form.actions.at(-1).onEvent.click.actions[0].actionType, "submit");
  const options = await env.fetcher({method: "get", url: dropdown.autoComplete.replace("${term}", "东")});
  assert.deepEqual(requested, ["detail", "ports", "东"]);
  assert.equal(options.data.data.options[0].value, 2);
  await env.fetcher({method: "post", url: form.api.url, data: {...props.data, filter0: [2, 3], filter3: 0}});
  assert.deepEqual(submitted.filters, {detail: {ports: [2, 3], minimum: 0}, summary: {ports: [2, 3]}});
  await env.fetcher({method: "post", url: form.api.url, data: {...props.data, filter0: [],
    rangeMode: "calendar", count: 1, calendarUnit: "month", offset: -1}});
  assert.deepEqual(submitted.timeRange, {kind: "calendar", count: 1, unit: "month", offset: -1});
  assert.deepEqual(submitted.filters, {detail: {ports: []}, summary: {ports: []}});

  const rule = {kind: "rolling", unit: "day", count: 3};
  group.timeRange = report.filters.timeRange = rule;
  const live = loadRenderer()(null, report, {refresh: async value => { submitted = JSON.parse(JSON.stringify(value)); }});
  assert.equal(live.props.data.rangeMode, "rolling");
  await live.env.fetcher({method: "post", url: form.api.url, data: {...live.props.data, rangeMode: "fixed"}});
  assert.deepEqual(submitted, {filters: {detail: {start: parameters.start, end: parameters.end}}, timeRange: "fixed"});
});
