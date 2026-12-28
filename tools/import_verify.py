# -*- coding: utf-8 -*-
"""人工核录表导入：把官网核对过的门票/开放时间写回数据库。

流程：
    1. 打开 data/verify_{city}.csv，逐行到 source_url 对应的官网/官方购票页核对；
    2. 填写 price（元）、open_time、close_time、closed_days、source_url；
    3. 确认无误后 verified 填 1；
    4. 执行 python -m tools.import_verify --city luoyang

未填写（空）的字段不会覆盖库中已有值；price 填 0 表示免费，填 FREE 同义。
"""
import argparse
import csv
from pathlib import Path

from . import db
from .models import now_iso

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def parse_price(raw: str):
    raw = (raw or "").strip()
    if raw == "":
        return None
    if raw.upper() in {"FREE", "免费", "0"}:
        return 0.0
    return float(raw)


def run(city_id: str) -> None:
    path = DATA / f"verify_{city_id}.csv"
    if not path.exists():
        raise SystemExit(f"找不到核录表：{path}")
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    db.init_db()
    updated = 0
    with db.connect() as conn:
        for r in rows:
            keyword = (r.get("keyword") or "").strip()
            if not keyword:
                continue
            price = parse_price(r.get("price", ""))
            verified = 1 if (r.get("verified") or "").strip() in {"1", "是", "y"} else 0
            cur = conn.execute(
                """UPDATE poi SET
                     price = COALESCE(?, price),
                     price_note = COALESCE(NULLIF(?,''), price_note),
                     open_time = COALESCE(NULLIF(?,''), open_time),
                     close_time = COALESCE(NULLIF(?,''), close_time),
                     closed_days = COALESCE(NULLIF(?,''), closed_days),
                     source_url = COALESCE(NULLIF(?,''), source_url),
                     fetched_at = ?,
                     verified = MAX(?, verified)
                   WHERE city_id = ? AND name LIKE ?""",
                (price, r.get("price_note", ""), r.get("open_time", ""), r.get("close_time", ""),
                 r.get("closed_days", ""), r.get("source_url", ""), now_iso(), verified,
                 city_id, f"%{keyword}%"),
            )
            if cur.rowcount:
                updated += 1
            else:
                print(f"  [未匹配] {keyword}")
        conn.commit()
        st = db.stats(conn)
    print(f"核录 {updated} 条；库内共 {st['total']} 条，已核实 {st['verified']} 条，门票待核 {st['price_missing']} 条")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", required=True, choices=["luoyang", "nanjing"])
    run(ap.parse_args().city)


if __name__ == "__main__":
    main()
