import asyncio
import json
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from server.api.app import create_app
from server.config import Failure, Policy, Settings
from server.security.auth import authenticate


def test_validation_and_error_envelope_never_echo_input():
    app = create_app(Settings(_env_file=None), store=object())
    app.dependency_overrides[authenticate] = lambda: (
        "user",
        Policy(tables={}, policy_version="1"),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/report-tasks",
            json={
                "sql": "SECRET_QUERY_PASSWORD",
                "instruction": "数据",
                "sessionId": "s",
                "idempotencyKey": "abcdefgh",
            },
        )
        assert response.status_code == 400
        assert response.json()["code"] == 400 and "data" in response.json()
        assert "SECRET_QUERY_PASSWORD" not in response.text
        response = client.post("/api/report-tasks", json={"instruction": "统计", "idempotencyKey": "abcdefgh"})
        assert response.status_code == response.json()["code"] == 400
        assert response.json()["data"]["fields"][0]["field"] == "body.categoryId"
        response = client.post(
            "/api/report-tasks",
            json={"instruction": "统计", "categoryId": "a" * 32, "idempotencyKey": "abcdefgh", "sessionId": "client"},
        )
        assert response.status_code == response.json()["code"] == 400
        assert response.json()["data"]["fields"][0]["field"] == "body.sessionId"
        response = client.post("/api/report-categories", json={"name": "  "})
        assert response.status_code == response.json()["code"] == 400
        response = client.put("/api/reports/demo/active-version", json={"version": 0})
        assert response.status_code == response.json()["code"] == 400
        assert client.get("/missing").json() == {"code": 404, "message": "资源不存在", "data": None}
        assert client.get("/").status_code == 200
        assert client.get("/assets/app.js").status_code == 200


def test_versioned_report_and_download_allow_only_the_embedded_scripts():
    import base64
    import hashlib
    import re

    from server.reports.service import render

    dataset = dict(columns={"地区": "string", "数量": "integer"}, rows=[{"地区": "西港", "数量": 7}],
                   returnedRows=1, truncated=False, generatedAt="2026-11-19T08:00:00Z")
    html = render(dataset, [dict(kind="pie", x="地区", y="数量")], "demo", 2,
                  filter_options={"datasets": [], "timeRange": "fixed", "dateFormat": "original"})

    def report(report_id, owner, policy, *, version):
        assert (report_id, owner, version) == ("demo", "alice", 2)
        return {"version": 2, "html": html}

    app = create_app(Settings(_env_file=None), store=SimpleNamespace(report=report))
    app.dependency_overrides[authenticate] = lambda: ("alice", Policy(policy_version="1", download=True))
    with TestClient(app) as client:
        view = client.get("/reports/demo?v=2")
        download = client.get("/api/reports/demo/download?v=2")
        assert view.status_code == download.status_code == 200
        assert view.text == download.text == html
        policy = view.headers["content-security-policy"]
        assert "sandbox allow-scripts;" in policy and "allow-same-origin" not in policy
        allowed = next(rule for rule in policy.split("; ") if rule.startswith("script-src ")).split()[1:]
        assert allowed[:6] == ["'sha256-rRsUt5pCjyn7b0GzMqZnCBiUIPUoeg9hIwDrV+qn7SA='",
                               "'sha256-cFo38yT0FanqcRUFIiQgrQg2X94Ty7Y7fqQirdGXmWI='",
                               "'sha256-pgdfQy564R6rLBZbGPtBdoDXD4SQ5thfD4rh/CzjNec='",
                               "'sha256-2h/pQomZNWkXfJUv0OFlt6i+4rP0249hG2/tEL8rz8U='",
                               "'sha256-E9IkZpagO6GTVRvW80xFyZaj54SaiNKPVAKBpe6YTaY='",
                               "'sha256-pFKM5ZkcdX+9OWkM/rQaCUJN6u7wP49W3cUVNI1oe9k='"]
        assert allowed[6:] == [
            "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
            for script in re.findall(r"<script>(.*?)</script>", html, re.S)
        ]


