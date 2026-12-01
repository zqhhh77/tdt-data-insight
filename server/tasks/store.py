import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager, suppress

from ..config import Failure
from ..database import database_time, mysql_engine
from ..diagnostics import logger

TERMINAL = {"completed", "failed", "cancelled"}
LEGACY_EVENTS = "JSON_EXTRACT(body, '$.type') IS NULL"
TECHNICAL_PHASES = ("model", "model_stream", "validate", "plan", "query", "reading", "check", "sandbox")
PUBLIC_EVENTS = "1=1"
SCRIPT_PATH = re.compile(r"scripts/([0-9a-f]{64})\.(?:py|sql)")
MESSAGES = {
    "scope_analysis": "已确定探索目标",
    "explore": "正在验证分析维度",
    "choose_visuals": "正在根据查询结果选择展示方式",
    "denied": "当前数据权限或查询策略不允许本次操作",
    "conflict": "任务或报表状态已变化，请基于最新版本重试",
    "unavailable": "数据库或模型服务暂不可用，请检查配置后重试",
    "budget": "分析预算已用完，请缩小范围后重试",
    "context_limit": "完整会话超过模型上下文容量",
    "queued": "已受理，等待执行服务领取",
    "model": "正在请求模型",
    "model_stream": "正在接收模型响应",
    "model_limit": "已达到单任务模型调用次数上限",
    "tool_limit": "已达到单任务工具调用次数上限",
    "sandbox": "正在沙箱中运行查询脚本",
    "prepare": "已开始处理任务",
    "analysis": "正在分析需求",
    "metadata": "正在读取可用的数据结构",
    "planning": "正在准备查询方案",
    "validate": "正在检查查询范围与权限",
    "plan": "正在检查查询开销",
    "query": "正在查询数据",
    "reading": "正在读取查询结果",
    "check": "查询结果已返回",
    "correct": "查询需要调整，正在重新准备",
    "action_required": "模型回复已结束，正在继续提交报表或追问",
    "tool_error": "报表工具执行异常",
    "layout": "正在整理报表内容与展示方案",
    "refresh": "正在读取已保存的查询条件",
    "refresh_retired": "刷新已改为实时取数，请重新查询报表数据",
    "reuse": "已读取原报表数据",
    "render": "正在生成概述与图表",
    "publish": "正在保存报表版本",
    "completed": "报表已完成",
    "failed": "任务未完成",
    "cancelled": "任务已取消",
    "cancelling": "已请求取消，正在停止任务",
    "waiting_input": "请补充关键口径",
    "expired": "等待超时，请重新提交",
    "worker_lost": "执行服务中断，请重新提交",
    "timeout": "任务超时，请缩小范围后重试",
}
DETAILS = {
    "queued": "任务已保存，执行服务尚未领取。",
    "model": "已进入模型调用，正在等待本轮响应。",
    "model_stream": "已收到本轮首个响应片段，正在接收后续内容。",
    "model_limit": "本任务已用完配置的模型调用次数。",
    "tool_limit": "本任务已用完配置的工具调用次数。",
    "sandbox": "正在按本组筛选条件生成查询语句。",
    "prepare": "正在核对任务和数据访问范围。",
    "analysis": "正在读取本次需求和已有对话。",
    "metadata": "只读取当前账号获准使用的库、表和字段信息。",
    "planning": "正在根据可用字段准备查询条件与统计方式。",
    "validate": "正在核对只读要求、数据范围和查询参数。",
    "plan": "正在检查本次查询的预计开销，尚未读取业务结果。",
    "query": "查询已进入执行阶段，结果尚未返回。",
    "reading": "正在接收结果并检查行数、大小和字段格式。",
    "check": "已取得本次查询结果，继续准备报表。",
    "correct": "上一次查询脚本试跑失败，正在根据错误提示调整。",
    "action_required": "尚未发布报表或发出追问，已提示模型继续调用工具。",
    "tool_error": "报表工具处理本轮请求时发生异常。可按任务 ID 查看 Worker 日志。",
    "layout": "正在归纳本次涉及的数据内容，并选择图表与字段的对应关系。",
    "refresh": "将按原查询条件读取最新数据。",
    "reuse": "先使用原报表的数据；仅调整展示时无需重新查询。",
    "render": "正在生成报表概述、图表和明细，并检查展示内容。",
    "publish": "图表已生成，正在保存数据和新版本；保存成功后才能查看。",
    "completed": "报表版本已保存，可以查看结果。",
    "waiting_input": "需要你确认关键口径。补充后继续，不会自行猜测。",
    "cancelling": "取消请求已收到，等待正在执行的操作停止；尚未确认取消完成。",
    "cancelled": "任务已停止。已有报表版本仍可查看。",
}
QUEUE_MESSAGES = {
    "ready": (MESSAGES["queued"], DETAILS["queued"]),
    "capacity": ("等待可用的处理名额", "当前运行任务数已达到全局并发上限。"),
    "running": ("等待同一会话的任务完成", "同一会话已有任务正在执行。"),
    "waiting_input": ("同一会话的前序任务正在等待补充", "请先处理前序任务的追问，或取消前序任务。"),
    "queued": ("等待同一会话的前序任务", "同一会话有更早提交的任务正在排队。"),
}
CLARIFICATIONS = {
    "metric": "请明确需要统计的指标及计算口径",
    "time": "请明确时间范围、粒度与业务时区",
    "scope": "请明确需要分析的数据范围及筛选条件",
}


def uid():
    return uuid.uuid4().hex


def work_activity(kind, title, parent=None, *, activity_id=None, status="queued", detail=None, **public):
    item = dict(
        activityId=activity_id or uid(),
        kind=kind,
        title=title.strip()[:240],
        status=status,
        attempt=1,
    )
    if parent:
        item["parentActivityId"] = parent
    if detail:
        item["detail"] = detail.strip()[:500]
    item.update(public)
    return item


