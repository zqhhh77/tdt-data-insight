import decimal
import json
import re
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from datetime import datetime

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..agent.session import assistant_message, conversation_checkpoint, restore_conversation
from ..config import DEFAULT_TIME_ZONE, DISPLAY_TIME_FORMAT, QUERY_CONCURRENCY, ROOT, Failure
from ..contracts import Block
from ..tasks.store import dumps, uid
from .chart_assets import CHART_LICENSE, CHART_SCRIPTS, FILTER_SCRIPT, REPORT_CSP
from .page import page_parts
from .refresh import filter_choices, refresh_options, refresh_parameters, relative_bounds, report_datasets
from .scripts import build_query, execute_saved

ENV = Environment(loader=FileSystemLoader(ROOT / "report-templates"), autoescape=select_autoescape())
NUMERIC_COLUMNS = {"decimal", "float", "integer"}
WIDTH_COLUMNS = {"full": 12, "half": 6, "third": 4, "two-thirds": 8, "quarter": 3}
ENV.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "allow_nan": False}


def plain_text(value, field):
    if not isinstance(value, str) or re.search(r"<(?:/?[a-zA-Z][\w:-]*(?:\s|/?>)|[!?])|\$\{", value):
        raise Failure(f"{field}须为纯文本")
    return value.strip()


def validate_summary(value):
    if value is None:
        return None
    return plain_text(value, "报表概述") or None


def column_labels(columns, labels=None):
    labels = labels or {}
    return {name: plain_text(labels.get(name, name), "展示名称") or plain_text(name, "字段名") for name in columns}


def refresh_summary(previous, original, refreshed, *, definition=None):
    previous = validate_summary(previous)
    if previous:
        return previous
    if not definition:
        return None
    kind_names = {
        "metric": "核心指标",
        "bar": "分类对比",
        "horizontalBar": "分类排名",
        "line": "变化趋势",
        "area": "变化趋势",
        "donut": "分类占比",
        "pie": "分类占比",
        "scatter": "数值关系",
        "bubble": "数值关系",
        "heatmap": "交叉分布",
        "table": "业务明细",
    }
    subjects = []
    for block in definition.get("blocks", []):
        subject = block.get("title") or kind_names.get(block.get("kind"), "业务数据")
        if subject not in subjects:
            subjects.append(subject)
    filters = []
    for data in report_datasets(definition).values():
        for label in data.get("filterLabels", {}).values():
            if label not in filters:
                filters.append(label)
    shown = subjects[:4]
    summary = "本报表展示" + ("、".join(shown) + ("等内容" if len(subjects) > 4 else "") if shown else "当前业务数据")
    if filters:
        summary += "，支持按" + "、".join(filters[:4]) + ("等条件" if len(filters) > 4 else "") + "筛选"
    return plain_text(summary + "。", "报表概述")


def report_number(value):
    number = decimal.Decimal(str(value))
    if not number.is_finite() or abs(number.as_tuple().exponent) > 400 or abs(number.adjusted()) > 400:
        raise ValueError
    return number


def decimal_text(value):
    try:
        return format(report_number(value), "f")
    except (decimal.InvalidOperation, ValueError):
        raise Failure("报表数值格式不合法") from None


def chart_value(value):
    try:
        return report_number(value)
    except (ValueError, decimal.InvalidOperation, TypeError, OverflowError):
        raise Failure("图表数值字段包含非数值或空值，请选择表格") from None


def chart_numbers(numbers):
    # Keep extreme decimals in ECharts' usable axis range. Tooltips retain the original precision.
    exponent = max((value.adjusted() for value in numbers if value is not None and value), default=0)
    scale = exponent if exponent > 100 or exponent < -10 else 0
    return [None if value is None else float(value.scaleb(-scale)) for value in numbers], (
        f" ×10^{scale}" if scale else ""
    )


