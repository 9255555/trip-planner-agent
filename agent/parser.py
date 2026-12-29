# -*- coding: utf-8 -*-
"""M2 偏好解析：自然语言 → 结构化偏好 JSON（含 Schema 校验、缺失与模糊标注）。

三条硬规则（对应报告「不确定性推理」与「真实性红线」）：
1. 只抽取、不生成事实：偏好 JSON 里不出现价格 / 营业时间 / 距离，这些只能由 tools 层
   带 source_url 提供；模型若输出这类字段，直接丢弃并记入 errors。
2. 抽不到就置 null 并写进 missing，不用「常见默认值」冒充用户意图。
3. 日期、天数、预算这类能在原文里定位的字段以规则结果为准：LLM 可能改写日期或算错天数。

双层解析：LLM 负责语义（"带小孩"→亲子），规则负责对齐原文（日期 / 预算 / 专名）。
规则结果同样要过一遍 Schema 校验，避免规则层绕过校验。

用法：
    python -m agent.parser                      # 演示输入（2027-01-15~17 洛阳 3 天）
    python -m agent.parser "洛阳3天，预算2000，带小孩" --offline
"""
import argparse
import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tools.cities import CITY_ALIASES, city_id_for, city_name_for, normalize_city_name

ROOT = Path(__file__).resolve().parent.parent
PROMPT_PATH = ROOT / "agent" / "prompts" / "extract_prefs.txt"
DATA = ROOT / "data"

DEMO_TEXT = "2027年1月15-17日去洛阳玩3天，预算2000，带小孩，别太累"

# 偏好标签白名单：与 data/keywords_*.json 的 tags 取值保持一致
TAG_WHITELIST = ("亲子", "摄影", "美食", "室内", "低强度")
PACE_ENUM = ("relaxed", "normal", "packed")
REQUIRED_FIELDS = ("city", "start_date", "end_date", "days")

# 事实型字段：出现在偏好 JSON 里说明模型越界了（价格/营业时间只能来自 tools 层）
FORBIDDEN_KEYS = ("price", "ticket_price", "tickets", "ticket", "open_time",
                  "close_time", "closed_days", "distance", "distance_km",
                  "rating", "popularity", "weather")

# 城市名候选的排除词：这些词跟在"去/在"后面但不是城市
_CITY_STOP = {
    "我们", "你们", "他们", "自己", "朋友", "家人", "公司", "同事",
    "明天", "后天", "下周", "周末", "春节", "元旦", "寒假", "暑假", "清明", "国庆",
    "当地", "附近", "周边", "国内", "国外", "外地", "郊区", "那边", "这边",
    "景区", "山里", "海边", "预算", "行程", "酒店", "机场", "高铁", "车站",
}
# 「去西安玩」「在成都吃」：去/到/在 之后、动词或标点之前的那段
_CITY_LEAD = re.compile(
    r"(?:去|到|在)\s*([\u4e00-\u9fa5]{2,6}?)(?=市|玩|旅游|旅行|自由行|出差|逛|转转|"
    r"看看|待|呆|吃|住|，|,|。|\s|$)")
_CITY_CITY = re.compile(r"([\u4e00-\u9fa5]{2,6})市")
_CITY_BARE = re.compile(r"^([\u4e00-\u9fa5]{2,6}?)(?:玩|旅游|自由行|\s*[\d一二两三四五六七八九十]+\s*[天日])")


def _extract_city(text: str) -> Optional[str]:
    """从原文里定位城市名（不靠城市白名单，任意城市都能识别）。"""
    for pattern in (_CITY_LEAD, _CITY_CITY, _CITY_BARE):
        m = pattern.search(text or "")
        if not m:
            continue
        name = normalize_city_name(m.group(1))
        if len(name) >= 2 and name not in _CITY_STOP:
            return name
    return None

# ---------------------------------------------------------------- 规则抽取用正则
_DATE_RANGE = re.compile(
    r"(?P<y>\d{4})\s*[年\-/.]\s*(?P<m>\d{1,2})\s*[月\-/.]\s*(?P<d>\d{1,2})\s*[日号]?"
    r"\s*(?:-|~|—|–|至|到|和)\s*"
    r"(?:(?P<y2>\d{4})\s*[年\-/.]\s*)?(?:(?P<m2>\d{1,2})\s*[月\-/.]\s*)?"
    r"(?P<d2>\d{1,2})\s*[日号]?")
