import asyncio
import contextlib
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from ..agent.session import restore_conversation
from ..config import DEFAULT_TIME_ZONE, DISPLAY_TIME_FORMAT, ROOT, Failure, Settings
from ..contracts import (
    ActiveVersion,
    Answer,
    CategoryId,
    CategoryName,
    CreateTask,
    Refresh,
    ReportCategory,
    Revision,
    VersionNumber,
)
from ..diagnostics import configure_logging
from ..query.service import QueryService
from ..reports.chart_assets import REPORT_PREVIEW_CSP
from ..reports.refresh import filter_choices, refresh_options
from ..reports.scripts import build_query
from ..security.auth import authenticate, rate_limit
from ..tasks.store import TERMINAL, Store, dumps, task_event, uid


def response_body(data=None, code=200, message="操作成功", *, rows=None):
    if rows is not None:
        return dict(code=code, message=message, rows=rows)
    return dict(code=code, message=message, data=data)


def response(data=None, code=200, message="操作成功", *, rows=None):
    if code in (401, 403):
        code = 401
    elif code >= 500:
        code = 500
    return JSONResponse(response_body(data, code, message, rows=rows), status_code=code)


def sse(event, message, data, event_id=None):
    cursor = "" if event_id is None else f"id: {event_id}\n"
    return f"{cursor}event: {event}\ndata: {dumps(response_body(data, message=message))}\n\n"