def chart(dataset, block, labels):
    rows = dataset["rows"]
    if not rows:
        return None
    kind = block.kind
    fields = [block.x, block.y] + ([block.z] if kind in ("bubble", "heatmap") else [])
    numeric = {block.z} if kind == "heatmap" else {block.y}
    if kind in ("scatter", "bubble"):
        numeric.update(fields)
    values, suffix, text = {}, {}, {}
    for field in fields:
        raw = [row[field] for row in rows]
        if field in numeric:
            try:
                numbers = [None if value is None else chart_value(value) for value in raw]
            except Failure:
                candidates = "、".join(name for name, kind in dataset["columns"].items() if kind in NUMERIC_COLUMNS)
                raise Failure(
                    f"组件“{block.title or block.kind}”的数值字段 {field} 包含非数值，请核对 x/y/z 绑定"
                    + (f"；当前数据集的数值列：{candidates}" if candidates else "")
                ) from None
            if not any(value is not None for value in numbers):
                raise Failure("图表数值字段全部为空，请选择表格")
            values[field], suffix[field] = chart_numbers(numbers)
            text[field] = ["—" if number is None else format(number, "f") for number in numbers]
        else:
            text[field] = [
                decimal_text(value)
                if value is not None and dataset["columns"][field] in NUMERIC_COLUMNS
                else "—"
                if value is None
                else str(value)
                for value in raw
            ]
    items = [{"detail": "\n".join(f"{labels[field]}：{text[field][i]}" for field in fields)} for i in range(len(rows))]
    series = {"type": kind, "name": labels[block.y], "data": items}
    option = {
        "series": [series],
        "animationDuration": 360,
        "backgroundColor": "transparent",
        "aria": {"enabled": True},
        "color": ["#65cec3", "#88abf7", "#e7b76e", "#b69cdd", "#83bd9c", "#df99a8"],
        "textStyle": {"fontFamily": 'system-ui, "Microsoft YaHei", sans-serif', "color": "#b9cbd9"},
    }
    x, y, z = block.x, block.y, block.z
    if kind in ("pie", "donut"):
        amounts = [chart_value(row[y]) for row in rows]
        if dataset["truncated"] or any(value < 0 for value in amounts):
            raise Failure("占比图需要完整的非负分类数据 请先按类别汇总")
        if len(set(text[x])) != len(rows):
            raise Failure("占比图需要不同类别 请按类别汇总")
        with decimal.localcontext() as context:
            context.prec = 810
            total = sum(amounts)
            for i, item in enumerate(items):
                share = f"{amounts[i] / total:.1%}" if total else "—"
                item.update(name=text[x][i], value=values[y][i])
                item["detail"] += f"\n占比：{share}"
        option["title"] = {
            "text": f"合计 {total:f}{block.unit or ''}" if total else "分类合计为零",
            "left": "center",
            "textStyle": {"fontSize": 14},
        }
        option["legend"] = {"type": "scroll", "bottom": 0}
        series.update(
            type="pie",
            radius=["42%" if kind == "donut" else 0, "64%"],
            stillShowZeroSum=False,
            label={"show": bool(total), "formatter": "{b} {d}%"},
        )
        return option

    def axis(field, category=False):
        if category:
            return {"type": "category", "data": text[field]}
        result = {
            "type": "value",
            "name": labels[field] + suffix[field],
            "nameLocation": "middle",
            "nameGap": 34,
            "splitLine": {"lineStyle": {"color": "#304154", "type": "dashed"}},
        }
        if dataset["columns"][field] == "integer" and not suffix[field]:
            result["minInterval"] = 1
        return result

    option["grid"] = {"left": 55, "right": 22, "top": 24, "bottom": 48}
    if kind == "heatmap":
        xs, ys = list(dict.fromkeys(text[x])), list(dict.fromkeys(text[y]))
        pairs = list(zip(text[x], text[y]))
        if len(set(pairs)) != len(rows):
            raise Failure("热力图的横纵类别组合必须唯一 请先按两个维度汇总")
        heat_values = [value for value in values[z] if value is not None]
        option.update(
            xAxis={"type": "category", "data": xs},
            yAxis={"type": "category", "data": ys},
            visualMap={"min": min(heat_values), "max": max(heat_values), "show": False, "dimension": 2},
        )
        for i, (a, b) in enumerate(pairs):
            items[i]["value"] = [xs.index(a), ys.index(b), values[z][i]]
    elif kind in ("scatter", "bubble"):
        option.update(xAxis=axis(x), yAxis=axis(y))
        series["type"] = "scatter"
        if kind == "bubble" and any(value is not None and value < 0 for value in values[z]):
            raise Failure("气泡大小需要使用非负数值")
        largest = (max((value for value in values[z] if value is not None), default=0) or 1) if kind == "bubble" else 1
        for i, item in enumerate(items):
            item["value"] = [values[x][i], values[y][i]]
            if kind == "bubble":
                item["symbolSize"] = 0 if values[z][i] is None else 6 + 28 * (values[z][i] / largest) ** 0.5
    else:
        category_axis, value_axis = axis(x, category=True), axis(y)
        horizontal = kind == "horizontalBar"
        if horizontal:
            category_axis.update(inverse=True, axisLabel={"overflow": "truncate", "width": 85})
            option["grid"].update(left=96, right=42)
        option.update(
            xAxis=value_axis if horizontal else category_axis, yAxis=category_axis if horizontal else value_axis
        )
        series["type"] = "line" if kind in ("line", "area") else "bar"
        if kind == "area":
            series["areaStyle"] = {"opacity": 0.16}
        if series["type"] == "bar":
            series.update(barMaxWidth=28, itemStyle={"borderRadius": [0, 4, 4, 0] if horizontal else [4, 4, 0, 0]})
            if len(rows) <= 10 and not suffix[y] and max(map(len, text[y])) <= 6:
                series["label"] = {"show": True, "position": "right" if horizontal else "top", "color": "#e1edf4"}
        for i, item in enumerate(items):
            item["value"] = values[y][i]
        if block.seriesField:
            categories = list(dict.fromkeys(text[x]))
            positions = {name: i for i, name in enumerate(categories)}
            category_axis["data"] = categories
            grouped = {}
            for row, category, item in zip(rows, text[x], items):
                label = row[block.seriesField]
                label = "—" if label is None else str(label)
                points = grouped.setdefault(label, {})
                index = positions[category]
                if index in points:
                    raise Failure("同一横轴类别和系列有多条数据，请按两者汇总后再比较")
                item["detail"] = f"{labels[block.seriesField]}：{label}\n" + item["detail"]
                item["value"] = [item["value"], index] if horizontal else [index, item["value"]]
                points[index] = item
            option["series"] = []
            for label, points in grouped.items():
                data = []
                previous = None
                for index in sorted(points):
                    if series["type"] == "line" and previous is not None and index > previous + 1:
                        data.append([previous + 1, None])
                    data.append(points[index])
                    previous = index
                option["series"].append(dict(series, name=label, data=data, emphasis={"focus": "series"}))
            option["legend"] = {"type": "scroll", "top": 0}
            option["grid"]["top"] = 52
        if len(category_axis["data"]) > 24:
            dimension = "yAxisIndex" if horizontal else "xAxisIndex"
            option["dataZoom"] = [
                {
                    "type": "slider",
                    dimension: 0,
                    "filterMode": "none",
                    **({"right": 2, "width": 14} if horizontal else {"bottom": 3, "height": 19}),
                }
            ]
            if not horizontal:
                option["grid"]["bottom"] = 66
    return option


