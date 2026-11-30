import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from server.config import Failure
from server.contracts import CreateTask, ReportDataQuery, Revision
from server.query.service import cell
from server.reports.chart_assets import CHART_SCRIPTS
from server.reports.refresh import refresh_options, refresh_parameters
from server.reports.service import refresh_summary, render, validate_summary
from server.tasks.store import Store


def dataset(rows=None):
    return dict(
        sql="SELECT SECRET_INTERNAL",
        parameters={"password": "DO_NOT_EXPOSE"},
        columns={"category": "str", "total": "str"},
        rows=rows if rows is not None else [{"category": "上海", "total": "123456789012345.67"}],
        generatedAt="2026-11-17T09:52:34.123456Z",
        returnedRows=1,
        truncated=False,
    )


def options(html):
    return [json.loads(unescape(value)) for value in re.findall(r' data-option="([^"]*)"', html)]


def test_chart_binding_error_identifies_the_field_and_available_numeric_column():
    data = dict(dataset(), columns={"category": "string", "total": "decimal"})
    with pytest.raises(Failure, match="数值字段 category.*数值列：total"):
        render(data, [{"kind": "bar", "x": "total", "y": "category"}], "id", 1)
    assert options(render(data, [{"kind": "bar", "x": "category", "y": "total"}], "id", 1))


def test_report_only_exports_public_data():
    html = render(
        dataset(),
        [{"kind": "bar", "x": "category", "y": "total"}],
        "id",
        1,
        "汇总所选时间范围内的业务金额，并按业务分类统计。",
    )
    assert options(html)[0]["series"][0]["data"][0]["value"] == 123456789012345.67
    assert "报表概述" in html and "所选时间范围内的业务金额" in html
    assert "SECRET_INTERNAL" not in html and "DO_NOT_EXPOSE" not in html
    assert re.findall(r"<script>(.*?)</script>", html, re.S) == list(CHART_SCRIPTS)
    assert "<script src=" not in html
    assert "<h1" not in html and "返回 TDT 问数平台" not in html
    assert "数据时间 2026-11-17 17:52:34" in html and "版本 1" in html


def test_query_script_files_are_atomic_and_confined(tmp_path):
    store = Store.__new__(Store)
    store.settings = SimpleNamespace(report_dir=tmp_path)
    path = store.save_script("SELECT 1", sql=True)
    assert store.read_script(path) == "SELECT 1"
    assert not list(tmp_path.rglob("*.tmp"))
    with pytest.raises(Failure, match="路径"):
        store.report_path("../outside.sql")


def test_xss_and_money():
    html = render(
        dataset([{"category": "</script><img src=x onerror=alert(1)>", "total": None}]), [{"kind": "table"}], "id", 1
    )
    assert "<img" not in html and "&lt;img" in html
    assert cell(Decimal("123456789012345.67")) == "123456789012345.67"
    label = "</script><img src=x onerror=alert(1)>"
    html = render(dataset([{"category": label, "total": 1}]), [{"kind": "pie", "x": "category", "y": "total"}], "id", 1)
    assert label not in html and options(html)[0]["series"][0]["data"][0]["name"] == label


def test_report_summary_preserves_business_text_and_numbers():
    for value in ("KPI 变化为-1.5%，建议复核。", "平均值 < 5", "甲" * 101):
        assert validate_summary(value) == value
    assert validate_summary("") is None
    for value in ("<b>概述</b>", "${field}", 123):
        with pytest.raises(Failure, match="概述"):
            validate_summary(value)


def test_refresh_summary_preserves_report_scope_when_data_changes():
    original = {"query": dataset()}
    refreshed = {"query": dict(dataset(), rows=[], returnedRows=0)}
    previous = "订单金额有所增加，建议复核大额订单。"
    assert refresh_summary(previous, original, original) == previous
    assert refresh_summary(previous, original, refreshed) == previous


