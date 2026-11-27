"use strict";

// Only this catalog builds amis schemas. Report values stay in the data scope.
function buildReportView(report, {choices, refresh, screen = false, downloadUrl}) {
  const settings = report.filters;
  const fields = [], inputs = [], formData = {}, data = {};
  const declared = new Map((settings.controls || []).map(control => [control.parameter, control]));
  const shared = new Map();
  for (const group of settings.datasets) {
    for (const [parameter, value] of Object.entries(group.parameters)) {
      const layout = declared.get(parameter);
      if (layout ? layout.widget === "hidden" || layout.datasetId !== group.datasetId : settings.onlyControls) continue;
      const spec = group.fields?.[parameter] || {type: typeof value, required: value != null};
      const bound = group.timeBounds.indexOf(parameter);
      const widget = layout?.widget || (group.choiceParameters.includes(parameter) ? "searchSelect" : "input");
      const label = group.labels[parameter] || parameter;
      const key = JSON.stringify([parameter, label, spec, value, bound, group.timeRange,
        widget, widget === "input" ? null : group.choiceGroups?.[parameter] ?? group.datasetId]);
      if (!layout && shared.has(key)) { shared.get(key).targets.push(group.datasetId); continue; }
      const name = "filter" + fields.length;
      const field = {name, parameter, group, spec, bound, value, targets: layout?.targets || [group.datasetId]};
      shared.set(key, field);
      fields.push(field);
      formData[name] = value;
      const input = {name, label, required: Boolean(spec.required), clearable: !spec.required};
      if (widget !== "input" || spec.type === "boolean") {
        Object.assign(input, {type: "select", multiple: Boolean(spec.multiple), joinValues: false, extractValue: true});
        if (widget === "input") input.options = [{label: "是", value: true}, {label: "否", value: false}];
        else {
          const url = "/report-choices/" + name;
          const hasSelection = Array.isArray(value) ? value.length > 0 : value != null;
          if (widget === "searchSelect") input.autoComplete = url + "?search=${term}";
          if (widget === "select" || hasSelection) input.source = url;
        }
      } else if (spec.multiple) {
        Object.assign(input, {type: "input-tag", joinValues: false, extractValue: true});
      } else if (spec.type === "integer" || spec.type === "number") {
        input.type = "input-number";
        if (spec.type === "integer") input.precision = 0;
      } else if (spec.type === "date") {
        const hasTime = typeof value === "string" && value.length > 10;
        input.type = hasTime ? "input-datetime" : "input-date";
        input.valueFormat = input.displayFormat = hasTime ? "YYYY-MM-DD HH:mm:ss" : "YYYY-MM-DD";
      } else input.type = "input-text";
      inputs.push(input);
    }
  }
  const select = (name, label, pairs, extra = {}) => ({
    type: "select", name, label, clearable: false, options: pairs.map(([value, label]) => ({value, label})), ...extra
  });
  if (!settings.onlyControls && fields.some(field => field.bound >= 0)) {
    const rule = settings.timeRange;
    const units = [["minute", "分钟"], ["hour", "小时"], ["day", "天"], ["week", "周"],
      ["month", "月"], ["quarter", "季度"], ["year", "年"]];
    const rolling = "${rangeMode === 'rolling'}", calendar = "${rangeMode === 'calendar'}";
    Object.assign(formData, {rangeMode: rule?.kind || (rule === "last7Days" ? "rolling" : "keep"),
      count: rule?.count || 7, offset: rule?.offset || 0,
      zone: rule?.timeZone || "", rollingUnit: rule?.kind === "rolling" ? rule.unit : "day",
      calendarUnit: rule?.kind === "calendar" ? rule.unit : "day"});
    for (const [index, field] of fields.entries()) {
      if (field.bound >= 0) inputs[index].disabledOn = field.group.timeRange === "fixed"
        ? "${rangeMode === 'rolling' || rangeMode === 'calendar'}" : "${rangeMode !== 'fixed'}";
    }
    inputs.push(select("rangeMode", "时间范围", [["keep", "沿用当前范围"], ["fixed", "指定起止时间"],
      ["rolling", "过去一段时间"], ["calendar", "自然周期"]]),
      {type: "input-number", name: "count", label: "周期数", min: 1, precision: 0, required: true,
        visibleOn: "${rangeMode === 'rolling' || rangeMode === 'calendar'}"},
      select("rollingUnit", "时间单位", units.slice(0, 4), {visibleOn: rolling}),
      select("calendarUnit", "时间单位", units.slice(2), {visibleOn: calendar}),
      {type: "input-number", name: "offset", label: "周期偏移", min: -1000, max: 0, precision: 0, visibleOn: calendar},
      {type: "input-text", name: "zone", label: "时区", visibleOn: "${rangeMode === 'rolling' || rangeMode === 'calendar'}"});
  }
  if (fields.length && !settings.onlyControls && Object.values(report.datasets).some(d =>
      Object.values(d.columns).some(t => t === "date" || t === "datetime"))) {
    formData.dateFormat = settings.dateFormat;
    inputs.push(select("dateFormat", "日期显示格式", [["original", "原格式"],
      ...["YYYY-MM-DD", "YYYY/MM/DD", "YYYY年MM月DD日"].map(value => [value, value])]));
  }
  Object.assign(data, formData);
  const body = [];
  if (screen) {
    const topic = report.analysis?.goal?.split(/[：:。，,\n]/, 1)[0].trim().replace(/^.*?(?:制作|生成)(?=.{2,30}(?:大屏|看板)$)/, "");
    data.screenTitle = topic && topic.length <= 30 ? topic : "数据分析大屏";
    data.screenVersion = ["第 " + report.version + " 版", report.generatedAt && "数据生成于 " + report.generatedAt]
      .filter(Boolean).join("  ·  ");
    const heading = [
      {type: "plain", name: "screenTitle", className: "screen-title"},
      {type: "plain", name: "screenVersion", className: "screen-version"}
    ];
    if (refresh) heading.push({type: "button", label: "刷新", icon: "fa fa-refresh", actionType: "ajax",
      api: {method: "post", url: "/report-reload"}});
    if (downloadUrl) heading.push({type: "button", label: "导出版本", icon: "fa fa-download", actionType: "url", url: downloadUrl, blank: false});
    body.push({type: "wrapper", className: "screen-heading", body: heading});
  }
  if (fields.length) {
    if (fields.length === 1 && inputs[0].type === "select" && !inputs[0].multiple) inputs[0].submitOnChange = true;
    body.push({type: "form", id: "reportFilters", title: "筛选条件", mode: "inline", body: inputs,
      api: {method: "post", url: "/report-refresh",
        data: Object.fromEntries(Object.keys(formData).map(key => [key, "${" + key + "}"]))},
      actions: [{type: "button", label: "恢复当前值", actionType: "reset"},
        {type: "button", label: "应用筛选", level: "primary",
          onEvent: {click: {actions: [{actionType: "submit", componentId: "reportFilters"}]}}}]});
  }
  if (report.summary) {
    data.summary = report.summary;
    body.push({type: "plain", name: "summary", className: "report-summary"});
  }
  const panels = report.blocks.map((block, index) => {
    const dataset = report.datasets[block.datasetId], labels = report.columnLabels;
    const key = "block" + index;
    const items = [];
    if (!dataset.rows.length) items.push({type: "plain", text: "当前筛选范围内没有数据。"});
    else if (block.kind === "table") {
      const names = block.columns || Object.keys(dataset.columns);
      data[key] = dataset.rows.map(row => {
        const cells = Object.fromEntries(names.map((name, i) => ["c" + i, row[name] ?? "—"]));
        const tone = block.statusColors?.[row[block.statusField]];
        if (["normal", "warning", "danger"].includes(tone)) cells.tone = "tone-" + tone;
        return cells;
      });
      items.push({type: "table", source: "$" + key, columns: names.map((name, i) => ({
        type: "plain", label: labels[name], name: "c" + i,
        ...(screen && ["integer", "number", "decimal"].includes(dataset.columns[name]) ? {align: "right"} : {}),
        ...(name === block.statusField ? {classNameExpr: "${tone}"} : {})
      }))});
    } else if (block.kind === "metric") {
      const value = String(block.value);
      data[key] = block.value == null ? "—" :
        (screen ? value.replace(/^-?\d+/, integer => integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",")) : value) + (screen ? "" : block.unit || "");
      items.push({type: "plain", name: key, className: "report-metric"});
      if (screen && block.unit && block.value != null) {
        data[key + "unit"] = block.unit;
        items.push({type: "plain", name: key + "unit", className: "screen-metric-unit"});
      }
      if (block.note != null) {
        data[key + "note"] = labels[block.noteField] + " " + block.note + (block.noteUnit || "");
        items.push({type: "plain", name: key + "note", className: "report-metric-note"});
      }
    } else {
      if (block.unit) { data[key + "unit"] = "单位 " + block.unit; items.push({type: "plain", name: key + "unit"}); }
      data[key] = {...block.option, textStyle: {...block.option.textStyle, color: screen ? "#c7d9e5" : "#334956"},
        tooltip: {renderMode: "richText", trigger: "item", formatter: item => item.data?.detail ?? String(item.value)}};
      if (screen) {
        const option = data[key];
        option.color = ["#51adff", "#40d9c2", "#f4bb64", "#a79be8", "#74c9dd", "#e68d9e"];
        if (option.dataZoom) option.dataZoom = option.dataZoom.map(zoom => zoom.type !== "slider" ? zoom : {
          ...zoom, backgroundColor: "#101e30", borderColor: "#30465c", fillerColor: "rgba(64,155,225,.22)",
          handleStyle: {color: "#61b8ef"}, moveHandleStyle: {color: "#365875"}, textStyle: {color: "#bfd1dc"}
        });
        Object.assign(option.tooltip, {backgroundColor: "#192f40", borderColor: "#415e70", textStyle: {color: "#dce9f2"}});
        if (option.legend) option.legend = {...option.legend, textStyle: {...option.legend.textStyle, color: "#bed1df"},
          pageTextStyle: {color: "#bed1df"}, pageIconColor: "#62d7c8"};
        if (option.title) option.title = {...option.title, textStyle: {...option.title.textStyle, color: "#e7f2fa"}};
        for (const axis of ["xAxis", "yAxis"]) {
          if (option[axis]) option[axis] = {...option[axis], axisLabel: {...option[axis].axisLabel, color: "#b5cbd9"},
            nameTextStyle: {...option[axis].nameTextStyle, color: "#b5cbd9"}};
        }
        if (option.yAxis?.type === "value" && option.yAxis.name) {
          option.grid = {...option.grid, left: 80};
          option.yAxis.nameGap = 57;
        }
        option.series = option.series.map((series, i) => {
          if (series.type === "pie") return {...series, minShowLabelAngle: 9, label: {...series.label, color: "#d5e6ef"}};
          if (series.type !== "bar" || i > 1) return series;
          const stops = i ? ["#80efda", "#22c9ad"] : ["#71c8ff", "#368df1"];
          return {...series, itemStyle: {...series.itemStyle, color: {type: "linear", x: 0, y: 0,
            x2: block.kind === "horizontalBar" ? 1 : 0, y2: block.kind === "horizontalBar" ? 0 : 1,
            colorStops: stops.map((color, offset) => ({offset, color}))}}};
        });
      }
      items.push({type: "chart", source: "$" + key, height: screen ? 244 : 300});
    }
    if (dataset.truncated) items.push({type: "plain", text: "结果已截断，仅显示限定范围内的数据。"});
    return {type: "panel", title: block.title || (block.kind === "table" ? "明细" : labels[block.y]),
      className: "report-panel span-" + block.width, body: items};
  });
  if (screen) {
    const metrics = [], charts = [], tables = [];
    const primary = report.blocks.find(b => b.seriesField) || report.blocks.find(b => ["line", "area"].includes(b.kind))
      || report.blocks.find(b => ["bar", "horizontalBar"].includes(b.kind));
    let lead;
    panels.forEach((panel, index) => {
      const kind = report.blocks[index].kind;
      if (kind === "metric") metrics.push(panel);
      else if (kind === "table") tables.push({...panel, className: panel.className + " screen-detail"});
      else if (report.blocks[index] === primary) lead = panel;
      else charts.push(panel);
    });
    if (metrics.length) body.push({type: "wrapper", className: "screen-metrics", body: metrics});
    lead ??= charts.shift();
    if (lead) body.push({...lead, className: lead.className + " screen-lead"});
    body.push(...tables);
    if (charts.length) body.push({type: "wrapper", className: "screen-charts", body: charts});
  } else if (panels.length) body.push({type: "wrapper", className: "report-grid", body: panels});
  if (report.analysis) {
    const {goal, queries, displayReason} = report.analysis;
    data.analysisGoal = goal;
    data.analysisReason = displayReason;
    data.analysisQueries = queries.map(q => ({question: q.question, result: q.returnedRows + " 行" +
      (q.truncated ? "（已截断）" : ""), usage: q.usedInReport ? "用于展示" : "用于探索"}));
    body.push({type: "collapse", header: "查看第 " + report.analysis.version + " 版生成时的分析记录", collapsed: true, body: [
      {type: "plain", name: "analysisGoal"},
      {type: "table", source: "$analysisQueries", columns: [{type: "plain", name: "question", label: "验证的问题"},
        {type: "plain", name: "result", label: "查询结果"}, {type: "plain", name: "usage", label: "用途"}]},
      {type: "plain", name: "analysisReason"}
    ]});
  }
  function changes(values) {
    const result = {}, filters = Object.create(null);
    for (const field of fields) {
      if (field.bound >= 0 && ["rolling", "calendar"].includes(values.rangeMode)) continue;
      let value = values[field.name];
      if (field.spec.multiple) {
        value = value ?? [];
        if (!Array.isArray(value)) throw new Error("多选控件须提交数组");
        if (["number", "integer"].includes(field.spec.type)) value = value.map(Number);
      } else if (value == null || value === "") value = null;
      const pinVisibleBound = values.rangeMode === "fixed" && field.bound >= 0 && field.group.timeRange !== "fixed";
      if (!pinVisibleBound && JSON.stringify(value) === JSON.stringify(field.value)) continue;
      for (const id of field.targets) (filters[id] ??= Object.create(null))[field.parameter] = value;
    }
    if (Object.keys(filters).length) result.filters = filters;
    if (values.dateFormat && values.dateFormat !== settings.dateFormat) result.dateFormat = values.dateFormat;
    if (values.rangeMode === "fixed") result.timeRange = "fixed";
    if (["rolling", "calendar"].includes(values.rangeMode)) {
      const calendar = values.rangeMode === "calendar";
      result.timeRange = {kind: values.rangeMode, unit: calendar ? values.calendarUnit : values.rollingUnit, count: Number(values.count)};
      if (calendar) result.timeRange.offset = Number(values.offset);
      if (values.zone?.trim()) result.timeRange.timeZone = values.zone.trim();
    }
    return result;
  }
  async function fetcher(api) {
    const url = new URL(api.url, location.href);
    try {
      let payload = {};
      if (url.pathname === "/report-reload" && api.method.toLowerCase() === "post") await refresh({});
      else if (url.pathname === "/report-refresh" && api.method.toLowerCase() === "post") await refresh(changes(api.data));
      else {
        const field = fields.find(entry => url.pathname === "/report-choices/" + entry.name);
        if (!field) throw new Error("未知的报表数据源");
        payload.options = await choices(field.group.datasetId, field.parameter, url.searchParams.get("search") || "");
      }
      return {status: 200, data: {status: 0, msg: "", data: payload}};
    } catch (error) {
      return {status: 200, data: {status: 1, msg: error.message || "报表请求失败", data: null}};
    }
  }
  const schema = {type: "page", className: screen ? ":AMISCSSWrapper screen-dashboard" : "", body};
  return {schema, data, fetcher};
}

function mountReport(root, report, options) {
  let view = buildReportView(report, options);
  const env = {fetcher: api => view.fetcher(api)};
  if (options.screen) {
    env.getModalContainer = () => {
      const host = typeof root === "string" ? document.querySelector(root) : root;
      return host.querySelector(".screen-dashboard") || host;
    };
  }
  const instance = amisRequire("amis/embed").embed(root, view.schema, {data: view.data}, env);
  instance.updateReport = (nextReport, nextOptions = options) => {
    view = buildReportView(nextReport, nextOptions);
    options = nextOptions;
    instance.updateSchema(view.schema, {data: view.data});
  };
  return instance;
}
