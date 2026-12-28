# -*- coding: utf-8 -*-
"""数据模型：所有外部数据统一带来源与核验状态。"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class SourceMeta:
    """来源元数据：真实性红线靠这三个字段兜底。"""
    source_url: str
    fetched_at: str = field(default_factory=now_iso)
    verified: int = 0          # 0 未核实 / 1 已人工比对官方渠道

    def to_dict(self) -> dict:
        return {"source_url": self.source_url, "fetched_at": self.fetched_at,
                "verified": self.verified}


@dataclass
class Poi:
    poi_id: str
    city_id: str
    name: str
    category: str                       # 景点 / 餐饮 / 交通枢纽 / 商圈
    tags: str = ""                      # 逗号分隔：亲子,摄影,美食,室内,低强度
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    open_time: Optional[str] = None
    close_time: Optional[str] = None
    closed_days: Optional[str] = None
    duration_min: Optional[int] = None  # 建议时长（估算，非官方数据）
    intensity: Optional[int] = None     # 体力强度 1-5（估算）
    price: Optional[float] = None       # 门票，None 表示未核实
    price_note: Optional[str] = None
    need_reserve: int = 0
    meta: SourceMeta = None             # type: ignore[assignment]

    def price_text(self) -> str:
        """对外展示用：未核实必须显式标注，不得用 0 或估算值冒充。"""
        if self.price is None:
            return "未核实"
        if self.price == 0:
            return self.price_note or "免费"
        return f"{self.price:.0f} 元"


@dataclass
class ToolResult:
    """工具统一返回结构：ok=False 时 error 必填，data 为空。"""
    ok: bool
    data: Any = None
    error: Optional[str] = None
    meta: Optional[dict] = None

    @staticmethod
    def success(data: Any, meta: Optional[dict] = None) -> "ToolResult":
        return ToolResult(True, data, None, meta or {})

    @staticmethod
    def fail(error: str, meta: Optional[dict] = None) -> "ToolResult":
        return ToolResult(False, None, error, meta or {})
