# -*- coding: utf-8 -*-
"""高德地图工具：POI 检索与驾车路线（唯一允许进入系统的坐标来源）。

密钥从环境变量 AMAP_KEY 读取；未配置时返回明确错误，由上层降级为离线清单。
注意：展示用 URL 一律抹掉 key，避免泄漏到日志与界面。
"""
import json
import os
import time
import urllib.parse
import urllib.request

from . import env
from .models import ToolResult, now_iso

BASE = "https://restapi.amap.com/v3"
MIN_INTERVAL = 0.35                 # 个人 Key 有 QPS 限制，串行节流避免 CUQPS 报错
_last_call = [0.0]


def _throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def _key() -> str:
    return env.get("AMAP_KEY")


def _safe_url(path: str, params: dict) -> str:
    params = dict(params)
    params.pop("key", None)
    return f"{BASE}{path}?" + urllib.parse.urlencode(params)


def _request(path: str, params: dict) -> ToolResult:
    key = _key()
    if not key:
        return ToolResult.fail("未配置 AMAP_KEY，无法检索在线 POI（可改用离线清单）")

    params = dict(params, key=key)
    url = _safe_url(path, params)                       # 展示/记录用 URL 已抹掉 key
    query = urllib.parse.urlencode(params)
    _throttle()
    try:
        with urllib.request.urlopen(f"{BASE}{path}?{query}", timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:                            # 网络异常降级
        return ToolResult.fail(f"高德接口调用失败：{exc}", {"source_url": url})
    if str(data.get("status")) != "1":
        return ToolResult.fail(f"高德返回错误：{data.get('info')}", {"source_url": url})
    return ToolResult.success(data, {"source_url": url, "fetched_at": now_iso()})


def search_poi(keyword: str, city: str, citylimit: bool = True) -> ToolResult:
    """按关键词在城市内检索 POI，取第一条结果。"""
    res = _request("/place/text", {
        "keywords": keyword, "city": city, "citylimit": str(citylimit).lower(),
        "offset": 3, "page": 1, "extensions": "base",
    })
    if not res.ok:
        return res
    pois = res.data.get("pois") or []
    if not pois:
        return ToolResult.fail(f"未检索到「{keyword}」", res.meta)
    top = pois[0]
    loc = (top.get("location") or "").split(",")
    lng = float(loc[0]) if len(loc) == 2 and loc[0] else None
    lat = float(loc[1]) if len(loc) == 2 and loc[1] else None
    return ToolResult.success({
        "name": top.get("name"),
        "address": top.get("address") if isinstance(top.get("address"), str) else None,
        "type": top.get("type"),
        "lat": lat, "lng": lng,
    }, res.meta)


def driving_route(origin: tuple, destination: tuple) -> ToolResult:
    """origin/destination 为 (lng, lat)，返回距离（米）与耗时（分钟）。"""
    res = _request("/direction/driving", {
        "origin": f"{origin[0]:.6f},{origin[1]:.6f}",
        "destination": f"{destination[0]:.6f},{destination[1]:.6f}",
        "extensions": "base",
    })
    if not res.ok:
        return res
    paths = (res.data.get("route") or {}).get("paths") or []
    if not paths:
        return ToolResult.fail("未取到路线", res.meta)
    p = paths[0]
    return ToolResult.success({
        "distance_m": int(float(p.get("distance", 0))),
        "duration_min": max(1, round(int(float(p.get("duration", 0))) / 60)),
    }, res.meta)
