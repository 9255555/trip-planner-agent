# -*- coding: utf-8 -*-
"""M3 入口：偏好 JSON → 排程 → 预算 → 校验 → 行程单 Markdown。

    python -m scheduler.plan --demo                # 演示：2027-01-15~17 洛阳 3 天
    python -m scheduler.plan --demo --offline      # 不调 LLM，走规则解析
    python -m scheduler.plan --text "2027年3月6-8日洛阳，想去龙门石窟" --offline
    python -m scheduler.plan --prefs prefs.json
"""
import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .budget import day_ticket_text, estimate, ticket_text
from .rules import validate_plan
from .solver import solve
from tools import env

ROOT = Path(__file__).resolve().parent.parent
DEMO_TEXT = "2027年1月15-17日去洛阳玩3天，预算2000，带小孩，想去龙门石窟，别太累"

PACE_LABEL = {
    "relaxed": "轻松（每天 1 个主景点 + 1 个顺路点）",
    "normal": "常规（每天 2–3 个景点）",
    "packed": "紧凑（尽量多塞，注意体力）",
}


def build(text: str = "", prefs: Optional[Dict[str, Any]] = None,
          offline: bool = False, trace: Optional[list] = None) -> Dict[str, Any]:
    """解析 + 澄清 + 排程 + 预算 + 校验。返回 dict，出错时带 error 与待追问。"""
    questions = []
    source = "prefs.json"
    parse = None
    if prefs is None:
        from agent.clarify import run as clarify_run
        parse = clarify_run(text, use_llm=not offline)
        prefs, questions, source = parse["prefs"], parse["questions"], parse["source"]
    out: Dict[str, Any] = {"source": source, "prefs": prefs, "questions": questions,
                           "parse": parse}
    try:
        plan = solve(prefs, trace=trace)
    except ValueError as exc:
        out["error"] = str(exc)
        return out
    budget = estimate(plan, prefs)
    out.update({"plan": plan, "budget": budget,
                "violations": validate_plan(plan, budget, prefs)})
    return out


def source_cell(item: Dict[str, Any]) -> str:
    """来源列：域名 + 获取日期（完整 URL 见数据来源说明与数据库 source_url 字段）。"""
    url = (item.get("source_url") or "").strip()
    when = (item.get("fetched_at") or "")[:10]
    if not url:
        return "未填来源" + (f"（{when}）" if when else "")
    host = url.split("//")[-1].split("/")[0]
    return f"{host}（{when}）" if when else host