def validate_blocks(blocks, datasets, default_id):
    parsed = [Block.model_validate(block) for block in blocks]
    if not parsed:
        raise Failure("请至少选择一个报表组件")
    for index, block in enumerate(parsed, 1):
        key = block.datasetId if block.datasetId is not None else default_id
        data = datasets.get(key)
        prefix = f"组件第 {index} 项「{block.title or block.kind}」（数据集 {key}）"
        if data is None:
            raise Failure(f"{prefix}引用了不存在的数据集，可用数据集：{'、'.join(datasets)}")
        columns = data["columns"]
        required = [] if block.kind == "table" else ["y"]
        if block.kind not in {"table", "metric"}:
            required.append("x")
        if block.kind in {"bubble", "heatmap"}:
            required.append("z")
        missing = [name for name in required if not getattr(block, name)]
        references = {
            name: getattr(block, name)
            for name in ("x", "y", "z", "seriesField", "noteField", "statusField")
            if getattr(block, name) is not None
        }
        unknown = [f"{name}={value}" for name, value in references.items() if value not in columns]
        unknown.extend(f"columns={name}" for name in block.columns or [] if name not in columns)
        if missing or unknown:
            problems = []
            if missing:
                problems.append(f"缺少必填绑定：{'、'.join(missing)}")
            if unknown:
                problems.append(f"引用了不存在的字段：{'、'.join(unknown)}")
            available = "、".join(f"{name}({kind})" for name, kind in columns.items())
            raise Failure(f"{prefix}{'；'.join(problems)}。实际字段：{available}。请仅修正此组件，保留其他组件。")
        if block.seriesField is not None and (
            block.kind not in ("bar", "horizontalBar", "line", "area") or block.seriesField in (block.x, block.y)
        ):
            raise Failure(f"{prefix}系列字段需引用柱状图或趋势图中独立于横纵轴的分类字段")
        if block.columns is not None and (block.kind != "table" or len(set(block.columns)) != len(block.columns)):
            raise Failure(f"{prefix}明细展示列须为该表中互不重复的字段")
        if block.title:
            plain_text(block.title, "组件标题")
        if block.kind == "metric" and (data.get("truncated") or len(data.get("rows", [])) > 1):
            raise Failure(f"{prefix}指标卡必须使用未截断的单行汇总结果")
        if block.noteField is not None and block.kind != "metric":
            raise Failure(f"{prefix}指标辅助字段必须引用本指标卡的数据字段")
        if block.statusField is not None and block.kind != "table":
            raise Failure(f"{prefix}状态字段必须引用本明细表的数据字段")
    return parsed


