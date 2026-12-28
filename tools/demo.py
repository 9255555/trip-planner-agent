# -*- coding: utf-8 -*-
"""候选清单演示：确认工具层与数据层已打通（M1 验收用）。

    python -m tools.demo --city luoyang
"""
import argparse

from . import db

CITIES = {"luoyang": "洛阳", "nanjing": "南京"}


def show(city_id: str, tag: str = "") -> None:
    db.init_db()
    with db.connect() as conn:
        rows = db.query_pois(conn, city_id, tag=tag or None)
        st = db.stats(conn, city_id)

    if not rows:
        print("没有候选数据，请先执行：python -m tools.fetch_pois --all --offline")
        return

    print(f"{CITIES[city_id]}　候选 {len(rows)} 条（门票缺失 {st['price_missing']} 条）\n")
    head = f"{'编号':<12}{'名称':<18}{'类别':<7}{'时长':<6}{'体力':<5}{'门票':<10}{'开放':<14}{'核验'}"
    print(head)
    print("-" * 96)
    for r in rows:
        price = "未核实" if r["price"] is None else (
            r["price_note"] or "免费") if r["price"] == 0 else f"{r['price']:.0f} 元"
        hours = f"{r['open_time'] or '?'}-{r['close_time'] or '?'}"
        flag = "已核实" if r["verified"] else "待核实"
        print(f"{r['poi_id']:<12}{(r['name'] or '')[:16]:<18}{r['category']:<7}"
              f"{str(r['duration_min'] or '?') + '分':<6}{str(r['intensity'] or '?'):<5}"
              f"{price:<10}{hours:<14}{flag}")

    indoor = [r["name"] for r in rows if "室内" in (r["tags"] or "")]
    print(f"\n室内候选（雨天重规划用）：{'、'.join(indoor) if indoor else '无'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="luoyang", choices=list(CITIES))
    ap.add_argument("--tag", default="", help="按标签过滤：亲子/摄影/室内/美食")
    args = ap.parse_args()
    show(args.city, args.tag)


if __name__ == "__main__":
    main()
