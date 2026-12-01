import asyncio
import contextlib
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from ..config import DEFAULT_TIME_ZONE, DISPLAY_TIME_FORMAT, Failure, Settings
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
from ..diagnostics import configure_logging, logger
from ..query.service import QueryService
from ..reports.service import LiveReportService, load_filter_choices, report_conversation
from ..tasks.store import TERMINAL, Store, dumps, public_event, task_event

SSE_HEARTBEAT_SECONDS = 10
routes = APIRouter()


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


def authenticate(request: Request):
    settings = request.app.state.settings
    peer = request.client.host if request.client else ""
    user_id = request.headers.get("user_id", "").strip()
    valid_user_id = bool(re.fullmatch(r"[\w.@:-]{1,80}", user_id))
    is_write = request.method not in {"GET", "HEAD", "OPTIONS"}
    if request.method == "GET" and request.scope["path"] == "/api/reports":
        logger.info(
            "报表列表收到请求 peer=%s username=%r user_id=%r valid_user_id=%s",
            peer,
            request.headers.get("username"),
            request.headers.get("user_id"),
            valid_user_id,
        )
    if not valid_user_id:
        if is_write:
            logger.warning("写请求缺少有效的用户身份 method=%s path=%r peer=%s", request.method, request.url.path, peer)
        raise Failure("缺少有效的用户身份", 401)
    return user_id, settings.policy()


def download_identity(identity=Depends(authenticate)):
    if not identity[1].download:
        raise Failure("当前账号不允许下载报表", 403)
    return identity


async def choice_query(request: Request):
    if request.app.state.choice_query is None:
        request.app.state.choice_query = QueryService(request.app.state.settings)
    return request.app.state.choice_query


def display_time(timestamp, time_zone):
    return datetime.fromtimestamp(timestamp, time_zone).strftime(DISPLAY_TIME_FORMAT)


def task_times(data, time_zone):
    result = dict(data)
    if "occurredAt" in result:
        result["occurredAt"] = datetime.fromtimestamp(result["occurredAt"], time_zone).isoformat()
    for field in ("createdAt", "phaseStartedAt", "serverTime"):
        if field in result:
            timestamp = result[field]
            result[f"{field}Epoch"] = timestamp
            result[field] = display_time(timestamp, time_zone)
    if "history" in result:
        result["history"] = [task_times(item, time_zone) for item in result["history"]]
    return result


def read_report_data(request, query, report_id, body, identity):
    state = request.app.state
    return state.live_reports.data(state.store, query, report_id, body, *identity[:2])


def configure_http(app):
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


@routes.get("/api/identity")
def identity(current=Depends(authenticate)):
    return response({"userId": current[0], "canDownload": current[1].download})


def accepted(request, task_id, identity):
    state = request.app.state
    return response(task_times(state.store.task(task_id, *identity[:2]), state.time_zone), message="请求已受理")


@routes.post("/api/report-tasks")
def generate(body: CreateTask, request: Request, identity=Depends(authenticate)):
    payload = dict(instruction=body.instruction, categoryId=body.categoryId)
    task_id = request.app.state.store.submit(*identity[:2], "generate", payload, body.idempotencyKey)
    return accepted(request, task_id, identity)


@routes.get("/api/report-tasks")
def active_report_tasks(request: Request, identity=Depends(authenticate)):
    state = request.app.state
    rows = state.store.active_report_tasks(*identity[:2])
    return response(rows=[task_times(row, state.time_zone) for row in rows], message="查询成功")


@routes.get("/api/report-tasks/{task_id}")
def task(task_id: str, request: Request, eventVersion: int = Query(1, ge=1, le=2), identity=Depends(authenticate)):
    state = request.app.state
    return response(task_times(state.store.task(task_id, *identity[:2], eventVersion), state.time_zone))


@routes.post("/api/report-tasks/{task_id}/cancel")
def cancel(task_id: str, request: Request, identity=Depends(authenticate)):
    request.app.state.store.cancel(task_id, *identity[:2])
    return accepted(request, task_id, identity)


@routes.post("/api/report-tasks/{task_id}/answer")
def answer(task_id: str, body: Answer, request: Request, identity=Depends(authenticate)):
    request.app.state.store.answer(task_id, *identity[:2], body.answer)
    return accepted(request, task_id, identity)


@routes.post("/api/reports/{report_id}/revisions")
def revise(report_id: str, body: Revision, request: Request, identity=Depends(authenticate)):
    payload = dict(reportId=report_id, baseVersion=body.baseVersion, instruction=body.instruction)
    task_id = request.app.state.store.submit(*identity[:2], "revision", payload, body.idempotencyKey)
    return accepted(request, task_id, identity)


@routes.get("/reports/{report_id}")
@routes.get("/api/reports/{report_id}/view")
@routes.get("/api/reports/{report_id}/data")
def report_data(
    report_id: str,
    request: Request,
    v: VersionNumber | None = None,
    identity=Depends(authenticate),
    query=Depends(choice_query),
):
    data = read_report_data(request, query, report_id, ReportDataQuery(baseVersion=v), identity)
    return response(data, message="查询成功")


@routes.post("/api/reports/{report_id}/data")
def query_report_data(
    report_id: str,
    body: ReportDataQuery,
    request: Request,
    identity=Depends(authenticate),
    query=Depends(choice_query),
):
    return response(read_report_data(request, query, report_id, body, identity), message="查询成功")


@routes.get("/api/reports/{report_id}/filter-choices")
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
    rows = load_filter_choices(
        request.app.state.store, query, report_id, *identity[:2], v, datasetId, parameter, search.strip()
    )
    return response(rows=rows, message="查询成功")


