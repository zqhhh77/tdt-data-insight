import asyncio
import contextlib
import json
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from ..agent.session import restore_conversation
from ..config import DEFAULT_TIME_ZONE, DISPLAY_TIME_FORMAT, QUERY_CONCURRENCY, ROOT, Failure, Settings
from ..contracts import (
    ActiveVersion,
    Answer,
    CategoryId,
    CategoryName,
    CreateTask,
    ReportCategory,
    ReportDataQuery,
    ReportPublication,
    Revision,
    VersionNumber,
)
from ..diagnostics import configure_logging
from ..query.service import QueryService
from ..reports.refresh import filter_choices, refresh_parameters, relative_bounds, report_datasets
from ..reports.scripts import build_query, execute_saved
from ..reports.service import public_snapshot
from ..security.auth import authenticate, rate_limit
from ..tasks.store import LEGACY_EVENTS, PUBLIC_EVENTS, TERMINAL, Store, dumps, public_event, task_event, uid

SSE_HEARTBEAT_SECONDS = 10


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
    query_executor = ThreadPoolExecutor(max_workers=QUERY_CONCURRENCY, thread_name_prefix="tdt-live-query")

    async def choice_query(request: Request):
        if request.app.state.choice_query is None:
            request.app.state.choice_query = QueryService(settings)
        return request.app.state.choice_query

    def display_time(timestamp):
        return datetime.fromtimestamp(timestamp, time_zone).strftime(DISPLAY_TIME_FORMAT)

    def task_times(data):
        result = dict(data)
        if "occurredAt" in result:
            result["occurredAt"] = datetime.fromtimestamp(result["occurredAt"], time_zone).isoformat()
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
        app.state.query_executor = query_executor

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
        app.state.query_executor.shutdown(wait=True, cancel_futures=True)
        if store is None:
            app.state.store.engine.dispose()
        if app.state.choice_query is not None:
            app.state.choice_query.engine.dispose()

    app = FastAPI(title="TDT 问数平台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.query_executor = query_executor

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
        result.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data:; connect-src 'self'; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; object-src 'none'; form-action 'self'",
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

    @app.get("/embedded-test")
    def embedded_preview(identity=Depends(authenticate)):
        return FileResponse(ROOT / "web/preview.html")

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

    @app.get("/api/report-tasks")
    def active_report_tasks(request: Request, identity=Depends(authenticate)):
        rows = request.app.state.store.active_report_tasks(*identity[:2])
        return response(rows=[task_times(row) for row in rows], message="查询成功")

    @app.get("/api/report-tasks/{task_id}")
    def task(task_id: str, request: Request, eventVersion: int = Query(1, ge=1, le=2), identity=Depends(authenticate)):
        return response(task_times(request.app.state.store.task(task_id, *identity[:2], eventVersion)))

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

    query_slots = threading.BoundedSemaphore(QUERY_CONCURRENCY)

    def live_data(store, query, executor, report_id, body, identity):
        owner, policy = identity[:2]
        saved = store.report_snapshot(report_id, owner, policy, version=body.baseVersion)
        definition = json.loads(saved["definition"])
        if not definition.get("blocks") or not definition.get("dataset", {}).get("datasetId"):
            raise Failure("历史版本缺少结构化定义，请重新生成报表", 409)
        payload = body.model_dump(mode="json", exclude_none=True)
        now = datetime.now(time_zone)
        parameters = refresh_parameters(definition, payload, now, policy.table_families)
        datasets = report_datasets(definition)
        if not query_slots.acquire(blocking=False):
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

            futures = {key: executor.submit(execute_dataset, key, data) for key, data in datasets.items()}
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
            query_slots.release()
        definition["dataset"] = refreshed.pop(definition["dataset"]["datasetId"])
        definition["datasets"] = refreshed
        for field in ("dateFormat", "timeRange"):
            if field in payload:
                definition[field] = payload[field]
        snapshot = public_snapshot(definition, report_id, saved["version"], time_zone)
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

    @app.get("/reports/{report_id}")
    @app.get("/api/reports/{report_id}/view")
    @app.get("/api/reports/{report_id}/data")
    def report_data(
        report_id: str,
        request: Request,
        v: VersionNumber | None = None,
        identity=Depends(authenticate),
        query=Depends(choice_query),
    ):
        data = live_data(
            request.app.state.store,
            query,
            request.app.state.query_executor,
            report_id,
            ReportDataQuery(baseVersion=v),
            identity,
        )
        return response(data, message="查询成功")

    @app.post("/api/reports/{report_id}/data")
    def query_report_data(
        report_id: str,
        body: ReportDataQuery,
        request: Request,
        identity=Depends(authenticate),
        query=Depends(choice_query),
    ):
        return response(
            live_data(request.app.state.store, query, request.app.state.query_executor, report_id, body, identity),
            message="查询成功",
        )

    @app.get("/api/reports/{report_id}/filter-choices")
    def report_filter_choices(
        report_id: str,
        v: VersionNumber,
        datasetId: str,
        parameter: str,
        request: Request,
        search: str = Query("", max_length=100),
        identity=Depends(authenticate),
        query=Depends(choice_query),
    ):
        store = request.app.state.store
        rate_limit(store, "choices:" + identity[0], maximum=120)
        report = store.report_snapshot(report_id, *identity[:2], version=v)
        cancelled = threading.Event()
        policy = identity[1]
        tables = policy.tables
        if policy.table_families or any(cols == "*" for entries in tables.values() for cols in entries.values()):
            tables = query.authorized_tables(policy, cancelled)

        def choice_source(source):
            script = store.dataset_scripts(source, load=True)["script"]
            if source.get("scriptPath", "").endswith(".sql"):
                return {"sql": script, "parameters": {}}
            return build_query(script, {}, tables)

        rows = filter_choices(
            json.loads(report["definition"]),
            datasetId,
            parameter,
            search.strip(),
            lambda sql, params: query.execute(sql, params, policy, cancelled, authorized_tables=tables),
            choice_source,
            tables=tables,
        )
        return response(rows=rows, message="查询成功")

    @app.get("/api/reports")
    def reports(request: Request, identity=Depends(authenticate)):
        with request.app.state.store.db() as db:
            rows = (
                db.exec_driver_sql(
                    """SELECT r.id AS reportId,r.active_version AS version,r.updated,r.name,r.published_version AS publishedVersion,
                        c.id AS categoryId,c.name AS categoryName
                        FROM reports r JOIN report_categories c ON c.id=r.category_id
                        WHERE r.scope=%s ORDER BY r.updated DESC LIMIT 100""",
                    (identity[1].fingerprint(),),
                )
                .mappings()
                .all()
            )
        return response(rows=[dict(row, updated=display_time(row["updated"])) for row in rows], message="查询成功")

    @app.delete("/api/reports/{report_id}")
    def delete_report(report_id: str, request: Request, identity=Depends(authenticate)):
        request.app.state.store.remove_report(report_id, *identity[:2])
        return response(message="删除成功")

    @app.get("/api/reports/{report_id}/publication")
    def publication(report_id: str, request: Request, identity=Depends(authenticate)):
        return response(request.app.state.store.publication(report_id, identity[1]), message="查询成功")

    @app.put("/api/reports/{report_id}/publication")
    def publish_version(report_id: str, body: ReportPublication, request: Request, identity=Depends(authenticate)):
        result = request.app.state.store.publication(report_id, identity[1], body.model_dump(exclude_unset=True))
        return response(result, message="发布成功")

    @app.get("/api/report-publications")
    def published_reports(request: Request, keyword: str = "", identity=Depends(authenticate)):
        return response(
            rows=request.app.state.store.published_reports(identity[1], keyword.strip()), message="查询成功"
        )

    @app.get("/api/report-categories")
    def categories(request: Request, identity=Depends(authenticate)):
        return response(rows=request.app.state.store.categories(), message="查询成功")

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
        request.app.state.store.move_report(report_id, identity[1], body.categoryId)
        return response()

    @app.get("/api/reports/{report_id}/versions")
    def versions(report_id: str, request: Request, identity=Depends(authenticate)):
        return response(rows=request.app.state.store.report_versions(report_id, identity[1]), message="查询成功")

    @app.get("/api/reports/{report_id}/conversation")
    def conversation(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
        store = request.app.state.store
        report = store.report_snapshot(report_id, *identity[:2], version=v, with_conversation=True)
        state = restore_conversation(store, report, identity[1])
        messages = {msg.id: dict(id=msg.id, role=msg.role, text=msg.get_text_content()) for msg in state.context}
        for msg in report.get("unpublishedMessages", []):
            messages[msg["id"]] = {key: msg[key] for key in ("id", "role", "text")}
        return response(dict(sessionId=state.session_id, version=report["version"], messages=list(messages.values())))

    @app.put("/api/reports/{report_id}/active-version")
    def activate(report_id: str, body: ActiveVersion, request: Request, identity=Depends(authenticate)):
        request.app.state.store.activate_version(report_id, identity[1], body.version)
        return response()

    def download_identity(identity=Depends(authenticate)):
        if not identity[1].download:
            raise Failure("当前账号不允许下载报表", 403)
        return identity

    @app.get("/api/reports/{report_id}/download")
    def download(
        report_id: str,
        request: Request,
        v: VersionNumber | None = None,
        identity=Depends(download_identity),
        query=Depends(choice_query),
    ):
        snapshot = live_data(
            request.app.state.store,
            query,
            request.app.state.query_executor,
            report_id,
            ReportDataQuery(baseVersion=v),
            identity,
        )
        result = response(snapshot)
        result.headers["Content-Disposition"] = f'attachment; filename="report-{report_id}-v{snapshot["version"]}.json"'
        return result

    @app.get("/api/report-tasks/{task_id}/events")
    def events(
        task_id: str, request: Request, eventVersion: int = Query(1, ge=1, le=2), identity=Depends(authenticate)
    ):
        store = request.app.state.store
        public = eventVersion == 2
        snapshot = store.task(task_id, *identity[:2], eventVersion)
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
                        "SELECT seq,body FROM events WHERE task_id=%s AND seq>%s AND "
                        + (PUBLIC_EVENTS if public else LEGACY_EVENTS)
                        + " ORDER BY seq LIMIT 100",
                        (task_id, after),
                    )
                    .mappings()
                    .all()
                )
            return state, rows

        async def stream():
            nonlocal cursor
            last_heartbeat = 0
            result_sent = False

            def read_result(report_id, version, query):
                current = authenticate(request)
                return live_data(
                    store,
                    query,
                    request.app.state.query_executor,
                    report_id,
                    ReportDataQuery(baseVersion=version),
                    current,
                )

            def final_snapshot():
                current = authenticate(request)
                return store.task(task_id, *current[:2], 2)

            async def frame(event, message, data, event_id):
                nonlocal result_sent
                if not public and data["status"] == "completed" and not result_sent:
                    report_id, version = data["reportId"], data["version"]
                    report = await asyncio.to_thread(read_result, report_id, version, await choice_query(request))
                    data = dict(data, report=report, reportUrl=f"/reports/{report_id}?v={version}")
                    result_sent = True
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
                        data = (
                            public_event(row, state["sessionId"])
                            if public
                            else dict(task_event(row), sessionId=state["sessionId"])
                        )
                        yield await frame("progress", "状态更新", data, cursor)
                    if state["status"] in TERMINAL and cursor >= state["eventId"]:
                        if public:
                            state = await asyncio.to_thread(final_snapshot)
                        yield await frame("snapshot", "查询成功", state, state["eventId"])
                        break
                    if time.monotonic() - last_heartbeat >= SSE_HEARTBEAT_SECONDS:
                        heartbeat = dict(
                            taskId=task_id,
                            sessionId=state["sessionId"],
                            status=state["status"],
                            phase=state.get("phase", state["status"]),
                            serverTime=time.time(),
                        )
                        if state.get("modelMetrics"):
                            heartbeat["modelMetrics"] = state["modelMetrics"]
                        yield sse(
                            "heartbeat",
                            "连接正常",
                            task_times(heartbeat),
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
