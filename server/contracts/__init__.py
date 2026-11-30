from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, StrictInt, StringConstraints

CategoryId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
VersionNumber = Annotated[int, Field(ge=1, le=2147483647)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateTask(Strict):
    instruction: str = Field(min_length=1, max_length=4000)
    categoryId: CategoryId
    idempotencyKey: str = Field(min_length=8, max_length=80)


class Revision(Strict):
    instruction: str = Field(min_length=1, max_length=4000)
    baseVersion: int = Field(ge=1)
    idempotencyKey: str = Field(min_length=8, max_length=80)


DateFormat = Literal["original", "YYYY-MM-DD", "YYYY/MM/DD", "YYYY年MM月DD日"]
FilterValue = Annotated[str, StringConstraints(max_length=1000)] | StrictBool | StrictInt | FiniteFloat
FilterInput = FilterValue | Annotated[list[FilterValue], Field(max_length=100)] | None


class ReportFilter(Strict):
    label: str = Field(min_length=1)
    type: Literal["string", "integer", "number", "boolean", "date"]
    default: FilterInput
    multiple: bool = False
    required: bool = False


class RollingRange(Strict):
    kind: Literal["rolling"]
    unit: Literal["minute", "hour", "day", "week"]
    count: int = Field(strict=True, ge=1, le=10000)
    timeZone: ZoneInfo | None = None


class CalendarRange(Strict):
    kind: Literal["calendar"]
    unit: Literal["day", "week", "month", "quarter", "year"]
    count: int = Field(strict=True, ge=1, le=1000)
    offset: int = Field(default=0, strict=True, ge=-1000, le=0)
    timeZone: ZoneInfo | None = None


TimeRange = Literal["fixed", "last7Days"] | RollingRange | CalendarRange


class ReportDataQuery(Strict):
    baseVersion: VersionNumber | None = None
    filters: dict[str, dict[str, FilterInput]] = Field(default_factory=dict)
    dateFormat: DateFormat | None = None
    timeRange: TimeRange | None = None


class Answer(Strict):
    answer: str = Field(min_length=1, max_length=2000)


class CategoryName(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class ReportCategory(Strict):
    categoryId: CategoryId


class ActiveVersion(Strict):
    version: VersionNumber


class ReportPublication(ActiveVersion):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    expectedPublishedVersion: VersionNumber | None


class Block(Strict):
    kind: Literal[
        "metric", "bar", "line", "area", "horizontalBar", "donut", "pie", "scatter", "bubble", "heatmap", "table"
    ]
    datasetId: str | None = None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    x: str | None = Field(default=None, description="除 metric、table 外必填，引用当前数据集的分类或横轴字段。")
    y: str | None = Field(default=None, description="除 table 外必填，引用当前数据集的数值字段；heatmap 为纵轴类别。")
    z: str | None = Field(default=None, description="bubble、heatmap 必填，引用当前数据集的数值字段。")
    seriesField: str | None = None
    columns: list[str] | None = Field(default=None, min_length=1)
    unit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    noteField: str | None = None
    noteUnit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    statusField: str | None = None
    statusColors: dict[str, Literal["normal", "warning", "danger"]] = Field(default_factory=dict, max_length=24)
    width: (
        Literal["auto", "full", "half", "third", "two-thirds", "quarter"]
        | Annotated[int, Field(strict=True, ge=1, le=12)]
    ) = "auto"
