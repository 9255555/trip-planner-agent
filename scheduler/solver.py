# -*- coding: utf-8 -*-
"""M3 排程求解：候选筛选 → 启发式打分 → 逐日装箱 → 回溯修复。

搜索方式的说明（报告第 4 章按此描述，不夸大）
--------------------------------------------
标准 A* 的状态是「(第几天, 当前时刻, 已选集合)」，候选 18 条 × 3 天时状态数已经爆炸，
而本项目的约束（开放时间、闭馆日、体力上限、每日上限、通勤阈值）都能在"插入单个点时"
局部判定。因此这里实现的是：
    f(候选) = 偏好得分 − 时间成本   →  最佳优先（best-first，A* 的贪心近似）
    + 逐点回溯修复（插不进去就跳过该点，换下一个点/下一天）
报告里写作「CSP 约束建模 + 最佳优先启发式搜索 + 回溯修复」，并说明为何不做完整 A*。

约束清单
--------
硬约束：闭馆日、开放时间窗、当日收工时间、单日景点上限（节奏）、单日体力上限、
        单段通勤阈值、必去项
软约束：开放时间未核实（按到达即可入内假设）、需预约提示、门票未核实
"""
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from tools import db

from .rules import (PACE_INTENSITY, PACE_SITES, MAX_SEGMENT_MIN, Site, add_min,
                    closed_reason, day_window, later, to_time, travel_leg,
                    LUNCH_DEADLINE, LUNCH_FROM, WEEKDAY_CN, hhmm)


# ------------------------------------------------------------------ 读取候选
def load_sites(conn, city_id: str) -> List[Site]:
    rows = conn.execute(
        "SELECT * FROM poi WHERE city_id = ? ORDER BY category, poi_id", (city_id,)).fetchall()
    return [Site.from_row(r) for r in rows]


def prefilter(sites: List[Site], prefs: Dict[str, Any],
              int_cap: int) -> Tuple[List[Site], List[dict]]:
    """排除避雷项、交通枢纽、以及体力强度连单日预算都放不下的极端项。

    注意：不按「单点强度 > max_intensity」一刀切。龙门石窟强度 3、博物馆强度 2
    都属正常，真正要控的是"单日累计体力"，那由 PACE_INTENSITY + 逐日装箱负责。
    """
    kept: List[Site] = []
    dropped: List[dict] = []
    avoid = set(prefs.get("avoid") or [])
    for s in sites:
        if s.name in avoid:
            dropped.append({"poi_id": s.poi_id, "name": s.name, "reason": "用户明确避开"})
        elif s.category == "交通枢纽":
            dropped.append({"poi_id": s.poi_id, "name": s.name,
                            "reason": "交通枢纽仅作接驳，不排入游玩时间轴"})
        elif (s.intensity or 0) > int_cap:
            dropped.append({"poi_id": s.poi_id, "name": s.name,
                            "reason": f"体力强度 {s.intensity} 超过单日体力预算 {int_cap}"})
        else:
            kept.append(s)
    return kept, dropped


def score(site: Site, prefs: Dict[str, Any]) -> float:
    """启发式打分：偏好标签命中为主，必去项给极大权重，可执行性风险做小幅扣分。"""
    s = 3.0 * len(set(site.tags) & set(prefs.get("preferences") or []))
    if site.name in (prefs.get("must_visit") or []):
        s += 20.0
    if site.need_reserve:
        s -= 0.5
    if site.price is None:
        s -= 0.2
    return s


# ------------------------------------------------------------------ 时间轴生成
def _item(site: Site, leg: Dict[str, Any], start, end, note: str = "") -> Dict[str, Any]:
    return {
        "poi_id": site.poi_id, "name": site.name, "category": site.category,
        "tags": site.tags, "start": hhmm(start), "end": hhmm(end),
        "duration_min": site.duration_min, "intensity": site.intensity,
        "travel_min_before": leg["minutes"], "travel_note": leg["note"],
        "travel_estimated": leg["estimated"],
        "price": site.price, "price_text": site.price_text(),
        "source_url": site.source_url, "fetched_at": site.fetched_at,
        "verified": site.verified, "lat": site.lat, "lng": site.lng,
        "close_time": site.close_time, "need_reserve": site.need_reserve,
        "open_unknown": not (site.open_time and site.close_time),
        "note": note,
    }


