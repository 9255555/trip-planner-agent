# -*- coding: utf-8 -*-
"""本地 SQLite 访问层：建库、写入 POI、查询候选。

库文件默认 data/local.db（已在 .gitignore 中排除，不入库）。
"""
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Iterable, List, Optional

from .models import Poi, now_iso

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("TP_DB_PATH", ROOT / "data" / "local.db"))
SCHEMA_PATH = ROOT / "data" / "schema.sql"


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Path = DB_PATH) -> None:
    """按 data/schema.sql 建表（幂等）。"""
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with connect(db_path) as conn:
        conn.executescript(sql)


def upsert_city(conn: sqlite3.Connection, city_id: str, name: str,
                source_url: str = "", lat: Optional[float] = None,
                lng: Optional[float] = None) -> None:
    conn.execute(
        "INSERT INTO city(city_id, name, lat, lng, source_url, fetched_at, verified) "
        "VALUES(?,?,?,?,?,?,0) "
        "ON CONFLICT(city_id) DO UPDATE SET name=excluded.name, "
        "source_url=COALESCE(NULLIF(excluded.source_url,''), city.source_url)",
        (city_id, name, lat, lng, source_url, now_iso()),
    )


def upsert_poi(conn: sqlite3.Connection, p: Poi) -> None:
    conn.execute(
        """INSERT INTO poi(poi_id, city_id, name, category, tags, address, lat, lng,
                           open_time, close_time, closed_days, duration_min, intensity,
                           price, price_note, need_reserve, source_url, fetched_at, verified)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(poi_id) DO UPDATE SET
             name=excluded.name, category=excluded.category, tags=excluded.tags,
             address=COALESCE(excluded.address, poi.address),
             lat=COALESCE(excluded.lat, poi.lat), lng=COALESCE(excluded.lng, poi.lng),
             open_time=COALESCE(excluded.open_time, poi.open_time),
             close_time=COALESCE(excluded.close_time, poi.close_time),
             closed_days=COALESCE(excluded.closed_days, poi.closed_days),
             duration_min=COALESCE(excluded.duration_min, poi.duration_min),
             intensity=COALESCE(excluded.intensity, poi.intensity),
             price=COALESCE(excluded.price, poi.price),
             price_note=COALESCE(excluded.price_note, poi.price_note),
             need_reserve=excluded.need_reserve,
             source_url=COALESCE(NULLIF(excluded.source_url,''), poi.source_url),
             fetched_at=excluded.fetched_at,
             verified=MAX(excluded.verified, poi.verified)""",
        (p.poi_id, p.city_id, p.name, p.category, p.tags, p.address, p.lat, p.lng,
         p.open_time, p.close_time, p.closed_days, p.duration_min, p.intensity,
         p.price, p.price_note, p.need_reserve,
         p.meta.source_url if p.meta else "", p.meta.fetched_at if p.meta else now_iso(),
         p.meta.verified if p.meta else 0),
    )


def query_pois(conn: sqlite3.Connection, city_id: str,
               categories: Optional[Iterable[str]] = None,
               tag: Optional[str] = None) -> List[sqlite3.Row]:
    sql = "SELECT * FROM poi WHERE city_id = ?"
    args: List = [city_id]
    if categories:
        cats = list(categories)
        sql += f" AND category IN ({','.join('?' * len(cats))})"
        args += cats
    if tag:
        sql += " AND tags LIKE ?"
        args.append(f"%{tag}%")
    sql += " ORDER BY category, name"
    return conn.execute(sql, args).fetchall()


def log_fetch(conn: sqlite3.Connection, target: str, target_id: str,
              source_url: str = "", result: str = "ok", note: str = "",
              http_status: Optional[int] = None) -> None:
    """采集日志：每次外部检索留痕，供审计与"日志留痕"要求使用。"""
    conn.execute(
        "INSERT INTO fetch_log(log_id, target, target_id, source_url, fetched_at, "
        "http_status, result, note) VALUES(?,?,?,?,?,?,?,?)",
        (f"log-{uuid.uuid4().hex[:12]}", target, target_id, source_url, now_iso(),
         http_status, result, note))


def stats(conn: sqlite3.Connection, city_id: Optional[str] = None) -> dict:
    sql = ("SELECT COUNT(*) AS total, SUM(verified) AS verified, "
           "SUM(CASE WHEN price IS NULL THEN 1 ELSE 0 END) AS no_price FROM poi")
    args: List = []
    if city_id:
        sql += " WHERE city_id = ?"
        args.append(city_id)
    row = conn.execute(sql, args).fetchone()
    return {"total": row["total"] or 0, "verified": row["verified"] or 0,
            "price_missing": row["no_price"] or 0}