def test_refresh_summary_describes_blocks_and_filters_without_current_values():
    data = dict(dataset(), datasetId="main", rows=[{"total": 18}], filterLabels={"region": "区域"})
    blocks = [
        {"kind": "metric", "y": "total", "title": "告警总量", "unit": "条"},
        {"kind": "line", "x": "date", "y": "total", "title": "每日趋势"},
    ]
    definition = dict(dataset=data, blocks=blocks, columnLabels={"total": "告警总数"})
    summary = refresh_summary(None, {}, {"main": data}, definition=definition)
    assert summary == "本报表展示告警总量、每日趋势，支持按区域筛选。"
    assert "18" not in summary


def test_refresh_rebinds_saved_filters_and_checks_time_range():
    data = dict(
        datasetId="query",
        sql="SELECT t.ts FROM biz.log202611 t WHERE t.ts >= :start AND t.ts < :end AND t.port = :port LIMIT :n",
        parameters=dict(start="2026-11-01", end="2026-11-08", port="东港", n=10),
    )
    definition = {"dataset": data}
    (group,) = refresh_options(definition)["datasets"]
    assert group["timeBounds"] == ["start", "end"] and set(group["parameters"]) == {"start", "end", "port"}
    now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
    families = {"biz": {"log": "*"}}
    updated = refresh_parameters(
        definition, {"timeRange": "last7Days", "filters": {"query": {"port": "西港"}}}, now, families
    )["query"]
    assert updated == dict(start="2026-11-11 12:00:00", end="2026-11-18 12:00:00", port="西港", n=10)
    assert data["parameters"]["port"] == "东港"
    for change in ({"start": "2026-10-31"}, {"start": "2026-11-08"}, {"port": 1}, {"n": 20}):
        with pytest.raises(Failure):
            refresh_parameters(definition, {"filters": {"query": change}}, now, families)
    with pytest.raises(Failure, match="不能同时指定"):
        refresh_parameters(
            definition, {"timeRange": "last7Days", "filters": {"query": {"end": "2026-11-19"}}}, now, families
        )


def test_refresh_exposes_one_frontend_time_range_control():
    first = dict(
        datasetId="summary",
        sql="SELECT ts FROM biz.events WHERE ts >= :start AND ts < :end",
        parameters={"start": "2026-11-18 12:00:00", "end": "2026-11-21 12:00:00"},
        filterLabels={"start": "开始时间", "end": "结束时间"},
    )
    second = dict(
        datasetId="detail",
        sql="SELECT ts FROM biz.detail WHERE ts >= :lo AND ts < :hi",
        parameters={"lo": "2026-11-18 12:00:00", "hi": "2026-11-21 12:00:00"},
        filterLabels={"lo": "明细开始时间", "hi": "明细结束时间"},
    )
    definition = {
        "dataset": first,
        "datasets": {"detail": second},
        "timeRange": {"kind": "rolling", "unit": "hour", "count": 72},
    }
    control = refresh_options(definition)["timeControl"]
    assert control["widget"] == "datetimeRange"
    assert control["valueFormat"] == "YYYY-MM-DD HH:mm:ss"
    assert control["endExclusive"] and control["submitMode"] == "fixed"
    assert control["selectedPreset"] == "last3Days"
    assert control["value"] == {"start": "2026-11-18 12:00:00", "end": "2026-11-21 12:00:00"}
    assert control["bindings"] == [
        dict(
            datasetId="summary",
            startParameter="start",
            endParameter="end",
            startLabel="开始时间",
            endLabel="结束时间",
            startValue="2026-11-18 12:00:00",
            endValue="2026-11-21 12:00:00",
        ),
        dict(
            datasetId="detail",
            startParameter="lo",
            endParameter="hi",
            startLabel="明细开始时间",
            endLabel="明细结束时间",
            startValue="2026-11-18 12:00:00",
            endValue="2026-11-21 12:00:00",
        ),
    ]
    assert [(item["key"], item["label"]) for item in control["presets"]] == [
        ("yesterday", "昨天"),
        ("last3Days", "最近3天"),
        ("last7Days", "最近7天"),
    ]
    definition["timePresets"] = ["lastWeek", "lastMonth"]
    assert [item["key"] for item in refresh_options(definition)["timeControl"]["presets"]] == [
        "yesterday",
        "last3Days",
        "last7Days",
        "lastWeek",
        "lastMonth",
    ]
    definition["timePresets"] = ["unsupported"]
    with pytest.raises(Failure, match="只支持"):
        refresh_options(definition)
    definition.pop("timePresets")
    definition["timeRange"] = {"kind": "rolling", "unit": "hour", "count": 168}
    assert refresh_options(definition)["timeControl"]["selectedPreset"] == "last7Days"
    definition["timeRange"] = {"kind": "calendar", "unit": "month", "count": 1, "offset": -1}
    control = refresh_options(definition)["timeControl"]
    assert control["selectedPreset"] == "lastMonth"
    assert [item["key"] for item in control["presets"]][-1] == "lastMonth"
    definition["timeRange"] = {"kind": "rolling", "unit": "hour", "count": 72}
    definition["filterLayout"] = {"controls": {"start": "hidden"}, "only": False}
    assert [item["datasetId"] for item in refresh_options(definition)["timeControl"]["bindings"]] == ["detail"]
    definition["filterLayout"] = {"controls": {}, "only": True}
    assert "timeControl" not in refresh_options(definition)


