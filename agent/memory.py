# -*- coding: utf-8 -*-
"""M4 记忆层：偏好、方案与反馈落库（itinerary_log），并做写入压缩。

- 只记本地会话标识（user_key），不记任何真实身份信息；
- 「写入压缩」= 每个 user_key 只保留最近 KEEP 条，更早的记录在写入时删除，
  避免方案表随演示次数无限膨胀（课程要求的记忆压缩在这里落地）。
"""
import json
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from tools import db

KEEP = 20


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id() -> str:
    return "itin-" + uuid.uuid4().hex[:10]


def save(prefs: Dict[str, Any], plan, user_key: str = "local",
         replanned: int = 0, feedback: str = "") -> str:
    """保存一次方案快照，返回 itinerary_id。"""
    iid = _new_id()
    db.init_db()
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO itinerary_log(itinerary_id, user_key, city_id, prefs_json, "
            "plan_json, created_at, feedback, replanned) VALUES(?,?,?,?,?,?,?,?)",
            (iid, user_key, plan.city_id, json.dumps(prefs, ensure_ascii=False),
             json.dumps(plan.to_dict(), ensure_ascii=False), _now(), feedback, replanned))
        conn.commit()
        _compact(conn, user_key)
    finally:
        conn.close()
    return iid


def _compact(conn, user_key: str) -> int:
    """写入压缩：只留最近 KEEP 条，返回删除条数。"""
    rows = conn.execute(
        "SELECT itinerary_id FROM itinerary_log WHERE user_key = ? "
        "ORDER BY created_at DESC, rowid DESC", (user_key,)).fetchall()
    stale = [r["itinerary_id"] for r in rows[KEEP:]]
    for iid in stale:
        conn.execute("DELETE FROM itinerary_log WHERE itinerary_id = ?", (iid,))
    if stale:
        conn.commit()
    return len(stale)


def latest(user_key: str = "local") -> Optional[Dict[str, Any]]:
    """取最近一次方案（含偏好），用于「接着上次的继续改」。"""
    db.init_db()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM itinerary_log WHERE user_key = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (user_key,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"itinerary_id": row["itinerary_id"], "city_id": row["city_id"],
            "prefs": json.loads(row["prefs_json"] or "{}"),
            "plan": json.loads(row["plan_json"] or "{}"),
            "created_at": row["created_at"], "replanned": row["replanned"],
            "feedback": row["feedback"] or ""}


def record_feedback(itinerary_id: str, feedback: str) -> None:
    db.init_db()
    conn = db.connect()
    try:
        conn.execute("UPDATE itinerary_log SET feedback = ? WHERE itinerary_id = ?",
                     (feedback, itinerary_id))
        conn.commit()
    finally:
        conn.close()


def history(user_key: str = "local", limit: int = 10) -> List[Dict[str, Any]]:
    db.init_db()
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT itinerary_id, city_id, created_at, replanned, feedback FROM itinerary_log "
            "WHERE user_key = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (user_key, limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]