def render(
    dataset,
    blocks,
    report_id,
    version,
    summary=None,
    labels=None,
    datasets=None,
    *,
    time_zone=DEFAULT_TIME_ZONE,
    date_format="original",
    filter_options=None,
    page=None,
    structured=False,
):
    summary = validate_summary(summary)
    datasets = {dataset.get("datasetId"): dataset, **(datasets or {})}
    parsed = validate_blocks(blocks, datasets, dataset.get("datasetId"))
    if date_format != "original":
        pattern = {"YYYY-MM-DD": "%Y-%m-%d", "YYYY/MM/DD": "%Y/%m/%d", "YYYY年MM月DD日": "%Y年%m月%d日"}[date_format]
        for key, data in datasets.items():
            temporal = {col for col, kind in data["columns"].items() if kind in ("date", "datetime")}
            if temporal:
                rows = []
                for row in data["rows"]:
                    displayed = dict(row)
                    for col in temporal:
                        if row[col] is not None:
                            value = datetime.fromisoformat(row[col])
                            displayed[col] = value.strftime(pattern)
                            if data["columns"][col] == "datetime":
                                displayed[col] += " " + value.time().isoformat()
                    rows.append(displayed)
                datasets[key] = dict(data, rows=rows)
    fields = {column: type_name for data in datasets.values() for column, type_name in data["columns"].items()}
    display_names = column_labels(fields, labels)
    numeric_columns = {
        key: {column for column, type_name in data["columns"].items() if type_name in NUMERIC_COLUMNS}
        for key, data in datasets.items()
    }
    visuals = []
    for block in parsed:
        key = block.datasetId if block.datasetId is not None else dataset.get("datasetId")
        data = datasets.get(key)
        metric = None
        note = None
        if block.kind not in ("table", "heatmap"):
            numeric_columns[key].add(block.y)
        if block.kind in ("scatter", "bubble"):
            numeric_columns[key].add(block.x)
        if block.kind in ("bubble", "heatmap"):
            numeric_columns[key].add(block.z)
        if block.kind == "metric" and data["rows"]:
            value = data["rows"][0][block.y]
            try:
                metric = decimal_text(value) if value is not None else None
            except Failure:
                raise Failure("指标卡必须使用数值字段") from None
            if block.noteField is not None:
                note = data["rows"][0][block.noteField]
                if note is not None and block.noteField in numeric_columns[key]:
                    note = decimal_text(note)
        default_width = 3 if block.kind == "metric" else 12
        columns = block.width if isinstance(block.width, int) else WIDTH_COLUMNS.get(block.width, default_width)
        visuals.append(
            {
                "block": block,
                "columns": columns,
                "chart": chart(data, block, display_names) if block.kind not in ("metric", "table") else None,
                "metric": metric,
                "note": note,
                "dataset": {"columns": block.columns or data["columns"], "rows": data["rows"]},
                "numeric_columns": numeric_columns[key],
            }
        )
    times = [datetime.fromisoformat(data["generatedAt"]) for data in datasets.values()]
    generated_at = max(value if value.tzinfo else value.replace(tzinfo=time_zone) for value in times)
    if structured:
        return dict(
            schemaVersion=1,
            reportId=report_id,
            version=version,
            summary=summary,
            filters=filter_options,
            generatedAt=generated_at.astimezone(time_zone).strftime(DISPLAY_TIME_FORMAT),
            columnLabels=display_names,
            datasets={
                key: {name: data[name] for name in ("columns", "rows", "truncated", "returnedRows")}
                for key, data in datasets.items()
            },
            blocks=[
                v["block"].model_dump(exclude_none=True)
                | {
                    "datasetId": v["block"].datasetId or dataset["datasetId"],
                    "width": v["columns"],
                    **({"option": v["chart"]} if v["chart"] else {}),
                    **({"value": v["metric"], "note": v["note"]} if v["block"].kind == "metric" else {}),
                }
                for v in visuals
            ],
        )
    return ENV.get_template("report.html").render(
        visuals=visuals,
        parts=page_parts(page, len(visuals)),
        scripts=CHART_SCRIPTS
        if any(visual["chart"] for visual in visuals)
        else CHART_SCRIPTS[-1:]
        if any(block.kind == "table" for block in parsed)
        else (),
        has_charts=any(visual["chart"] for visual in visuals),
        filter_options=filter_options,
        has_date_columns=any(
            kind in ("date", "datetime") for data in datasets.values() for kind in data["columns"].values()
        ),
        filter_script=FILTER_SCRIPT,
        chart_license=CHART_LICENSE,
        report_csp=REPORT_CSP,
        report_id=report_id,
        version=version,
        summary=summary,
        labels=display_names,
        truncated=any(data["truncated"] for data in datasets.values()),
        generated_at=generated_at.astimezone(time_zone).strftime(DISPLAY_TIME_FORMAT),
        returned_rows=dataset["returnedRows"],
        dataset_count=len(datasets),
        decimal_text=decimal_text,
    )