@pytest.mark.parametrize(
    ("rule", "today", "tomorrow"),
    [
        (
            {"kind": "rolling", "unit": "day", "count": 3},
            ("2024-02-26 12:00:00", "2024-02-29 12:00:00"),
            ("2024-02-27 12:00:00", "2024-03-01 12:00:00"),
        ),
        (
            {"kind": "rolling", "unit": "day", "count": 7},
            ("2024-02-22 12:00:00", "2024-02-29 12:00:00"),
            ("2024-02-23 12:00:00", "2024-03-01 12:00:00"),
        ),
        (
            {"kind": "calendar", "unit": "month", "count": 1, "offset": -1},
            ("2024-01-01 00:00:00", "2024-02-01 00:00:00"),
            ("2024-02-01 00:00:00", "2024-03-01 00:00:00"),
        ),
        (
            {"kind": "calendar", "unit": "day", "count": 3, "timeZone": "Pacific/Auckland"},
            ("2024-02-28 00:00:00", "2024-03-02 00:00:00"),
            ("2024-02-29 00:00:00", "2024-03-03 00:00:00"),
        ),
    ],
)
def test_saved_relative_rule_is_resolved_again_on_next_refresh(rule, today, tomorrow):
    data = dict(
        datasetId="a",
        sql="SELECT ts FROM biz.events WHERE ts >= :lo AND ts < :hi AND port = :port",
        parameters={"lo": "2023-01-01", "hi": "2023-02-01", "port": "东港"},
        filterLabels={"lo": "开始", "hi": "结束", "port": "港区"},
        timeRange=rule,
    )
    definition = {"dataset": data}
    assert ReportDataQuery(baseVersion=1, timeRange=rule).timeRange
    assert refresh_options(definition)["timeRange"] == rule
    for date, expected in [("2024-02-29", today), ("2024-03-01", tomorrow)]:
        now = datetime.fromisoformat(date + "T12:00:00+00:00")
        result = refresh_parameters(definition, {}, now, {})["a"]
        assert (result["lo"], result["hi"]) == expected and result["port"] == "东港"
        data["parameters"] = result
    assert refresh_parameters(definition, {"timeRange": "fixed"}, now, {})["a"] == result