def schedule_day(d: date, chosen: List[Site], prefs: Dict[str, Any],
                 meal: Optional[Site] = None) -> Optional[dict]:
    """把当日选点排成时间轴；任一硬约束不满足就返回 None（表示该组合不可行）。"""
    start_t, end_t = day_window(prefs.get("pace"))
    cursor = start_t
    items: List[Dict[str, Any]] = []
    prev: Optional[Site] = None
    lunch_done = False

    for site in chosen:
        leg = travel_leg(prev, site)
        if leg["minutes"] > MAX_SEGMENT_MIN:        # 单段通勤超阈值：这个点排不进来
            return None
        arrive = add_min(cursor, leg["minutes"])

        # 到点先吃午饭：已经过 11:30，或这个点会跨过 13:30 的午饭截止线
        if meal and not lunch_done and site.category != "餐饮":
            lunch_from = to_time(LUNCH_FROM)
            deadline = to_time(LUNCH_DEADLINE)
            if arrive >= lunch_from or add_min(arrive, site.duration_min) > deadline:
                lunch_start = later(arrive, lunch_from)
                lunch_end = add_min(lunch_start, meal.duration_min)
                meal_leg = travel_leg(prev, meal)
                if meal_leg["minutes"] > MAX_SEGMENT_MIN:
                    return None
                note = "午餐" if lunch_start <= deadline else "午餐（偏晚）"
                items.append(_item(meal, meal_leg, lunch_start, lunch_end, note=note))
                lunch_done = True
                prev, cursor = meal, lunch_end
                leg = travel_leg(prev, site)
                if leg["minutes"] > MAX_SEGMENT_MIN:
                    return None
                arrive = add_min(cursor, leg["minutes"])

        start_site = later(arrive, to_time(site.open_time))
        end_site = add_min(start_site, site.duration_min)
        close_t = to_time(site.close_time)
        if close_t and end_site > close_t:          # 赶不上闭园
            return None
        if end_site > (end_t or end_site):          # 超出当日收工时间
            return None

        items.append(_item(site, leg, start_site, end_site))
        prev, cursor = site, end_site

    # 兜底：一天结束时还没吃午饭（例如最后一个点跨过了饭点），补在末尾并标注偏晚
    if meal and not lunch_done:
        lunch_start = later(cursor, to_time(LUNCH_FROM))
        lunch_end = add_min(lunch_start, meal.duration_min)
        meal_leg = travel_leg(prev, meal)
        if meal_leg["minutes"] > MAX_SEGMENT_MIN:
            return None
        if lunch_end <= (end_t or lunch_end):
            items.append(_item(meal, meal_leg, lunch_start, lunch_end, note="午餐（偏晚）"))
            lunch_done = True

    return {"items": items, "lunch": lunch_done}


# ---------------------------------------------------------------------- 方案
def _pack_day(d: date, remaining: List[Site], prefs: Dict[str, Any],
              meal: Optional[Site], per_day: int,
              int_cap: int) -> Tuple[List[Site], List[str]]:
    """当日装箱：按得分顺序尝试插入，插不进（闭馆/体力/通勤/时间窗）就跳过该点。"""
    chosen: List[Site] = []
    skipped: List[str] = []
    for site in remaining:
        if len(chosen) >= per_day:
            break
        reason = closed_reason(site, d)
        if reason:
            skipped.append(f"{site.name}：{reason}")
            continue
        if sum(s.intensity for s in chosen) + site.intensity > int_cap:
            continue
        if schedule_day(d, chosen + [site], prefs, meal) is None:
            # 必去项不能被"午餐排不进去"连坐：允许当天不排午餐再试一次，
            # 否则晚高峰路况一变（如龙门石窟→餐厅 89 分钟）就会把用户点名要去的点整条丢掉。
            if site.name in (prefs.get("must_visit") or []) and \
                    schedule_day(d, chosen + [site], prefs, None) is not None:
                chosen.append(site)
                skipped.append(f"{site.name}：为保证必去项，当日午餐留空")
                continue
            continue
        chosen.append(site)
    return chosen, skipped


@dataclass
class DayPlan:
    date: str
    weekday: str
    items: List[Dict[str, Any]] = field(default_factory=list)
    ticket_total: float = 0.0
    intensity_sum: int = 0
    total_minutes: int = 0
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"date": self.date, "weekday": self.weekday, "items": self.items,
                "ticket_total": self.ticket_total, "intensity_sum": self.intensity_sum,
                "total_minutes": self.total_minutes, "notes": self.notes}


@dataclass
class Plan:
    city: str
    city_id: str
    start_date: str
    end_date: str
    days: int
    pace: str
    day_plans: List[DayPlan] = field(default_factory=list)
    dropped: List[dict] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    must_unplaced: List[str] = field(default_factory=list)
    prefs: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"city": self.city, "city_id": self.city_id,
                "start_date": self.start_date, "end_date": self.end_date,
                "days": self.days, "pace": self.pace,
                "day_plans": [d.to_dict() for d in self.day_plans],
                "dropped": self.dropped, "warnings": self.warnings,
                "must_unplaced": self.must_unplaced}


