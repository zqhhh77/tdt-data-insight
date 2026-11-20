(() => {
  "use strict";
  const form = document.getElementById("report-filters");
  if (!form || window.parent === window) return;
  const settings = JSON.parse(form.dataset.options);
  const reportId = form.dataset.report, version = Number(form.dataset.version);
  const fields = form.querySelector("fieldset"), status = form.querySelector("output");
  const clear = form.querySelector(".filter-clear"), state = form.querySelector(".filter-state");
  const bindings = new Map(), pendingChoices = new Map();
  let port, serial = 0, refreshId, mode, count, unit, offset, zone;

  function input(caption, tag, parent = fields) {
    const label = document.createElement("label"), control = document.createElement(tag);
    label.textContent = caption;
    label.append(control);
    parent.append(label);
    return control;
  }

  function addChoices(select, items) {
    select.replaceChildren(...items.map(([value, text]) => new Option(text, value)));
  }

  function applySingleChoice() {
    if (bindings.size === 1) fields.querySelector(".filter-apply").click();
  }

  function bindChoices(field, select, group, name, picker) {
    const search = picker.querySelector("input"), summary = picker.querySelector("summary");
    const list = picker.querySelector(".choice-list"), hint = picker.querySelector(".choice-hint");
    function showValue() {
      const labels = [...select.selectedOptions].map(option => option.text);
      summary.lastElementChild.textContent = labels.join("、") || (field.optional ? "全部" : "请选择");
    }
    function drawRows() {
      const rows = Array.from(select.options, option => {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "choice-row";
        row.tabIndex = -1;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", String(option.selected));
        row.disabled = option.disabled && !(select.multiple && option.selected);
        row.textContent = option.text;
        row.onclick = () => {
          if (select.multiple) option.selected = !option.selected;
          else select.value = option.value;
          select.dispatchEvent(new Event("change", {bubbles: true}));
          if (select.multiple) {
            row.setAttribute("aria-selected", String(option.selected));
            row.disabled = option.disabled && !option.selected;
          }
          else { close(); applySingleChoice(); }
        };
        return row;
      });
      list.replaceChildren(...rows);
      const first = list.querySelector('[aria-selected="true"]:enabled') || list.querySelector(":enabled");
      if (first) first.tabIndex = 0;
    }
    let lastId, timer;
    function load() {
      clearTimeout(timer);
      if (!port || refreshId) return;
      pendingChoices.delete(lastId);
      lastId = String(++serial);
      list.replaceChildren();
      list.setAttribute("aria-busy", "true");
      hint.textContent = "正在加载选项…";
      pendingChoices.set(lastId, (rows, error) => {
        list.removeAttribute("aria-busy");
        if (error) {
          hint.textContent = error;
          return;
        }
        const selectedOptions = [...select.selectedOptions];
        const selected = new Map(selectedOptions.map(option => [option.value, option.text]));
        const items = new Map(selected);
        const savedOnly = new Set(selectedOptions.filter(option => option.disabled).map(option => option.value));
        if (field.optional && !select.multiple) items.set("null", "全部");
        for (const row of rows) {
          const key = JSON.stringify(row.value);
          items.set(key, String(row.label ?? row.value));
          savedOnly.delete(key);
        }
        addChoices(select, [...items]);
        for (const option of select.options) {
          option.selected = selected.has(option.value);
          option.disabled = savedOnly.has(option.value);
        }
        showValue();
        if (!selected.size && !select.multiple) select.selectedIndex = -1;
        drawRows();
        hint.textContent = rows.length ? "" : "没有匹配的候选项";
      });
      port.postMessage({type: "choices", requestId: lastId, datasetId: group.datasetId, parameter: name, search: search?.value || ""});
    }
    summary.firstElementChild.textContent = field.label;
    list.setAttribute("aria-label", field.label);
    if (select.multiple) list.setAttribute("aria-multiselectable", "true");
    search.placeholder = "搜索" + field.label;
    search.setAttribute("aria-label", search.placeholder);
    select.setAttribute("aria-label", field.label);
    select.onchange = showValue;
    showValue();
    picker.ontoggle = () => {
      clearTimeout(timer);
      pendingChoices.delete(lastId);
      if (!picker.open) return;
      search.value = "";
      if (!search.hidden) search.focus();
      load();
    };
    function close() {
      picker.open = false;
      summary.focus();
    }
    picker.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === "Escape" && picker.open) close();
      else if (picker.open && ["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        if (event.target === search && ["Home", "End"].includes(event.key)) return;
        const rows = [...list.querySelectorAll("button:enabled")];
        const index = rows.indexOf(event.target);
        const next = event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1 :
          event.key === "ArrowDown" ? Math.min(index + 1, rows.length - 1) : Math.max(index - 1, 0);
        if (rows[next]) {
          for (const row of rows) row.tabIndex = -1;
          rows[next].tabIndex = 0;
          rows[next].focus();
        }
      }
      else return;
      event.preventDefault();
    };
    picker.onfocusout = event => {
      if (event.relatedTarget && !picker.contains(event.relatedTarget)) picker.open = false;
    };
    document.addEventListener("pointerdown", event => {
      if (picker.open && !picker.contains(event.target)) picker.open = false;
    });
    select.oninvalid = () => { picker.open = true; };
    search.oninput = () => {
      pendingChoices.delete(lastId);
      clearTimeout(timer);
      list.replaceChildren();
      hint.textContent = "正在搜索…";
      timer = setTimeout(load, 250);
    };
  }

  function addField(group, name, value, groupIndex, layout) {
    const label = group.labels[name];
    const choices = layout ? layout.widget !== "input" : group.choiceParameters.includes(name);
    const bound = group.timeBounds.indexOf(name);
    const spec = group.fields?.[name];
    // Legacy unnamed parameters belong to their individual query.
    const source = choices ? (group.choiceGroups?.[name] ?? group.datasetId) : null;
    const key = layout ? name : JSON.stringify([label || [group.datasetId, name], value, source, bound, group.timeRange, spec]);
    if (bindings.has(key)) {
      bindings.get(key).targets.push([group.datasetId, name]);
      return;
    }
    const caption = label || (settings.datasets.length > 1 ? "查询 " + (groupIndex + 1) + " · " + name : name);
    const kind = spec?.type || typeof value;
    const select = choices || kind === "boolean";
    const picker = choices ? document.getElementById("choice-picker").content.firstElementChild.cloneNode(true) : null;
    if (picker) {
      picker.querySelector("input").hidden = layout?.widget === "select";
      fields.append(picker);
    }
    const control = picker?.querySelector("select") || input(caption, select ? "select" : spec?.multiple ? "textarea" : "input");
    const targets = layout ? layout.targets.map(id => [id, name]) : [[group.datasetId, name]];
    const field = {label: caption, control, picker, value, targets, bound, group, spec,
      optional: spec && !spec.required};
    bindings.set(key, field);
    control.required = Boolean(spec?.required);
    if (choices) {
      control.multiple = Boolean(spec?.multiple);
      if (field.optional && !control.multiple) control.add(new Option("全部", "null", false, value === null));
      for (const v of (control.multiple ? value : [value])) {
        if (v === null) continue;
        const saved = new Option(String(v), JSON.stringify(v), false, true);
        saved.disabled = true;
        control.add(saved);
      }
      bindChoices(field, control, group, name, picker);
    } else if (select) {
      control.multiple = Boolean(spec?.multiple);
      addChoices(control, [...(field.optional && !control.multiple ? [["null", "全部"]] : []), ["true", "是"], ["false", "否"]]);
      for (const option of control.options) option.selected = (control.multiple ? value : [value]).includes(JSON.parse(option.value));
    } else if (spec?.multiple) {
      control.placeholder = "每行填写一个值";
      control.value = value.join("\n");
    } else {
      if (kind === "number" || kind === "integer") {
        control.type = "number";
        control.step = kind === "integer" ? "1" : "any";
        control.required = !field.optional;
      } else if (kind === "date" && (value === null || /^\d{4}-\d\d-\d\d$/.test(value))) {
        control.type = "date";
      } else {
        control.maxLength = 1000;
        if (field.optional) control.placeholder = "输入" + caption;
      }
      control.value = value === null ? "" : String(value);
    }
    if (select && !picker && !control.multiple) control.onchange = applySingleChoice;
  }

  function rangeControls() {
    mode = input("时间范围", "select");
    const current = settings.timeRange;
    const units = {minute: "分钟", hour: "小时", day: "天", week: "周", month: "月", quarter: "季度", year: "年"};
    const currentText = current === "fixed" ? "固定区间" : current === "mixed" ? "各查询使用各自的规则" :
      current === "last7Days" ? "近七天" : current.kind === "rolling" ? "过去 " + current.count + " " + units[current.unit] :
        current.count + " 个自然" + units[current.unit] + "（周期偏移 " + (current.offset || 0) + "）";
    addChoices(mode, [["keep", "沿用：" + currentText], ["fixed", "指定起止时间"], ["rolling", "过去一段时间"], ["calendar", "自然周期"]]);
    count = input("周期数", "input");
    count.type = "number"; count.min = "1"; count.value = String(current?.count || 7);
    unit = input("单位", "select");
    offset = input("最后周期偏移（0 为当前）", "input");
    offset.type = "number"; offset.min = "-1000"; offset.max = "0"; offset.value = String(current?.offset || 0);
    zone = input("业务时区（可选）", "input");
    zone.value = current?.timeZone || "";
    mode.onchange = () => {
      const custom = ["rolling", "calendar"].includes(mode.value);
      for (const control of [count, unit, offset, zone]) {
        control.disabled = !custom || (control === offset && mode.value !== "calendar");
        control.parentElement.hidden = control.disabled;
      }
      count.max = mode.value === "rolling" ? "10000" : "1000";
      count.required = offset.required = custom;
      const keys = mode.value === "rolling" ? ["minute", "hour", "day", "week"] : ["day", "week", "month", "quarter", "year"];
      addChoices(unit, keys.map(key => [key, units[key]]));
      unit.value = keys.includes(current?.unit) ? current.unit : "day";
      for (const field of bindings.values()) {
        if (field.bound >= 0) field.control.disabled = (mode.value === "keep" ? field.group.timeRange : mode.value) !== "fixed";
        if (field.picker) field.picker.inert = field.control.disabled;
      }
    };
    mode.onchange();
  }

  function initialize() {
    if (settings.controls) {
      for (const layout of settings.controls) {
        if (layout.widget === "hidden") continue;
        const i = settings.datasets.findIndex(group => group.datasetId === layout.datasetId);
        const group = settings.datasets[i], name = layout.parameter;
        addField(group, name, group.parameters[name], i, layout);
      }
    }
    if (!settings.onlyControls) {
      const edited = new Set((settings.controls || []).map(layout => layout.parameter));
      settings.datasets.forEach((group, i) => {
        for (const [name, value] of Object.entries(group.parameters)) {
          if (!edited.has(name)) addField(group, name, value, i);
        }
      });
      if ([...bindings.values()].some(field => field.bound >= 0)) rangeControls();
    }
    let format;
    if (!settings.onlyControls && form.hasAttribute("data-date-columns")) {
      format = input("日期显示格式", "select");
      addChoices(format, ["original", "YYYY-MM-DD", "YYYY/MM/DD", "YYYY年MM月DD日"].map(key => [key, key === "original" ? "原格式" : key]));
      format.value = settings.dateFormat;
    }
    const submit = document.createElement("button");
    submit.type = "button";
    submit.className = "filter-apply";
    submit.textContent = bindings.size ? "应用筛选" : "刷新报表";
    fields.append(submit);
    const inputs = [...fields.querySelectorAll("select,input,textarea")].filter(el => el.type !== "search");
    const read = el => el.multiple ? JSON.stringify([...el.selectedOptions].map(option => option.value)) : el.value;
    const initial = inputs.map(read);
    function updateState() {
      const dirty = inputs.some((el, i) => !el.disabled && read(el) !== initial[i]);
      const optional = [...bindings.values()].filter(field => field.optional && !field.control.disabled);
      const active = optional.filter(({control}) => control.multiple ? control.selectedOptions.length :
        control.value !== "" && !(control.tagName === "SELECT" && control.value === "null"));
      clear.hidden = !active.length;
      state.classList.toggle("dirty", dirty);
      state.textContent = dirty ? "待应用" : active.length ? "已应用" : "";
    }
    clear.onclick = () => {
      for (const {control, optional, picker} of bindings.values()) {
        if (!optional || control.disabled) continue;
        if (control.multiple) control.selectedIndex = -1;
        else control.value = control.tagName === "SELECT" ? "null" : "";
        if (picker) { picker.open = false; control.onchange(); }
      }
      updateState();
      submit.focus();
    };
    fields.addEventListener("change", updateState);
    fields.addEventListener("input", updateState);
    updateState();
    form.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing && event.target.tagName === "INPUT") {
        event.preventDefault();
        if (event.target.type !== "search") submit.click();
      }
    };
    // A sandboxed snapshot has no allow-forms permission. Send through the port directly.
    submit.onclick = () => {
      for (const {control, picker, label} of bindings.values()) {
        if (picker && !control.validity.valid) {
          picker.open = true;
          picker.querySelector("summary").focus();
          status.textContent = "请选择" + label;
          return;
        }
      }
      if (refreshId || !form.reportValidity()) return;
      const filters = Object.create(null);
      for (const {control, value, targets, spec} of bindings.values()) {
        if (control.disabled) continue;
        let next;
        if (control.multiple) next = [...control.selectedOptions].map(option => JSON.parse(option.value));
        else if (control.tagName === "SELECT") next = control.selectedIndex < 0 ? value : JSON.parse(control.value);
        else if (spec?.multiple) {
          next = control.value.split(/\r?\n/).map(v => v.trim()).filter(Boolean);
          if (["integer", "number"].includes(spec.type)) {
            next = next.map(Number);
            if (!next.every(Number.isFinite)) { status.textContent = "请每行填写一个有效数字"; return; }
          }
        } else if (spec && control.value === "") next = null;
        else next = control.type === "number" ? control.valueAsNumber : control.value;
        if (JSON.stringify(next) === JSON.stringify(value)) continue;
        for (const [id, name] of targets) (filters[id] ??= Object.create(null))[name] = next;
      }
      const changes = {};
      if (Object.keys(filters).length) changes.filters = filters;
      if (format && format.value !== settings.dateFormat) changes.dateFormat = format.value;
      if (mode && mode.value !== "keep") {
        changes.timeRange = mode.value === "fixed" ? "fixed" : {kind: mode.value, count: count.valueAsNumber, unit: unit.value};
        if (mode.value === "calendar") changes.timeRange.offset = offset.valueAsNumber;
        if (mode.value !== "fixed" && zone.value.trim()) changes.timeRange.timeZone = zone.value.trim();
      }
      refreshId = String(++serial);
      pendingChoices.clear();
      fields.inert = fields.disabled = true;
      clear.disabled = true;
      status.textContent = "正在刷新报表…";
      port.postMessage({type: "refresh", requestId: refreshId, changes});
    };
    form.hidden = false;
  }

  window.addEventListener("message", event => {
    const msg = event.data;
    if (port || event.source !== window.parent || msg?.type !== "tdt.report.connect.v1" ||
        msg.reportId !== reportId || msg.version !== version || !event.ports[0]) return;
    port = event.ports[0];
    port.onmessage = ({data}) => {
      if (!data) return;
      if (data.requestId === refreshId && data.type === "error") {
        refreshId = undefined;
        fields.inert = fields.disabled = false;
        clear.disabled = false;
        status.textContent = data.message || "刷新失败，请重试";
        return;
      }
      const accept = pendingChoices.get(data.requestId);
      if (!accept) return;
      pendingChoices.delete(data.requestId);
      if (data.type === "choicesResult" && Array.isArray(data.rows)) accept(data.rows);
      else if (data.type === "error") accept([], data.message || "候选项加载失败");
    };
    initialize();
    port.postMessage({type: "ready"});
  });
})();