@pytest.mark.parametrize(
    "predicate,expected",
    [
        ("ts >= DATE_FORMAT(:lo,'%Y%m%d%H%i%s') AND ts < DATE_FORMAT(:hi,'%Y%m%d%H%i%s')", ["lo", "hi"]),
        ("STR_TO_DATE(ts,'%Y%m%d%H%i%s') >= :lo AND STR_TO_DATE(ts,'%Y%m%d%H%i%s') < :hi", ["lo", "hi"]),
        ("ts >= DATE_FORMAT(:lo,'%Y%m%d%H%i%s') AND ts < :hi", []),
    ],
)
def test_datetime_text_range_recognizes_matching_bounds(predicate, expected):
    report = {
        "dataset": dict(
            datasetId="a",
            sql="SELECT ts FROM biz.events WHERE " + predicate,
            parameters={"lo": "2026-11-18", "hi": "2026-11-21"},
        )
    }
    assert refresh_options(report)["datasets"][0]["timeBounds"] == expected


def test_refresh_formats_dates_in_html_without_changing_saved_rows():
    data = dict(
        dataset(), columns={"day": "datetime", "total": "integer"}, rows=[{"day": "2026-11-18T12:30:01", "total": 3}]
    )
    blocks = [{"kind": "table"}, {"kind": "bar", "x": "day", "y": "total"}]
    html = render(data, blocks, "report", 2, date_format="YYYY年MM月DD日")
    assert html.count("2026年11月18日 12:30:01") >= 2
    assert data["rows"][0]["day"] == "2026-11-18T12:30:01"
    assert " data-date-columns " in render(data, blocks, "report", 2, filter_options={})
    assert " data-date-columns " not in render(dataset(), [{"kind": "table"}], "report", 2, filter_options={})


def test_refresh_only_binds_filters_agreed_for_this_report():
    data = dict(
        datasetId="details",
        sql="SELECT t.id FROM biz.visits t WHERE t.hours > :threshold AND t.port = :area",
        parameters={"threshold": 2, "area": "东港"},
        filterLabels={"threshold": "单次停留时长下限（小时）"},
    )
    definition = {"dataset": data}
    (group,) = refresh_options(definition)["datasets"]
    assert group["labels"] == data["filterLabels"] and group["parameters"] == {"threshold": 2}
    now = datetime.now(timezone.utc)
    assert refresh_parameters(definition, {"filters": {"details": {"threshold": 4}}}, now, {}) == {
        "details": {"threshold": 4, "area": "东港"}
    }
    with pytest.raises(Failure, match="筛选参数不存在：area。当前可用参数：threshold$"):
        refresh_parameters(definition, {"filters": {"details": {"area": "西港"}}}, now, {})
    with pytest.raises(Failure, match="threshold.*整数"):
        refresh_parameters(definition, {"filters": {"details": {"threshold": "4"}}}, now, {})
    data["filterLabels"] = {}
    assert refresh_options(definition)["datasets"] == []


def test_combined_refresh_requires_every_selected_condition():
    import sqlite3

    from server.query.policy import validate

    params = {"area": "东区", "kind": "拖网"}
    sql = validate(
        "SELECT id FROM main.boats WHERE area=:area AND kind=:kind", params, {"main": {"boats": ["id", "area", "kind"]}}
    )
    data = dict(datasetId="boats", sql=sql, parameters=params, filterLabels={"area": "水域", "kind": "船型"})
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE boats(id INTEGER,area TEXT,kind TEXT)")
        db.executemany(
            "INSERT INTO boats VALUES(?,?,?)",
            [(1, "东区", "拖网"), (2, "西区", "拖网"), (3, "东区", "围网"), (4, "西区", "围网")],
        )
        now = datetime.now(timezone.utc)
        for changes, expected in [({"area": "西区", "kind": "围网"}, 4), ({"area": "东区"}, 3)]:
            resolved = refresh_parameters({"dataset": data}, {"filters": {"boats": changes}}, now, {})
            assert db.execute(sql, resolved["boats"]).fetchall() == [(expected,)]
            data["parameters"] = resolved["boats"]


