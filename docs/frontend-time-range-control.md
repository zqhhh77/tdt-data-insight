# 前端时间范围组件对接说明

## 目标

报表接口存在时间边界时，`GET /api/reports/{reportId}/data` 返回 `data.filters.timeControl`。前端根据该对象渲染一个日期或日期时间范围组件。默认快捷项为“昨天、最近3天、最近7天”；用户明确要求时，后端可追加“上周、这个月、上个月、上个季度”。

用户应用时间范围后，前端计算明确的开始和结束时间，调用 `POST /api/reports/{reportId}/data` 实时取数。该操作不调用 Agent，也不创建报表版本。

## 接口响应

统一响应体：

```json
{
  "code": 200,
  "message": "查询成功",
  "data": {
    "reportId": "报表ID",
    "version": 2,
    "filters": {
      "timeControl": {
        "widget": "datetimeRange",
        "label": "时间范围",
        "valueFormat": "YYYY-MM-DD HH:mm:ss",
        "timeZone": "Asia/Shanghai",
        "endExclusive": true,
        "submitMode": "fixed",
        "selectedPreset": "last3Days",
        "value": {
          "start": "2026-11-20 12:00:00",
          "end": "2026-11-23 12:00:00"
        },
        "bindings": [
          {
            "datasetId": "数据集ID",
            "startParameter": "start_dt",
            "endParameter": "end_dt",
            "startLabel": "开始时间",
            "endLabel": "结束时间",
            "startValue": "2026-11-20 12:00:00",
            "endValue": "2026-11-23 12:00:00"
          }
        ],
        "presets": [
          {
            "key": "yesterday",
            "label": "昨天",
            "rule": {"kind": "calendar", "unit": "day", "count": 1, "offset": -1}
          },
          {
            "key": "last3Days",
            "label": "最近3天",
            "rule": {"kind": "rolling", "unit": "day", "count": 3}
          },
          {
            "key": "last7Days",
            "label": "最近7天",
            "rule": {"kind": "rolling", "unit": "day", "count": 7}
          }
        ]
      }
    }
  }
}
```

没有时间范围筛选时，`timeControl` 不返回，前端不显示时间范围组件。

## 字段定义

```ts
type TimeRangeRule = {
  kind: "rolling" | "calendar";
  unit: "day" | "week" | "month" | "quarter";
  count: number;
  offset?: number;
};

type TimeRangeBinding = {
  datasetId: string;
  startParameter: string;
  endParameter: string;
  startLabel: string;
  endLabel: string;
  startValue: string;
  endValue: string;
};

type TimeControl = {
  widget: "dateRange" | "datetimeRange";
  label: string;
  valueFormat: "YYYY-MM-DD" | "YYYY-MM-DD HH:mm:ss";
  timeZone: string;
  endExclusive: true;
  submitMode: "fixed";
  selectedPreset: string | null;
  value: {start: string; end: string} | null;
  bindings: TimeRangeBinding[];
  presets: Array<{
    key: string;
    label: string;
    rule: TimeRangeRule;
  }>;
};
```

| 字段 | 用途 |
| --- | --- |
| `widget` | `datetimeRange` 映射为 AMIS `input-datetime-range`；`dateRange` 映射为 AMIS `input-date-range` |
| `valueFormat` | AMIS组件的提交和显示格式 |
| `timeZone` | 快捷时间按该 IANA 时区计算 |
| `value` | 组件初始值；绑定数据集的当前范围不一致时为 `null` |
| `endExclusive` | 查询区间包含开始时间、不包含结束时间 |
| `submitMode` | 提交明确起止值时，请求体中的 `timeRange` |
| `selectedPreset` | 默认选中的快捷项；为 `null` 时表示当前是自定义固定范围 |
| `bindings` | 同一个时间组件需要更新的数据集及其真实参数名 |
| `presets` | 快捷项名称及计算规则 |

前端渲染 `timeControl` 后，不要再单独渲染 `bindings` 中的开始、结束参数，避免页面出现重复时间控件。

## AMIS组件映射

```js
function buildAmisTimeControl(control) {
  return {
    type: control.widget === "datetimeRange"
      ? "input-datetime-range"
      : "input-date-range",
    name: "reportStartTime",
    extraName: "reportEndTime",
    label: control.label,
    valueFormat: control.valueFormat,
    displayFormat: control.valueFormat,
    clearable: false
  };
}

function buildInitialFormData(control) {
  return control.value
    ? {
        reportStartTime: control.value.start,
        reportEndTime: control.value.end
      }
    : {};
}
```

快捷项可渲染为日期面板顶部按钮。按钮文字取 `preset.label`，点击后按 `preset.rule` 和 `timeControl.timeZone` 计算起止时间，并更新 `reportStartTime`、`reportEndTime`。

页面初始化时，用 `selectedPreset` 设置默认选中的快捷按钮。用户点击其他快捷项时更新本地 `selectedPreset`；用户手工修改起止时间时将本地 `selectedPreset` 设为 `null`。

