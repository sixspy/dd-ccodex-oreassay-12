"""化验台资源争用锁 — lock_events 表。"""
from __future__ import annotations

import os
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def _holder(conn, resource_key: str) -> str | None:
    row = conn.execute(
        """
        SELECT holder FROM lock_events
        WHERE resource_key=? AND action='acquire'
        AND id > COALESCE(
          (SELECT MAX(id) FROM lock_events WHERE resource_key=? AND action='release'), 0
        )
        ORDER BY id DESC LIMIT 1
        """,
        (resource_key, resource_key),
    ).fetchone()
    return row["holder"] if row else None


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    existing = _holder(conn, resource_key)
    if existing and existing != holder:
        return False
    if existing:
        return True
    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder, "acquire", reason, time.time()),
    )
    return True


MUTEX_STALE_SECONDS = 120


def _mutex_acquired_at(conn, resource_key: str, holder: str) -> float | None:
    row = conn.execute(
        """SELECT created_at FROM lock_events
           WHERE resource_key=? AND action='acquire' AND holder=?
           ORDER BY id DESC LIMIT 1""",
        (resource_key, holder),
    ).fetchone()
    return row["created_at"] if row else None


def acquire_exclusive(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    """改口回滚互斥：先提交占位再改口，双抢仅一席进入正式写路径。

    占位在独立事务中提交，其他席位可即时看到持有人并整笔 409（败者零正式）。
    超过 MUTEX_STALE_SECONDS 的占位视为掉线残留，可被接管并留痕。
    争用记录写入 lock_events，可在锁台账回看。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _holder(conn, resource_key)
        if existing:
            acquired_at = _mutex_acquired_at(conn, resource_key, existing)
            stale = acquired_at is not None and time.time() - acquired_at > MUTEX_STALE_SECONDS
            if not stale:
                conn.rollback()
                raise HTTPException(409, f"改口回滚互斥占用中：{existing}")
            audit(conn, holder, "lock.takeover", resource_key, f"接管掉线占位：{existing}")
        code = f"LKX-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (code, resource_key, holder, "acquire", reason or "改口回滚互斥", time.time()),
        )
        conn.commit()
        return True
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise


def release(conn, resource_key: str, holder: str | None = None, *, commit: bool = False) -> None:
    cur = _holder(conn, resource_key)
    if not cur:
        return
    if holder and cur != holder:
        raise HTTPException(409, "仅持有者方可释放")
    code = f"LKR-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder or cur, "release", "", time.time()),
    )
    if commit:
        conn.commit()


@router.get("")
def list_lock_events(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute("SELECT * FROM lock_events ORDER BY id DESC LIMIT 200").fetchall()
        )


@router.get("/active")
def list_active(user=Depends(current_user)):
    with connect() as conn:
        keys = conn.execute(
            "SELECT DISTINCT resource_key FROM lock_events"
        ).fetchall()
        out = []
        for k in keys:
            h = _holder(conn, k["resource_key"])
            if h:
                out.append({"resource_key": k["resource_key"], "holder": h})
        return out


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                """
                SELECT holder FROM lock_events
                WHERE resource_key=? AND action='acquire'
                ORDER BY id DESC LIMIT 1
                """,
                (body.resource_key,),
            ).fetchone()
            raise HTTPException(409, f"化验台占用中：{row['holder'] if row else '未知'}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}