# -*- coding: utf-8 -*-
"""M2 模糊指令澄清：量化 + 二次确认。

分工：parser 只抽「用户说了什么」，本模块负责「用户没说清的部分怎么办」——
能量化的给确定值（附置信度与依据），不能量化的不猜，直接生成确认问题。

量化规则只作用于排程参数（强度、时长、出发时间），不产出任何价格/营业时间，
所以「早点去」「别太累」这类主观词可以量化，「门票多少钱」必须留给票务工具。

用法：
    python -m agent.clarify "下周去洛阳，别太累，随便逛逛" --offline
"""
import argparse
import json
import re
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional

# (正则, 目标字段, 量化结果, 置信度, 依据, 确认问题)
# resolved=None 表示「不能量化」：只生成问题，不写入偏好。
RULES = [
    (r"别太累|不要太累|不想太累|轻松点|轻松一些|悠闲|慢节奏|休闲",
     "pace", "relaxed", 0.8,
     "把主观疲劳感映射为 pace=relaxed（每天 1 个主景点 + 1 个顺路点），并把单日体力强度上限压到 2",
     "「别太累」我按每天 1 个主景点 + 1 个顺路点、单日体力强度 ≤2 来排，这样可以吗？"),
    (r"尽早|早点|一早|早出发|越早越好",
     "earliest_start", "08:30", 0.7,
     "「尽早」映射为首站 08:30 出发（首站是否开门仍以核实到的开放时间为准）",
     "「尽早」默认首站 08:30 出发，需要改成 08:00 吗？"),
    (r"走不动|腿脚不便|行动不便|老人走得慢",
     "max_intensity", 1, 0.85,
     "同行人有行动不便线索，单日体力强度上限压到 1，景点间优先短途接驳",
     "同行人行动不便，我按单日体力强度 ≤1、景点间尽量短途接驳来排，是这样吗？"),
    (r"随便逛逛|随便玩|随便安排|随缘|都可以|看着办|你定",
     "preferences", "auto", 0.5,
     "「随便逛逛」视为不设必去项，按偏好标签与热度自动选点",
     "「随便逛逛」我会按偏好标签自动选点、不设必去项；如果有非去不可的地方，请补充。"),
    (r"下周|下个月|过几天|月底|元旦|春节|寒假|暑假|下周[一二三四五六日天]",
     "start_date", None, 0.0,
     "相对日期无法换算成确定日期（存在多个合理解释），不能猜",
     "「{raw}」这类相对日期无法确定，请给具体日期，例如 2027-01-15 至 2027-01-17。"),
    (r"有空的时候|有时间|哪天都行|日子不定|还没定",
     "start_date", None, 0.0,
     "日期未定，排程无法确定开放时间与闭馆日校验",
     "日期还没定的话，先给一个候选区间（如 2027-01-15 至 2027-01-17），我按该区间排并标注可替换日。"),
    (r"预算(?:不限|随便|无所谓|你看着办)|钱不是问题|不差钱",
     "budget_total", None, 0.0,
     "预算上限缺失，无法做超支校验与分项核算",
     "预算未设上限就无法做超支校验。请给一个上限（元），并说明是否含往返大交通。"),
    (r"好玩|值得去|网红|热门|必打卡",
     "preferences", None, 0.2,
     "「好玩」不是可量化偏好，无法映射到标签体系",
     "「好玩」不好量化。请选一个方向：亲子 / 摄影 / 美食 / 室内 / 低强度（可多选）。"),
]

MISSING_QUESTIONS = {
    "city": "目的地是哪个城市？（当前样本库：洛阳、南京）",
    "start_date": "出发日期是哪天？",
    "end_date": "行程最后一天是哪天？",
    "days": "计划玩几天？",
    "budget_total": "预算上限多少元？是否含往返大交通？",
}


@dataclass
class Clarification:
    field: str
    raw: str
    resolved: Any
    confidence: float
    reason: str
    question: str

    @property
    def must_confirm(self) -> bool:
        return self.resolved is None


