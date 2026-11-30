"""扣湿系数。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from locks import acquire_exclusive, release
from lots_svc import revert_lot_after_rollback
from settle_svc import rollback_posted_for_cut

router = APIRouter(prefix="/api/moisture", tags=["moisture"])

REVISE_MUTEX = "改口回滚互斥"


class MoistureBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    cut_pct: float
    note: str = ""


class ReviseBody(BaseModel):
    cut_pct: float
    reason: str = ""
    note: str = ""


@router.get("")
def list_moisture(user=Depends(current_user), lot_id: int | None = Query(None)):
    with connect() as conn:
        q = (
            "SELECT m.*, l.code lot_code, "
            "(SELECT MAX(ch.created_at) FROM change_history ch WHERE ch.entity_type='moisture_cuts' "
            " AND ch.entity_id=m.id AND ch.field_name='cut_pct') revised_at "
            "FROM moisture_cuts m "
            "JOIN ore_lots l ON l.id=m.lot_id WHERE 1=1"
        )
        args: list = []
        if lot_id:
            q += " AND m.lot_id=?"
            args.append(lot_id)
        q += " ORDER BY m.id DESC"
        return rows_to_list(conn.execute(q, args).fetchall())


@router.post("")
def create_moisture_draft(body: MoistureBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        lot = conn.execute("SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)).fetchone()
        if not lot:
            raise HTTPException(404, "矿批不存在")
        if conn.execute("SELECT id FROM moisture_cuts WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "扣湿单号重复")
        cur = conn.execute(
            "INSERT INTO moisture_cuts(code,lot_id,status,cut_pct,note) VALUES(?,?,?,?,?)",
            (body.code, body.lot_id, "draft", body.cut_pct, body.note),
        )
        mid = cur.lastrowid
        audit(conn, user["username"], "moisture.draft", body.code, f"{body.cut_pct}%")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (mid,)).fetchone())


@router.post("/{cut_id}/lock")
def lock_moisture(cut_id: int, user=Depends(require_roles("assayer", "admin"))):
    """draft→locked。"""
    with connect() as conn:
        row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "扣湿单不存在")
        if row["status"] != "draft":
            raise HTTPException(409, "仅草稿可锁定")
        now = time.time()
        conn.execute(
            "UPDATE moisture_cuts SET status='locked', locked_at=?, locked_by=? WHERE id=?",
            (now, user["username"], cut_id),
        )
        record_change(conn, "moisture_cuts", cut_id, "status", "draft", "locked", user["username"])
        audit(conn, user["username"], "moisture.lock", row["code"], "扣湿锁定")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone())


@router.post("/{cut_id}/revise")
def revise_moisture(cut_id: int, body: ReviseBody, user=Depends(require_roles("assayer", "admin"))):
    """扣湿改口：先回滚已交割吨，再改系数，全程同一事务、互斥串行化。

    甲路径：未回滚吨则整笔拒写新系数，吨册正式区零增。
    """
    with connect() as conn:
        row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "扣湿单不存在")
        if row["status"] != "locked":
            raise HTTPException(409, "仅已锁定扣湿单可改口")

        mutex_key = f"{REVISE_MUTEX}:{cut_id}"
        acquire_exclusive(conn, mutex_key, user["username"], body.reason)
        try:
            # 互斥内重读：双抢时败者按最新系数校验，零正式写入
            row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
            old_cut = float(row["cut_pct"])
            if abs(old_cut - body.cut_pct) < 1e-9:
                raise HTTPException(409, "改口系数与原值相同")
            rolled = rollback_posted_for_cut(conn, cut_id, user["username"], body.reason or "扣湿改口")
            for item in rolled:
                revert_lot_after_rollback(conn, item["lot_id"], user["username"])
            now = time.time()
            conn.execute(
                "UPDATE moisture_cuts SET cut_pct=?, note=? WHERE id=?",
                (
                    body.cut_pct,
                    (f"{row['note']} | 改口 {old_cut}→{body.cut_pct}".strip(" |") + (
                        f" | {body.note}" if body.note else ""
                    )),
                    cut_id,
                ),
            )
            record_change(
                conn, "moisture_cuts", cut_id, "cut_pct", f"{old_cut}", f"{body.cut_pct}", user["username"]
            )
            audit(
                conn,
                user["username"],
                "moisture.revise",
                row["code"],
                f"{old_cut}%→{body.cut_pct}% 回滚交割吨 {len(rolled)} 笔",
            )
            release(conn, mutex_key, user["username"])
            conn.commit()
        except Exception:
            conn.rollback()
            # 占位已独立提交，失败路径另开事务释放，避免锁残留
            try:
                release(conn, mutex_key, user["username"])
                conn.commit()
            except Exception:
                conn.rollback()
            raise
        receipt = {
            "lock_key": REVISE_MUTEX,
            "mutex_key": mutex_key,
            "cut_code": row["code"],
            "from_cut_pct": old_cut,
            "to_cut_pct": body.cut_pct,
            "rolled_at": now,
            "operator": user["username"],
        }
        return {
            "moisture_cut": row_to_dict(
                conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
            ),
            "rollback": {"count": len(rolled), "settles": rolled},
            "receipt": receipt,
        }