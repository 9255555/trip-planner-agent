# -*- coding: utf-8 -*-
"""按需建城：用户说到库里没有的城市时，用高德实时检索现建一份可排程的候选集。

用法：
    python -m tools.city_bootstrap --city 西安
    python -m tools.city_bootstrap --city 天水 --force      # 重建（覆盖同城已有候选）

红线（与两座人工核录城市保持一致）
--------------------------------
1. 只搬运高德返回的事实字段（名称、地址、坐标、营业时间、评分），字段缺失就留空；
2. 门票一律不写。高德对景点不返回票价，接口里的 biz_ext.cost 是餐饮人均消费，
   拿它冒充门票会直接违反"门票不得生成"的约定，所以 price 保持 NULL，
   行程单照旧显示「未核实」；
3. 新数据一律 verified=0，界面上与人工核录的两座城市区分。
"""
import argparse
import re
from typing import Any, Dict, List, Optional, Tuple

from . import amap, db
from .cities import city_id_for, normalize_city_name
from .models import Poi, SourceMeta, now_iso

SIGHT_KEYWORDS = ("景点", "博物馆", "公园", "古镇")
MEAL_KEYWORDS = ("美食",)
PAGES = 2                 # 每个关键词取 2 页（每页 25 条），覆盖市中心为主
SIGHT_LIMIT = 12          # 候选景点上限：够 3–4 天排程，又不至于把池子灌满
MEAL_LIMIT = 4
SAME_SPOT_DEGREE = 0.0025  # 约 250 米内有同名包含关系的点视为同一处（避免"XX公园-东门"）

# 标签启发式：只做"像不像"的判断，不产出任何价格/时长事实
TAG_PATTERNS = (
    ("亲子", r"动物园|植物园|水族馆|海洋|游乐园|科技馆|博物馆|儿童|公园"),
    ("摄影", r"风景名胜|寺|塔|楼|阁|古城|古镇|湖|山|街|桥|广场|夜景"),
    ("美食", r"餐饮|小吃|美食|夜市|茶|咖啡"),
    ("室内", r"博物馆|展览馆|美术馆|科技馆|水族馆|剧院|图书馆|艺术馆"),
    ("低强度", r"公园|广场|书店|咖啡|博物馆|展览馆|游船|步行街"),
)


def _rank(item: Dict[str, Any]) -> float:
    """候选排序分：评分优先，国家级景点与博物馆略加权，有营业时间的优先。"""
    try:
        score = float(item.get("rating") or 4.0)
    except (TypeError, ValueError):
        score = 4.0
    typecode = item.get("typecode") or ""
    if typecode.startswith("1102"):
        score += 0.3
    if "博物馆" in (item.get("type") or ""):
        score += 0.2
    if item.get("open_time"):
        score += 0.1
    return score


def category_of(type_str: Optional[str]) -> Optional[str]:
    """高德 type 形如「风景名胜;风景名胜;国家级景点」「餐饮服务;中餐厅;火锅店」。"""
    t = type_str or ""
    if t.startswith("餐饮服务"):
        return "餐饮"
    if t.startswith("风景名胜"):
        return "景点"
    if any(k in t for k in ("博物馆", "展览馆", "美术馆", "科技馆", "水族馆", "动物园", "游乐园")):
        return "景点"
    if "公园" in t or "城市广场" in t:
        return "景点"
    if "步行街" in t or "特色商业街" in t:
        return "景点"
    return None


def tags_of(name: str, type_str: str, category: str) -> List[str]:
    text = f"{name}{type_str}"
    if category == "餐饮":
        return ["美食"]
    tags = [tag for tag, pattern in TAG_PATTERNS if re.search(pattern, text)]
    return tags[:3]