@pytest.mark.parametrize("values", [("-10", "30"), ("-10", "-30"), ("0", "0"), ("1e308", "-1e308")])
def test_chart_zero_axis_and_finite_geometry(values):
    data = dataset([{"category": str(i), "total": value} for i, value in enumerate(values)])
    html = render(data, [{"kind": "bar", "x": "category", "y": "total"}], "id", 1)
    (option,) = options(html)
    assert option["yAxis"]["type"] == "value" and not option["yAxis"].get("scale")
    for item, value in zip(option["series"][0]["data"], values, strict=True):
        assert math.isfinite(item["value"]) and (item["value"] < 0) == (Decimal(value) < 0)
        assert format(Decimal(value), "f") in item["detail"]


def test_chart_tooltips_keep_decimal_precision_and_single_line_point():
    value = "123456789012345.6700"
    html = render(
        dataset([{"category": "A", "total": value}]), [{"kind": "line", "x": "category", "y": "total"}], "id", 1
    )
    (series,) = options(html)[0]["series"]
    assert series["type"] == "line" and len(series["data"]) == 1
    assert value in series["data"][0]["detail"]


@pytest.mark.parametrize(("kind", "integer_ticks"), [("integer", True), ("decimal", False)])
def test_horizontal_ranking_retains_query_order_and_axis_precision(kind, integer_ticks):
    data = dict(
        dataset([{"category": "东港", "total": 3}, {"category": "西港", "total": 1}]),
        columns={"category": "string", "total": kind},
    )
    (option,) = options(render(data, [{"kind": "horizontalBar", "x": "category", "y": "total"}], "id", 1))
    assert option["yAxis"]["inverse"] and option["yAxis"]["data"] == ["东港", "西港"]
    assert (option["xAxis"].get("minInterval") == 1) == integer_ticks
    (series,) = option["series"]
    assert series["barMaxWidth"] and series["label"]["show"]


@pytest.mark.parametrize(("value", "plain"), [("1.2300E-7", "0.00000012300"), ("-1.25E+9", "-1250000000")])
def test_report_numbers_use_fixed_decimal_notation(value, plain):
    html = render(
        dataset([{"category": "A", "total": value}]),
        [{"kind": "metric", "y": "total"}, {"kind": "bar", "x": "category", "y": "total"}, {"kind": "table"}],
        "id",
        1,
    )
    assert f'<p class="metric">{plain}</p>' in html
    assert plain in options(html)[0]["series"][0]["data"][0]["detail"] and f'<td class="numeric">{plain}</td>' in html
    assert value not in html


def test_report_uses_chinese_display_names_with_original_data():
    html = render(
        dataset(),
        [{"kind": "metric", "y": "total"}, {"kind": "bar", "x": "category", "y": "total"}, {"kind": "table"}],
        "id",
        1,
        labels={"category": "地区", "total": "金额（元）"},
    )
    assert "<h2>金额（元）</h2>" in html and "<h2>地区 · 金额（元）</h2>" in html
    assert '<th scope="col">地区</th>' in html and "123456789012345.67" in html
    assert "<h2>total" not in html
    html = render(dataset(), [{"kind": "table", "title": "KPI"}], "id", 1, labels={"total": "订单 Total"})
    assert "<h2>KPI</h2>" in html and '<th scope="col">订单 Total</th>' in html


@pytest.mark.parametrize("kinds", [("bar", "table"), ("bar", "line"), ("table", "table"), ("bar", "bar", "table")])
def test_only_requested_components_are_rendered(kinds):
    blocks = [{"kind": kind, "x": "category", "y": "total"} for kind in kinds]
    html = render(dataset(), blocks, "id", 1)
    assert html.count("<table>") == kinds.count("table")
    assert [o["series"][0]["type"] for o in options(html)] == [k for k in kinds if k != "table"]
    assert html.count("<script>") == (2 if options(html) else 1)


