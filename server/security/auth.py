import hashlib
import re
import time

from fastapi import Request

from ..config import Failure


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
    trusted = {item.strip() for item in settings.trusted_proxy_ips.split(",") if item.strip()}
    if peer not in trusted:
        raise Failure("身份来源不可信", 403)
    user_id = request.headers.get("x-user-id", "").strip()
    if not user_id and peer in {"127.0.0.1", "::1"}:
        user_id = getattr(settings, "local_user_id", "")
    if not re.fullmatch(r"[\w.@:-]{1,80}", user_id):
        raise Failure("缺少有效的用户身份", 401)
    policy = settings.policy()
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            raise Failure("不允许跨站操作", 403)
    return user_id, policy