def public_snapshot(definition, report_id, version, time_zone, options=None):
    options = options if options is not None else refresh_options(definition)
    if control := options.get("timeControl"):
        rule = definition.get("timeRange")
        control["timeZone"] = str(rule.get("timeZone", time_zone) if isinstance(rule, dict) else time_zone)
    sources = {}
    datasets = report_datasets(definition)
    for group in options["datasets"]:
        for name in group["choiceParameters"]:
            source = datasets[group["datasetId"]]["filterSources"][name]
            key = json.dumps(source, sort_keys=True)
            group.setdefault("choiceGroups", {})[name] = sources.setdefault(key, len(sources))
    snapshot = render(
        definition["dataset"],
        definition["blocks"],
        report_id,
        version,
        definition.get("summary"),
        definition.get("columnLabels"),
        definition.get("datasets"),
        time_zone=time_zone,
        date_format=definition.get("dateFormat", "original"),
        filter_options=options,
        structured=True,
    )
    if definition.get("analysis"):
        snapshot["analysis"] = definition["analysis"]
    return snapshot


class LiveReportService:
    def __init__(self, time_zone):
        self.time_zone = time_zone
        self.executor = ThreadPoolExecutor(max_workers=QUERY_CONCURRENCY, thread_name_prefix="tdt-live-query")
        self.query_slots = threading.BoundedSemaphore(QUERY_CONCURRENCY)

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)

    def data(self, store, query, report_id, body, owner, policy):
        saved = store.report_snapshot(report_id, owner, policy, version=body.baseVersion)
        definition = json.loads(saved["definition"])
        if not definition.get("blocks") or not definition.get("dataset", {}).get("datasetId"):
            raise Failure("历史版本缺少结构化定义，请重新生成报表", 409)
        payload = body.model_dump(mode="json", exclude_none=True)
        now = datetime.now(self.time_zone)
        parameters = refresh_parameters(definition, payload, now, policy.table_families)
        datasets = report_datasets(definition)
        if not self.query_slots.acquire(blocking=False):
            raise Failure("当前查询较多，请稍后重试", 429)
        try:
            cancelled = threading.Event()
            tables = (
                query.authorized_tables(policy, cancelled)
                if any(d.get("queryVersion") in (2, 3) for d in datasets.values())
                else None
            )

            def execute_dataset(key, data):
                result = execute_saved(store, query, data, parameters[key], tables, policy, cancelled)
                return data | result | {"datasetId": key}

            futures = {key: self.executor.submit(execute_dataset, key, data) for key, data in datasets.items()}
            done, pending = wait(futures.values(), return_when=FIRST_EXCEPTION)
            failure = None
            for future in done:
                try:
                    future.result()
                except Exception as error:
                    failure = error
                    break
            if failure is not None:
                cancelled.set()
                for future in pending:
                    future.cancel()
                wait(futures.values())
                raise failure
            refreshed = {key: future.result() for key, future in futures.items()}
        finally:
            self.query_slots.release()
        definition["dataset"] = refreshed.pop(definition["dataset"]["datasetId"])
        definition["datasets"] = refreshed
        for field in ("dateFormat", "timeRange"):
            if field in payload:
                definition[field] = payload[field]
        snapshot = public_snapshot(definition, report_id, saved["version"], self.time_zone)
        midnights = []
        for group in snapshot["filters"]["datasets"]:
            rule = group["timeRange"]
            if group["timeBounds"] and rule != "fixed":
                zone = rule.get("timeZone") if isinstance(rule, dict) else None
                _, midnight = relative_bounds(dict(kind="calendar", unit="day", count=1, timeZone=zone), now)
                midnights.append(midnight.timestamp())
        if midnights:
            snapshot["nextDayRefreshSeconds"] = max(0, min(midnights) - time.time())
        return snapshot


