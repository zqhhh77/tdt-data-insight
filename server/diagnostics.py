import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

from .config import Failure

task_id = ContextVar("task_id", default="-")
logger = logging.getLogger("server.report")


def configure_logging():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger.setLevel(logging.INFO)


@contextmanager
def operation(name, **fields):
    # Callers pass identifiers and counters only. Exception text may contain SQL or model input.
    label = " ".join([f"taskId={task_id.get()}", name, *(f"{k}={v}" for k, v in fields.items())])
    started = time.monotonic()
    logger.info("%s 开始", label)
    result = {}
    try:
        yield result
    except BaseException as error:
        reason = error.phase if isinstance(error, Failure) else type(error).__name__
        details = " ".join(f"{k}={v}" for k, v in result.items())
        logger.warning(
            "%s 中止 reason=%s elapsedMs=%.0f %s", label, reason, (time.monotonic() - started) * 1000, details
        )
        raise
    else:
        details = " ".join(f"{k}={v}" for k, v in result.items())
        logger.info("%s 结束 elapsedMs=%.0f %s", label, (time.monotonic() - started) * 1000, details)
