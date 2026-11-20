import asyncio
import functools
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from ..agent.runtime import Runtime
from ..config import Failure, Settings
from ..diagnostics import configure_logging, logger, task_id
from ..query.service import QueryService
from ..reports.refresh import refresh_parameters, report_datasets
from ..reports.page import without_observations
from ..reports.scripts import execute_script
from ..reports.service import ReportService, refresh_summary
from .store import Store, uid


async def execute(settings, store, query, reports, task, model=None, shutdown=None):
    cancelled = threading.Event()
    runtime = Runtime(settings, store, query, reports, task, cancelled, model)

    async def work():
        task_id.set(task["id"])
        logger.info("taskId=%s Worker 开始处理 kind=%s", task["id"], task["kind"])
        if task["kind"] == "refresh":
            store.progress(task["id"], "refresh")
            _, policy = runtime.guard()
            payload = json.loads(task["payload"])
            original = store.report_snapshot(payload["reportId"], task["owner"], policy)
            if original["version"] != payload["baseVersion"]:
                raise Failure("报表已更新", 409)
            definition = json.loads(original["definition"])
            datasets = report_datasets(definition)
            if any(data.get("dialect") != "mysql" or data.get("queryVersion") not in (1, 2) for data in datasets.values()):
                raise Failure("查询定义版本不兼容，请重新生成报表", 409)
            refreshed = {}
            parameters = refresh_parameters(
                definition, payload, datetime.fromtimestamp(task["created"], settings.time_zone), policy.table_families
            )
            progress = functools.partial(store.progress, task["id"])
            tables = None
            for key, data in datasets.items():
                if data["queryVersion"] == 2:
                    if "script" in data:
                        data = store.dataset_scripts(data)
                    script = store.read_script(data["scriptPath"])
                    if tables is None:
                        tables = await runtime.blocking(query.authorized_tables, policy, cancelled)
                    fresh = await runtime.blocking(
                        execute_script, script, data, parameters[key], tables, query, policy, cancelled, progress,
                    )
                    fresh["timeRange"] = payload.get("timeRange", definition.get("timeRange", data["timeRange"]))
                else:
                    fresh = await runtime.blocking(query.execute, data["sql"], parameters[key], policy, cancelled, progress)
                store.progress(task["id"], "check", returned_rows=fresh["returnedRows"], truncated=fresh["truncated"])
                if "filterLabels" in data:
                    fresh["filterLabels"] = data["filterLabels"]
                if "filterSources" in data:
                    fresh["filterSources"] = data["filterSources"]
                if "timeRange" in data and "timeRange" not in payload and "timeRange" not in definition:
                    fresh["timeRange"] = data["timeRange"]
                refreshed[key] = fresh
            blocks = [
                dict(block, datasetId=refreshed[block["datasetId"]]["datasetId"])
                if block.get("datasetId") is not None
                else block
                for block in definition["blocks"]
            ]
            summary = refresh_summary(definition.get("summary"), datasets, refreshed, definition=definition)
            page = definition.get("page")
            if page and any(old.get(k) != refreshed[key].get(k) for key, old in datasets.items()
                            for k in ("parameters", "columns", "truncated", "rows")):
                page = without_observations(page)
            primary = refreshed.pop(definition["dataset"]["datasetId"])
            datasets = {data["datasetId"]: data for data in refreshed.values()}
            reports.publish(
                task["id"], primary, blocks, summary, labels=definition.get("columnLabels"), datasets=datasets,
                date_format=payload.get("dateFormat", definition.get("dateFormat", "original")),
                time_range=payload.get("timeRange", definition.get("timeRange", "fixed")),
                filter_layout=definition.get("filterLayout"),
                page=page,
            )
        else:
            await runtime.run()

    pending = asyncio.create_task(work())
    try:
        while not pending.done():
            await asyncio.wait({pending}, timeout=1)
            with store.db(True) as db:
                row = (
                    db.exec_driver_sql("SELECT status,cancel FROM tasks WHERE id=%s", (task["id"],)).mappings().first()
                )
                if row["status"] == "running":
                    db.exec_driver_sql(
                        "UPDATE tasks SET lease=%s WHERE id=%s", (time.time() + settings.lease_seconds, task["id"])
                    )
                stop = (
                    row["cancel"]
                    or row["status"] in {"failed", "cancelled"}
                    or shutdown is not None
                    and shutdown.is_set()
                )
            if stop:
                cancelled.set()
                pending.cancel()
                try:
                    await pending
                except (asyncio.CancelledError, Exception):
                    pass
                if row["cancel"]:
                    store.finish(task["id"], "cancelled")
                elif shutdown is not None and shutdown.is_set():
                    store.finish(task["id"], "worker_lost")
                return
        await pending
        logger.info("taskId=%s Worker 本轮处理结束", task["id"])
    except asyncio.CancelledError:
        cancelled.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        store.finish(task["id"], "worker_lost")
        raise
    except Failure as error:
        logger.warning("taskId=%s 任务失败 phase=%s code=%s", task["id"], error.phase, error.code)
        store.finish(task["id"], error.phase)
    except Exception as error:
        logger.error("taskId=%s 任务异常 error=%s", task["id"], type(error).__name__)
        store.finish(task["id"])


async def run():
    configure_logging()
    settings = Settings()
    store, query = Store(settings), QueryService(settings)
    reports, worker = ReportService(store), uid()
    logger.info("Worker 已启动 worker=%s maxActive=%s", worker, settings.max_active)
    active = set()
    shutdown = threading.Event()
    executor = ThreadPoolExecutor(max_workers=settings.max_active, thread_name_prefix="tdt-analysis")
    loop = asyncio.get_running_loop()

    def run_task(task):
        asyncio.run(execute(settings, store, query, reports, task, shutdown=shutdown))

    try:
        while True:
            for job in active:
                if job.done():
                    job.result()
            active = {job for job in active if not job.done()}
            if len(active) < settings.max_active:
                task = await asyncio.to_thread(store.claim, worker)
                if task:
                    active.add(loop.run_in_executor(executor, run_task, task))
                    continue
            await asyncio.sleep(0.5)
    finally:
        shutdown.set()
        await asyncio.gather(*active, return_exceptions=True)
        executor.shutdown(wait=True)
        store.engine.dispose()
        query.engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
