import hashlib
import re
import time

from fastapi import Request

from ..config import Failure
from ..diagnostics import logger


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def rate_limit(store, key, maximum=20, seconds=60):
    now = time.time()
    with store.db(True) as db:
        row = (
            db.exec_driver_sql("SELECT count,expires FROM rate_limits WHERE bucket=%s", (digest(key),))
            .mappings()
            .first()
        )
        if row and row["expires"] > now and row["count"] >= maximum:
            raise Failure("请求过于频繁，请稍后重试", 429)
        if not row or row["expires"] <= now:
            db.exec_driver_sql(
                "INSERT INTO rate_limits(bucket,count,expires) VALUES(%s,1,%s) ON DUPLICATE KEY UPDATE count=1,expires=VALUES(expires)",
                (digest(key), now + seconds),
            )
        else:
            db.exec_driver_sql("UPDATE rate_limits SET count=count+1 WHERE bucket=%s", (digest(key),))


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
