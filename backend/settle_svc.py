"""交割吨位回写。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from policies import require_moisture_locked, require_official_grade

router = APIRouter(prefix="/api/settle", tags=["settle"])


class SettleBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    grade_cert_id: int
    moisture_cut_id: int
    note: str = ""


@router.get("")
def list_settle(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT st.*, l.code lot_code, l.gross_tonnes, mc.cut_pct, mc.code moisture_code "
                "FROM settle_tonnes st "
                "JOIN ore_lots l ON l.id=st.lot_id "
                "JOIN moisture_cuts mc ON mc.id=st.moisture_cut_id ORDER BY st.id DESC"
            ).fetchall()
        )


def rollback_posted_for_cut(conn, cut_id: int, actor: str, reason: str) -> list:
    """扣湿改口前回滚该扣湿单下全部 posted 交割吨 — 先回滚后改口。

    已发运放行的交割吨不可回滚，整笔拒绝（调用方同事务回滚）。
    只置 void、保留原始 dry_tonnes/payable_cu_t，交割吨页不闪数。
    """
    rows = conn.execute(
        """SELECT st.*, l.code lot_code
           FROM settle_tonnes st
           JOIN ore_lots l ON l.id=st.lot_id
           WHERE st.moisture_cut_id=? AND st.status='posted'
           ORDER BY st.id""",
        (cut_id,),
    ).fetchall()
    shipped = []
    for r in rows:
        if conn.execute(
            "SELECT id FROM ship_releases WHERE settle_id=? LIMIT 1", (r["id"],)
        ).fetchone():
            shipped.append(r["code"])
    if shipped:
        raise HTTPException(409, f"交割吨已发运放行，不可回滚：{','.join(shipped)}")
    out = []
    for r in rows:
        conn.execute(
            "UPDATE settle_tonnes SET status='void', note=? WHERE id=?",
            (f"{r['note']} | 扣湿改口回滚：{reason}".strip(" |"), r["id"]),
        )
        record_change(conn, "settle_tonnes", r["id"], "status", "posted", "void", actor)
        audit(conn, actor, "settle.rollback", r["code"], f"扣湿改口回滚干吨 {r['dry_tonnes']:.2f}")
        out.append(
            {
                "id": r["id"],
                "code": r["code"],
                "lot_id": r["lot_id"],
                "dry_tonnes": r["dry_tonnes"],
                "payable_cu_t": r["payable_cu_t"],
            }
        )
    return out


@router.post("/post")
def post_settle_tonnes(body: SettleBody, user=Depends(require_roles("assayer", "admin"))):
    """须扣湿已锁且存在正式品位证，否则拒写。"""
    with connect() as conn:
        lot = conn.execute("SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)).fetchone()
        if not lot:
            raise HTTPException(404, "矿批不存在")
        mc = conn.execute(
            "SELECT * FROM moisture_cuts WHERE id=? AND lot_id=?", (body.moisture_cut_id, body.lot_id)
        ).fetchone()
        if not mc or mc["status"] != "locked":
            require_moisture_locked(conn, body.lot_id)
        cert = conn.execute("SELECT * FROM grade_certs WHERE id=?", (body.grade_cert_id,)).fetchone()
        if not cert or cert["cert_kind"] != "official" or cert["status"] != "active":
            require_official_grade(conn, body.lot_id)
        if conn.execute("SELECT id FROM settle_tonnes WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "交割单号重复")
        dry = lot["gross_tonnes"] * (1 - mc["cut_pct"] / 100.0)
        payable_cu = dry * (cert["cu_grade"] / 100.0)
        cur = conn.execute(
            "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
            "status,posted_at,posted_by,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                body.code,
                body.lot_id,
                body.grade_cert_id,
                body.moisture_cut_id,
                dry,
                payable_cu,
                "posted",
                time.time(),
                user["username"],
                body.note,
            ),
        )
        sid = cur.lastrowid
        conn.execute("UPDATE ore_lots SET status='settling' WHERE id=?", (body.lot_id,))
        record_change(conn, "settle_tonnes", sid, "status", "", "posted", user["username"])
        audit(conn, user["username"], "settle.post", body.code, f"干吨 {dry:.2f}")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM settle_tonnes WHERE id=?", (sid,)).fetchone())