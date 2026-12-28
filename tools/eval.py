# -*- coding: utf-8 -*-
"""M5 量化评估：4 项指标一次跑完，直接进报告第 6 章。

指标定义（都在代码里可复算）
1. 门票核验覆盖率 = 门票非空且 verified=1 的 POI / 全部 POI
2. 约束满足率     = 硬约束违反为 0 的场景数 / 场景总数（并给出违反条目总数）
3. 解析字段完成率 = 必填字段（城市/开始日期/结束日期/天数）齐全的用例数 / 用例总数
4. 端到端时延     = 「解析 + 排程 + 预算 + 校验」耗时，报均值与最大值（毫秒）

用法：
    python -m tools.eval                # 只测规则模式（不花 token）
    python -m tools.eval --with-llm     # 额外实测 1 次 LLM 解析的时延
    python -m tools.eval --json
"""
import argparse
import json
import statistics
import time
from datetime import date
from typing import Any, Dict, List

from agent.parser import parse
from scheduler.budget import estimate
from scheduler.plan import DEMO_TEXT, build
from scheduler.rules import validate_plan
from scheduler.solver import solve
from tools import db

PARSER_CASES = [
    "2027年1月15-17日去洛阳玩3天，预算2000，带小孩，别太累",
    "下个月去南京玩两天，别太累，预算1500",
    "2027年3月6日到8日去洛阳，想去龙门石窟，不要去老君山",
    "2027-04-10 至 2027-04-12 洛阳，喜欢拍照，怕下雨",
    "2027年5月1日-3日去南京",
    "2027年2月1日到3日洛阳，主要想吃小吃，预算800",
    "2027年6月1日到2日南京，带老人和两个小孩",
    "洛阳玩5天",
]

PREF_BASE = {
    "city": "洛阳", "city_id": "luoyang", "start_date": "2027-01-15",
    "end_date": "2027-01-17", "days": 3, "budget_total": 2000.0,
    "party": {"adults": None, "children": [None], "elders": None},
    "preferences": ["亲子", "低强度"], "avoid": [], "must_visit": [],
    "pace": "relaxed", "max_intensity": 2,
}

SCENARIOS = [
    ("亲子线·洛阳3天", PREF_BASE),
    ("摄影线·洛阳2天", dict(PREF_BASE, days=2, start_date="2027-02-05", end_date="2027-02-06",
                       preferences=["摄影"], avoid=[], must_visit=[],
                       party=None, max_intensity=None, pace="normal")),
    ("室内线·南京2天（周一）", dict(PREF_BASE, city="南京", city_id="nanjing",
                            start_date="2027-01-18", end_date="2027-01-19", days=2,
                            preferences=["室内", "亲子"], party=None, pace="normal",
                            max_intensity=None)),
    ("必去冲突·老君山", dict(PREF_BASE, must_visit=["老君山"])),
]


def metric_price() -> Dict[str, Any]:
    db.init_db()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN price IS NOT NULL THEN 1 ELSE 0 END) AS with_price, "
            "SUM(CASE WHEN price IS NOT NULL AND verified = 1 THEN 1 ELSE 0 END) AS verified "
            "FROM poi").fetchone()
    finally:
        conn.close()
    total = row["total"] or 0
    verified = row["verified"] or 0
    return {"total": total, "with_price": row["with_price"] or 0, "verified": verified,
            "rate": round(verified / total, 4) if total else 0.0}


def metric_constraints() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    hard_total = 0
    ok_count = 0
    for name, prefs in SCENARIOS:
        plan = solve(prefs)
        budget = estimate(plan, prefs)
        violations = validate_plan(plan, budget, prefs)
        hard = [v for v in violations if v.level == "硬约束"]
        hard_total += len(hard)
        if not hard:
            ok_count += 1
        rows.append({"scenario": name, "days": plan.days,
                     "items": sum(len(d.items) for d in plan.day_plans),
                     "hard_violations": len(hard),
                     "soft": len([v for v in violations if v.level != "硬约束"]),
                     "cost": round(budget["total_known"], 1),
                     "detail": [v.message for v in hard]})
    return {"scenarios": rows, "passed": ok_count, "total": len(rows),
            "rate": round(ok_count / len(rows), 4) if rows else 0.0,
            "hard_violations": hard_total}