def load_filter_choices(store, query, report_id, owner, policy, version, dataset_id, parameter, search):
    report = store.report_snapshot(report_id, owner, policy, version=version)
    cancelled = threading.Event()
    tables = policy.tables
    if policy.table_families or any(cols == "*" for entries in tables.values() for cols in entries.values()):
        tables = query.authorized_tables(policy, cancelled)

    def choice_source(source):
        script = store.dataset_scripts(source, load=True)["script"]
        if source.get("scriptPath", "").endswith(".sql"):
            return {"sql": script, "parameters": {}}
        return build_query(script, {}, tables)

    return filter_choices(
        json.loads(report["definition"]),
        dataset_id,
        parameter,
        search,
        lambda sql, params: query.execute(sql, params, policy, cancelled, authorized_tables=tables),
        choice_source,
        tables=tables,
    )


def report_conversation(store, report_id, owner, policy, version):
    report = store.report_snapshot(report_id, owner, policy, version=version, with_conversation=True)
    state = restore_conversation(store, report, policy)
    messages = {msg.id: dict(id=msg.id, role=msg.role, text=msg.get_text_content()) for msg in state.context}
    for msg in report.get("unpublishedMessages", []):
        messages[msg["id"]] = {key: msg[key] for key in ("id", "role", "text")}
    return dict(sessionId=state.session_id, version=report["version"], messages=list(messages.values()))


