# -*- coding: utf-8 -*-
"""生成人工核录表（data/verify_{city}.csv），供逐条到官网核对门票与开放时间。

    python -m tools.make_verify_sheet --all

已存在的表不会被覆盖，避免冲掉已填内容；需要重建时加 --force。
"""
import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CITIES = {"luoyang": "洛阳", "nanjing": "南京"}
HEADER = ["keyword", "price", "price_note", "open_time", "close_time",
          "closed_days", "source_url", "verified"]


def make(city_id: str, force: bool) -> None:
    path = DATA / f"verify_{city_id}.csv"
    if path.exists() and not force:
        print(f"已存在，跳过：{path.name}")
        return
    cfg = json.loads((DATA / f"keywords_{city_id}.json").read_text(encoding="utf-8"))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for item in cfg["items"]:
            w.writerow([item["keyword"], "", "", "", "", "", "", ""])
    print(f"已生成：{path.name}（{len(cfg['items'])} 行）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", choices=list(CITIES))
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    targets = list(CITIES) if args.all else ([args.city] if args.city else [])
    if not targets:
        ap.error("请指定 --city 或 --all")
    for c in targets:
        make(c, args.force)


if __name__ == "__main__":
    main()
