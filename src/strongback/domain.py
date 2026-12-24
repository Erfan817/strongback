"""智能排障领域契约，负责外部数据校验与 JSON 往返。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class DomainModel(BaseModel):
    """拒绝未知字段与隐式类型转换，禁止字段重新赋值的领域对象。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    def to_dict(self) -> dict[str, JsonValue]:
        """返回可嵌入事件 payload 的 JSON 数据，不负责持久化。"""
        return self.model_dump(mode="json")


class TimeRange(DomainModel):
    """包含起止边界且必须显式指定时区的查询窗口。"""

    start: AwareDatetime
    end: AwareDatetime

    @field_validator("start", "end", mode="before")
    @classmethod
    def parse_timestamp(cls, value: object) -> object:
        """同时接受带时区的 datetime 和 ISO 8601 字符串。"""
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """拒绝颠倒的时间窗口，允许同一时刻的快照。"""
        if self.start > self.end:
            raise ValueError("时间窗口 start 不得晚于 end")
        return self


class Incident(DomainModel):
    """一次调查的服务、环境、症状和时间边界。"""

    incident_id: NonEmptyText
    title: NonEmptyText
    environment: NonEmptyText
    service: NonEmptyText
    time_range: TimeRange
    symptoms: list[NonEmptyText] = Field(min_length=1)
    correlation_keys: list[NonEmptyText] = Field(default_factory=list)


class EvidenceProvenance(DomainModel):
    """将一条证据关联到连接器与原始查询。"""

    connector: NonEmptyText
    query_id: NonEmptyText


class Evidence(DomainModel):
    """进入推理前完成归一化的外部证据。"""

    evidence_id: NonEmptyText
    source_type: NonEmptyText
    source_name: NonEmptyText
    query_type: NonEmptyText
    time_range: TimeRange
    query_scope: dict[str, JsonValue]
    observed_at: AwareDatetime
    summary: NonEmptyText
    content: dict[str, JsonValue]
    provenance: EvidenceProvenance
    sensitivity: Annotated[str, Field(pattern=r"^(public|internal|sensitive)$")]
    redacted: bool

    @field_validator("observed_at", mode="before")
    @classmethod
    def parse_observed_at(cls, value: object) -> object:
        """证据观测时间必须可解析且携带时区。"""
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        return value

    @field_validator("content", "query_scope")
    @classmethod
    def validate_json_numbers(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """拒绝非标准 JSON 数值，避免事件序列化产生 NaN。"""
        def visit(item: JsonValue) -> None:
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("JSON 数值必须有限")
            if isinstance(item, dict):
                for child in item.values():
                    visit(child)
            elif isinstance(item, list):
                for child in item:
                    visit(child)

        visit(value)
        return value


class Hypothesis(DomainModel):
    """记录置信度、支持证据、反证和下一步查询的根因假设。"""

    hypothesis_id: NonEmptyText
    statement: NonEmptyText
    confidence: float = Field(ge=0, le=1)
    evidence_for: list[NonEmptyText] = Field(default_factory=list)
    evidence_against: list[NonEmptyText] = Field(default_factory=list)
    predictions: list[NonEmptyText] = Field(default_factory=list)
    next_queries: list[NonEmptyText] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evidence_sets(self) -> Self:
        """同一条证据不能同时被标记为支持和反证。"""
        if set(self.evidence_for) & set(self.evidence_against):
            raise ValueError("支持证据与反证不得重叠")
        return self

    def validate_references(self, evidence: list[Evidence]) -> None:
        """在调查范围内拒绝重复证据 ID 和悬空引用。"""
        ids = [item.evidence_id for item in evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("调查中的 evidence_id 必须唯一")
        missing = (set(self.evidence_for) | set(self.evidence_against)) - set(ids)
        if missing:
            raise ValueError("假设引用了不存在的 evidence_id")