def test_incomplete_metric_rejected():
    data = dataset()
    data["truncated"] = True
    with pytest.raises(Failure):
        render(data, [{"kind": "metric", "y": "total"}], "id", 1)
    with pytest.raises(ValidationError):
        render(dataset(), [{"kind": "table", "html": "<script>"}], "id", 1)
    with pytest.raises(Failure):
        render(dataset(), [{"kind": "metric", "y": "category"}], "id", 1)


def test_agent_page_composes_real_blocks_and_survives_revisions():
    from server.reports.page import page_parts, revise_page, without_observations

    page = '<section span="8"><h2>趋势</h2><block ref="2"/></section><details><summary>明细</summary><block ref="1"/></details>'
    rows = [
        dict(category=str(i), total=i, boat=kind) for i in range(120) for kind in ("甲", "乙") if i != 4 or kind == "乙"
    ]
    data = dict(dataset(rows), columns={"category": "string", "total": "integer", "boat": "string"})
    blocks = [dict(kind="table", columns=["boat"]), dict(kind="line", x="category", y="total", seriesField="boat")]
    html = render(data, blocks, "r", 1, page=page)
    assert html.index('<div class="chart"') < html.index("<table>") and html.count('<th scope="col">') == 1
    (chart,) = options(html)
    assert chart["dataZoom"] and len(chart["xAxis"]["data"]) == 120
    a, b = chart["series"]
    assert [a["name"], b["name"]] == ["甲", "乙"] and a["data"][4] == [4, None]
    assert b["data"][4]["value"] == [4, 4]

    def refs(fragment, count):
        return [p for p in page_parts(fragment, count) if isinstance(p, int)]

    assert refs(revise_page(page, 2, 3, None), 3) == [2, 1, 3]
    assert refs(revise_page(page, 2, 3, [1]), 3) == [3, 1, 2]
    assert refs(without_observations("<p>此前数量为十</p>" + page), 2) == [2, 1]
    assert "此前数量" not in without_observations("<p>此前数量为十</p>" + page)
    for invalid in ['<block ref="1"/>', '<div onclick="run()"><block ref="1"/><block ref="2"/></div>']:
        with pytest.raises(Failure):
            page_parts(invalid, 2)


def test_metric_distinguishes_no_rows_zero_and_null():
    block = [{"kind": "metric", "y": "total", "unit": "条"}]
    assert '<p class="empty-state">' in render(dataset([]), block, "id", 1)
    assert '<p class="metric">0 <span class="unit">条' in render(dataset([{"total": 0}]), block, "id", 1)
    assert '<p class="metric">—</p>' in render(dataset([{"total": None}]), block, "id", 1)


@pytest.mark.parametrize("width", ["100%;color:red", "<script>", "6", 0, 13, True, None])
def test_layout_rejects_arbitrary_styles_and_invalid_width(width):
    with pytest.raises(ValidationError):
        render(dataset(), [{"kind": "table", "width": width}], "id", 1)


def test_layout_keeps_order_and_legacy_defaults_without_mutating_data():
    import copy
    from html.parser import HTMLParser

    class Sections(HTMLParser):
        def __init__(self, html):
            super().__init__()
            self.widths = []
            self.feed(html)

        def handle_starttag(self, tag, attrs):
            if tag == "section":
                self.widths.append(dict(attrs)["style"])

    data = dataset()
    original = copy.deepcopy(data)
    blocks = [
        {"kind": "bar", "x": "category", "y": "total", "width": 9},
        {"kind": "line", "x": "category", "y": "total", "width": "quarter"},
        {"kind": "table", "width": 11},
    ]
    assert Sections(render(data, blocks, "id", 2)).widths == [f"--report-columns: {width}" for width in (9, 3, 11)]
    legacy = render(data, [{"kind": "metric", "y": "total"}, {"kind": "table"}], "id", 1)
    assert Sections(legacy).widths == ["--report-columns: 3", "--report-columns: 12"]
    assert data == original


