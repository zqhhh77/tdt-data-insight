import asyncio
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.exc import DBAPIError

from ..agent.runtime import Runtime
from ..config import Failure, Settings
from ..diagnostics import configure_logging, logger, task_id
from ..query.service import QueryService
from ..reports.service import ReportService
from .store import Store, uid


async def execute(settings, store, query, reports, task, model=None, shutdown=None):
    cancelled = threading.Event()
    runtime = Runtime(settings, store, query, reports, task, cancelled, model)

    async def work():
        task_id.set(task["id"])
        logger.info("taskId=%s Worker 开始处理 kind=%s", task["id"], task["kind"])
        if task["kind"] not in {"generate", "revision"}:
            raise Failure("旧版刷新任务已停用，请重新查询报表数据", 409, "refresh_retired")
        await runtime.run()

    pending = asyncio.create_task(work())
    try:
        while not pending.done():
            await asyncio.wait({pending}, timeout=1)
            if pending.done():
                break
            with store.db() as db:
                row = (
                    db.exec_driver_sql("SELECT status,phase,cancel FROM tasks WHERE id=%s", (task["id"],))
                    .mappings()
                    .first()
                )
                if row["status"] == "running":
                    db.exec_driver_sql(
                        "UPDATE tasks SET lease=UNIX_TIMESTAMP(NOW(6)) + %s WHERE id=%s AND status='running'",
                        (settings.lease_seconds, task["id"]),
                    )
            stop = (
                row["cancel"] or row["status"] in {"failed", "cancelled"} or shutdown is not None and shutdown.is_set()
            )
            if stop:
                logger.info(
                    "taskId=%s Worker 请求停止 status=%s phase=%s cancel=%s shutdown=%s",
                    task["id"],
                    row["status"],
                    row["phase"],
                    row["cancel"],
                    shutdown is not None and shutdown.is_set(),
                )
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
        store.finish(task["id"], error.phase, failure_details=error.details)
    except Exception as error:
        number = error.orig.args[0] if isinstance(error, DBAPIError) and error.orig.args else "-"
        frame = traceback.extract_tb(error.__traceback__)[-1]
        logger.error(
            "taskId=%s 任务异常 error=%s errno=%s location=%s:%s",
            task["id"],
            type(error).__name__,
            number,
            frame.name,
            frame.lineno,
        )
        store.finish(task["id"])
    finally:
        if not pending.done():
            cancelled.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def run():
    configure_logging()
    settings = Settings()
    store, query = Store(settings), QueryService(settings)
    reports, worker = ReportService(store), uid()
    logger.info("Worker 已启动 worker=%s maxActive=%s", worker, settings.max_active)
    active = {}
    shutdown = threading.Event()
    executor = ThreadPoolExecutor(max_workers=settings.max_active, thread_name_prefix="tdt-analysis")
    loop = asyncio.get_running_loop()

    def run_task(task):
        asyncio.run(execute(settings, store, query, reports, task, shutdown=shutdown))

    try:
        while True:
            for job in list(active):
                if job.done():
                    try:
                        job.result()
                    except DBAPIError as error:
                        number = error.orig.args[0] if error.orig.args else "-"
                        logger.error("taskId=%s 任务收尾数据库操作失败 errno=%s，Worker 继续运行", active[job], number)
                    del active[job]
            if len(active) < settings.max_active:
                task = await asyncio.to_thread(store.claim, worker)
                if task:
                    active[loop.run_in_executor(executor, run_task, task)] = task["id"]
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