_DATE_ONE = re.compile(r"(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})")
_DAYS = re.compile(r"([0-9]+|[一二两三四五六七八九十]+)\s*天")
_BUDGET_A = re.compile(r"(?:预算|总预算|花费|人均)[^\d]{0,4}(\d+(?:\.\d+)?)\s*(万|千|[kK])?")
_BUDGET_B = re.compile(r"(\d+(?:\.\d+)?)\s*(万|千|[kK])?\s*元?\s*(?:的)?(?:预算|以内|左右)")
_CHILD_CNT = re.compile(r"([0-9]+|[一两二三四五六七八九十]+)\s*(?:个|名)?\s*(?:小孩|孩子|儿童|娃|宝宝)")
_ELDER_CNT = re.compile(r"([0-9]+|[一两二三四五六七八九十]+)\s*(?:个|名)?\s*(?:老人|长辈|老人)")

_TAG_HINTS = {
    "亲子": r"亲子|小孩|孩子|儿童|娃|宝宝|带娃",
    "摄影": r"摄影|拍照|出片|拍大片|相机|照片",
    "美食": r"美食|好吃|小吃|水席|夜市|吃|美食街",
    "室内": r"室内|下雨|雨天|怕晒|怕下雨|不进山",
    "低强度": r"低强度|别太累|不要太累|不想太累|轻松|悠闲|休闲|腿脚不便",
}

_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


# ==================================================================== 基础工具
def load_env(path: Path = ROOT / ".env") -> Dict[str, str]:
    """不依赖 python-dotenv：按 KEY=VALUE 解析 .env，环境变量优先。"""
    cfg: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        if os.getenv(k):
            cfg[k] = os.getenv(k)
    return cfg


def call_llm(system_prompt: str, user_text: str, cfg: Dict[str, str],
             timeout: int = 60) -> str:
    """OpenAI 兼容接口，只用标准库 urllib，不装第三方依赖。"""
    api_key = cfg.get("LLM_API_KEY", "")
    if not api_key:
        raise RuntimeError("缺少 LLM_API_KEY（写在 .env 里）")
    base = (cfg.get("LLM_BASE_URL") or "https://api.siliconflow.cn/v1").rstrip("/")
    body = {
        "model": cfg.get("LLM_MODEL") or "Qwen/Qwen2.5-7B-Instruct",
        "temperature": 0,                     # 抽取任务不需要创造性
        "messages": [{"role": "system", "content": system_prompt},
                     {"role": "user", "content": user_text}],
    }
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["choices"][0]["message"]["content"]