def test_metrics_chart_and_details_use_their_own_queries():
    totals = dict(dataset([{"count": 9}]), datasetId="totals", columns={"count": "integer"})
    groups = dict(dataset([{"category": "甲类", "total": 3}, {"category": "乙类", "total": 6}]), datasetId="groups")
    details = dict(dataset([{"detail": "第一条记录"}]), datasetId="details", columns={"detail": "string"})
    blocks = [
        {"kind": "metric", "y": "count"},
        {"kind": "bar", "datasetId": "groups", "x": "category", "y": "total", "width": 8},
        {"kind": "table", "datasetId": "details", "title": "近期记录", "width": 4},
    ]
    labels = {"count": "总数", "category": "类别", "total": "数量", "detail": "记录"}
    html = render(totals, blocks, "id", 1, labels=labels, datasets={"groups": groups, "details": details})
    assert '<p class="metric">9</p>' in html and options(html)[0]["xAxis"]["data"] == ["甲类", "乙类"]
    assert "<h2>近期记录</h2>" in html and "<td>第一条记录</td>" in html
    assert "使用 3 组查询结果" in html and html.count("<table>") == 1
    with pytest.raises(Failure, match="不存在的数据集"):
        render(totals, blocks, "id", 1, datasets={"groups": groups})


def test_composition_report_shows_data_bound_totals_percentages_and_status():
    grouped = dict(
        dataset([{"类别": "船长", "人数": 25, "状态": "正常"}, {"类别": "船员", "人数": 75, "状态": "待检"}]),
        datasetId="groups",
        columns={"类别": "string", "人数": "integer", "状态": "string"},
        returnedRows=2,
    )
    totals = dict(dataset([{"总人数": 100, "变化": "2.40"}]), columns={"总人数": "integer", "变化": "decimal"})
    blocks = [
        {"kind": "metric", "y": "总人数", "unit": "人", "noteField": "变化", "noteUnit": "%"},
        {"kind": "donut", "datasetId": "groups", "x": "类别", "y": "人数", "unit": "人"},
        {
            "kind": "table",
            "datasetId": "groups",
            "statusField": "状态",
            "statusColors": {"正常": "normal", "待检": "warning"},
        },
    ]
    html = render(totals, blocks, "id", 1, datasets={"groups": grouped})
    (option,) = options(html)
    items = option["series"][0]["data"]
    assert option["title"]["text"] == "合计 100人"
    assert [item["detail"].splitlines()[-1] for item in items] == ["占比：25.0%", "占比：75.0%"]
    assert '<span class="unit">人</span>' in html and '<p class="metric-note">变化 2.40 %</p>' in html
    assert (
        '<span class="badge badge-normal">正常</span>' in html
        and '<span class="badge badge-warning">待检</span>' in html
    )
    with pytest.raises(Failure, match="完整的非负分类数据"):
        render(totals, blocks, "id", 1, datasets={"groups": dict(grouped, truncated=True)})


def test_donut_handles_zero_total_and_rejects_duplicate_categories():
    block = {"kind": "donut", "x": "category", "y": "total"}
    rows = [{"category": "甲", "total": 0}]
    html = render(dataset(rows), [block], "id", 1)
    assert "分类合计为零" in html and options(html)[0]["series"][0]["stillShowZeroSum"] is False
    with pytest.raises(Failure, match="不同类别"):
        render(dataset(rows * 2), [block], "id", 1)


