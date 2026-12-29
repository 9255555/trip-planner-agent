# -*- coding: utf-8 -*-
"""对话式外壳：把用户一句话路由成智能体动作，并组装"带依据"的回复。

为什么路由用确定性规则而不是让模型判断意图：
1) 可解释：每条规则都能在报告里写清触发条件，评审可复算；
2) 可测试：不需要模型在线就能验证"下雨 → 天气重规划"这类映射；
3) 责任边界清晰：模型只做需求解析（agent/parser.py）与措辞，不做动作决策。
"""
import re
from typing import Any, Dict, List

UNDO = re.compile(r"(撤销|回滚|退回上一版|恢复上一版)")
CONFIRM = re.compile(r"^(确认|确认生效|可以|好的?|行|没问题|就这么定)")
DISMISS = re.compile(r"(放弃|不用了|算了|先不要)")
WHY = re.compile(r"(为什么|依据|理由|怎么排的|凭什么)")
BUDGET = re.compile(r"(超预算|太贵|钱不够|预算不够|省点钱|降点预算)")
WEATHER = re.compile(r"(下雨|雨天|有雨|暴雨|台风|高温|太热)")
CLOSURE = re.compile(r"(闭馆|关门|暂停开放|临时关闭|不开门|不开放)")
ADD = re.compile(r"(加个|加上|增加|顺路去|补个|再加|想去)")
DAY = re.compile(r"第\s*([1-9])\s*天")
RAIN = re.compile(r"(下雨|雨天|有雨|暴雨|台风)")
NEWTRIP = re.compile(r"(\d{4}\s*[年\-/]|\d{1,2}\s*月\s*\d{1,2}\s*[日号])")

PACE_SHORT = {"relaxed": "轻松", "normal": "常规", "packed": "紧凑"}


def route(text: str, has_plan: bool, has_pending: bool,
          site_names: List[str], city_names: List[str]) -> Dict[str, Any]:
    """把一句话路由成动作：plan / replan / confirm / dismiss / undo / explain。"""
    t = (text or "").strip()
    m = DAY.search(t)
    day = int(m.group(1)) - 1 if m else 0
    hit = [n for n in site_names if n in t]

    if UNDO.search(t):
        return {"intent": "undo"}
    if has_pending and CONFIRM.search(t):
        return {"intent": "confirm"}
    if has_pending and DISMISS.search(t):
        return {"intent": "dismiss"}
    if not has_plan:
        return {"intent": "plan", "text": t}
    if NEWTRIP.search(t):
        return {"intent": "plan", "text": t}
    if WHY.search(t):
        return {"intent": "explain"}
    if BUDGET.search(t):
        return {"intent": "replan", "kind": "budget", "day": day}
    if WEATHER.search(t):
        return {"intent": "replan", "kind": "weather", "day": day,
                "value": "雨" if RAIN.search(t) else "高温"}
    if CLOSURE.search(t) and hit:
        return {"intent": "replan", "kind": "closure", "day": day, "target": hit[0]}
    if CLOSURE.search(t) and not hit:
        return {"intent": "ask", "text": "请告诉我哪一天、哪个景点闭馆，例如「第 2 天洛邑古城闭馆」。"}
    if ADD.search(t) and hit:
        return {"intent": "replan", "kind": "add_poi", "day": day, "target": hit[0]}
    if ADD.search(t) and not hit:
        return {"intent": "reject",
                "text": "这句里我没认出库内已有的景点（当前：" + "、".join(city_names)
                        + "）。要加的点如果还没入库，先说清城市和日期，我建好候选库后再加。"}
    return {"intent": "plan", "text": t}


# ------------------------------------------------------------------ 回复组装
def say_plan(result: Dict[str, Any]) -> List[str]:
    prefs, plan = result["prefs"], result["plan"]
    budget, violations = result["budget"], result["violations"]
    sights = sum(1 for dp in plan.day_plans for i in dp.items if i["category"] == "景点")
    meals = sum(1 for dp in plan.day_plans for i in dp.items if i["category"] == "餐饮")
    hard = [v for v in violations if v.level == "硬约束"]
    soft = [v for v in violations if v.level != "硬约束"]
    total = prefs.get("budget_total")
    if budget["within"] is None:
        verdict = "未设预算上限"
    elif budget["within"]:
        verdict = f"预算 {total:.0f} 元内，余 {budget['remaining']:.0f} 元"
    else:
        verdict = f"超预算 {-budget['remaining']:.0f} 元，建议提高预算或缩短天数"

    lines = [f"我按「{PACE_SHORT.get(plan.pace, plan.pace)}」节奏排好了 {plan.days} 天"
             f"（{plan.start_date} ~ {plan.end_date}）：{sights} 个景点 + {meals} 顿午餐。",
             f"已知花费 {budget['total_known']:.0f} 元，{verdict}。",
             f"约束校验：硬约束违反 {len(hard)} 项，软约束 {len(soft)} 条。"]
    if result.get("questions"):
        lines.append("有几处需要你确认（我先按默认值排了）：")
        lines.extend("· " + q for q in result["questions"])
    lines.append("逐日安排看右侧「行程单」，我刚做的每一步看「运行轨迹」。")
    return lines


def say_clarify(result: Dict[str, Any]) -> List[str]:
    prefs = result["prefs"]
    lines = ["这句我还排不了行程，缺关键信息："]
    for i, q in enumerate(result["questions"], start=1):
        lines.append(f"{i}. {q}")
    if prefs.get("days"):
        lines.append(f"已经识别到：{prefs.get('city') or ''} {prefs.get('days')} 天。补齐日期和预算我就开始排。")
    return lines


def say_replan(result) -> List[str]:
    if not result.ok:
        return [f"这次重规划做不了：{result.message}",
                "我不会硬凑一个看起来能用的方案；你可以换个日期、放宽条件，或直接告诉我要保留哪些点。"]
    before, after = result.budget_before, result.budget_after
    removed = sum(len(d["removed"]) for d in result.diff["days"])
    added = sum(len(d["added"]) for d in result.diff["days"])
    lines = [f"按「{result.trigger.label()}」生成了新方案（还没生效）："]
    lines.extend("· " + r for r in result.reasons)
    lines.append(f"差异：移除 {removed} 项、新增 {added} 项；已知花费 "
                 f"{before['total_known']:.0f} 元 → {after['total_known']:.0f} 元。")
    lines.append("右侧是预览，回复「确认」生效，或「放弃」保持原方案。")
    return lines


def say_confirm(ok: bool) -> List[str]:
    if not ok:
        return ["现在没有待确认的新方案。"]
    return ["新方案已生效，原方案进了回滚栈。需要退回就回复「撤销」。"]


def say_undo(ok: bool) -> List[str]:
    return ["已回滚到上一版方案，预算与校验都重新算过了。"] if ok else ["没有可回滚的方案。"]