def duration_of(name: str, type_str: str, category: str) -> Tuple[int, int]:
    """(建议时长, 体力强度)：按类型给区间中位数，属排程假设，不是官方数据。"""
    t, n = type_str or "", name or ""
    if category == "餐饮":
        return 60, 1
    if any(k in n for k in ("山", "峡", "长城", "索道")):
        return 210, 4
    if any(k in t for k in ("动物园", "游乐园", "水族馆")):
        return 180, 3
    if any(k in n for k in ("陵", "宫", "城墙", "古镇", "古城")):
        return 150, 2
    if any(k in t or k in n for k in ("博物馆", "博物院", "展览馆", "美术馆", "科技馆")):
        return 150, 1
    if "公园" in t or "广场" in t:
        return 90, 2
    return 90, 2


def parse_hours(raw: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """营业时间 → (开, 关)。

    「24小时营业」视为全天；跨零点（如火锅店 09:00-07:00）或格式认不出时不硬解，
    留空即表示"开放时间未核实"，由排程器按到达即可入内处理。
    """
    t = (raw or "").strip()
    if not t:
        return None, None
    if "24小时" in t:
        return "00:00", "23:59"
    m = re.search(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", t)
    if not m:
        return None, None
    o, c = m.group(1), m.group(2)
    return (o, c) if c > o else (None, None)


def _search(keyword: str, city: str,
            notes: List[str]) -> Tuple[List[Dict[str, Any]], str]:
    """翻页取一个关键词的结果；接口报错（缺 Key / 网络异常）时提前返回错误原因。"""
    out: List[Dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        res = amap.search_pois(keyword, city, page=page)
        if not res.ok:
            notes.append(f"关键词「{keyword}」第 {page} 页检索失败：{res.error}")
            return out, res.error or "接口调用失败"
        got = res.data["pois"]
        out.extend(got)
        if len(got) < 25 or len(out) >= int(res.data.get("count") or 0):
            break
    return out, ""


def _brand(name: str) -> str:
    return re.sub(r"[（(].*?[)）]", "", name or "").strip()


def _same_spot(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """同一处景点常被拆成多个条目（「西安城墙」/「西安城墙·碑林历史文化景区」）。"""
    dlat = abs(a["lat"] - b["lat"])
    dlng = abs(a["lng"] - b["lng"])
    na, nb = a["name"], b["name"]
    if len(na) >= 4 and len(nb) >= 4 and (na.startswith(nb) or nb.startswith(na)):
        return True                         # 「西安城墙」⊂「西安城墙·碑林历史文化景区」
    if na in nb or nb in na:
        return dlat < 0.01 and dlng < 0.01
    return dlat < SAME_SPOT_DEGREE and dlng < SAME_SPOT_DEGREE and na[:4] == nb[:4]


def _pick(items: List[Dict[str, Any]], limit: int, category: str) -> List[Dict[str, Any]]:
    """按分数从高到低取，跳过重名、同一处景点的不同门与同品牌连锁店。"""
    kept: List[Dict[str, Any]] = []
    for item in sorted(items, key=_rank, reverse=True):
        if len(kept) >= limit:
            break
        if not item.get("name") or category_of(item.get("type")) != category:
            continue
        key = _brand(item["name"]) if category == "餐饮" else item["name"]
        if any((_brand(k["name"]) if category == "餐饮" else k["name"]) == key
               or _same_spot(k, item) for k in kept):
            continue
        kept.append(item)
    return kept


def _build_poi(city_id: str, item: Dict[str, Any], idx: int, url: str,
               fetched_at: str) -> Poi:
    category = category_of(item.get("type")) or "景点"
    open_t, close_t = parse_hours(item.get("open_time"))
    duration, intensity = duration_of(item["name"], item.get("type") or "", category)
    return Poi(
        poi_id=f"{city_id}-{idx:02d}", city_id=city_id, name=item["name"],
        category=category,
        tags=",".join(tags_of(item["name"], item.get("type") or "", category)),
        address=item.get("address"), lat=item["lat"], lng=item["lng"],
        open_time=open_t, close_time=close_t, duration_min=duration,
        intensity=intensity, price=None,        # 门票不生成，见模块说明
        meta=SourceMeta(source_url=url, fetched_at=fetched_at, verified=0),
    )


def bootstrap(city_name: str, city_id: Optional[str] = None, force: bool = False,
              progress: Optional[List[str]] = None) -> Dict[str, Any]:
    """为一座城市建候选库。返回 {ok, city, city_id, sights, meals, notes...}。

    progress 传入列表时按步骤追加人话进度，供 Web 端在对话里播报。
    已建过的城市默认直接返回（不覆盖人工核录数据），force=True 才重建。
    """
    notes: List[str] = progress if progress is not None else []
    name = normalize_city_name(city_name)
    if not name:
        return {"ok": False, "error": "没识别到城市名，请说「去XX玩几天」这样的句子"}

    cid = city_id or city_id_for(name)
    db.init_db()
    conn = db.connect()
    try:
        exist = conn.execute("SELECT COUNT(*) AS c FROM poi WHERE city_id = ?",
                             (cid,)).fetchone()["c"]
        if exist and not force:
            return {"ok": True, "skipped": True, "city": name, "city_id": cid,
                    "sights": 0, "meals": 0, "exist": exist, "notes": notes}

        notes.append(f"库里没有「{name}」，开始用高德检索景点与餐厅…")
        sights_raw: List[Dict[str, Any]] = []
        meals_raw: List[Dict[str, Any]] = []
        errors: List[str] = []
        calls = 0
        for kw in SIGHT_KEYWORDS + MEAL_KEYWORDS:
            got, err = _search(kw, name, notes)
            calls += 1
            if err:
                errors.append(err)
            (meals_raw if kw in MEAL_KEYWORDS else sights_raw).extend(got)

        if not sights_raw and not meals_raw:
            reason = errors[0] if len(errors) == calls else \
                f"高德没有检索到「{name}」的景点，可能是地名写错或数据缺失"
            return {"ok": False, "city": name, "city_id": cid, "notes": notes,
                    "error": reason}

        sights = _pick(sights_raw, SIGHT_LIMIT, "景点")
        meals = _pick(meals_raw, MEAL_LIMIT, "餐饮")
        if not sights:
            return {"ok": False, "city": name, "city_id": cid, "notes": notes,
                    "error": f"「{name}」只检索到餐饮，没有可排程的景点"}

        url = amap._safe_url("/place/text", {"keywords": "景点", "city": name})
        fetched_at = now_iso()
        db.upsert_city(conn, cid, name, source_url=url)
        rows = sights + meals
        for i, item in enumerate(rows, start=1):
            poi = _build_poi(cid, item, i, url, fetched_at)
            db.upsert_poi(conn, poi)
            db.log_fetch(conn, "poi", poi.poi_id, url, "ok",
                         f"高德建城：{poi.name}｜type={item.get('type')}")
        db.log_fetch(conn, "city", cid, url, "ok",
                     f"{name}：景点 {len(sights)} 条 / 餐饮 {len(meals)} 条（门票与核录状态为未核实）")
        conn.commit()
        notes.append(f"已建库：{name} 景点 {len(sights)} 条 + 餐饮 {len(meals)} 条"
                     f"（来源：高德，门票未核实）")
        return {"ok": True, "city": name, "city_id": cid, "sights": len(sights),
                "meals": len(meals), "source_url": url, "fetched_at": fetched_at,
                "names": [item["name"] for item in rows], "notes": notes}
    finally:
        conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="按需建城：用高德为任意城市建候选库")
    ap.add_argument("--city", required=True, help="城市名，如 西安 / 天水")
    ap.add_argument("--force", action="store_true", help="覆盖该城已有候选")
    args = ap.parse_args()
    out = bootstrap(args.city, force=args.force, progress=[])
    for line in out.get("notes") or []:
        print("  " + line)
    if out["ok"]:
        print(f"\n{out['city']}（city_id={out['city_id']}）：景点 {out['sights']} 条，"
              f"餐饮 {out['meals']} 条")
        if out.get("names"):
            print("候选：" + "、".join(out["names"]))
    else:
        print("建城失败：" + str(out.get("error")))


if __name__ == "__main__":
    main()