class ReportService:
    def __init__(self, store):
        self.store = store

    def publish(
        self,
        task_id,
        dataset,
        blocks,
        summary=None,
        *,
        conversation=None,
        labels=None,
        datasets=None,
        date_format="original",
        time_range="fixed",
        time_presets=None,
        filter_layout=None,
        controls_revision=False,
        analysis=None,
    ):
        self.store.progress(task_id, "render")
        with self.store.db() as db:
            task, _ = self.store.guard(db, task_id)
            payload = json.loads(task["payload"])
            report_id = payload.get("reportId") or uid()
            version = self.store.next_version(db, report_id)
        summary = validate_summary(summary)
        dataset = self.store.dataset_scripts(dataset)
        if datasets:
            datasets = {key: self.store.dataset_scripts(data) for key, data in datasets.items()}
        output = dict(reportId=report_id, version=version)
        agent_state = None
        fields = {
            column: kind for data in (dataset, *(datasets or {}).values()) for column, kind in data["columns"].items()
        }
        labels = column_labels(fields, labels)
        definition = dict(dataset=dataset, blocks=blocks, summary=summary, columnLabels=labels)
        if analysis:
            definition["analysis"] = {"version": version, **analysis}
        if datasets:
            definition["datasets"] = datasets
        if date_format != "original":
            definition["dateFormat"] = date_format
        if filter_layout is not None:
            definition["filterLayout"] = filter_layout
        if time_range != "fixed":
            definition["timeRange"] = time_range
        if time_presets is not None:
            definition["timePresets"] = time_presets
        options = refresh_options(definition)
        if controls_revision:
            widgets = {"input": "输入控件", "select": "下拉框", "searchSelect": "可搜索下拉框", "hidden": "已隐藏"}
            groups = {group["datasetId"]: group for group in options["datasets"]}
            names = [
                groups[c["datasetId"]]["labels"].get(c["parameter"], c["parameter"]) + widgets[c["widget"]]
                for c in options["controls"]
                if not (filter_layout["only"] and c["widget"] == "hidden")
            ]
            prefix = "筛选栏仅显示" if filter_layout["only"] else "筛选栏已更新："
            if names:
                reply = prefix + "、".join(names) + "。"
            else:
                reply = "筛选控件已全部隐藏。" if filter_layout["only"] else "已恢复默认筛选栏。"
            summary = definition.get("summary")
        else:
            reply = f"已生成报表版本。{summary}" if summary else "已生成报表版本。"
        if conversation is not None:
            agent_state = conversation_checkpoint(conversation, reply)
            output.update(
                sessionId=agent_state["session_id"], assistantMessage=assistant_message(agent_state, "report")
            )
        snapshot = public_snapshot(definition, report_id, version, self.store.settings.time_zone, options)
        content = dumps(snapshot)
        if len(content.encode("utf-8")) > 8_000_000:
            raise Failure("报表产物过大，请减少组件或数据范围")
        self.store.progress(task_id, "publish")
        with self.store.db(scheduler=True) as db:
            task, policy = self.store.guard(db, task_id)
            if task["kind"] != "generate":
                current = self.store.report_record(db, report_id, policy, for_update=True)
                if (
                    current["active_version"] != payload["baseVersion"]
                    or self.store.next_version(db, report_id) != version
                ):
                    raise Failure("报表已更新，请基于当前版本重试", 409)
            if "sessionId" in payload:
                definition["sessionId"] = payload["sessionId"]
            if agent_state is not None:
                definition["agentState"] = agent_state
            db.exec_driver_sql(
                "INSERT INTO versions(report_id,version,definition) VALUES(%s,%s,%s)",
                (report_id, version, dumps(definition)),
            )
            if task["kind"] == "generate":
                category_id = payload.get("categoryId") or self.store.legacy_category(db, task["owner"])
                db.exec_driver_sql(
                    "INSERT INTO reports(id,owner,active_version,updated,category_id) VALUES(%s,%s,%s,%s,%s)",
                    (report_id, task["owner"], version, time.time(), category_id),
                )
            else:
                db.exec_driver_sql(
                    "UPDATE reports SET active_version=%s,updated=%s WHERE id=%s", (version, time.time(), report_id)
                )
            db.exec_driver_sql("UPDATE tasks SET report_id=%s,version=%s WHERE id=%s", (report_id, version, task_id))
            self.store.event(db, task_id, "completed", "completed", **output)
        return dict(
            reportId=report_id,
            version=version,
            reportUrl=f"/reports/{report_id}?v={version}",
            downloadUrl=f"/api/reports/{report_id}/download?v={version}",
        )
