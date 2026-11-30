import re

from fastapi import Request

from ..config import Failure
from ..diagnostics import logger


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