def test_empty_refresh_replaces_chart_with_empty_state_and_keeps_layout():
    block = {"kind": "line", "x": "category", "y": "total", "width": 6, "title": "船舶趋势"}
    old = render(dataset(), [block], "id", 1)
    fresh = render(dataset([]), [block], "id", 2)
    assert options(old) and not options(fresh) and "<script>" not in fresh
    assert "当前筛选范围内没有数据" in fresh and "版本 2" in fresh
    assert "<h2>船舶趋势</h2>" in fresh and "--report-columns: 6" in fresh


@pytest.mark.parametrize(
    ("kind", "rows", "error"),
    [
        ("line", [("甲", None, 0)], "全部为空"),
        ("pie", [("甲", -1, 0)], "非负分类"),
        ("bubble", [(1, 2, "-1e-400")], "非负数值"),
        ("heatmap", [("甲", "春", 0), ("甲", "春", 1)], "组合必须唯一"),
    ],
)
def test_chart_validation_before_publication(kind, rows, error):
    data = dict(dataset([dict(zip(("x", "y", "z"), row)) for row in rows]), columns=dict.fromkeys("xyz", "string"))
    with pytest.raises(Failure, match=error):
        render(data, [dict(kind=kind, x="x", y="y", z="z")], "report", 1)


def test_chart_keeps_partial_null_numeric_values_as_gaps():
    data = dict(
        dataset([{"x": "甲", "y": 3}, {"x": "乙", "y": None}, {"x": "丙", "y": 5}]),
        columns={"x": "string", "y": "number"},
        returnedRows=3,
    )
    (chart,) = options(render(data, [{"kind": "line", "x": "x", "y": "y"}], "report", 1))
    assert [item["value"] for item in chart["series"][0]["data"]] == [3.0, None, 5.0]


def test_varied_charts_support_more_than_eight_blocks_and_categories():
    columns = ["类别", "日期", "数量", "比率", "规模"]
    rows = [dict(zip(columns, (f"类别{i}", f"第{i}天", i, i * 2, i * 3))) for i in range(1, 11)]
    data = dict(dataset(rows), columns=dict.fromkeys(columns, "string"), returnedRows=len(rows))
    blocks = [dict(kind=kind, x="类别", y="数量") for kind in ("bar", "line", "area", "horizontalBar", "donut", "pie")]
    blocks.extend(
        [
            {"kind": "scatter", "x": "数量", "y": "比率"},
            {"kind": "bubble", "x": "数量", "y": "比率", "z": "规模"},
            {"kind": "heatmap", "x": "类别", "y": "日期", "z": "规模"},
        ]
    )
    html = render(data, blocks, "id", 1)
    assert html.count("<section ") == 9
    charts = options(html)
    series = [o["series"][0] for o in charts]
    assert [s["type"] for s in series] == ["bar", "line", "line", "bar", "pie", "pie", "scatter", "scatter", "heatmap"]
    assert all(len(s["data"]) == 10 for s in series)
    assert "areaStyle" in series[2] and charts[3]["yAxis"]["type"] == "category"
    assert series[4]["radius"][0] != series[5]["radius"][0]
    assert series[6]["data"][-1]["value"] == [10, 20]
    assert series[7]["data"][0]["symbolSize"] < series[7]["data"][-1]["symbolSize"]
    assert series[8]["data"][-1]["value"] == [9, 9, 30]
    with pytest.raises(Failure, match="缺少必填绑定：z"):
        render(data, [{"kind": "bubble", "x": "数量", "y": "比率"}], "id", 1)


@pytest.mark.parametrize(
    "model,body",
    [
        (CreateTask, dict(instruction="统计", categoryId="a" * 32, idempotencyKey="abcdefgh")),
        (Revision, dict(instruction="调整", baseVersion=1, idempotencyKey="abcdefgh")),
        (ReportDataQuery, dict(baseVersion=1)),
    ],
)
def test_browser_contract_rejects_sql_and_identity(model, body):
    for key in ("sql", "tenant", "user", "html", "parameters", "dataSource"):
        with pytest.raises(ValidationError):
            model.model_validate(body | {key: "malicious"})