@routes.get("/api/reports")
def reports(request: Request, keyword: str = "", identity=Depends(authenticate)):
    state = request.app.state
    rows = [
        dict(row, updated=display_time(row["updated"], state.time_zone)) for row in state.store.reports(keyword.strip())
    ]
    return response(rows=rows, message="查询成功")


@routes.delete("/api/reports/{report_id}")
def delete_report(report_id: str, request: Request, identity=Depends(authenticate)):
    request.app.state.store.remove_report(report_id, *identity[:2])
    return response(message="删除成功")


@routes.get("/api/reports/{report_id}/publication")
def publication(report_id: str, request: Request, identity=Depends(authenticate)):
    return response(request.app.state.store.publication(report_id, identity[1]), message="查询成功")


@routes.put("/api/reports/{report_id}/publication")
def publish_version(report_id: str, body: ReportPublication, request: Request, identity=Depends(authenticate)):
    result = request.app.state.store.publication(report_id, identity[1], body.model_dump(exclude_unset=True))
    return response(result, message="发布成功")


@routes.get("/api/report-publications")
def published_reports(request: Request, keyword: str = "", identity=Depends(authenticate)):
    return response(rows=request.app.state.store.published_reports(identity[1], keyword.strip()), message="查询成功")


@routes.get("/api/report-categories")
def categories(request: Request, identity=Depends(authenticate)):
    return response(rows=request.app.state.store.categories(), message="查询成功")


@routes.post("/api/report-categories")
def create_category(body: CategoryName, request: Request, identity=Depends(authenticate)):
    return response(request.app.state.store.save_category(identity[0], body.name))


@routes.put("/api/report-categories/{category_id}")
def update_category(category_id: CategoryId, body: CategoryName, request: Request, identity=Depends(authenticate)):
    return response(request.app.state.store.save_category(identity[0], body.name, category_id))


@routes.delete("/api/report-categories/{category_id}")
def delete_category(category_id: CategoryId, request: Request, identity=Depends(authenticate)):
    request.app.state.store.remove_category(identity[0], category_id)
    return response()


@routes.put("/api/reports/{report_id}/category")
def move_report(report_id: str, body: ReportCategory, request: Request, identity=Depends(authenticate)):
    request.app.state.store.move_report(report_id, identity[1], body.categoryId)
    return response()


@routes.get("/api/reports/{report_id}/versions")
def versions(report_id: str, request: Request, identity=Depends(authenticate)):
    return response(rows=request.app.state.store.report_versions(report_id, identity[1]), message="查询成功")


@routes.get("/api/reports/{report_id}/conversation")
def conversation(report_id: str, request: Request, v: VersionNumber | None = None, identity=Depends(authenticate)):
    return response(report_conversation(request.app.state.store, report_id, *identity[:2], v))


@routes.put("/api/reports/{report_id}/active-version")
def activate(report_id: str, body: ActiveVersion, request: Request, identity=Depends(authenticate)):
    request.app.state.store.activate_version(report_id, identity[1], body.version)
    return response()


@routes.get("/api/reports/{report_id}/download")
def download(
    report_id: str,
    request: Request,
    v: VersionNumber | None = None,
    identity=Depends(download_identity),
    query=Depends(choice_query),
):
    snapshot = read_report_data(request, query, report_id, ReportDataQuery(baseVersion=v), identity)
    result = response(snapshot)
    result.headers["Content-Disposition"] = f'attachment; filename="report-{report_id}-v{snapshot["version"]}.json"'
    return result


@routes.get("/api/report-tasks/{task_id}/events")
def events(task_id: str, request: Request, eventVersion: int = Query(1, ge=1, le=2), identity=Depends(authenticate)):
    store = request.app.state.store
    time_zone = request.app.state.time_zone
    public = eventVersion == 2
    snapshot = store.task(task_id, *identity[:2], eventVersion)
    supplied_cursor = request.headers.get("last-event-id", request.query_params.get("cursor"))
    try:
        cursor = max(0, int(supplied_cursor or "0"))
    except ValueError:
        raise Failure("事件游标不合法") from None

    def read(after):
        current = authenticate(request)
        return store.task_updates(task_id, *current[:2], after, eventVersion)

    async def stream():
        nonlocal cursor
        last_heartbeat = 0
        result_sent = False

        def read_result(report_id, version, query):
            current = authenticate(request)
            return read_report_data(request, query, report_id, ReportDataQuery(baseVersion=version), current)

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
            return sse(event, message, task_times(data, time_zone), event_id)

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
                        task_times(heartbeat, time_zone),
                    )
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(0.7)
        except Failure as error:
            retryable = error.code == 503
            message = error.message if retryable else "进度访问已失效"
            yield sse("unavailable", message, dict(taskId=task_id, retryable=retryable))
        except SQLAlchemyError:
            yield sse("unavailable", "进度服务暂不可用", dict(taskId=task_id, retryable=True))

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


def create_app(settings=None, store=None):
    settings = settings or Settings()
    time_zone = getattr(settings, "time_zone", DEFAULT_TIME_ZONE)

    @asynccontextmanager
    async def lifespan(app):
        configure_logging()
        app.state.store = store or Store(settings)
        app.state.choice_query = None
        app.state.live_reports = LiveReportService(time_zone)

        async def supervise():
            while True:
                try:
                    await asyncio.to_thread(app.state.store.maintain)
                except Exception:
                    pass
                await asyncio.sleep(2)

        supervisor = asyncio.create_task(supervise())
        try:
            yield
        finally:
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor
            app.state.live_reports.close()
            if store is None:
                app.state.store.engine.dispose()
            if app.state.choice_query is not None:
                app.state.choice_query.engine.dispose()

    app = FastAPI(title="TDT 问数平台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.time_zone = time_zone
    configure_http(app)
    app.include_router(routes)
    return app


app = create_app()
