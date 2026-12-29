# -*- coding: utf-8 -*-
"""M6 路线图：调高德静态地图接口，把每天的行程画成一张 PNG。

红线：图上只画「库内坐标 + 真实连线」，不手绘、不编造地点；
没有坐标或没有 Key 时返回空字典，行程单里就不插图，并说明原因。

用法（一般由 scheduler.plan 自动调用）：
    python -m tools.route_map --city luoyang --date 2027-01-15
"""
import argparse
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from . import env

BASE = "https://restapi.amap.com/v3/staticmap"
ROOT = Path(__file__).resolve().parent.parent


def _key() -> str:
    return env.get("AMAP_KEY")


def _points(day_items: List[dict]) -> List[dict]:
    return [i for i in day_items if i.get("lng") and i.get("lat")]


def _zoom(lngs: List[float], lats: List[float]) -> int:
    """按点集跨度选缩放级别（750*400 画布的经验上限），保证点位都在画面内。"""
    span = max(max(lngs) - min(lngs), max(lats) - min(lats))
    for z, cap in ((12, 0.05), (11, 0.09), (10, 0.18), (9, 0.36), (8, 0.70)):
        if span <= cap:
            return z
    return 8


def day_png(day_items: List[dict], out_path: Path, size: str = "750*400",
            zoom: Optional[int] = None) -> bool:
    """画一天：所有点打 marker，按顺序连线。返回是否成功。"""
    key = _key()
    pts = _points(day_items)
    if not key or len(pts) < 2:
        return False
    lngs = [p["lng"] for p in pts]
    lats = [p["lat"] for p in pts]
    center = (sum(lngs) / len(lngs), sum(lats) / len(lats))
    params = [("key", key), ("size", size), ("zoom", str(zoom or _zoom(lngs, lats))),
              ("scale", "2"), ("location", f"{center[0]:.6f},{center[1]:.6f}")]
    # 多个 marker 必须用 | 拼在一个参数里：重复传同名参数时高德只认第一个
    markers = "|".join(f"mid,0x1F6FEB,{i}:{p['lng']:.6f},{p['lat']:.6f}"
                       for i, p in enumerate(pts, start=1) if i <= 9)
    params.append(("markers", markers))
    path = ";".join(f"{p['lng']:.6f},{p['lat']:.6f}" for p in pts)
    params.append(("paths", f"5,0x1F6FEB,0.85,,:{path}"))

    url = f"{BASE}?{urllib.parse.urlencode(params)}"
    time.sleep(0.4)                                  # 与 amap.py 同样的 QPS 节流
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            ctype = resp.headers.get("Content-Type", "")
            data = resp.read()
    except Exception as exc:
        print(f"  [路线图失败] {out_path.name}：{exc}")
        return False
    if "image" not in ctype or len(data) < 1024:      # 接口报错时返回的是 JSON
        print(f"  [路线图失败] {out_path.name}：{data[:160]!r}")
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return True


def make_maps(plan, out_dir: Optional[Path] = None) -> Dict[str, str]:
    """为方案里的每一天生成 PNG，返回 {日期: 文件名}（供行程单插图引用）。"""
    out_dir = out_dir or (ROOT / "export")
    made: Dict[str, str] = {}
    for dp in plan.day_plans:
        if len(_points(dp.items)) < 2:
            continue
        name = f"路线-{plan.city_id}-{dp.date}.png"
        if day_png(dp.items, out_dir / name):
            made[dp.date] = name
    return made


def main() -> None:
    ap = argparse.ArgumentParser(description="生成单日路线图（调试用）")
    ap.add_argument("--city", default="luoyang", help="city_id，如 luoyang / 西安")
    ap.add_argument("--date", required=True)
    args = ap.parse_args()
    from scheduler.plan import build
    from .cities import city_name_for
    plans = build(text=f"{args.date.replace('-', '年', 1)}{city_name_for(args.city)}",
                  offline=True)
    if "plan" not in plans:
        raise SystemExit("排程失败")
    made = make_maps(plans["plan"])
    print(made or "没有生成路线图（缺 Key 或坐标）")


if __name__ == "__main__":
    main()
