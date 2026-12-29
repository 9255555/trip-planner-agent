# -*- coding: utf-8 -*-
"""城市名 → city_id 的唯一映射。

人工核录的两座城市保留英文 id（luoyang / nanjing），其余城市直接用中文名做 id：
SQLite 主键是 TEXT，中文做主键不会出问题，也省得为每座城市维护拼音表。
"""

CITY_ALIASES = {"洛阳": "luoyang", "南京": "nanjing"}

CITY_SUFFIXES = ("市", "地区", "自治州", "盟")


def normalize_city_name(name: str) -> str:
    """「西安市」「西安」都归一成「西安」；过短的（如单字）原样返回。"""
    n = (name or "").strip()
    for suf in CITY_SUFFIXES:
        if n.endswith(suf) and len(n) > len(suf) + 1:
            n = n[: -len(suf)]
            break
    return n


def city_id_for(name: str) -> str:
    n = normalize_city_name(name)
    if not n:
        return ""
    return CITY_ALIASES.get(n, n)


def city_name_for(city_id: str) -> str:
    for name, cid in CITY_ALIASES.items():
        if cid == city_id:
            return name
    return city_id or ""