def query_activity(title, parent=None):
    return work_activity("query", title or "执行查询", parent)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def script_paths(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "scriptPath" and isinstance(item, str) and SCRIPT_PATH.fullmatch(item):
                yield item
            yield from script_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from script_paths(item)


def user_message(task_id, text, answer_number=0):
    return dict(
        id=f"{task_id}-user-{answer_number}",
        role="user",
        kind="answer" if answer_number else "instruction",
        text=text,
    )


def task_event(row):
    data = dict(json.loads(row["body"]), eventId=row["seq"])
    if "assistantMessage" in data:
        data["conversationMessage"] = data["assistantMessage"]
    return data


def public_event(row, session_id):
    data = task_event(row)
    kind = data.get("type", "task.updated")
    event = dict(
        schemaVersion=2,
        type=kind,
        sessionId=session_id,
        taskId=data["taskId"],
        eventId=row["seq"],
        occurredAt=data["serverTime"],
    )
    if kind == "activity.updated":
        return event | {"activity": data["activity"]}
    if kind == "message.upserted":
        return event | {"item": data["item"]}
    event.update(
        {
            key: data[key]
            for key in (
                "status",
                "phase",
                "message",
                "detail",
                "serverTime",
                "phaseStartedAt",
                "queueReason",
                "clarification",
                "conversationMessage",
                "reportId",
                "version",
            )
            if key in data
        }
    )
    event["cancelRequested"] = data["phase"] == "cancelling"
    if event["status"] == "completed":
        event["result"] = {"reportId": data["reportId"], "version": data["version"]}
    return event


class Store:
    def __init__(self, settings):
        self.settings = settings
        self.engine = mysql_engine(settings.platform_mysql_url.get_secret_value(), 4)

    def initialize(self):
        from ..config import ROOT

        try:
            self.settings.report_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise Failure("报表存储目录无法创建，请检查配置", 503) from None
        with self.engine.begin() as db:
            for statement in (ROOT / "migrations/001.sql").read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    db.exec_driver_sql(statement)
            for table in ("tasks", "reports"):
                legacy = db.exec_driver_sql(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME='tenant'",
                    (table,),
                ).scalar_one()
                if legacy:
                    db.exec_driver_sql(f"ALTER TABLE `{table}` DROP COLUMN `tenant`")
            db.exec_driver_sql("DROP TABLE IF EXISTS sessions")
            columns = {
                row[0]
                for row in db.exec_driver_sql(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='versions'"
                )
            }
            for column in ("html", "html_path"):
                if column in columns:
                    db.exec_driver_sql(f"ALTER TABLE versions DROP COLUMN {column}")
            report_columns = set(db.exec_driver_sql("SHOW COLUMNS FROM reports").scalars())
            if "version" in report_columns:
                if "category_id" not in report_columns:
                    db.exec_driver_sql("ALTER TABLE reports ADD COLUMN category_id CHAR(32) NULL")
                for owner in db.exec_driver_sql(
                    "SELECT DISTINCT owner FROM reports WHERE category_id IS NULL"
                ).scalars():
                    db.exec_driver_sql(
                        "UPDATE reports SET category_id=%s WHERE owner=%s AND category_id IS NULL",
                        (self.legacy_category(db, owner), owner),
                    )
                db.exec_driver_sql("ALTER TABLE versions MODIFY report_id CHAR(32) COLLATE utf8mb4_bin NOT NULL")
                db.exec_driver_sql("""ALTER TABLE reports RENAME COLUMN version TO active_version,
                    MODIFY category_id CHAR(32) NOT NULL,
                    ADD CONSTRAINT reports_category_fk FOREIGN KEY(owner,category_id) REFERENCES report_categories(owner,id),
                    ADD CONSTRAINT reports_active_version_fk FOREIGN KEY(id,active_version) REFERENCES versions(report_id,version)""")
            additions = {
                "name": "VARCHAR(80) NULL",
                "description": "VARCHAR(200) NOT NULL DEFAULT ''",
                "published_version": "INT NULL",
            }
            changes = [f"ADD COLUMN {name} {sql}" for name, sql in additions.items() if name not in report_columns]
            if not db.exec_driver_sql(
                "SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA=DATABASE() "
                "AND TABLE_NAME='reports' AND CONSTRAINT_NAME='reports_published_version_fk'"
            ).scalar():
                changes.append(
                    "ADD CONSTRAINT reports_published_version_fk FOREIGN KEY(id,published_version) "
                    "REFERENCES versions(report_id,version)"
                )
            if changes:
                db.exec_driver_sql("ALTER TABLE reports " + ", ".join(changes))
            if not db.exec_driver_sql(
                "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
                "AND TABLE_NAME='report_categories' AND INDEX_NAME='report_category_id'"
            ).scalar():
                db.exec_driver_sql("ALTER TABLE report_categories ADD UNIQUE KEY report_category_id(id)")
            if not db.exec_driver_sql(
                "SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA=DATABASE() "
                "AND TABLE_NAME='reports' AND CONSTRAINT_NAME='reports_shared_category_fk'"
            ).scalar():
                db.exec_driver_sql(
                    "ALTER TABLE reports ADD CONSTRAINT reports_shared_category_fk "
                    "FOREIGN KEY(category_id) REFERENCES report_categories(id)"
                )
            if db.exec_driver_sql(
                "SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA=DATABASE() "
                "AND TABLE_NAME='reports' AND CONSTRAINT_NAME='reports_category_fk'"
            ).scalar():
                db.exec_driver_sql("ALTER TABLE reports DROP FOREIGN KEY reports_category_fk")

        self.migrate_inline_scripts()

    def migrate_inline_scripts(self):
        for table, keys, paths in (
            ("datasets", ("id",), ("$.script", "$.filterSources.*.script")),
            (
                "versions",
                ("report_id", "version"),
                (
                    "$.dataset.script",
                    "$.dataset.filterSources.*.script",
                    "$.datasets.*.script",
                    "$.datasets.*.filterSources.*.script",
                ),
            ),
        ):
            select = (
                f"SELECT {','.join(keys)},definition FROM {table} WHERE JSON_CONTAINS_PATH(definition,'one',"
                + ",".join(["%s"] * len(paths))
                + ") ORDER BY "
                + ",".join(keys)
                + " LIMIT 16 FOR UPDATE"
            )
            update = f"UPDATE {table} SET definition=%s WHERE " + " AND ".join(key + "=%s" for key in keys)
            while True:
                with self.engine.begin() as db:
                    rows = db.exec_driver_sql(select, paths).mappings().all()
                    for row in rows:
                        data = json.loads(row["definition"])
                        if table == "versions":
                            data["dataset"] = self.dataset_scripts(data["dataset"])
                            if "datasets" in data:
                                data["datasets"] = {k: self.dataset_scripts(v) for k, v in data["datasets"].items()}
                        else:
                            data = self.dataset_scripts(data)
                        db.exec_driver_sql(update, (dumps(data), *(row[key] for key in keys)))
                if len(rows) < 16:
                    break

    def report_path(self, relative):
        root = self.settings.report_dir.resolve()
        path = (root / relative).resolve()
        if path == root or root not in path.parents:
            raise Failure("报表文件路径不合法", 500)
        return path

    def write_report(self, relative, content):
        path, temporary = self.report_path(relative), None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.{uid()}.tmp")
            temporary.write_bytes(content.encode("utf-8"))
            os.replace(temporary, path)
        except OSError:
            if temporary:
                with suppress(OSError):
                    temporary.unlink()
            raise Failure("报表文件无法保存，请检查存储目录", 503) from None

    def save_script(self, source, *, sql=False):
        if not isinstance(source, str) or not source.strip():
            raise Failure("查询脚本内容为空或格式不正确", 503)
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        relative = f"scripts/{digest}.{'sql' if sql else 'py'}"
        if self.report_path(relative).is_file():
            self.read_script(relative)
        else:
            self.write_report(relative, source)
        return relative

    def read_script(self, relative):
        match = SCRIPT_PATH.fullmatch(relative) if isinstance(relative, str) else None
        if not match:
            raise Failure("查询脚本文件路径不合法", 503)
        try:
            content = self.report_path(relative).read_bytes()
            if hashlib.sha256(content).hexdigest() != match[1]:
                raise Failure("查询脚本文件内容校验失败", 503)
            return content.decode("utf-8")
        except (OSError, UnicodeError):
            raise Failure("查询脚本文件暂不可用，请检查报表存储目录", 503) from None

    def dataset_scripts(self, data, *, load=False):
        """Translate only query definitions and candidate queries, never business rows."""
        result = dict(data)
        if load and "scriptPath" in result:
            result["script"] = self.read_script(result.pop("scriptPath"))
        elif not load and "script" in result:
            result["scriptPath"] = self.save_script(result.pop("script"))
        elif not load and ("scriptPath" in result or result.get("queryVersion") in (2, 3)):
            self.read_script(result.get("scriptPath"))
        if "filterSources" in result:
            result["filterSources"] = {
                name: self.dataset_scripts(source, load=load) for name, source in result["filterSources"].items()
            }
        return result

    @contextmanager
    def db(self, transaction=False, *, scheduler=False):
        if not transaction and not scheduler:
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
                yield db
            return
        with self.engine.begin() as db:
            if scheduler:
                # 仅需要跨任务协调时锁调度器，普通事务只锁相关业务行。
                db.exec_driver_sql("INSERT INTO scheduler(id) VALUES(1) ON DUPLICATE KEY UPDATE id=1")
            yield db

    def event(self, db, task_id, phase, status=None, **extra):
        now = database_time(db)
        if status:
            previous = (
                db.exec_driver_sql("SELECT status,started,budget_usage FROM tasks WHERE id=%s", (task_id,))
                .mappings()
                .first()
            )
            if previous["status"] == "running" and status != "running":
                budget_usage = json.loads(previous["budget_usage"] or "{}")
                budget_usage["seconds"] = budget_usage.get("seconds", 0) + max(0, now - previous["started"])
                db.exec_driver_sql("UPDATE tasks SET budget_usage=%s WHERE id=%s", (dumps(budget_usage), task_id))
            db.exec_driver_sql("UPDATE tasks SET status=%s WHERE id=%s", (status, task_id))
        db.exec_driver_sql("UPDATE tasks SET phase=%s, updated=%s WHERE id=%s", (phase, now, task_id))
        if phase == "queued":
            self.sync_queue(db, task_id, extra)
            return
        status_now = status or db.exec_driver_sql("SELECT status FROM tasks WHERE id=%s", (task_id,)).scalar_one()
        self.record_event(db, task_id, phase, status_now, now, **extra)
        if status:
            self.sync_queue(db)

    def record_event(self, db, task_id, phase, status, now, **extra):
        body = dict(
            taskId=task_id,
            status=status,
            phase=phase,
            message=MESSAGES[phase],
            detail=DETAILS.get(phase, "本次任务没有完成，已有报表版本仍可查看。"),
            serverTime=now,
            phaseStartedAt=now,
        )
        body.update(extra)
        message = body.get("assistantMessage") or body.get("conversationMessage")
        if message:
            self.write_public_events(db, task_id, [dict(type="message.upserted", item=message)], now)
        if status in {"cancelled", "failed"}:
            rows = db.exec_driver_sql(
                "SELECT body FROM events WHERE task_id=%s AND JSON_EXTRACT(body,'$.type')='activity.updated' ORDER BY seq",
                (task_id,),
            ).scalars()
            activities = {}
            for entry in rows:
                activity = json.loads(entry)["activity"]
                activities[activity["activityId"]] = activity
            self.write_public_events(
                db,
                task_id,
                [
                    dict(
                        type="activity.updated",
                        activity=a
                        | {
                            "status": "cancelled" if a["status"] == "queued" else status,
                            "finishedAt": now,
                            "detail": "任务结束，此项尚未开始执行。"
                            if a["status"] == "queued"
                            else "任务已停止，此项未完成。",
                        },
                    )
                    for a in activities.values()
                    if a["status"] in {"running", "queued"}
                ],
                now,
            )
        if status == "running":
            written = db.exec_driver_sql(
                "INSERT INTO events(task_id,body) SELECT id,%s FROM tasks "
                "WHERE id=%s AND status='running' AND cancel=0",
                (dumps(body), task_id),
            )
            if not written.rowcount:
                return
        else:
            db.exec_driver_sql("INSERT INTO events(task_id,body) VALUES(%s,%s)", (task_id, dumps(body)))
        logger.info("taskId=%s status=%s phase=%s %s", task_id, status, phase, body["message"])

    def write_public_events(self, db, task_id, entries, now):
        if entries:
            db.exec_driver_sql(
                "INSERT INTO events(task_id,body) VALUES(%s,%s)",
                [(task_id, dumps(dict(taskId=task_id, serverTime=now, **entry))) for entry in entries],
            )

    def activities(self, task_id, *items):
        with self.db() as db:
            status = db.exec_driver_sql("SELECT status FROM tasks WHERE id=%s", (task_id,)).scalar()
            clarification_finished = status == "waiting_input" and all(
                item["kind"] == "tool" and item.get("tool") == "request_clarification" and item["status"] == "succeeded"
                for item in items
            )
            if status != "completed" and not clarification_finished:
                self.guard(db, task_id)
            self.write_public_events(
                db, task_id, [dict(type="activity.updated", activity=item) for item in items], database_time(db)
            )

    def model_metrics(self, task_id, metrics):
        with self.db() as db:
            self.guard(db, task_id)
            db.exec_driver_sql(
                "UPDATE tasks SET budget_usage=JSON_SET(COALESCE(budget_usage,JSON_OBJECT()), "
                "'$.modelMetrics',JSON_EXTRACT(%s,'$')) WHERE id=%s AND status='running'",
                (dumps(metrics), task_id),
            )

    def sync_queue(self, db, entering=None, extra=None):
        rows = (
            db.exec_driver_sql("""
            SELECT t.id,t.owner,t.session,t.status,
                (SELECT JSON_UNQUOTE(JSON_EXTRACT(e.body,'$.queueReason')) FROM events e
                 WHERE t.status='queued' AND e.task_id=t.id ORDER BY e.seq DESC LIMIT 1) AS previous
            FROM tasks t WHERE t.status IN ('running','waiting_input','queued') ORDER BY t.created,t.id
        """)
            .mappings()
            .all()
        )
        blockers = {(r["owner"], r["session"]): r["status"] for r in rows if r["status"] != "queued"}
        running = sum(r["status"] == "running" for r in rows)
        eligible = None
        for row in rows:
            if row["status"] != "queued":
                continue
            session = row["owner"], row["session"]
            reason = blockers.get(session, "capacity" if running >= self.settings.max_active else "ready")
            blockers.setdefault(session, "queued")
            if eligible is None and reason == "ready":
                eligible = row["id"]
            if reason != row["previous"] or row["id"] == entering:
                message, detail = QUEUE_MESSAGES[reason]
                event_fields = extra if row["id"] == entering and extra else {}
                # A new reason advances the SSE cursor while preserving the original queue timeout.
                self.record_event(
                    db,
                    row["id"],
                    "queued",
                    "queued",
                    database_time(db),
                    queueReason=reason,
                    message=message,
                    detail=detail,
                    **event_fields,
                )
        return eligible

    def guard(self, db, task_id):
        task = db.exec_driver_sql("SELECT * FROM tasks WHERE id=%s", (task_id,)).mappings().first()
        now = database_time(db)
        if not task or task["status"] != "running" or task["cancel"] or task["lease"] < now:
            state = {key: task.get(key) for key in ("status", "phase", "cancel", "lease", "worker")} if task else None
            logger.warning("taskId=%s 任务状态检查未通过 state=%s checkedAt=%s", task_id, state, now)
            raise Failure("任务已停止", 409)
        policy = self.settings.policy()
        return task, policy

    def progress(self, task_id, phase, *, returned_rows=None, truncated=None, detail=None, activity_id=None):
        with self.db() as db:
            self.guard(db, task_id)
            extra = {} if returned_rows is None else {"returnedRows": returned_rows, "truncated": bool(truncated)}
            if detail:
                extra["detail"] = detail
            if activity_id:
                extra["activityId"] = activity_id
            now = database_time(db)
            if phase not in TECHNICAL_PHASES:
                changed = db.exec_driver_sql(
                    "UPDATE tasks SET phase=%s,updated=%s WHERE id=%s AND status='running' AND cancel=0",
                    (phase, now, task_id),
                )
                if not changed.rowcount:
                    raise Failure("任务已停止", 409)
            self.record_event(db, task_id, phase, "running", now, **extra)

    def categories(self):
        with self.db() as db:
            return [
                dict(row)
                for row in db.exec_driver_sql(
                    "SELECT id AS categoryId,name FROM report_categories ORDER BY name,id"
                ).mappings()
            ]

    def category(self, db, category_id, *, for_update=False):
        if not db.exec_driver_sql(
            "SELECT 1 FROM report_categories WHERE id=%s" + (" FOR UPDATE" if for_update else ""), (category_id,)
        ).scalar():
            raise Failure("报表类别不存在", 500)

    def save_category(self, owner, name, category_id=None):
        with self.db(scheduler=True) as db:
            if category_id is not None:
                current_name = db.exec_driver_sql(
                    "SELECT name FROM report_categories WHERE id=%s", (category_id,)
                ).scalar()
                if current_name is None:
                    raise Failure("报表类别不存在", 500)
                if current_name == name:
                    return dict(categoryId=category_id, name=name)
            existing = db.exec_driver_sql("SELECT 1 FROM report_categories WHERE name=%s LIMIT 1", (name,)).scalar()
            if existing:
                raise Failure("报表类别名称已存在", 409)
            if category_id is None:
                category_id = uid()
                db.exec_driver_sql(
                    "INSERT INTO report_categories(owner,id,name) VALUES(%s,%s,%s)", (owner, category_id, name)
                )
            else:
                db.exec_driver_sql("UPDATE report_categories SET name=%s WHERE id=%s", (name, category_id))
        return dict(categoryId=category_id, name=name)

    def remove_category(self, owner, category_id):
        with self.db(scheduler=True) as db:
            if not db.exec_driver_sql(
                "SELECT 1 FROM report_categories WHERE owner=%s AND id=%s FOR UPDATE", (owner, category_id)
            ).scalar():
                raise Failure("报表类别不存在或当前用户无权删除", 500)
            if db.exec_driver_sql("SELECT 1 FROM reports WHERE category_id=%s LIMIT 1", (category_id,)).scalar():
                raise Failure("该类别仍有关联报表，请先移动报表", 409)
            if db.exec_driver_sql(
                """SELECT 1 FROM tasks WHERE kind='generate'
                AND status IN ('queued','running','waiting_input')
                AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.categoryId'))=%s LIMIT 1""",
                (category_id,),
            ).scalar():
                raise Failure("该类别仍有待处理的报表任务", 409)
            db.exec_driver_sql("DELETE FROM report_categories WHERE id=%s", (category_id,))

    def legacy_category(self, db, owner):
        db.exec_driver_sql(
            "INSERT INTO report_categories(owner,id,name) VALUES(%s,%s,'未分类') ON DUPLICATE KEY UPDATE name=name",
            (owner, uid()),
        )
        return db.exec_driver_sql(
            "SELECT id FROM report_categories WHERE owner=%s AND name='未分类'", (owner,)
        ).scalar_one()

    def report_record(self, db, report_id, policy, *, for_update=False):
        report = (
            db.exec_driver_sql(
                "SELECT * FROM reports WHERE id=%s" + (" FOR UPDATE" if for_update else ""),
                (report_id,),
            )
            .mappings()
            .first()
        )
        if not report:
            raise Failure("报表不存在", 500)
        return report

    def remove_report(self, report_id, owner, policy):
        quarantined = []
        try:
            with self.db(scheduler=True) as db:
                report = self.report_record(db, report_id, policy, for_update=True)
                if report["owner"] != owner:
                    raise Failure("当前用户无权删除该报表", 500)
                task_rows = (
                    db.exec_driver_sql(
                        """SELECT id,status,payload FROM tasks WHERE
                    report_id=%s OR session=%s OR JSON_UNQUOTE(JSON_EXTRACT(payload,'$.reportId'))=%s
                    FOR UPDATE""",
                        (report_id, "report-" + report_id, report_id),
                    )
                    .mappings()
                    .all()
                )
                if any(row["status"] in {"queued", "running", "waiting_input"} for row in task_rows):
                    raise Failure("报表仍有未结束任务，请先等待任务完成或取消任务", 409)

                candidates = set()
                for definition in db.exec_driver_sql(
                    "SELECT definition FROM versions WHERE report_id=%s", (report_id,)
                ).scalars():
                    candidates.update(script_paths(json.loads(definition)))
                task_ids = [row["id"] for row in task_rows]
                for row in task_rows:
                    candidates.update(script_paths(json.loads(row["payload"])))
                if task_ids:
                    placeholders = ",".join(["%s"] * len(task_ids))
                    for definition in db.exec_driver_sql(
                        f"SELECT definition FROM datasets WHERE task_id IN ({placeholders})", tuple(task_ids)
                    ).scalars():
                        candidates.update(script_paths(json.loads(definition)))
                    for table in ("request_keys", "events", "datasets"):
                        db.exec_driver_sql(f"DELETE FROM {table} WHERE task_id IN ({placeholders})", tuple(task_ids))
                    db.exec_driver_sql(f"DELETE FROM tasks WHERE id IN ({placeholders})", tuple(task_ids))
                db.exec_driver_sql("DELETE FROM reports WHERE id=%s", (report_id,))
                db.exec_driver_sql("DELETE FROM versions WHERE report_id=%s", (report_id,))

                for relative in candidates:
                    if any(
                        db.exec_driver_sql(
                            f"SELECT 1 FROM {table} WHERE JSON_SEARCH({column},'one',%s) IS NOT NULL LIMIT 1",
                            (relative,),
                        ).scalar()
                        for table, column in (
                            ("versions", "definition"),
                            ("datasets", "definition"),
                            ("tasks", "payload"),
                        )
                    ):
                        continue
                    path = self.report_path(relative)
                    if not path.exists():
                        continue
                    temporary = path.with_name(f".{path.name}.{uid()}.delete")
                    try:
                        os.replace(path, temporary)
                    except OSError:
                        raise Failure("报表脚本无法清理，请检查存储目录", 503) from None
                    quarantined.append((path, temporary))
        except Exception:
            for path, temporary in reversed(quarantined):
                try:
                    os.replace(temporary, path)
                except OSError:
                    logger.exception("恢复待删除报表脚本失败 path=%s", path)
            raise
        for _, temporary in quarantined:
            try:
                temporary.unlink()
            except OSError:
                logger.exception("清理已删除报表的脚本临时文件失败 path=%s", temporary)

    def publication(self, report_id, policy, change=None):
        with self.db(change is not None) as db:
            row = self.report_record(db, report_id, policy, for_update=change is not None)
            current = dict(
                reportId=report_id,
                name=row["name"],
                description=row["description"],
                publishedVersion=row["published_version"],
            )
            if change is None:
                return current
            target = dict(
                reportId=report_id,
                name=change["name"],
                description=change.get("description", row["description"]),
                publishedVersion=change["version"],
            )
            if target == current:
                return current
            if change["expectedPublishedVersion"] != current["publishedVersion"]:
                raise Failure("已发布版本已变化，请重新读取并确认", 409)
            if not db.exec_driver_sql(
                "SELECT 1 FROM versions WHERE report_id=%s AND version=%s", (report_id, target["publishedVersion"])
            ).scalar():
                raise Failure("报表版本不存在", 404)
            db.exec_driver_sql(
                "UPDATE reports SET name=%s,description=%s,published_version=%s,updated=%s WHERE id=%s",
                (target["name"], target["description"], target["publishedVersion"], time.time(), report_id),
            )
            return target

    def reports(self, keyword=""):
        with self.db() as db:
            return (
                db.exec_driver_sql(
                    """SELECT r.id AS reportId,r.active_version AS version,r.updated,r.name,
                              r.published_version AS publishedVersion,c.id AS categoryId,c.name AS categoryName
                       FROM reports r JOIN report_categories c ON c.id=r.category_id
                       WHERE %s = '' OR LOCATE(LOWER(%s),LOWER(r.name)) > 0
                       ORDER BY r.updated DESC""",
                    (keyword, keyword),
                )
                .mappings()
                .all()
            )

    def published_reports(self, policy, keyword):
        with self.db() as db:
            rows = db.exec_driver_sql(
                """
                SELECT c.id AS categoryId,c.name AS categoryName,r.id AS reportId,r.name,r.description,
                       r.published_version AS publishedVersion
                FROM reports r JOIN report_categories c ON c.id=r.category_id
                WHERE r.published_version IS NOT NULL
                  AND (LOCATE(LOWER(%s),LOWER(r.name))>0 OR LOCATE(LOWER(%s),LOWER(r.description))>0)
                ORDER BY c.name,c.id,r.name,r.id
            """,
                (keyword, keyword),
            ).mappings()
            groups = {}
            for row in rows:
                card = dict(row)
                category_id, category_name = card.pop("categoryId"), card.pop("categoryName")
                group = groups.setdefault(
                    category_id, dict(categoryId=category_id, categoryName=category_name, reports=[])
                )
                group["reports"].append(card)
            return list(groups.values())

    def report_versions(self, report_id, policy):
        with self.db() as db:
            report = self.report_record(db, report_id, policy)
            versions = db.exec_driver_sql(
                "SELECT version FROM versions WHERE report_id=%s ORDER BY version DESC", (report_id,)
            ).scalars()
            return [dict(version=version, active=version == report["active_version"]) for version in versions]

    def activate_version(self, report_id, policy, version):
        with self.db(True) as db:
            report = self.report_record(db, report_id, policy, for_update=True)
            if version != report["active_version"]:
                if not db.exec_driver_sql(
                    "SELECT 1 FROM versions WHERE report_id=%s AND version=%s", (report_id, version)
                ).scalar():
                    raise Failure("报表版本不存在", 404)
                db.exec_driver_sql(
                    "UPDATE reports SET active_version=%s,updated=%s WHERE id=%s", (version, time.time(), report_id)
                )

    def move_report(self, report_id, policy, category_id):
        with self.db(True) as db:
            report = self.report_record(db, report_id, policy, for_update=True)
            self.category(db, category_id, for_update=True)
            if category_id != report["category_id"]:
                db.exec_driver_sql(
                    "UPDATE reports SET category_id=%s,updated=%s WHERE id=%s", (category_id, time.time(), report_id)
                )

    def report_snapshot(self, report_id, owner, policy, *, version=None, with_conversation=False):
        with self.db() as db:
            report = self.report_record(db, report_id, policy)
            version = self.version_record(db, report_id, report["active_version"] if version is None else version)
            snapshot = dict(report) | dict(version)
            if with_conversation and version["version"] == report["active_version"]:
                messages = db.exec_driver_sql(
                    """SELECT COALESCE(JSON_EXTRACT(e.body,'$.assistantMessage'),
                                       JSON_EXTRACT(e.body,'$.conversationMessage')) AS msg
                       FROM tasks t JOIN events e ON e.task_id=t.id
                       WHERE t.owner=%s AND t.session=%s AND t.kind='revision'
                         AND t.version IS NULL AND JSON_EXTRACT(t.payload,'$.baseVersion')=%s
                         AND JSON_CONTAINS_PATH(e.body,'one','$.assistantMessage','$.conversationMessage')
                       ORDER BY e.seq""",
                    (owner, "report-" + report_id, version["version"]),
                ).scalars()
                snapshot["unpublishedMessages"] = [json.loads(message) for message in messages]
        return snapshot

    def version_record(self, db, report_id, version_number):
        version = (
            db.exec_driver_sql("SELECT * FROM versions WHERE report_id=%s AND version=%s", (report_id, version_number))
            .mappings()
            .first()
        )
        if not version:
            raise Failure("报表版本不存在", 404)
        return version

    def next_version(self, db, report_id):
        return db.exec_driver_sql(
            "SELECT COALESCE(MAX(version),0)+1 FROM versions WHERE report_id=%s", (report_id,)
        ).scalar_one()

    def completed_report_tasks(self, report_id, policy, version):
        with self.db() as db:
            rows = db.exec_driver_sql(
                """SELECT id,version,kind,payload FROM tasks WHERE report_id=%s
                    AND version<=%s AND status='completed'""",
                (report_id, version),
            ).mappings()
            return {row["version"]: row for row in rows}

    def report_session_id(self, db, report_id, version):
        return (
            db.exec_driver_sql(
                "SELECT COALESCE(JSON_UNQUOTE(JSON_EXTRACT(definition,'$.sessionId')), "
                "JSON_UNQUOTE(JSON_EXTRACT(definition,'$.agentState.session_id'))) "
                "FROM versions WHERE report_id=%s AND version=%s",
                (report_id, version),
            ).scalar()
            or report_id
        )

    def submit(self, owner, policy, kind, payload, idem):
        if kind not in {"generate", "revision"}:
            raise Failure("仅生成和修订可以提交报表任务")

        def request_hash(session):
            return hashlib.sha256(dumps([kind, payload, session]).encode()).hexdigest()

        with self.db(scheduler=True) as db:
            old = (
                db.exec_driver_sql(
                    "SELECT k.task_id AS id,k.request_hash,t.session FROM request_keys k "
                    "JOIN tasks t ON t.id=k.task_id WHERE k.owner=%s AND k.idem=%s",
                    (owner, idem),
                )
                .mappings()
                .first()
            )
            if old:
                if old["request_hash"] != request_hash(old["session"]):
                    raise Failure("重复请求内容不一致", 409)
                return old["id"]
            task_id = uid()
            now = database_time(db)
            if kind == "generate":
                self.category(db, payload["categoryId"])
                session = session_id = task_id
            else:
                report = self.report_record(db, payload["reportId"], policy, for_update=True)
                if report["active_version"] != payload["baseVersion"]:
                    raise Failure("报表已更新，请基于最新版本重试", 409)
                session = "report-" + report["id"]
                session_id = self.report_session_id(db, report["id"], payload["baseVersion"])
            count = db.exec_driver_sql(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','running','waiting_input')"
            ).scalar_one()
            mine = db.exec_driver_sql(
                "SELECT COUNT(*) FROM tasks WHERE owner=%s AND status IN ('queued','running','waiting_input')", (owner,)
            ).scalar_one()
            if count >= self.settings.max_queue or mine >= self.settings.per_user_tasks:
                raise Failure("当前任务较多，请稍后重试", 429)
            db.exec_driver_sql(
                "INSERT INTO tasks(id,owner,session,kind,payload,status,phase,created,updated) VALUES(%s,%s,%s,%s,%s,'queued','queued',%s,%s)",
                (
                    task_id,
                    owner,
                    session,
                    kind,
                    dumps(dict(payload, sessionId=session_id)),
                    now,
                    now,
                ),
            )
            db.exec_driver_sql(
                "INSERT INTO request_keys(owner,idem,request_hash,task_id) VALUES(%s,%s,%s,%s)",
                (owner, idem, request_hash(session), task_id),
            )
            extra = (
                {"conversationMessage": user_message(task_id, payload["instruction"])}
                if "instruction" in payload
                else {}
            )
            self.event(db, task_id, "queued", **extra)
            return task_id

    def active_report_tasks(self, owner, policy):
        with self.db() as db:
            rows = (
                db.exec_driver_sql(
                    """SELECT t.id, t.kind, t.status, t.created, t.payload, r.category_id
                FROM tasks t
                LEFT JOIN reports r ON r.id=JSON_UNQUOTE(JSON_EXTRACT(t.payload,'$.reportId'))
                WHERE t.owner=%s AND t.kind IN ('generate','revision')
                    AND t.status IN ('queued','running','waiting_input')
                ORDER BY t.created DESC, t.id DESC""",
                    (owner,),
                )
                .mappings()
                .all()
            )
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            result.append(
                {
                    "taskId": row["id"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "createdAt": row["created"],
                    "instruction": payload.get("instruction", ""),
                    "reportId": payload.get("reportId"),
                    "baseVersion": payload.get("baseVersion"),
                    "categoryId": row["category_id"] or payload.get("categoryId"),
                }
            )
        return result

    def task_updates(self, task_id, owner, policy, after, event_version):
        state = self.task(task_id, owner, policy)
        with self.db() as db:
            rows = (
                db.exec_driver_sql(
                    "SELECT seq,body FROM events WHERE task_id=%s AND seq>%s AND "
                    + (PUBLIC_EVENTS if event_version == 2 else LEGACY_EVENTS)
                    + " ORDER BY seq LIMIT 100",
                    (task_id, after),
                )
                .mappings()
                .all()
            )
        return state, rows

    def task(self, task_id, owner, policy, event_version=1):
        public = event_version == 2
        with self.db() as db:
            row = (
                db.exec_driver_sql(
                    "SELECT t.*, (SELECT MAX(seq) FROM events WHERE task_id=t.id) AS cursor_seq "
                    "FROM tasks t WHERE id=%s AND owner=%s",
                    (task_id, owner),
                )
                .mappings()
                .first()
            )
            if not row:
                raise Failure("任务不存在或不属于当前用户", 500)
            payload = json.loads(row["payload"])
            session_id = payload.get("sessionId")
            if session_id is None:
                session_id = (
                    row["id"]
                    if row["kind"] == "generate"
                    else self.report_session_id(db, payload["reportId"], payload["baseVersion"])
                )
            events = (
                db.exec_driver_sql(
                    "SELECT seq,body FROM events WHERE task_id=%s AND seq<=%s AND "
                    + (PUBLIC_EVENTS + " ORDER BY seq" if public else LEGACY_EVENTS + " ORDER BY seq DESC LIMIT 20"),
                    (task_id, row["cursor_seq"] or 0),
                )
                .mappings()
                .all()
            )
            now = database_time(db)
        activities, messages = {}, {}
        if public:
            history = []
            for entry in events:
                item = public_event(entry, session_id)
                if item["type"] == "activity.updated":
                    activities[item["activity"]["activityId"]] = item["activity"]
                elif item["type"] == "message.upserted":
                    messages[item["item"]["id"]] = item["item"]
                else:
                    history.append(item)
                    if message := item.get("conversationMessage"):
                        messages[message["id"]] = message
        else:
            history = [task_event(event) for event in reversed(events)]
        latest = history[-1] if history else {}
        snapshot = dict(
            taskId=row["id"],
            sessionId=session_id,
            status=row["status"],
            phase=latest.get("phase", row["phase"]),
            serverTime=now,
            createdAt=row["created"],
            cancelRequested=bool(row["cancel"]),
            eventId=latest.get("eventId", 0),
            history=history[-20:],
            message=latest.get("message", MESSAGES[row["phase"]]),
            detail=latest.get("detail", DETAILS.get(row["phase"], "本次任务没有完成，已有报表版本仍可查看。")),
            phaseStartedAt=latest.get("phaseStartedAt", row["updated"]),
            **{
                key: latest[key]
                for key in ("queueReason", "returnedRows", "truncated", "assistantMessage", "conversationMessage")
                if key in latest
            },
            reportId=row["report_id"],
            version=row["version"],
            clarification=(latest.get("clarification") if row["status"] == "waiting_input" else None)
            or CLARIFICATIONS.get(row["clarification"]),
        )
        usage = json.loads(row["budget_usage"] or "{}")
        if metrics := usage.get("modelMetrics"):
            snapshot["modelMetrics"] = metrics
        if public:
            snapshot.update(
                schemaVersion=2,
                eventId=events[-1]["seq"] if events else 0,
                baseReportId=payload.get("reportId"),
                activities=list(activities.values()),
                messages=list(messages.values()),
            )
            if "result" in latest:
                snapshot["result"] = latest["result"]
        return snapshot

    def maintain(self, db=None):
        if db is None:
            with self.db() as connection:
                expired = connection.exec_driver_sql(
                    "SELECT 1 FROM tasks WHERE (status='running' AND lease<UNIX_TIMESTAMP(NOW(6))) "
                    "OR (status='queued' AND updated<UNIX_TIMESTAMP(NOW(6))-%s) "
                    "OR (status='waiting_input' AND updated<UNIX_TIMESTAMP(NOW(6))-%s) LIMIT 1",
                    (self.settings.queue_seconds, self.settings.input_seconds),
                ).scalar()
            if expired:
                with self.db(scheduler=True) as connection:
                    self.maintain(connection)
            return
        now = database_time(db)
        for row in (
            db.exec_driver_sql(
                "SELECT * FROM tasks WHERE (status='running' AND lease<%s) "
                "OR (status='queued' AND updated<%s) OR (status='waiting_input' AND updated<%s) FOR UPDATE",
                (now, now - self.settings.queue_seconds, now - self.settings.input_seconds),
            )
            .mappings()
            .all()
        ):
            phase = None
            if row["status"] == "running" and row["lease"] < now:
                phase = "worker_lost"
            elif row["status"] == "queued" and now - row["updated"] > self.settings.queue_seconds:
                phase = "timeout"
            elif row["status"] == "waiting_input" and now - row["updated"] > self.settings.input_seconds:
                phase = "expired"
            if phase:
                self.event(db, row["id"], phase, "cancelled" if row["cancel"] else "failed")

    def claim(self, worker):
        self.maintain()
        with self.db() as db:
            if not db.exec_driver_sql("SELECT 1 FROM tasks WHERE status='queued' LIMIT 1").scalar():
                return None
        with self.db(scheduler=True) as db:
            self.maintain(db)
            eligible = self.sync_queue(db)
            if eligible is None:
                return None
            row = db.exec_driver_sql("SELECT * FROM tasks WHERE id=%s", (eligible,)).mappings().one()
            now = database_time(db)
            db.exec_driver_sql(
                "UPDATE tasks SET worker=%s,started=%s,lease=%s WHERE id=%s",
                (worker, now, now + self.settings.lease_seconds, row["id"]),
            )
            self.event(db, row["id"], "prepare", "running")
            return dict(row)

    def finish(self, task_id, phase="failed", *, failure_details=None, **extra):
        with self.db(scheduler=True) as db:
            row = db.exec_driver_sql("SELECT status,cancel,phase FROM tasks WHERE id=%s", (task_id,)).mappings().first()
            if row and row["status"] == "running":
                if row["cancel"]:
                    phase = "cancelled"
                self.event(db, task_id, phase, "cancelled" if phase == "cancelled" else "failed", **extra)
                if phase == "model_limit":
                    details = failure_details or {}
                    db.exec_driver_sql(
                        """INSERT INTO report_model_limit_cases
                           (task_id, kind, report_id, base_version, instruction, answers, last_phase,
                            model_name, budget_scope, model_call_limit, budget_usage, failed_at)
                           SELECT id, kind, COALESCE(report_id, JSON_UNQUOTE(JSON_EXTRACT(payload,'$.reportId'))),
                                  JSON_UNQUOTE(JSON_EXTRACT(payload,'$.baseVersion')),
                                  JSON_UNQUOTE(JSON_EXTRACT(payload,'$.instruction')),
                                  COALESCE(JSON_EXTRACT(payload,'$.answers'), '[]'), %s, %s, %s, %s,
                                  COALESCE(budget_usage, '{}'), updated
                           FROM tasks WHERE id=%s AND kind IN ('generate', 'revision')""",
                        (
                            row["phase"],
                            self.settings.model_name,
                            details.get("budgetScope"),
                            details.get("modelCallLimit"),
                            task_id,
                        ),
                    )

    def cancel(self, task_id, owner, policy):
        self.task(task_id, owner, policy)
        with self.db(scheduler=True) as db:
            row = db.exec_driver_sql("SELECT status FROM tasks WHERE id=%s", (task_id,)).mappings().first()
            if row["status"] not in TERMINAL:
                db.exec_driver_sql("UPDATE tasks SET cancel=1 WHERE id=%s", (task_id,))
                self.event(
                    db,
                    task_id,
                    "cancelling" if row["status"] == "running" else "cancelled",
                    None if row["status"] == "running" else "cancelled",
                )

    def answer(self, task_id, owner, policy, answer):
        self.task(task_id, owner, policy)
        with self.db(scheduler=True) as db:
            self.maintain(db)
            row = db.exec_driver_sql("SELECT * FROM tasks WHERE id=%s", (task_id,)).mappings().first()
            if row["status"] != "waiting_input":
                raise Failure("当前任务不在等待补充状态", 409)
            payload = json.loads(row["payload"])
            payload.setdefault("answers", []).append(answer)
            if len(payload["answers"]) > 3:
                raise Failure("补充次数已达上限，请重新提交", 409)
            db.exec_driver_sql("UPDATE tasks SET payload=%s,clarification=NULL WHERE id=%s", (dumps(payload), task_id))
            message = user_message(task_id, answer, len(payload["answers"]))
            self.event(db, task_id, "queued", "queued", conversationMessage=message)
