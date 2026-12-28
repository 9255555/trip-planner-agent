# -*- coding: utf-8 -*-
"""M4 重规划：四类触发条件的重算、新旧方案差异对比与回滚。

四类触发（对应报告功能④）
1. weather   天气突变（下雨 / 高温）→ 当天室外项换成室内候选
2. closure   景点临时闭馆 → 同日换等价候选，没有就少排一个点并说明
3. budget    预算超支 → 移除最贵的「非必去」付费景点，直到不超支
4. add_poi   临时加点 → 插入指定景点，排不下就移出当天最不重要的点

红线：重规划只做「替换 / 增删 + 重排时间轴」，不生成任何价格与开放时间；
每次改动都要重新过一遍 schedule_day 的约束，过不了就降级并如实说明原因。
回滚由调用方（app / 会话）保存旧 plan 实现，本模块只负责生成新 plan。
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional

from scheduler.budget import estimate
from scheduler.rules import (PACE_INTENSITY, PACE_SITES, Site, closed_reason)
from scheduler.solver import DayPlan, Plan, load_sites, schedule_day, score

KINDS = ("weather", "closure", "budget", "add_poi")
KIND_LABEL = {"weather": "天气突变", "closure": "景点闭馆",
              "budget": "预算超支", "add_poi": "临时加点"}


@dataclass
class Trigger:
    kind: str                    # weather / closure / budget / add_poi
    day_index: int = 0           # 0-based，应用于哪一天
    target: str = ""             # closure / add_poi 的景点名
    value: str = ""              # weather 的具体情况，如「雨」「高温」

    def label(self) -> str:
        base = KIND_LABEL.get(self.kind, self.kind)
        if self.kind in ("closure", "add_poi"):
            return f"{base}：{self.target}"
        if self.kind == "weather":
            return f"{base}：{self.value or '天气变化'}"
        return base


@dataclass
class ReplanResult:
    ok: bool
    trigger: Trigger
    new_plan: Optional[Plan] = None
    diff: Dict[str, Any] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)
    message: str = ""
    budget_before: Dict[str, Any] = field(default_factory=dict)
    budget_after: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "trigger": self.trigger.__dict__,
                "trigger_label": self.trigger.label(), "reasons": self.reasons,
                "message": self.message, "diff": self.diff,
                "budget_before": self.budget_before, "budget_after": self.budget_after,
                "new_plan": self.new_plan.to_dict() if self.new_plan else None}


# ------------------------------------------------------------------ 内部工具
def _sites_map(conn, city_id: str) -> Dict[str, Site]:
    return {s.poi_id: s for s in load_sites(conn, city_id)}


def _day_state(plan: Plan, sites: Dict[str, Site]) -> List[dict]:
    """把方案拆成「每天：景点列表 + 午餐」的可编辑结构。"""
    state = []
    for dp in plan.day_plans:
        sights = [sites[i["poi_id"]] for i in dp.items
                  if i["category"] == "景点" and i["poi_id"] in sites]
        meal = next((sites[i["poi_id"]] for i in dp.items
                     if i["category"] == "餐饮" and i["poi_id"] in sites), None)
        state.append({"date": dp.date, "sights": sights, "meal": meal,
                      "notes": list(dp.notes)})
    return state


def _used_ids(state: List[dict]) -> set:
    return {s.poi_id for st in state for s in st["sights"]}


def _candidates(sites: Dict[str, Site], prefs: Dict[str, Any], used: set,
                d: date, indoor_only: bool = False) -> List[Site]:
    """候选池：排除已用、当天闭馆、体力超单日预算的项，按偏好得分降序。"""
    cap = PACE_INTENSITY.get(prefs.get("pace") or "normal", 6)
    out = [s for s in sites.values()
           if s.category == "景点" and s.poi_id not in used
           and not closed_reason(s, d) and (s.intensity or 0) <= cap
           and (not indoor_only or "室内" in s.tags)]
    out.sort(key=lambda s: -score(s, prefs))
    return out


def _rebuild(plan: Plan, state: List[dict], prefs: Dict[str, Any],
             reasons: List[str]) -> List[DayPlan]:
    """按新选点重排时间轴；排不下就从末尾（得分最低）回溯减点。"""
    days: List[DayPlan] = []
    from scheduler.rules import WEEKDAY_CN
    for old_dp, st in zip(plan.day_plans, state):
        d = date.fromisoformat(st["date"])
        sights = list(st["sights"])
        while True:
            res = schedule_day(d, sights, prefs, st["meal"]) if sights else \
                {"items": [], "lunch": False}
            if res is not None:
                break
            dropped = sights.pop()
            reasons.append(f"{st['date']} 时间排不下，移除「{dropped.name}」")
        items = res["items"]
        days.append(DayPlan(
            date=st["date"], weekday=WEEKDAY_CN[d.weekday()], items=items,
            ticket_total=sum(i["price"] or 0 for i in items
                             if i["category"] == "景点" and i["price"] is not None),
            intensity_sum=sum(i["intensity"] for i in items if i["category"] == "景点"),
            total_minutes=sum(i["duration_min"] for i in items),
            notes=st["notes"]))
    return days


def _make_plan(old: Plan, days: List[DayPlan], prefs: Dict[str, Any]) -> Plan:
    placed = {i["name"] for dp in days for i in dp.items}
    must_unplaced = [n for n in (prefs.get("must_visit") or []) if n not in placed]
    return Plan(city=old.city, city_id=old.city_id, start_date=old.start_date,
                end_date=old.end_date, days=old.days, pace=old.pace,
                day_plans=days, dropped=list(old.dropped),
                warnings=list(old.warnings), must_unplaced=must_unplaced, prefs=prefs)


def _clamp(idx: int, size: int) -> int:
    return 0 if idx < 0 or idx >= size else idx


# ------------------------------------------------------------------ 差异对比
def diff_plans(old: Plan, new: Plan) -> Dict[str, Any]:
    """逐日对比：移除 / 新增 / 保留但时间变化。"""
    days = []
    for od, nd in zip(old.day_plans, new.day_plans):
        o = {i["name"]: i for i in od.items}
        n = {i["name"]: i for i in nd.items}
        days.append({
            "date": nd.date, "weekday": nd.weekday,
            "removed": [o[k] for k in o if k not in n],
            "added": [n[k] for k in n if k not in o],
            "kept": [n[k] for k in n if k in o],
            "moved": sorted(k for k in n if k in o and o[k]["start"] != n[k]["start"]),
            "before": od.items, "after": nd.items,
        })
    changed = [d for d in days if d["removed"] or d["added"] or d["moved"]]
    return {"days": days, "changed_days": len(changed),
            "removed_total": sum(len(d["removed"]) for d in days),
            "added_total": sum(len(d["added"]) for d in days)}


# ------------------------------------------------------------------ 主入口
def replan(plan: Plan, prefs: Dict[str, Any], trigger: Trigger, conn=None) -> ReplanResult:
    if trigger.kind not in KINDS:
        return ReplanResult(False, trigger, message=f"未知触发类型 {trigger.kind}")

    own = conn is None
    from tools import db
    conn = conn or db.connect()
    try:
        sites = _sites_map(conn, plan.city_id)
    finally:
        if own:
            conn.close()
    if not sites:
        return ReplanResult(False, trigger, message="库内没有候选数据")

    state = _day_state(plan, sites)
    reasons: List[str] = []
    budget_before = estimate(plan, prefs)
    must = set(prefs.get("must_visit") or [])
    int_cap = PACE_INTENSITY.get(prefs.get("pace") or "normal", 6)

    # ---- 1. 天气突变：当天室外 → 室内
    if trigger.kind == "weather":
        idx = _clamp(trigger.day_index, len(state))
        d = date.fromisoformat(state[idx]["date"])
        outdoor = [s for s in state[idx]["sights"] if "室外" in s.tags]
        if not outdoor:
            return ReplanResult(False, trigger, message=f"{state[idx]['date']} 没有室外安排，无需重规划")
        cands = _candidates(sites, prefs, _used_ids(state), d, indoor_only=True)
        if not cands:
            return ReplanResult(False, trigger,
                                message="库内室内候选已用完，建议当天改为自由活动或调整日期")
        for old in outdoor:
            if not cands:
                reasons.append(f"{old.name} 找不到室内替代，保留原安排（请自备雨具）")
                continue
            rep = cands.pop(0)
            state[idx]["sights"] = [rep if s is old else s for s in state[idx]["sights"]]
            reasons.append(f"{state[idx]['date']} 因{trigger.value or '天气'}，"
                           f"「{old.name}」（室外）→「{rep.name}」（室内）")

    # ---- 2. 景点闭馆：换等价候选，没有则少排一个点
    elif trigger.kind == "closure":
        hit = [(i, s) for i, st in enumerate(state) for s in st["sights"]
               if s.name == trigger.target]
        if not hit:
            return ReplanResult(False, trigger, message=f"行程里没有「{trigger.target}」")
        for idx, old in hit:
            d = date.fromisoformat(state[idx]["date"])
            cands = _candidates(sites, prefs, _used_ids(state), d)
            if cands:
                rep = cands.pop(0)
                state[idx]["sights"] = [rep if s is old else s for s in state[idx]["sights"]]
                reasons.append(f"「{old.name}」闭馆 → 换成「{rep.name}」"
                               f"（{rep.category}/{','.join(rep.tags)}）")
            else:
                state[idx]["sights"] = [s for s in state[idx]["sights"] if s.poi_id != old.poi_id]
                reasons.append(f"「{old.name}」闭馆且无可替代候选，当天少排一个点")

    # ---- 3. 预算超支：从最贵的非必去付费景点开始减
    elif trigger.kind == "budget":
        removed = 0
        while removed < 6:
            days = _rebuild(plan, state, prefs, [])
            est = estimate(_make_plan(plan, days, prefs), prefs)
            if est["within"] is not False:
                break
            # 只删「非必去、收费、且当天还剩不止一个景点」的点，避免把一天删空
            pool = [(s.price or 0, i, s) for i, st in enumerate(state)
                    for s in st["sights"]
                    if s.name not in must and (s.price or 0) > 0 and len(st["sights"]) > 1]
            if not pool:
                break
            pool.sort(key=lambda x: -x[0])
            price, idx, victim = pool[0]
            state[idx]["sights"] = [s for s in state[idx]["sights"] if s.poi_id != victim.poi_id]
            removed += 1
            reasons.append(f"超预算，移除「{victim.name}」（门票 {price:.0f} 元；每天至少保留 1 个景点）")
        if removed == 0:
            if estimate(plan, prefs)["within"] is False:
                return ReplanResult(False, trigger, budget_before=budget_before,
                                    message="已无「非必去且收费」的景点可减，仍超预算；"
                                            "建议提高预算上限或缩短天数")
            return ReplanResult(False, trigger, budget_before=budget_before,
                                message="当前方案未超预算，无需重规划")

    # ---- 4. 临时加点：插到当天，排不下就移出最不重要的点
    else:
        site = next((s for s in sites.values() if s.name == trigger.target), None)
        if site is None:
            return ReplanResult(False, trigger, message=f"库内没有「{trigger.target}」，"
                                                       "需要先补数据再排")
        idx = _clamp(trigger.day_index, len(state))
        d = date.fromisoformat(state[idx]["date"])
        if closed_reason(site, d):
            return ReplanResult(False, trigger, message=f"「{site.name}」在 {state[idx]['date']} 闭馆")
        if any(s.poi_id == site.poi_id for st in state for s in st["sights"]):
            return ReplanResult(False, trigger, message=f"「{site.name}」已在行程中")

        new_list = sorted(state[idx]["sights"] + [site], key=lambda s: -score(s, prefs))
        while True:
            trial = schedule_day(d, new_list, prefs, state[idx]["meal"])
            intensity = sum(s.intensity for s in new_list)
            if trial is not None and intensity <= int_cap:
                break
            removable = [s for s in new_list
                         if s.poi_id != site.poi_id and s.name not in must]
            if not removable:
                return ReplanResult(False, trigger,
                                    message=f"当天时间/体力排不下「{site.name}」，"
                                            "建议换到其他日期")
            victim = min(removable, key=lambda s: score(s, prefs))
            new_list.remove(victim)
            reasons.append(f"为加入「{site.name}」，移出「{victim.name}」")
        state[idx]["sights"] = new_list
        reasons.append(f"{state[idx]['date']} 新增「{site.name}」"
                       f"（{site.duration_min} 分钟 / 强度 {site.intensity}）")

    days = _rebuild(plan, state, prefs, reasons)
    new_plan = _make_plan(plan, days, prefs)
    budget_after = estimate(new_plan, prefs)
    if budget_after["within"] is False:
        reasons.append("调整后仍超预算：剩余支出主要来自餐饮与市内交通估算，"
                       "建议提高预算上限或缩短天数")
    diff = diff_plans(plan, new_plan)
    return ReplanResult(True, trigger, new_plan=new_plan, diff=diff, reasons=reasons,
                        budget_before=budget_before, budget_after=budget_after,
                        message=f"{trigger.label()}：方案已调整，涉及 {diff['changed_days']} 天")


def auto_detect(plan: Plan, prefs: Dict[str, Any]) -> List[Trigger]:
    """自动触发检测：目前可自动判定的是「预算超支」。

    天气与临时闭馆属于外部事件，需要由用户或外部数据告知，系统不臆测。
    """
    out: List[Trigger] = []
    est = estimate(plan, prefs)
    if est["within"] is False:
        out.append(Trigger("budget", -1, value=f"超 {est['total_known'] - (est['budget'] or 0):.0f} 元"))
    return out