def detect(text: str) -> List[Clarification]:
    """扫出所有模糊表述；同一条规则只记第一次命中。"""
    out: List[Clarification] = []
    for pattern, field, resolved, conf, reason, question in RULES:
        m = re.search(pattern, text or "")
        if not m:
            continue
        out.append(Clarification(field=field, raw=m.group(0), resolved=resolved,
                                 confidence=conf, reason=reason,
                                 question=question.replace("{raw}", m.group(0))))
    return out


def apply(prefs: Dict[str, Any], items: List[Clarification]) -> Dict[str, Any]:
    """把可量化的澄清结果写进偏好；resolved=None 的只留问题，不改值。"""
    for it in items:
        if it.resolved is None:
            continue
        if it.field == "pace" and not prefs.get("pace"):
            prefs["pace"] = it.resolved
            cur = prefs.get("max_intensity") or 5
            prefs["max_intensity"] = min(cur, 2)
        elif it.field == "max_intensity":
            cur = prefs.get("max_intensity") or 5
            prefs["max_intensity"] = min(cur, it.resolved)
        elif it.field == "earliest_start" and not prefs.get("earliest_start"):
            prefs["earliest_start"] = it.resolved
    return prefs


def questions_for_missing(prefs: Dict[str, Any],
                          asking: Optional[List[str]] = None) -> List[str]:
    """必填字段缺失的追问；asking 里已经在问的字段不重复问。"""
    skip = set(asking or [])
    if "start_date" in skip:            # 日期区间问一次就够
        skip.add("end_date")
    qs = [q for k, q in MISSING_QUESTIONS.items()
          if k not in skip and prefs.get(k) in (None, "", [])]
    if prefs.get("party") is None:
        qs.append("同行人有哪些？（是否带小孩 / 老人，各几位）")
    return qs


def run(text: str, prefs: Optional[Dict[str, Any]] = None,
        use_llm: bool = True) -> Dict[str, Any]:
    """解析 + 澄清一步到位：返回澄清后的偏好、量化记录与待确认问题。"""
    source = "provided"
    if prefs is None:
        from .parser import parse
        res = parse(text, use_llm=use_llm)
        prefs, source = res.prefs, res.source
    items = detect(text)
    apply(prefs, items)
    asking = [it.field for it in items if it.resolved is None]
    questions = list(dict.fromkeys(
        [it.question for it in items] + questions_for_missing(prefs, asking)))
    return {"source": source, "prefs": prefs,
            "clarifications": [asdict(it) for it in items],
            "questions": questions}


def render(result: Dict[str, Any]) -> str:
    """给演示与 Web 入口用的中文摘要。"""
    lines = []
    items = result["clarifications"]
    if items:
        lines.append("识别到模糊表述：")
        for it in items:
            if it["resolved"] is None:
                lines.append(f"  · 「{it['raw']}」→ 无法量化（置信度 {it['confidence']:.2f}）：{it['reason']}")
            else:
                lines.append(f"  · 「{it['raw']}」→ {it['field']} = {it['resolved']}"
                             f"（置信度 {it['confidence']:.2f}）：{it['reason']}")
    else:
        lines.append("未发现模糊表述。")
    if result["questions"]:
        lines.append("\n需要用户确认：")
        for i, q in enumerate(result["questions"], start=1):
            lines.append(f"  {i}. {q}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="M2 模糊指令澄清")
    ap.add_argument("text", nargs="*", help="用户输入")
    ap.add_argument("--offline", action="store_true", help="不调 LLM，只用规则")
    args = ap.parse_args()
    text = " ".join(args.text) or "下个月去洛阳玩三天，别太累，随便逛逛，预算随便"
    print(f"输入：{text}\n")
    result = run(text, use_llm=not args.offline)
    print(render(result))
    print("\n澄清后的偏好 JSON：")
    print(json.dumps(result["prefs"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