def create_app(settings=None, store=None):
    settings = settings or Settings()
    time_zone = getattr(settings, "time_zone", DEFAULT_TIME_ZONE)

    async def choice_query(request: Request):
        if request.app.state.choice_query is None:
            request.app.state.choice_query = QueryService(settings)
        return request.app.state.choice_query

    def display_time(timestamp):
        return datetime.fromtimestamp(timestamp, time_zone).strftime(DISPLAY_TIME_FORMAT)

    def task_times(data):
        result = dict(data)
        for field in ("createdAt", "phaseStartedAt", "serverTime"):
            if field in result:
                timestamp = result[field]
                result[f"{field}Epoch"] = timestamp
                result[field] = display_time(timestamp)
        if "history" in result:
            result["history"] = [task_times(item) for item in result["history"]]
        return result

    @asynccontextmanager
    async def lifespan(app):
        configure_logging()
        app.state.store = store or Store(settings)
        app.state.choice_query = None

        def maintain():
            with app.state.store.db(True) as db:
                app.state.store.maintain(db)
                for table in ("rate_limits", "streams"):
                    db.exec_driver_sql(f"DELETE FROM {table} WHERE expires<%s", (time.time(),))

        async def supervise():
            while True:
                try:
                    await asyncio.to_thread(maintain)
                except Exception:
                    pass
                await asyncio.sleep(2)

        supervisor = asyncio.create_task(supervise())
        yield
        supervisor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await supervisor
        if store is None:
            app.state.store.engine.dispose()
        if app.state.choice_query is not None:
            app.state.choice_query.engine.dispose()

    app = FastAPI(title="TDT 问数平台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings

    @app.middleware("http")
    async def headers(request, call_next):
        length = request.headers.get("content-length")
        if length and (not length.isdigit() or int(length) > 16000):
            return response(code=413, message="请求内容过大")
        if request.method in {"POST", "PUT", "PATCH"}:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 16000:
                    return response(code=413, message="请求内容过大")
            request._body = bytes(body)
        result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Referrer-Policy"] = "no-referrer"
        result.headers.setdefault("Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; object-src 'none'; form-action 'self'"
        )
        return result

    @app.exception_handler(Failure)
    async def failure(request, error):
        return response(code=error.code, message=error.message)

    @app.exception_handler(RequestValidationError)
    async def validation(request, error):
        fields = [
            {"field": ".".join(map(str, item["loc"])), "message": "字段格式不合法或不允许提供"}
            for item in error.errors()
        ]
        return response(data={"fields": fields}, code=400, message="请求参数校验失败")

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        return response(code=error.status_code, message="资源不存在" if error.status_code == 404 else "请求无法处理")

    @app.exception_handler(Exception)
    async def unexpected(request, error):
        return response(code=500, message="服务端处理失败，请稍后重试")

    @app.exception_handler(SQLAlchemyError)
    async def database_unavailable(request, error):
        return response(code=500, message="数据库暂不可用，请检查配置后重试")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (ROOT / "web/index.html").read_text(encoding="utf-8")

    app.mount("/assets", StaticFiles(directory=ROOT / "web"), name="assets")

    @app.get("/api/identity")
    def identity(current=Depends(authenticate)):
        return response({"userId": current[0], "canDownload": current[1].download})

    def accepted(request, task_id, identity):
        return response(task_times(request.app.state.store.task(task_id, *identity[:2])), message="请求已受理")

    @app.post("/api/report-tasks")
    def generate(body: CreateTask, request: Request, identity=Depends(authenticate)):
        rate_limit(request.app.state.store, "task:" + identity[0])
        payload = dict(instruction=body.instruction, categoryId=body.categoryId)
        task_id = request.app.state.store.submit(*identity[:2], "generate", payload, body.idempotencyKey)
        return accepted(request, task_id, identity)

    @app.get("/api/report-tasks/{task_id}")
    def task(task_id: str, request: Request, identity=Depends(authenticate)):
        return response(task_times(request.app.state.store.task(task_id, *identity[:2])))

    @app.post("/api/report-tasks/{task_id}/cancel")
    def cancel(task_id: str, request: Request, identity=Depends(authenticate)):
        request.app.state.store.cancel(task_id, *identity[:2])
        return accepted(request, task_id, identity)

    @app.post("/api/report-tasks/{task_id}/answer")
    def answer(task_id: str, body: Answer, request: Request, identity=Depends(authenticate)):
        request.app.state.store.answer(task_id, *identity[:2], body.answer)
        return accepted(request, task_id, identity)

    @app.post("/api/reports/{report_id}/revisions")
    def revise(report_id: str, body: Revision, request: Request, identity=Depends(authenticate)):
        rate_limit(request.app.state.store, "task:" + identity[0])
        payload = dict(reportId=report_id, baseVersion=body.baseVersion, instruction=body.instruction)
        task_id = request.app.state.store.submit(*identity[:2], "revision", payload, body.idempotencyKey)
        return accepted(request, task_id, identity)

    @app.post("/api/reports/{report_id}/refresh")
    def refresh(report_id: str, body: Refresh, request: Request, identity=Depends(authenticate)):
        rate_limit(request.app.state.store, "task:" + identity[0])
        payload = dict(reportId=report_id, baseVersion=body.baseVersion)
        if body.filters:
            payload["filters"] = {key: dict(sorted(values.items())) for key, values in sorted(body.filters.items())}
        if body.dateFormat is not None:
            payload["dateFormat"] = body.dateFormat
        if body.timeRange is not None:
            payload["timeRange"] = body.model_dump(mode="json", include={"timeRange"}, exclude_none=True)["timeRange"]
        task_id = request.app.state.store.submit(*identity[:2], "refresh", payload, body.idempotencyKey)
        return accepted(request, task_id, identity)

    @app.get("/api/reports/{report_id}/refresh-options")
    def report_refresh_options(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
        report = request.app.state.store.report_snapshot(report_id, *identity[:2], version=v)
        options = refresh_options(json.loads(report["definition"]))
        return response(dict(version=report["version"], **options), message="查询成功")

    @app.get("/api/reports/{report_id}/filter-choices")
    def report_filter_choices(report_id: str, v: VersionNumber, datasetId: str, parameter: str, request: Request,
                              search: str = Query("", max_length=100), identity=Depends(authenticate),
                              query=Depends(choice_query)):
        store = request.app.state.store
        rate_limit(store, "choices:" + identity[0], maximum=120)
        report = store.report_snapshot(report_id, *identity[:2], version=v)
        cancelled = threading.Event()
        policy = identity[1]
        tables = policy.tables
        if policy.table_families or any(cols == "*" for entries in tables.values() for cols in entries.values()):
            tables = query.authorized_tables(policy, cancelled)
        rows = filter_choices(json.loads(report["definition"]), datasetId, parameter, search.strip(),
                              lambda sql, params: query.execute(sql, params, policy, cancelled, authorized_tables=tables),
                              lambda source: build_query(store.dataset_scripts(source, load=True)["script"], {}, tables),
                              tables=tables)
        return response(rows=rows, message="查询成功")

    @app.get("/api/reports")
    def reports(request: Request, identity=Depends(authenticate)):
        with request.app.state.store.db() as db:
            rows = (
                db.exec_driver_sql(
                    """SELECT r.id AS reportId,r.active_version AS version,r.updated,
                        c.id AS categoryId,c.name AS categoryName
                        FROM reports r JOIN report_categories c ON c.owner=r.owner AND c.id=r.category_id
                        WHERE r.owner=%s AND r.scope=%s ORDER BY r.updated DESC LIMIT 100""",
                    (identity[0], identity[1].fingerprint()),
                )
                .mappings()
                .all()
            )
        return response(rows=[dict(row, updated=display_time(row["updated"])) for row in rows], message="查询成功")

    @app.get("/api/report-categories")
    def categories(request: Request, identity=Depends(authenticate)):
        return response(rows=request.app.state.store.categories(identity[0]), message="查询成功")

    @app.post("/api/report-categories")
    def create_category(body: CategoryName, request: Request, identity=Depends(authenticate)):
        return response(request.app.state.store.save_category(identity[0], body.name))

    @app.put("/api/report-categories/{category_id}")
    def update_category(category_id: CategoryId, body: CategoryName, request: Request, identity=Depends(authenticate)):
        return response(request.app.state.store.save_category(identity[0], body.name, category_id))

    @app.delete("/api/report-categories/{category_id}")
    def delete_category(category_id: CategoryId, request: Request, identity=Depends(authenticate)):
        request.app.state.store.remove_category(identity[0], category_id)
        return response()

    @app.put("/api/reports/{report_id}/category")
    def move_report(report_id: str, body: ReportCategory, request: Request, identity=Depends(authenticate)):
        request.app.state.store.move_report(report_id, *identity[:2], body.categoryId)
        return response()

    @app.get("/api/reports/{report_id}/versions")
    def versions(report_id: str, request: Request, identity=Depends(authenticate)):
        return response(rows=request.app.state.store.report_versions(report_id, *identity[:2]), message="查询成功")

    @app.get("/api/reports/{report_id}/conversation")
    def conversation(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
        store = request.app.state.store
        report = store.report_snapshot(report_id, *identity[:2], version=v, with_conversation=True)
        state = restore_conversation(store, report, *identity[:2])
        messages = {msg.id: dict(id=msg.id, role=msg.role, text=msg.get_text_content()) for msg in state.context}
        for msg in report.get("unpublishedMessages", []):
            messages[msg["id"]] = {key: msg[key] for key in ("id", "role", "text")}
        return response(
            dict(sessionId=state.session_id, version=report["version"], messages=list(messages.values()))
        )

    @app.put("/api/reports/{report_id}/active-version")
    def activate(report_id: str, body: ActiveVersion, request: Request, identity=Depends(authenticate)):
        request.app.state.store.activate_version(report_id, *identity[:2], body.version)
        return response()

    def report_response(report_id, request, identity, version, download=False):
        if download and not identity[1].download:
            raise Failure("当前账号不允许下载报表", 403)
        report = request.app.state.store.report(report_id, *identity[:2], version=version)
        headers = (
            {"Content-Disposition": f'attachment; filename="report-{report_id}-v{report["version"]}.html"'}
            if download
            else {}
        )
        headers["Content-Security-Policy"] = REPORT_PREVIEW_CSP + "; sandbox allow-scripts; frame-ancestors 'self'"
        return HTMLResponse(report["html"], headers=headers)

    @app.get("/reports/{report_id}")
    def view(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
        return report_response(report_id, request, identity, v)

    @app.get("/api/reports/{report_id}/download")
    def download(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
        return report_response(report_id, request, identity, v, True)

    @app.get("/api/report-tasks/{task_id}/events")
    def events(task_id: str, request: Request, identity=Depends(authenticate)):
        store = request.app.state.store
        snapshot = store.task(task_id, *identity[:2])
        supplied_cursor = request.headers.get("last-event-id", request.query_params.get("cursor"))
        try:
            cursor = max(0, int(supplied_cursor or "0"))
        except ValueError:
            raise Failure("事件游标不合法") from None
        stream_id = uid()
        with store.db(True) as db:
            count = db.exec_driver_sql(
                "SELECT COUNT(*) FROM streams WHERE owner=%s AND expires>%s", (identity[0], time.time())
            ).scalar_one()
            if count >= 3:
                raise Failure("进度连接过多，请关闭其他页面", 429)
            db.exec_driver_sql(
                "INSERT INTO streams(id,owner,expires) VALUES(%s,%s,%s)", (stream_id, identity[0], time.time() + 35)
            )

        def read(after):
            current = authenticate(request)
            state = store.task(task_id, *current[:2])
            with store.db(True) as db:
                db.exec_driver_sql("UPDATE streams SET expires=%s WHERE id=%s", (time.time() + 35, stream_id))
                rows = (
                    db.exec_driver_sql(
                        "SELECT seq,body FROM events WHERE task_id=%s AND seq>%s ORDER BY seq LIMIT 100",
                        (task_id, after),
                    )
                    .mappings()
                    .all()
                )
            return state, rows

        async def stream():
            nonlocal cursor
            last_heartbeat = 0
            html_sent = False

            def read_html(report_id, version):
                current = authenticate(request)
                return store.report(report_id, *current[:2], version=version)["html"]

            async def frame(event, message, data, event_id):
                nonlocal html_sent
                if data["status"] == "completed" and not html_sent:
                    report_id, version = data["reportId"], data["version"]
                    html = await asyncio.to_thread(read_html, report_id, version)
                    data = dict(data, html=html, reportUrl=f"/reports/{report_id}?v={version}")
                    html_sent = True
                return sse(event, message, task_times(data), event_id)

            try:
                if supplied_cursor is None or cursor > snapshot["eventId"]:
                    cursor = snapshot["eventId"]
                    yield await frame("snapshot", "查询成功", snapshot, cursor)
                    if snapshot["status"] in TERMINAL:
                        return
                while not await request.is_disconnected():
                    state, rows = await asyncio.to_thread(read, cursor)
                    for row in rows:
                        cursor = row["seq"]
                        data = dict(task_event(row), sessionId=state["sessionId"])
                        yield await frame("progress", "状态更新", data, cursor)
                    if state["status"] in TERMINAL and cursor >= state["eventId"]:
                        yield await frame("snapshot", "查询成功", state, state["eventId"])
                        break
                    if time.monotonic() - last_heartbeat >= 10:
                        yield sse(
                            "heartbeat",
                            "连接正常",
                            task_times(dict(taskId=task_id, sessionId=state["sessionId"], serverTime=time.time())),
                        )
                        last_heartbeat = time.monotonic()
                    await asyncio.sleep(0.7)
            except Failure as error:
                retryable = error.code == 503
                message = error.message if retryable else "进度访问已失效"
                yield sse("unavailable", message, dict(taskId=task_id, retryable=retryable))
            except SQLAlchemyError:
                yield sse("unavailable", "进度服务暂不可用", dict(taskId=task_id, retryable=True))
            finally:

                def release():
                    with store.db(True) as db:
                        db.exec_driver_sql("DELETE FROM streams WHERE id=%s", (stream_id,))

                with contextlib.suppress(SQLAlchemyError):
                    await asyncio.to_thread(release)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    return app


app = create_app()
