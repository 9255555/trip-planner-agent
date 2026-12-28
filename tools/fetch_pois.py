# -*- coding: utf-8 -*-
"""采集入口：把关键词清单落成 POI 记录。

用法：
    python -m tools.fetch_pois --city luoyang            # 走高德接口（需 AMAP_KEY）
    python -m tools.fetch_pois --city luoyang --offline  # 只用关键词建骨架（无坐标）
    python -m tools.fetch_pois --all --offline

设计：关键词清单只提供"检索意图"（名称、类别、标签、估算时长/体力），
坐标与地址必须由接口回填；门票与开放时间由人工核录表写入，脚本不生成。
"""
import argparse
import json
import time
from pathlib import Path

from . import db
from .models import Poi, SourceMeta, now_iso

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CITIES = {"luoyang": "洛阳", "nanjing": "南京"}


def load_keywords(city_id: str) -> dict:
    path = DATA / f"keywords_{city_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def build_poi(city_id: str, item: dict, idx: int, online: bool, conn=None) -> Poi:
    name = item["keyword"]
    poi_id = f"{city_id}-{idx:02d}"
    meta = SourceMeta(source_url="", fetched_at=now_iso(), verified=0)
    poi = Poi(
        poi_id=poi_id, city_id=city_id, name=name,
        category=item.get("category", "景点"),
        tags=",".join(item.get("tags", [])),
        duration_min=item.get("duration_min"),
        intensity=item.get("intensity"),
        price=None,                      # 门票一律留空，等人工核录
        meta=meta,
    )
    if not online:
        return poi

    from . import amap
    res = amap.search_poi(name, CITIES[city_id])
    time.sleep(0.6)                      # 个人 Key 有 QPS 限制，串行节流
    if not res.ok:
        print(f"  [跳过] {name}：{res.error}")
        db.log_fetch(conn, "poi", poi_id, "", "error", res.error)
        return poi

    d = res.data
    # 名称保持关键词不变：name 是核录数据（verify_*.csv）的匹配锚点，
    # 让高德名称覆盖它会导致核录表对不上、餐饮被写成"博物馆"这类错误。
    # 坐标来源只写进 fetch_log，不占用 poi.source_url——那个字段留给核录的门票/开放时间来源。
    poi.address = d.get("address")
    poi.lat, poi.lng = d.get("lat"), d.get("lng")
    amap_name = d.get("name") or name
    note = "" if amap_name == name else f"高德名称：{amap_name}"
    db.log_fetch(conn, "poi", poi_id, poi.meta.source_url, "ok", note)
    if note:
        print(f"  [名称差异] {name} ↔ {amap_name}（保留关键词名，写日志）")
    return poi


def run(city_id: str, offline: bool) -> None:
    cfg = load_keywords(city_id)
    db.init_db()
    with db.connect() as conn:
        db.upsert_city(conn, city_id, cfg["city"])
        for i, item in enumerate(cfg["items"], start=1):
            poi = build_poi(city_id, item, i, online=not offline, conn=conn)
            db.upsert_poi(conn, poi)
            flag = "离线骨架" if offline else ("已回填坐标" if poi.lat else "仅名称")
            print(f"  {poi.poi_id}  {poi.name:<14} {poi.category:<6} {flag}")
        conn.commit()
        st = db.stats(conn)
    print(f"\n库内共 {st['total']} 条，已核实 {st['verified']} 条，门票待核 {st['price_missing']} 条")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", choices=list(CITIES), help="城市标识")
    ap.add_argument("--all", action="store_true", help="采集全部城市")
    ap.add_argument("--offline", action="store_true", help="不调用接口，只建关键词骨架")
    args = ap.parse_args()

    targets = list(CITIES) if args.all else ([args.city] if args.city else [])
    if not targets:
        ap.error("请指定 --city 或 --all")
    for c in targets:
        print(f"== {CITIES[c]} ==")
        run(c, args.offline)


if __name__ == "__main__":
    main()