## 快捷时间计算口径

所有自然周期使用 `timeControl.timeZone`，当前返回值通常为 `Asia/Shanghai`。

| 快捷项 | 计算口径 |
| --- | --- |
| 昨天 | 昨天 `00:00:00` 至今天 `00:00:00` |
| 最近3天 | 当前时刻向前 72 小时至当前时刻 |
| 最近7天 | 当前时刻向前 168 小时至当前时刻 |
| 上周 | 上周一 `00:00:00` 至本周一 `00:00:00` |
| 这个月 | 本月第一天 `00:00:00` 至下月第一天 `00:00:00` |
| 上个月 | 上月第一天 `00:00:00` 至本月第一天 `00:00:00` |
| 上个季度 | 上季度第一天 `00:00:00` 至本季度第一天 `00:00:00` |

不要把 `preset.rule` 原样提交给后端。前端应先计算明确的开始、结束时间，再按固定范围提交。

## 构造实时取数请求

一个时间组件可以绑定多个数据集，各数据集的开始、结束参数名可以不同。必须遍历全部 `bindings`：

```js
function buildTimeFilterPayload(page, start, end) {
  const control = page.filters.timeControl;
  const filters = {};

  for (const binding of control.bindings) {
    filters[binding.datasetId] = {
      [binding.startParameter]: start,
      [binding.endParameter]: end
    };
  }

  return {
    baseVersion: page.version,
    timeRange: control.submitMode,
    filters
  };
}
```

请求示例：

```http
POST /api/reports/{reportId}/data
Content-Type: application/json
```

```json
{
  "baseVersion": 2,
  "timeRange": "fixed",
  "filters": {
    "数据集ID": {
      "start_dt": "2026-11-16 12:00:00",
      "end_dt": "2026-11-23 12:00:00"
    }
  }
}
```

调用代码：

```js
async function refreshByTime(page, start, end) {
  const payload = buildTimeFilterPayload(page, start, end);
  const response = await fetch(`/api/reports/${page.reportId}/data`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  const result = await response.json();

  if (!response.ok || result.code !== 200) {
    throw new Error(result.message || "时间筛选失败");
  }

  return result.data;
}
```

成功后使用新的 `result.data` 整体更新报表，不要只替换某一张图。返回的`version`保持不变，筛选不会生成新版本。

## 自动刷新

页面自动刷新时按当前选择状态处理：

```js
async function autoRefresh(page, selectedPreset, currentStart, currentEnd) {
  const control = page.filters.timeControl;
  let start = currentStart;
  let end = currentEnd;

  if (selectedPreset) {
    const preset = control.presets.find(item => item.key === selectedPreset);
    ({start, end} = resolveTimePreset(preset.rule, control.timeZone, new Date()));
  }

  return refreshByTime(page, start, end);
}
```

例如页面默认选中“最近3天”，首次请求时间为`11月20日 12:00`至`11月23日 12:00`。一分钟后自动刷新时，应重新计算为`11月20日 12:01`至`11月23日 12:01`，不能继续提交旧范围。`selectedPreset`是首次加载时的默认值；用户切换快捷项后，当前选中状态由前端本地保存，更新报表数据时不要重置。

## 与其他筛选条件合并

每次`POST /data`都从该版本的默认条件开始。页面已经选择地区、船名等其他条件时，时间筛选请求必须同时携带这些当前条件，避免切换时间后丢失其他筛选。

```json
{
  "baseVersion": 2,
  "timeRange": "fixed",
  "filters": {
    "数据集ID": {
      "start_dt": "2026-11-16 12:00:00",
      "end_dt": "2026-11-23 12:00:00",
      "region": "东区",
      "ship_name": "鲁即"
    }
  }
}
```

共享筛选控件只需要提交一个取值，后端会根据报表定义传播到相关数据集；时间组件仍按 `timeControl.bindings` 逐个写入明确的开始、结束参数。

## 验收条件

1. `timeControl`不存在时不显示时间组件。
2. `datetimeRange`使用 AMIS `input-datetime-range`，`dateRange`使用`input-date-range`。
3. 组件初始值取`timeControl.value`。
4. 显示返回的全部`presets`，不要在前端重新定义另一套快捷项。
5. 默认选中`selectedPreset`对应的快捷项。
6. 自动刷新时，前端按当前快捷项重新计算最新起止时间。
7. 用户切换快捷项后，由前端本地保持选中状态。
8. 快捷时间按`timeZone`计算。
9. 自定义范围和快捷范围最终都提交明确起止时间。
10. 提交时遍历全部`bindings`。
11. 开始时间必须早于结束时间。
12. 后端返回错误时展示中文`message`。
13. 成功后使用返回的完整`data`刷新报表。
14. 筛选后报表`version`保持不变。
15. 时间筛选不调用 Agent，不创建任务或新版本。