def metric_parser() -> Dict[str, Any]:
    ok, rows = 0, []
    for text in PARSER_CASES:
        res = parse(text, use_llm=False)
        complete = not res.prefs.get("missing")
        ok += 1 if complete else 0
        rows.append({"text": text, "missing": res.prefs.get("missing"),
                     "prefs": {k: res.prefs.get(k) for k in
                               ("city", "start_date", "end_date", "days",
                                "budget_total", "preferences")}})
    return {"cases": rows, "passed": ok, "total": len(rows),
            "rate": round(ok / len(rows), 4) if rows else 0.0}


def metric_latency(repeat: int = 3) -> Dict[str, Any]:
    times = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        build(text=DEMO_TEXT, offline=True)
        times.append((time.perf_counter() - t0) * 1000)
    return {"mode": "rule", "repeat": repeat,
            "mean_ms": round(statistics.mean(times), 1),
            "max_ms": round(max(times), 1),
            "min_ms": round(min(times), 1)}


def metric_llm_latency() -> Dict[str, Any]:
    t0 = time.perf_counter()
    res = build(text=DEMO_TEXT, offline=False)
    ms = (time.perf_counter() - t0) * 1000
    return {"mode": "llm", "ms": round(ms, 1),
            "source": res.get("source"), "error": res.get("error", "")}


def report() -> Dict[str, Any]:
    return {"price": metric_price(), "constraints": metric_constraints(),
            "parser": metric_parser(), "latency": metric_latency(),
            "date": date.today().isoformat()}


def to_markdown(data: Dict[str, Any]) -> str:
    p, c, pa, la = data["price"], data["constraints"], data["parser"], data["latency"]
    L = [f"## 量化指标（{data['date']} 实测）", ""]
    L.append("| 指标 | 计算方式 | 结果 |")
    L.append("|---|---|---|")
    L.append(f"| 门票核验覆盖率 | `price` 非空且 `verified=1` 的 POI ÷ 全部 POI | "
             f"{p['verified']}/{p['total']} = **{p['rate'] * 100:.1f}%**（有门票数据 {p['with_price']} 条） |")
    L.append(f"| 约束满足率 | 硬约束违反为 0 的场景 ÷ 场景数 | "
             f"{c['passed']}/{c['total']} = **{c['rate'] * 100:.0f}%**（违反条目合计 {c['hard_violations']}） |")
    L.append(f"| 解析字段完成率 | 必填字段齐全的用例 ÷ 用例数（规则模式） | "
             f"{pa['passed']}/{pa['total']} = **{pa['rate'] * 100:.0f}%** |")
    L.append(f"| 端到端时延（规则） | 解析+排程+预算+校验，{la['repeat']} 次 | "
             f"均值 **{la['mean_ms']:.0f} ms**，最大 {la['max_ms']:.0f} ms |")
    L.append("")
    L.append("### 场景明细")
    L.append("")
    L.append("| 场景 | 天数 | 条目 | 硬约束违反 | 软约束/提示 | 已知花费 |")
    L.append("|---|---|---|---|---|---|")
    for s in c["scenarios"]:
        L.append(f"| {s['scenario']} | {s['days']} | {s['items']} | {s['hard_violations']} | "
                 f"{s['soft']} | {s['cost']:.0f} 元 |")
    L.append("")
    L.append("### 解析用例明细")
    L.append("")
    L.append("| 输入 | 缺失字段 | 城市 | 日期 | 天数 | 预算 | 偏好 |")
    L.append("|---|---|---|---|---|---|---|")
    for s in pa["cases"]:
        prefs = s["prefs"]
        span = f"{prefs['start_date'] or '—'}~{prefs['end_date'] or '—'}"
        L.append(f"| {s['text']} | {('、'.join(s['missing']) or '无')} | {prefs['city'] or '—'} | "
                 f"{span} | {prefs['days'] or '—'} | "
                 f"{('%g' % prefs['budget_total']) if prefs['budget_total'] else '—'} | "
                 f"{'、'.join(prefs['preferences']) or '—'} |")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description="M5 量化评估")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--with-llm", action="store_true", help="额外实测 1 次 LLM 解析时延")
    args = ap.parse_args()
    data = report()
    if args.with_llm:
        data["llm"] = metric_llm_latency()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(to_markdown(data))
    if args.with_llm:
        llm = data["llm"]
        print(f"\n端到端时延（含 LLM 解析）：{llm['ms']:.0f} ms（解析来源 {llm['source']}）")


if __name__ == "__main__":
    main()