def test_filter_choices_uses_saved_query_and_search_binding(monkeypatch):
    from server.query.policy import validate

    policy = Policy(tables={"biz": {"ports": ["id", "name"]}}, policy_version="1")
    saved = {"sql": "SELECT id AS value, name AS label FROM biz.ports WHERE id >= :min_id", "parameters": {"min_id": 1}}
    dataset = dict(datasetId="k", filterLabels={"port": "港区"}, filterSources={"port": saved})
    def snapshot(report_id, owner, current, *, version):
        assert (report_id, owner, current, version) == ("r", "alice", policy, 3)
        return {"version": version, "definition": json.dumps({"dataset": dataset})}

    def execute(sql, params, current, cancelled, *, authorized_tables):
        assert authorized_tables == policy.tables
        assert current == policy and params == {"min_id": 1, "filter_search": "%西%"}
        assert "LIMIT 50" in validate(sql, params, policy.tables)
        return {"rows": [{"value": 12, "label": "西港"}]}

    store = SimpleNamespace(report_snapshot=snapshot)
    app = create_app(Settings(_env_file=None), store=store)
    app.dependency_overrides[authenticate] = lambda: ("alice", policy)
    monkeypatch.setattr("server.api.app.rate_limit", lambda *args, **kwargs: None)
    with TestClient(app) as client:
        app.state.choice_query = SimpleNamespace(execute=execute, engine=SimpleNamespace(dispose=lambda: None))
        url = "/api/reports/r/filter-choices?v=3&datasetId=k"
        result = client.get(url, params={"v": 3, "datasetId": "k", "parameter": "port", "search": "西"})
        assert result.json() == {"code": 200, "message": "查询成功", "rows": [{"value": 12, "label": "西港"}]}
        assert client.get(url + "&parameter=unknown").status_code == 404
        assert client.get(url + "&parameter=port&search=" + "x" * 101).status_code == 400


def test_identity_comes_only_from_a_trusted_proxy_header():
    policy = Policy(policy_version="1")

    def settings(trusted):
        return SimpleNamespace(trusted_proxy_ips=trusted, policy=lambda: policy)

    untrusted = create_app(settings("127.0.0.1"), store=object())
    with TestClient(untrusted, raise_server_exceptions=False) as client:
        assert client.post("/api/login", json={}).status_code == 404
        assert client.post("/api/logout", json={}).status_code == 404
        response = client.get("/api/identity", headers={"X-User-Id": "user-42"})
        assert response.status_code == response.json()["code"] == 401
    trusted = create_app(settings("testclient"), store=object())
    with TestClient(trusted, raise_server_exceptions=False) as client:
        response = client.get("/api/identity")
        assert response.status_code == response.json()["code"] == 401
        response = client.get("/api/identity", headers={"X-User-Id": "user-42"})
        assert response.json() == {
            "code": 200,
            "message": "操作成功",
            "data": {"userId": "user-42", "canDownload": False},
        }
        assert client.get("/api/identity", headers={"X-User-Id": "new-user"}).json()["data"]["userId"] == "new-user"
        response = client.get("/api/reports/example/download", headers={"X-User-Id": "user-42"})
        assert response.status_code == response.json()["code"] == 401


def test_local_proxy_uses_configured_user_for_headerless_requests():
    settings = SimpleNamespace(
        trusted_proxy_ips="127.0.0.1,testclient", local_user_id="11", policy=lambda: Policy(policy_version="1")
    )
    app = create_app(settings, store=object())
    with TestClient(app, client=("127.0.0.1", 39000)) as client:
        assert client.get("/api/identity").json()["data"]["userId"] == "11"
        assert client.get("/api/identity", headers={"X-User-Id": "alice"}).json()["data"]["userId"] == "alice"
    with TestClient(app) as client:
        assert client.get("/api/identity").status_code == 401


@pytest.mark.parametrize("error", [Failure("数据库暂不可用", 503), SQLAlchemyError(), RuntimeError()])
def test_server_failures_return_500(error):
    def unavailable(*args):
        raise error

    store = SimpleNamespace(move_report=unavailable)
    settings = SimpleNamespace(trusted_proxy_ips="testclient", policy=lambda: Policy(policy_version="1"))
    with TestClient(create_app(settings, store=store), raise_server_exceptions=False) as client:
        response = client.put("/api/reports/demo/category", headers={"X-User-Id": "alice"},
                              json={"categoryId": "a" * 32})
    assert response.status_code == response.json()["code"] == 500
    assert response.json()["data"] is None


def test_report_creation_returns_the_server_session_id(monkeypatch):
    from server.api import app as api

    policy = Policy(policy_version="1")
    payload = dict(instruction="统计", categoryId="a" * 32)
    snapshot = dict(
        taskId="server-task", sessionId="server-session", status="queued", createdAt=0, history=[{"phaseStartedAt": 60}]
    )
    submitted = []

    def submit(owner, current_policy, kind, body, idem):
        submitted.append((owner, current_policy, kind, body, idem))
        return snapshot["taskId"]

    monkeypatch.setattr(api, "rate_limit", lambda *_: None)
    store = SimpleNamespace(submit=submit, task=lambda *_: snapshot)
    app = create_app(
        SimpleNamespace(trusted_proxy_ips="testclient", policy=lambda: policy, time_zone=ZoneInfo("UTC")), store=store
    )
    with TestClient(app) as client:
        result = client.post(
            "/api/report-tasks", headers={"X-User-Id": "alice"}, json=dict(payload, idempotencyKey="abcdefgh")
        )
    assert result.status_code == result.json()["code"] == 200
    assert result.json()["data"] == dict(
        snapshot,
        createdAt="1970-01-01 00:00:00",
        createdAtEpoch=0,
        history=[dict(phaseStartedAt="1970-01-01 00:01:00", phaseStartedAtEpoch=60)],
    )
    assert submitted == [("alice", policy, "generate", payload, "abcdefgh")]


