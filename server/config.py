import hashlib
import json
import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TIME_ZONE = ZoneInfo("Asia/Shanghai")
DISPLAY_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
QUERY_CONCURRENCY = 20
ColumnRule = list[str] | Literal["*"]


class TableRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    target_table: str
    target_column: str
    description: str = ""
    cardinality: str = ""


class TableMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = ""
    columns: dict[str, str] = Field(default_factory=dict)
    relations: list[TableRelation] = Field(default_factory=list)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tables: dict[str, dict[str, ColumnRule]] = Field(default_factory=dict)
    table_families: dict[str, dict[str, ColumnRule]] = Field(default_factory=dict)
    policy_version: str
    download: bool = False
    model_data_allowed: bool = False
    context: str = ""
    table_metadata: dict[str, TableMetadata] = Field(default_factory=dict)

    @field_validator("tables", "table_families")
    @classmethod
    def validate_objects(cls, databases):
        identifier = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}$")
        for database, entries in databases.items():
            if not identifier.fullmatch(database) or not entries:
                raise ValueError("数据库授权配置不合法")
            for name, columns in entries.items():
                if not identifier.fullmatch(name):
                    raise ValueError("表或表族授权配置不合法")
                if columns == "*":
                    continue
                if not columns or len(columns) != len(set(columns)):
                    raise ValueError("表或表族授权配置不合法")
                if any(not identifier.fullmatch(column) for column in columns):
                    raise ValueError("字段授权配置不合法")
        return databases

    def catalog(self):
        names = {
            f"{db}.{name}"
            for rules in (self.tables, self.table_families)
            for db, entries in rules.items()
            for name in entries
        }
        return {
            name: self.table_metadata[name].description if name in self.table_metadata else "" for name in sorted(names)
        }

    def fingerprint(self):
        values = self.model_dump(exclude={"table_metadata"})
        if not values["table_families"]:
            del values["table_families"]
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TDT_", env_file=".env", extra="ignore")
    policy_path: Path = Path("config.local.json")
    report_dir: Path = ROOT / "var/reports"
    mysql_url: SecretStr = SecretStr("")
    platform_mysql_url: SecretStr = SecretStr("")
    model_api_key: SecretStr = SecretStr("")
    model_base_url: str | None = None
    model_name: str = ""
    model_context_tokens: int = Field(32768, ge=8192, le=2000000)
    fast_single_query: bool = False
    adaptive_reasoning: bool = False
    trusted_proxy_ips: str = "127.0.0.1,::1"
    time_zone: ZoneInfo = DEFAULT_TIME_ZONE
    max_queue: int = Field(32, ge=1, le=1000)
    max_active: int = Field(2, ge=1, le=16)
    per_user_tasks: int = Field(4, ge=1, le=32)
    query_seconds: int = Field(15, ge=1, le=120)
    queue_seconds: int = Field(300, ge=10)
    input_seconds: int = Field(1800, ge=30)
    lease_seconds: int = Field(30, ge=10)
    max_rows: int = Field(1000, ge=1, le=10000)
    max_bytes: int = Field(2000000, ge=1000, le=10000000)
    model_calls: int = Field(12, ge=1, le=50)
    tool_calls: int = Field(24, ge=1, le=100)
    output_tokens: int = Field(2048, ge=128)

    def policy(self) -> Policy:
        return Policy.model_validate(json.loads(self.policy_path.read_text(encoding="utf-8")))


class Failure(Exception):
    def __init__(self, message="处理失败，请稍后重试", code=400, phase=None):
        self.message, self.code = message, code
        self.phase = phase or {403: "denied", 409: "conflict", 503: "unavailable"}.get(code, "failed")
        super().__init__(message)
