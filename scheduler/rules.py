# -*- coding: utf-8 -*-
"""M3 排程规则层：时间窗、闭馆日、通勤、约束与方案校验。

真实性约定
----------
1. 门票、开放时间、闭馆日只读 `data/local.db` 里人工核录的字段；缺失就输出「未核实」，
   排程器不生成、不估算这三类事实数据。
2. 通勤时长：只有「有坐标 + 配了 AMAP_KEY」才走真实驾车路线；否则走保守估算
   （同城默认 25 分钟），并在结果里打 `estimated=True`，行程单上显示「估算」。
"""
import re
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any, Dict, List, Optional

# 节奏 → 每日景点上限 / 单日体力预算 / 首站出发时间
PACE_SITES = {"relaxed": 2, "normal": 3, "packed": 4}
PACE_INTENSITY = {"relaxed": 4, "normal": 6, "packed": 9}
PACE_DAY_START = {"relaxed": "09:30", "normal": "09:00", "packed": "08:30"}

DAY_END = "18:30"            # 当日最晚收工时间
LUNCH_FROM = "11:30"         # 到点先吃午饭，再排下午的点
LUNCH_DEADLINE = "13:30"     # 午饭最晚开始时间：再晚这顿饭就会挤占下午时间轴
TRAVEL_DEFAULT_MIN = 25      # 无坐标时的同城保守估算（分钟）
MAX_SEGMENT_MIN = 60         # 单段通勤阈值，超过视为硬约束违反
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


# ------------------------------------------------------------------ 时间小工具
def to_time(value: Optional[str]) -> Optional[time]:
    if not value:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(value).strip())
    if not m:
        return None
    return time(int(m.group(1)), int(m.group(2)))