@pytest.mark.parametrize("mode", ["live", "snapshot", "resume_after_completion"])
async def test_report_sse_delivers_conversation_and_published_html(mode):
    sent_question = Event()
    if mode != "live":
        sent_question.set()
    question = {"id": "question", "role": "assistant", "kind": "clarification", "text": "请明确时间范围"}
    answer = {"id": "report", "role": "assistant", "kind": "report", "text": "已生成报表版本。"}
    instruction = {"id": "task-user-0", "role": "user", "kind": "instruction", "text": "统计告警"}
    supplement = {"id": "task-user-1", "role": "user", "kind": "answer", "text": "本月"}
    queued = dict(
        taskId="task", sessionId="server-session", status="queued", eventId=1, conversationMessage=instruction
    )
    waiting = dict(
        taskId="task", sessionId="server-session", status="waiting_input", eventId=2, assistantMessage=question
    )
    resumed = dict(queued, eventId=3, conversationMessage=supplement)
    completed = dict(
        taskId="task",
        sessionId="server-session",
        status="completed",
        eventId=4,
        assistantMessage=answer,
        conversationMessage=answer,
        reportId="report",
        version=2,
    )
    html = '<!doctype html>\n<p lang="zh-CN">第二版报表</p>\n'
    report_reads = []

    class Store:
        task = staticmethod(lambda *_: completed if sent_question.is_set() else waiting)

        def report(self, report_id, owner, policy, *, version=None):
            report_reads.append((report_id, owner, policy.policy_version, version))
            return {"html": html}

        @contextmanager
        def db(self, write=False):
            yield self

        def exec_driver_sql(self, sql, params):
            if sql.startswith("SELECT COUNT"):
                return SimpleNamespace(scalar_one=lambda: 0)
            if sql.startswith("SELECT seq"):
                available = [queued, waiting, resumed, completed] if sent_question.is_set() else [queued, waiting]
                rows = [
                    dict(seq=item["eventId"], body=json.dumps(item))
                    for item in available
                    if item["eventId"] > params[1]
                ]
                return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    policy = Policy(policy_version="1")
    app = create_app(SimpleNamespace(trusted_proxy_ips="testclient", policy=lambda: policy))
    app.state.store = Store()
    headers = [(b"x-user-id", b"alice")]
    if mode != "snapshot":
        headers.append((b"last-event-id", b"0" if mode == "live" else b"4"))
    scope = dict(
        type="http",
        asgi={"version": "3.0", "spec_version": "2.4"},
        http_version="1.1",
        method="GET",
        scheme="http",
        path="/api/report-tasks/task/events",
        query_string=b"cursor=99" if mode == "live" else b"",
        root_path="",
        headers=headers,
        client=("testclient", 1),
        server=("test", 80),
    )
    received = asyncio.Queue()
    received.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    frames = []

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"content-type"].startswith(b"text/event-stream")
        if message["type"] != "http.response.body" or not message.get("body"):
            return
        lines = message["body"].decode().splitlines()
        frame = dict(line.split(": ", 1) for line in lines if line)
        frames.append(frame)
        if frame.get("id") == "2":
            assert message["more_body"]
            sent_question.set()

    await asyncio.wait_for(app(scope, received.get, send), timeout=5)
    assert report_reads == [("report", "alice", "1", 2)]
    data = [json.loads(frame["data"])["data"] for frame in frames]
    assert {item["sessionId"] for item in data} == {"server-session"}
    assert [item["html"] for item in data if "html" in item] == [html]
    assert [item["reportUrl"] for item in data if "reportUrl" in item] == ["/reports/report?v=2"]
    if mode != "live":
        assert [(item.get("id"), item["event"]) for item in frames] == [("4", "snapshot")]
        return
    assert [(item.get("id"), item["event"]) for item in frames] == [
        ("1", "progress"),
        ("2", "progress"),
        (None, "heartbeat"),
        ("3", "progress"),
        ("4", "progress"),
        ("4", "snapshot"),
    ]
    assert data[4]["html"] == html and "html" not in data[5]
    assert [item["conversationMessage"] for item in data if "conversationMessage" in item] == [
        instruction,
        question,
        supplement,
        answer,
        answer,
    ]
