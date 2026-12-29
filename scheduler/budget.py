# -*- coding: utf-8 -*-
"""M3 预算核算：门票取库内核录值，餐饮与市内交通是可替换的估算参数。

红线：门票只用 data/local.db 里的值，未核实的门票单独列条数，不用估算值补洞，
所以这里给的是「已知花费」，而不是一个假装精确的「预估总价」。
"""
from typing import Any, Dict, List, Tuple

MEAL_PER_PERSON = 60.0           # 元 / 餐 / 人（估算参数，可改）
LOCAL_TRANSPORT_PER_LEG = 20.0   # 元 / 段（估算参数，打车/公交混合均值）


def person_count(prefs: Dict[str, Any]) -> Tuple[int, bool]:
    """同行人数。人数未确认时按 1 人计并打 estimated 标记，不静默假设。"""
    party = prefs.get("party") or {}
    adults = party.get("adults")
    children = party.get("children") or []
    elders = party.get("elders")
    persons = (adults or 1) + len(children) + (elders or 0)
    return max(1, persons), adults is None


def ticket_text(budget: Dict[str, Any]) -> str:
    """门票合计的对外说法：一个核录价都没拿到时不说「0 元」，直接说未核实。"""
    t = budget["tickets"]
    if t["known"] or not t["unknown"]:
        return f"{t['known']:.0f} 元"
    return "未核实"


def day_ticket_text(dp) -> str:
    """单日门票合计的对外说法：当日景点一个核录价都没有时，不说「0 元」而说未核实。"""
    prices = [it["price"] for it in dp.items if it["category"] == "景点"]
    if any(p is not None for p in prices):
        return f"{dp.ticket_total:.0f} 元"
    if prices:
        return "未核实"
    return "0 元"          # 当天没有景点，确实没有门票


def estimate(plan, prefs: Dict[str, Any]) -> Dict[str, Any]:
    persons, persons_estimated = person_count(prefs)

    tickets: List[Dict[str, Any]] = []
    for dp in plan.day_plans:
        for item in dp.items:
            if item["category"] != "景点":
                continue
            tickets.append({
                "name": item["name"], "price": item["price"],
                "price_text": item["price_text"], "source_url": item["source_url"],
                "verified": item["verified"], "date": dp.date,
            })
    known_tickets = sum(t["price"] for t in tickets if t["price"] is not None)
    unknown_tickets = [t["name"] for t in tickets if t["price"] is None]

    meal_count = plan.days * 2                     # 午 + 晚；晚餐未排进时间轴，只计预算
    meal_amount = meal_count * persons * MEAL_PER_PERSON
    legs = sum(1 for dp in plan.day_plans for i in dp.items if i["travel_min_before"] > 0)
    transport_amount = legs * LOCAL_TRANSPORT_PER_LEG
    total = known_tickets + meal_amount + transport_amount

    budget = prefs.get("budget_total")
    notes = ["不含往返大交通与住宿，按市内行程核算"]
    notes.append(f"餐饮按 {MEAL_PER_PERSON:.0f} 元/餐/人、{meal_count} 餐估算")
    notes.append(f"市内交通按 {LOCAL_TRANSPORT_PER_LEG:.0f} 元/段、{legs} 段估算")
    if unknown_tickets:
        notes.append(f"{len(unknown_tickets)} 个景点门票未核实，未计入合计")
    if persons_estimated:
        notes.append("同行人数未确认，按 1 人计；确认后按人数放大餐饮与门票（半价另计）")

    return {
        "persons": persons, "persons_estimated": persons_estimated,
        "tickets": {"items": tickets, "known": known_tickets, "unknown": unknown_tickets},
        "meals": {"count": meal_count, "per_person": MEAL_PER_PERSON, "amount": meal_amount},
        "transport": {"legs": legs, "per_leg": LOCAL_TRANSPORT_PER_LEG,
                      "amount": transport_amount},
        "total_known": total,
        "budget": budget,
        "within": None if not budget else total <= budget,
        "remaining": None if not budget else budget - total,
        "notes": notes,
    }