def solve(prefs: Dict[str, Any], conn=None,
          trace: Optional[List[dict]] = None) -> Plan:
    """主入口：偏好 JSON → 逐日时间轴方案。

    trace 传入列表时，按步骤追加可展示的求解轨迹（候选筛选、打分、逐日装箱），
    供 Web 端"运行轨迹"面板使用；不传则行为与之前完全一致。
    """
    city_id = prefs.get("city_id") or ""
    if not city_id:
        raise ValueError("偏好缺少 city_id，无法定位候选城市（先走 clarify 追问）")
    if not prefs.get("start_date") or not prefs.get("days"):
        raise ValueError("偏好缺少 start_date / days，无法排程（先走 clarify 追问）")

    own_conn = conn is None
    conn = conn or db.connect()
    try:
        sites = load_sites(conn, city_id)
    finally:
        if own_conn:
            conn.close()
    if not sites:
        # 城市是否支持由库内数据决定，不再靠硬编码白名单；缺数据时由上层自动建城后重试
        raise ValueError(f"未建城：「{prefs.get('city') or city_id}」库内还没有候选 POI")

    pace = prefs.get("pace") or "normal"
    per_day = PACE_SITES.get(pace, 3)
    int_cap = PACE_INTENSITY.get(pace, 6)
    start = date.fromisoformat(prefs["start_date"])
    days = int(prefs["days"])

    kept, dropped = prefilter(sites, prefs, int_cap)
    attractions = [s for s in kept if s.category == "景点"]
    meals_all = [s for s in sites if s.category == "餐饮"]

    remaining = sorted(attractions, key=lambda s: (-score(s, prefs), s.duration_min, s.poi_id))
    if trace is not None:
        trace.append({"step": "候选筛选", "total": len(sites), "kept": len(kept),
                      "dropped": dropped, "int_cap": int_cap, "per_day": per_day,
                      "meals": len(meals_all)})
        trace.append({"step": "启发式打分", "total": len(remaining),
                      "items": [{"name": s.name, "score": round(score(s, prefs), 2),
                                 "tags": s.tags, "duration": s.duration_min}
                                for s in remaining[:8]]})
    day_plans: List[DayPlan] = []
    warnings: List[str] = []
    used_meals: List[str] = []

    for name in prefs.get("must_visit") or []:
        if name in (prefs.get("avoid") or []):
            warnings.append(f"「{name}」同时出现在必去与避开列表，按避开处理，请确认")

    for i in range(days):
        d = start + timedelta(days=i)
        open_meals = [m for m in meals_all if not closed_reason(m, d)]
        if open_meals:
            # 午餐按天轮换；若某家餐厅离当天所有点都超过通勤阈值，换下一家再试
            meal_order: List[Optional[Site]] = [
                open_meals[(i + k) % len(open_meals)] for k in range(len(open_meals))]
        else:
            meal_order = [None]
            warnings.append(f"{d.isoformat()} 库内没有可用餐饮候选，午餐留空")

        meal: Optional[Site] = None
        chosen: List[Site] = []
        skipped: List[str] = []
        for meal_try in meal_order:
            chosen, skipped = _pack_day(d, remaining, prefs, meal_try, per_day, int_cap)
            meal = meal_try
            if chosen:
                break
        if meal:
            if meal.poi_id in used_meals:
                warnings.append(f"{d.isoformat()} 午餐沿用「{meal.name}」（库内餐饮候选仅 "
                                f"{len(open_meals)} 家，可替换）")
            used_meals.append(meal.poi_id)

        chosen_ids = {s.poi_id for s in chosen}
        remaining = [s for s in remaining if s.poi_id not in chosen_ids]
        if trace is not None:
            trace.append({"step": "逐日装箱", "date": d.isoformat(),
                          "weekday": WEEKDAY_CN[d.weekday()],
                          "chosen": [s.name for s in chosen], "skipped": skipped,
                          "limit": per_day,
                          "intensity": sum(s.intensity for s in chosen),
                          "int_cap": int_cap})

        result = schedule_day(d, chosen, prefs, meal) if chosen else {"items": [], "lunch": False}
        if result is None:                     # 含必去项时允许放弃当日午餐（见 _pack_day 注释）
            result = schedule_day(d, chosen, prefs, None)
            if result is not None:
                warnings.append(f"{d.isoformat()} 为保证必去项，当日午餐留空")
        items = result["items"]
        dp = DayPlan(
            date=d.isoformat(), weekday=WEEKDAY_CN[d.weekday()], items=items,
            ticket_total=sum(i["price"] or 0 for i in items
                             if i["category"] == "景点" and i["price"] is not None),
            intensity_sum=sum(i["intensity"] for i in items if i["category"] == "景点"),
            total_minutes=sum(i["duration_min"] for i in items),
            notes=skipped)
        if not chosen:
            warnings.append(f"{dp.date}（{dp.weekday}）没有可排入的景点，建议调整为自由活动")
        day_plans.append(dp)

    placed = {i["name"] for dp in day_plans for i in dp.items}
    must_unplaced = [n for n in (prefs.get("must_visit") or []) if n not in placed]
    if must_unplaced:
        warnings.append("必去项未能排入：" + "、".join(must_unplaced)
                        + "（可提高节奏、增加天数，或放宽体力上限）")
    if remaining:
        warnings.append("未排入候补（天数/节奏限制）：" + "、".join(s.name for s in remaining))

    end = start + timedelta(days=days - 1)
    return Plan(city=prefs.get("city") or city_id, city_id=city_id,
                start_date=start.isoformat(), end_date=end.isoformat(), days=days,
                pace=pace, day_plans=day_plans, dropped=dropped,
                warnings=warnings, must_unplaced=must_unplaced, prefs=prefs)