def add_min(t: time, minutes: int) -> time:
    total = t.hour * 60 + t.minute + max(0, int(minutes))
    return time(total // 60 % 24, total % 60)


def later(a: time, b: Optional[time]) -> time:
    if b is None:
        return a
    return a if a >= b else b


def hhmm(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def day_window(pace: Optional[str]) -> tuple:
    """当日可活动时间窗：返回 (首站出发时间, 收工时间)。"""
    start = to_time(PACE_DAY_START.get(pace or "normal")) or time(9, 0)
    return start, to_time(DAY_END)


# ----------------------------------------------------------------------- POI
@dataclass
class Site:
    """排程用的 POI 视图：只保留排程需要的字段，价格/开放时间不在核录值上就保持空缺。"""
    poi_id: str
    name: str
    category: str
    tags: List[str] = field(default_factory=list)
    open_time: Optional[str] = None
    close_time: Optional[str] = None
    closed_days: Optional[str] = None
    duration_min: int = 60
    intensity: int = 2
    price: Optional[float] = None
    price_note: str = ""
    need_reserve: int = 0
    verified: int = 0
    source_url: str = ""
    fetched_at: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None

    @classmethod
    def from_row(cls, row) -> "Site":
        return cls(
            poi_id=row["poi_id"], name=row["name"], category=row["category"] or "景点",
            tags=[t for t in (row["tags"] or "").split(",") if t],
            open_time=row["open_time"], close_time=row["close_time"],
            closed_days=row["closed_days"], duration_min=row["duration_min"] or 60,
            intensity=row["intensity"] or 2, price=row["price"],
            price_note=row["price_note"] or "", need_reserve=row["need_reserve"] or 0,
            verified=row["verified"] or 0, source_url=row["source_url"] or "",
            fetched_at=row["fetched_at"] or "", lat=row["lat"], lng=row["lng"])

    def price_text(self) -> str:
        if self.price is None:
            return "未核实"
        if self.price == 0:
            return self.price_note or "免费"
        return f"{self.price:.0f} 元"

    def open_text(self) -> str:
        if not self.open_time or not self.close_time:
            return "开放时间未核实"
        return f"{self.open_time}-{self.close_time}"


# ------------------------------------------------------------------ 约束判定
def closed_reason(site: Site, d: date) -> Optional[str]:
    """闭馆日判定：closed_days 里出现当天星期即视为闭馆。"""
    if not site.closed_days:
        return None
    weekday = WEEKDAY_CN[d.weekday()]
    if weekday in site.closed_days:
        return f"{weekday}闭馆（{site.closed_days}）"
    return None


def _route_cache_path():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "data" / "route_cache.json"


_ROUTE_CACHE: Dict[str, Any] = {}


def _cache_load() -> Dict[str, Any]:
    global _ROUTE_CACHE
    if _ROUTE_CACHE:
        return _ROUTE_CACHE
    try:
        import json
        _ROUTE_CACHE = json.loads(_route_cache_path().read_text(encoding="utf-8"))
    except Exception:
        _ROUTE_CACHE = {}
    return _ROUTE_CACHE


def _cache_put(key: str, value: Dict[str, Any]) -> None:
    import json
    cache = _cache_load()
    cache[key] = value
    try:
        _route_cache_path().write_text(
            json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    except Exception:
        pass


def travel_leg(prev: Optional[Site], nxt: Site) -> Dict[str, Any]:
    """两点通勤。有坐标且配了 Key 才走真实路线，否则估算并标记。

    取到的结果会写进 data/route_cache.json 复用：高德驾车时长含实时路况，
    同一方案早晚跑会差出几十分钟，演示与报告数字就对不上了。缓存键是坐标对，
    值里带抓取时间与来源，可追溯；删掉该文件即可重新按当前路况采集。
    """
    if prev is None:
        return {"minutes": 0, "estimated": True, "note": "当日首站，不计通勤"}
    if prev.lat and prev.lng and nxt.lat and nxt.lng:
        key = f"{prev.lng:.5f},{prev.lat:.5f}->{nxt.lng:.5f},{nxt.lat:.5f}"
        hit = _cache_load().get(key)
        if hit:
            return {"minutes": int(hit["minutes"]), "estimated": False,
                    "note": "高德驾车路线（缓存）", "source_url": hit.get("source_url", "")}
        try:
            from tools import amap
            res = amap.driving_route((prev.lng, prev.lat), (nxt.lng, nxt.lat))
            if res.ok:
                _cache_put(key, {"minutes": int(res.data["duration_min"]),
                                 "distance_m": res.data.get("distance_m"),
                                 "source_url": res.meta.get("source_url", ""),
                                 "fetched_at": res.meta.get("fetched_at", "")})
                return {"minutes": int(res.data["duration_min"]), "estimated": False,
                        "note": "高德驾车路线", "source_url": res.meta.get("source_url", "")}
        except Exception:
            pass                     # 缺依赖 / 无 Key / 网络异常，一律退回估算
    return {"minutes": TRAVEL_DEFAULT_MIN, "estimated": True,
            "note": "无坐标或无 Key，按同城保守估算（可替换为真实路线）"}


@dataclass
class Violation:
    level: str                       # 硬约束 / 软约束 / 提示
    code: str
    message: str
    day: Optional[str] = None
    poi_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"level": self.level, "code": self.code, "message": self.message,
                "day": self.day, "poi_id": self.poi_id}


def validate_plan(plan, budget: Dict[str, Any], prefs: Dict[str, Any]) -> List[Violation]:
    """对最终方案做一次独立校验（不复用求解过程的状态，避免"自己验自己"）。"""
    out: List[Violation] = []
    per_day = PACE_SITES.get(prefs.get("pace") or "normal", 3)
    int_budget = PACE_INTENSITY.get(prefs.get("pace") or "normal", 6)

    for dp in plan.day_plans:
        sights = [i for i in dp.items if i["category"] == "景点"]
        if len(sights) > per_day:
            out.append(Violation("硬约束", "DAILY_COUNT",
                                 f"当日景点 {len(sights)} 个，超过节奏上限 {per_day} 个", dp.date))
        if dp.intensity_sum > int_budget:
            out.append(Violation("硬约束", "DAILY_INTENSITY",
                                 f"当日体力累计 {dp.intensity_sum}，超过上限 {int_budget}", dp.date))
        for item in dp.items:
            if item["end"] > DAY_END:
                out.append(Violation("硬约束", "DAY_END",
                                     f"{item['name']} 结束时间 {item['end']} 晚于 {DAY_END}",
                                     dp.date, item["poi_id"]))
            if item.get("close_time") and item["end"] > item["close_time"]:
                out.append(Violation("硬约束", "CLOSE_TIME",
                                     f"{item['name']} 结束 {item['end']} 晚于闭园 {item['close_time']}",
                                     dp.date, item["poi_id"]))
            if item["travel_min_before"] > MAX_SEGMENT_MIN:
                out.append(Violation("硬约束", "TRAVEL_TOO_LONG",
                                     f"前往 {item['name']} 的通勤 {item['travel_min_before']} 分钟，超过 {MAX_SEGMENT_MIN} 分钟阈值",
                                     dp.date, item["poi_id"]))
            if item["price"] is None:
                out.append(Violation("提示", "PRICE_UNKNOWN",
                                     f"{item['name']} 门票未核实，未计入预算", dp.date, item["poi_id"]))
            if item.get("open_unknown"):
                out.append(Violation("软约束", "OPEN_UNKNOWN",
                                     f"{item['name']} 开放时间未核实，时间轴按到达即可入内假设",
                                     dp.date, item["poi_id"]))
            if item.get("need_reserve"):
                out.append(Violation("提示", "NEED_RESERVE",
                                     f"{item['name']} 需提前预约，请出行前确认", dp.date, item["poi_id"]))

    for name in plan.must_unplaced:
        out.append(Violation("硬约束", "MUST_UNPLACED", f"必去项「{name}」未能排入行程"))

    if budget.get("budget") and budget["total_known"] > budget["budget"]:
        out.append(Violation("硬约束", "OVER_BUDGET",
                             f"已知花费 {budget['total_known']:.0f} 元，超过预算 {budget['budget']:.0f} 元"))
    return out