def extract_json(text: str) -> Dict[str, Any]:
    """从模型输出里截出 JSON 对象（容忍 ```json 代码块与前后废话）。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```\s*$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型输出中没有 JSON 对象")
    obj = json.loads(t[start:end + 1])
    if not isinstance(obj, dict):
        raise ValueError("模型输出的 JSON 不是对象")
    return obj


def _clean_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _as_int(v: Any, lo: Optional[int] = None, hi: Optional[int] = None) -> Optional[int]:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    if lo is not None and n < lo:
        return None
    if hi is not None and n > hi:
        return None
    return n


def _as_iso_date(v: Any) -> Optional[str]:
    s = _clean_str(v)
    if not s:
        return None
    m = re.match(r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _cn_num(s: str) -> Optional[int]:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + _CN_NUM.get(s[1], 0)
    if len(s) == 2 and s.endswith("十"):
        return _CN_NUM.get(s[0], 0) * 10
    return _CN_NUM.get(s)


def empty_prefs() -> Dict[str, Any]:
    return {
        "city": None, "city_id": None, "origin": None,
        "start_date": None, "end_date": None, "days": None,
        "budget_total": None, "party": None,
        "preferences": [], "avoid": [], "must_visit": [],
        "pace": None, "max_intensity": None, "transport": None,
        "missing": [], "ambiguous": [], "notes": "",
    }


# ================================================================== 规则抽取层
def _poi_names(city_id: Optional[str]) -> List[str]:
    """必去/避雷的匹配锚点：人工核录城市读关键词清单，自动建城的城市读库里的景点名。"""
    if not city_id:
        return []
    path = DATA / f"keywords_{city_id}.json"
    if path.exists():
        cfg = json.loads(path.read_text(encoding="utf-8"))
        return [it["keyword"] for it in cfg.get("items", [])]
    try:
        from tools import db
        if not Path(db.DB_PATH).exists():
            return []
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT name FROM poi WHERE city_id = ? AND category = '景点'",
                (city_id,)).fetchall()
            return [r["name"] for r in rows]
        finally:
            conn.close()
    except Exception:
        return []


def parse_by_rules(text: str) -> Dict[str, Any]:
    """纯规则抽取：只在原文里定位，不推断用户没说的话。"""
    t = text or ""
    p = empty_prefs()

    for name, cid in CITY_ALIASES.items():
        if name in t:
            p["city"], p["city_id"] = name, cid
            break
    if not p["city"]:                      # 白名单外的新城市：按句式定位，不靠词表
        name = _extract_city(t)
        if name:
            p["city"], p["city_id"] = name, city_id_for(name)

    m = _DATE_RANGE.search(t)
    if m:
        y, mo, d = int(m.group("y")), int(m.group("m")), int(m.group("d"))
        y2 = int(m.group("y2") or y)
        m2 = int(m.group("m2") or mo)
        p["start_date"] = _as_iso_date(f"{y}-{mo}-{d}")
        p["end_date"] = _as_iso_date(f"{y2}-{m2}-{int(m.group('d2'))}")
    if not p["start_date"]:
        m1 = _DATE_ONE.search(t)
        if m1:
            p["start_date"] = _as_iso_date("-".join(m1.groups()))

    m = _DAYS.search(t)
    if m:
        p["days"] = _cn_num(m.group(1))
    if p["start_date"] and p["end_date"] and not p["days"]:
        p["days"] = (date.fromisoformat(p["end_date"])
                     - date.fromisoformat(p["start_date"])).days + 1
    elif p["start_date"] and p["days"] and not p["end_date"]:
        p["end_date"] = (date.fromisoformat(p["start_date"])
                         + timedelta(days=p["days"] - 1)).isoformat()

    m = _BUDGET_A.search(t) or _BUDGET_B.search(t)
    if m:
        mult = {"万": 10000, "千": 1000, "k": 1000, "K": 1000}.get(m.group(2) or "", 1)
        p["budget_total"] = float(m.group(1)) * mult

    for tag, pattern in _TAG_HINTS.items():
        if re.search(pattern, t):
            p["preferences"].append(tag)

    kids = _CHILD_CNT.search(t)
    elders = _ELDER_CNT.search(t)
    has_kid = kids or re.search(r"亲子|小孩|孩子|儿童|带娃|宝宝", t)
    has_elder = elders or re.search(r"老人|长辈|父母|爸妈", t)
    if has_kid or has_elder:
        p["party"] = {
            "adults": None,
            "children": [None] * ((_cn_num(kids.group(1)) if kids else 1) or 1) if has_kid else [],
            "elders": _cn_num(elders.group(1)) if elders else None,
        }
        if has_elder and not elders:
            p["ambiguous"].append({"field": "party.elders", "raw": "带老人（人数未说明）",
                                   "guess": None})

    for name in _poi_names(p["city_id"]):
        if re.search(rf"(?:不要|不想|不去|别去|避开|排除)[^,;。]{{0,6}}{re.escape(name)}", t):
            p["avoid"].append(name)
        elif name in t:
            p["must_visit"].append(name)

    return p


# ================================================================ Schema 校验层
def _norm_party(raw: Any, ambig: List[dict]) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    adults = _as_int(raw.get("adults"), 0, 20)
    elders = _as_int(raw.get("elders"), 0, 10)
    kids = raw.get("children")
    children: List[Optional[int]] = []
    if isinstance(kids, int) and not isinstance(kids, bool):
        children = [kids]
    elif isinstance(kids, list):
        for c in kids:
            if isinstance(c, dict):
                c = c.get("age")
            children.append(_as_int(c, 0, 18))
    elif kids is not None:
        ambig.append({"field": "party.children", "raw": str(kids), "guess": None})
    if adults is None and elders is None and not children:
        return None
    if any(c is None for c in children):
        ambig.append({"field": "party.children", "raw": "带小孩（数量/年龄未说明）",
                      "guess": None})
    return {"adults": adults, "children": children, "elders": elders}


def validate(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[dict]]:
    """把模型/规则输出对齐到固定 Schema。非法值丢弃并记录原因，不做「修补后照用」。"""
    errors: List[str] = []
    ambig: List[dict] = []
    p = empty_prefs()
    if not isinstance(raw, dict):
        return p, ["输出不是 JSON 对象"], ambig

    for k in list(raw):
        if k in FORBIDDEN_KEYS:
            errors.append(f"拒绝字段 {k}：价格/营业时间/距离只能由 tools 层带 source_url 提供")
            raw.pop(k)

    p["city"] = normalize_city_name(_clean_str(raw.get("city")) or "")
    p["city_id"] = _clean_str(raw.get("city_id"))
    if p["city"] and not p["city_id"]:
        p["city_id"] = city_id_for(p["city"])
    if not p["city"] and p["city_id"]:
        p["city"] = city_name_for(p["city_id"])
    if not p["city"]:
        p["city"] = None
    if p["city_id"] and p["city"]:
        # 城市不限名单：city_id 只做库内主键，缺数据时由 tools.city_bootstrap 现建
        p["city_id"] = city_id_for(p["city"]) or p["city_id"]
    p["origin"] = _clean_str(raw.get("origin"))
    p["start_date"] = _as_iso_date(raw.get("start_date"))
    p["end_date"] = _as_iso_date(raw.get("end_date"))
    days = _as_int(raw.get("days"), 1, 30)
    if raw.get("days") is not None and days is None:
        errors.append(f"days={raw.get('days')!r} 不是 1-30 的整数，已置 null")
    p["days"] = days

    if p["start_date"] and p["end_date"]:
        span = (date.fromisoformat(p["end_date"])
                - date.fromisoformat(p["start_date"])).days + 1
        if span < 1:
            errors.append("end_date 早于 start_date，已忽略 end_date")
            p["end_date"] = None
        elif p["days"] is None:
            p["days"] = span
        elif p["days"] != span:
            errors.append(f"days={p['days']} 与日期区间（{span} 天）不一致，按日期区间修正")
            p["days"] = span
    elif p["start_date"] and p["days"]:
        p["end_date"] = (date.fromisoformat(p["start_date"])
                         + timedelta(days=p["days"] - 1)).isoformat()
    elif p["end_date"] and p["days"]:
        p["start_date"] = (date.fromisoformat(p["end_date"])
                           - timedelta(days=p["days"] - 1)).isoformat()

    budget = raw.get("budget_total")
    if budget is not None:
        try:
            budget = float(str(budget).replace(",", "").rstrip("元块"))
        except ValueError:
            errors.append(f"budget_total={budget!r} 不是数字，已置 null")
            budget = None
    if budget is not None and budget <= 0:
        ambig.append({"field": "budget_total", "raw": f"{budget:g} 元", "guess": None})
        budget = None
    if budget is not None and budget > 1_000_000:
        errors.append("budget_total 超过 100 万，疑似单位错误，已置 null")
        budget = None
    p["budget_total"] = budget

    p["party"] = _norm_party(raw.get("party"), ambig)

    prefs = raw.get("preferences") or []
    if isinstance(prefs, str):
        prefs = [x for x in re.split(r"[,，、/]", prefs) if x.strip()]
    if not isinstance(prefs, list):
        errors.append("preferences 不是列表，已置空")
        prefs = []
    for tag in prefs:
        tag = _clean_str(tag)
        if not tag:
            continue
        if tag in TAG_WHITELIST:
            if tag not in p["preferences"]:
                p["preferences"].append(tag)
        else:
            ambig.append({"field": "preferences", "raw": tag, "guess": None})

    for key in ("avoid", "must_visit"):
        vals = raw.get(key) or []
        if isinstance(vals, str):
            vals = [vals]
        if isinstance(vals, list):
            p[key] = [x for x in (_clean_str(v) for v in vals) if x]

    pace = _clean_str(raw.get("pace"))
    if pace in PACE_ENUM:
        p["pace"] = pace
    elif pace:
        ambig.append({"field": "pace", "raw": pace, "guess": None})

    p["max_intensity"] = _as_int(raw.get("max_intensity"), 1, 5)
    p["transport"] = _clean_str(raw.get("transport"))
    p["notes"] = _clean_str(raw.get("notes")) or ""

    if isinstance(raw.get("ambiguous"), list):
        for a in raw["ambiguous"]:
            if isinstance(a, dict) and _clean_str(a.get("field")):
                ambig.append({"field": _clean_str(a.get("field")),
                              "raw": _clean_str(a.get("raw")) or "",
                              "guess": _clean_str(a.get("guess"))})

    p["missing"] = [k for k in REQUIRED_FIELDS if p.get(k) in (None, "", [])]
    return p, errors, _dedupe_ambig(ambig)


def _dedupe_ambig(items: List[dict]) -> List[dict]:
    """同一字段只留一条：一个字段对应一个确认问题，重复会干扰澄清环节。"""
    seen, out = set(), []
    for it in items:
        key = (it.get("field"), it.get("guess"))
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


# ============================================================== 规则 + LLM 对齐
def reconcile(prefs: Dict[str, Any], rules: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """原文可定位的字段以规则为准；列表型字段取并集（原文提到的必去/避雷不能丢）。"""
    notes: List[str] = []
    for key in ("city", "city_id", "start_date", "end_date", "days", "budget_total"):
        rv = rules.get(key)
        if rv in (None, ""):
            continue
        cur = prefs.get(key)
        if cur is None:
            prefs[key] = rv
            notes.append(f"{key} 由规则补全：{rv}")
        elif isinstance(rv, float) and isinstance(cur, (int, float)):
            if abs(float(cur) - rv) > 1e-6:
                notes.append(f"{key} 冲突：模型={cur} / 原文={rv}，以原文为准")
                prefs[key] = rv
        elif cur != rv:
            notes.append(f"{key} 冲突：模型={cur} / 原文={rv}，以原文为准")
            prefs[key] = rv
    for key in ("preferences", "avoid", "must_visit"):
        merged = list(dict.fromkeys((prefs.get(key) or []) + (rules.get(key) or [])))
        if merged != (prefs.get(key) or []):
            notes.append(f"{key} 合并原文命中项：{merged}")
        prefs[key] = merged
    if prefs.get("party") is None and rules.get("party"):
        prefs["party"] = rules["party"]
        notes.append("party 由规则补全")
    return prefs, notes


@dataclass
class ParseResult:
    prefs: Dict[str, Any]
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    source: str = "rule"
    raw_output: str = ""

    @property
    def ready(self) -> bool:
        """必填字段齐了才算可排程。"""
        return not self.prefs.get("missing")

    def to_dict(self) -> Dict[str, Any]:
        return {"source": self.source, "ready": self.ready,
                "prefs": self.prefs, "errors": self.errors, "notes": self.notes}


def parse(text: str, use_llm: bool = True,
          cfg: Optional[Dict[str, str]] = None) -> ParseResult:
    """主入口：规则抽取 →（可选）LLM 抽取 → Schema 校验 → 与原文对齐。"""
    rules = parse_by_rules(text)

    if not use_llm:
        prefs, errors, ambig = validate(rules)
        prefs["ambiguous"] = ambig
        return ParseResult(prefs, errors, ["离线模式：只用规则解析，未调用 LLM"], "rule")

    cfg = cfg or load_env()
    try:
        raw_text = call_llm(PROMPT_PATH.read_text(encoding="utf-8"), text, cfg)
        raw = extract_json(raw_text)
    except Exception as exc:                       # 网络/额度/格式任一失败都退回规则
        prefs, errors, ambig = validate(rules)
        prefs["ambiguous"] = ambig
        return ParseResult(prefs, errors + [f"LLM 调用失败：{exc}"],
                           ["已回退到规则解析"], "rule(fallback)")

    prefs, errors, ambig = validate(raw)
    prefs, notes = reconcile(prefs, rules)
    prefs["ambiguous"] = _dedupe_ambig(ambig)
    prefs["missing"] = [k for k in REQUIRED_FIELDS if prefs.get(k) in (None, "", [])]
    return ParseResult(prefs, errors, notes, "llm", raw_text)


def main() -> None:
    ap = argparse.ArgumentParser(description="M2 偏好解析：自然语言 → 结构化偏好 JSON")
    ap.add_argument("text", nargs="*", help="用户输入；缺省用演示文本")
    ap.add_argument("--offline", action="store_true", help="不调 LLM，只用规则解析")
    ap.add_argument("--demo", action="store_true", help="使用固定演示输入")
    args = ap.parse_args()

    text = DEMO_TEXT if (args.demo or not args.text) else " ".join(args.text)
    print(f"输入：{text}\n")
    res = parse(text, use_llm=not args.offline)
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