def render_markdown(result: Dict[str, Any], maps: Optional[Dict[str, str]] = None) -> str:
    prefs, plan = result["prefs"], result["plan"]
    budget, violations = result["budget"], result["violations"]
    L = [f"# {plan.city} {plan.days} 日行程单", ""]
    L.append(f"- **日期**：{plan.start_date} ~ {plan.end_date}")
    L.append(f"- **节奏**：{PACE_LABEL.get(plan.pace, plan.pace)}")
    L.append(f"- **偏好**：{'、'.join(prefs.get('preferences') or ['未指定'])}")
    budget_text = f"{prefs['budget_total']:.0f} 元" if prefs.get("budget_total") else "未给"
    L.append(f"- **预算**：{budget_text}（已知花费 {budget['total_known']:.0f} 元）")
    if prefs.get("must_visit"):
        L.append(f"- **必去**：{'、'.join(prefs['must_visit'])}")
    if prefs.get("avoid"):
        L.append(f"- **避开**：{'、'.join(prefs['avoid'])}")
    L.append("")

    for idx, dp in enumerate(plan.day_plans, start=1):
        L.append(f"## 第 {idx} 天 · {dp.date}（{dp.weekday}）")
        L.append("")
        if not dp.items:
            L.append("（当日无可排入景点，建议改为自由活动）")
            L.append("")
            continue
        L.append("| 时间 | 安排 | 通勤 | 门票 | 来源（获取时间） | 备注 |")
        L.append("|---|---|---|---|---|---|")
        for it in dp.items:
            travel = "首站" if it["travel_min_before"] == 0 else \
                f"{it['travel_min_before']} 分钟" + ("（估算）" if it["travel_estimated"] else "")
            notes = []
            if it.get("note"):
                notes.append(it["note"])
            if it["need_reserve"]:
                notes.append("需预约")
            if it["open_unknown"]:
                notes.append("开放时间未核实")
            if it["category"] == "景点":
                if it["price"] is None:
                    notes.append("门票未核实")
                elif not it["verified"]:
                    notes.append("门票来源待核实")
            if it["tags"]:
                notes.append("/".join(it["tags"]))
            L.append(f"| {it['start']}–{it['end']} | {it['name']} | {travel} | "
                     f"{it['price_text']} | {source_cell(it)} | {'；'.join(notes)} |")
        L.append("")
        L.append(f"当日门票合计 {day_ticket_text(dp)}，体力累计 {dp.intensity_sum}")
        if maps and dp.date in maps:
            L.append("")
            L.append(f"![第 {idx} 天路线图]({maps[dp.date]})")
            L.append("")
            L.append(f"*第 {idx} 天路线示意：标号 1—{min(9, len(dp.items))} 为当日顺序，"
                     f"连接线按顺序连接各点（底图：高德静态地图）。*")
        if dp.notes:
            L.append("")
            L.append("今日闭馆未排：" + "；".join(dp.notes))
        L.append("")

    L.append("## 预算核算")
    L.append("")
    L.append("| 项目 | 金额 | 说明 |")
    L.append("|---|---|---|")
    L.append(f"| 门票 | {ticket_text(budget)} | "
             f"{len(budget['tickets']['items'])} 个景点，"
             f"{len(budget['tickets']['unknown'])} 项未核实 |")
    L.append(f"| 餐饮 | {budget['meals']['amount']:.0f} 元 | "
             f"{budget['meals']['count']} 餐 × {budget['persons']} 人 × "
             f"{budget['meals']['per_person']:.0f} 元（估算） |")
    L.append(f"| 市内交通 | {budget['transport']['amount']:.0f} 元 | "
             f"{budget['transport']['legs']} 段 × {budget['transport']['per_leg']:.0f} 元（估算） |")
    L.append(f"| **已知合计** | **{budget['total_known']:.0f} 元** | "
             f"{'预算内，余 %.0f 元' % budget['remaining'] if budget['within'] else ('超预算 %.0f 元' % -budget['remaining']) if budget['within'] is False else '未设预算上限'} |")
    L.append("")
    for note in budget["notes"]:
        L.append(f"- {note}")
    L.append("")

    L.append("## 约束校验")
    L.append("")
    hard = [v for v in violations if v.level == "硬约束"]
    L.append(f"- 硬约束违反：{len(hard)} 项" + ("（见下）" if hard else "（全部通过）"))
    for v in violations:
        where = f"（{v.day}）" if v.day else ""
        L.append(f"- [{v.level}] {v.message}{where}")
    L.append("")

    if plan.dropped:
        L.append("## 已排除的候选")
        L.append("")
        for d in plan.dropped:
            L.append(f"- {d['name']}：{d['reason']}")
        L.append("")
    if plan.warnings:
        L.append("## 排程提示")
        L.append("")
        for w in plan.warnings:
            L.append(f"- {w}")
        L.append("")

    L.append("## 数据来源说明")
    L.append("")
    L.append("- 门票、开放时间、闭馆日：洛阳/南京来自 `data/verify_*.csv` 人工核录"
             "（`verified=1` 表示已比对官网/政府页）；库外城市由 `tools/city_bootstrap.py` "
             "按需建城，开放时间取高德返回的营业时间（`verified=0`）。"
             "每行「来源（获取时间）」列即该 POI 的 `source_url` 域名与 `fetched_at`；"
             "未核实的字段在表中写「未核实」，不做估算。")
    L.append("- 通勤时长：未配置高德 Key 时按同城 25 分钟保守估算，表中标注「估算」。")
    L.append("- 餐饮与市内交通金额：可替换的估算参数，见 `scheduler/budget.py`。")
    L.append("- 本行程单由排程器生成，价格与开放时间不参与生成，只做引用。")
    L.append("")
    L.append("> **AI 生成，仅供参考**：本行程单由智能体自动生成，价格只来自人工核录数据、"
             "开放时间来自核录表或高德检索结果（未核实项已显式标注），出行前请以官方渠道实时信息为准。")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description="M3 排程引擎：偏好 → 逐日行程单")
    ap.add_argument("--text", default="", help="用户输入，如「2027年1月15-17日洛阳3天」")
    ap.add_argument("--demo", action="store_true", help="使用固定演示输入")
    ap.add_argument("--prefs", default="", help="直接读取偏好 JSON 文件")
    ap.add_argument("--offline", action="store_true", help="不调 LLM，只用规则解析")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而不是行程单")
    ap.add_argument("--out", default="", help="行程单输出路径")
    args = ap.parse_args()

    prefs = None
    if args.prefs:
        prefs = json.loads(Path(args.prefs).read_text(encoding="utf-8"))
    text = args.text or DEMO_TEXT
    if args.demo or args.text or not args.prefs:
        print(f"输入：{text}\n")

    result = build(text=text, prefs=prefs, offline=args.offline)

    # 路线图：有 Key 且当天有两个以上带坐标的点才画（不手绘、不编造地点）
    maps = {}
    if not args.json and "plan" in result and env.get("AMAP_KEY"):
        from tools.route_map import make_maps
        maps = make_maps(result["plan"], out_dir=ROOT / "export")

    if args.json:
        payload = {"source": result["source"], "prefs": result["prefs"]}
        if "plan" in result:
            payload.update({
                "plan": result["plan"].to_dict(), "budget": result["budget"],
                "violations": [v.to_dict() for v in result["violations"]],
            })
        payload["questions"] = result.get("questions", [])
        if "error" in result:
            payload["error"] = result["error"]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if "error" in result:
        print("无法排程：" + result["error"])
        for q in result.get("questions", []):
            print("  待确认：" + q)
        return

    md = render_markdown(result, maps=maps)
    print(md)
    plan = result["plan"]
    out = Path(args.out) if args.out else \
        ROOT / "export" / f"行程单-{plan.city_id}-{plan.start_date}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    print(f"\n已写入：{out}")
    if maps:
        print("已生成路线图：" + "、".join(maps.values()))
    elif env.get("AMAP_KEY"):
        print("未生成路线图：当天有坐标的点不足 2 个")


if __name__ == "__main__":
    main()
