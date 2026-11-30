"""化验台总览。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import PRODUCT_META, connect
from models import H3_CANDIDATES, SKELETON

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("")
def dashboard(user=Depends(current_user)):
    with connect() as conn:
        def c(sql: str, args=()) -> int:
            return conn.execute(sql, args).fetchone()[0]

        lots_by = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) c FROM ore_lots GROUP BY status").fetchall()
        }
        samples_sealed = c("SELECT COUNT(*) FROM sample_seals WHERE status='sealed'")
        samples_draft = c("SELECT COUNT(*) FROM sample_seals WHERE status='draft'")
        official_certs = c(
            "SELECT COUNT(*) FROM grade_certs WHERE cert_kind='official' AND status='active'"
        )
        moisture_locked = c("SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'")
        settle_posted = c("SELECT COUNT(*) FROM settle_tonnes WHERE status='posted'")
        settle_void = c("SELECT COUNT(*) FROM settle_tonnes WHERE status='void'")
        ship_released = c("SELECT COUNT(*) FROM ship_releases WHERE status='released'")
        pending_assay = c("SELECT COUNT(*) FROM assay_runs WHERE status='running'")
        # 改口口径：posted 交割吨干吨与当前扣湿系数重算不一致 = 系数已改、吨未回滚
        stale = conn.execute(
            """
            SELECT COUNT(*) c FROM settle_tonnes st
            JOIN ore_lots l ON l.id=st.lot_id
            JOIN moisture_cuts mc ON mc.id=st.moisture_cut_id
            WHERE st.status='posted'
              AND ABS(st.dry_tonnes - l.gross_tonnes * (1 - mc.cut_pct / 100.0)) > 0.01
            """
        ).fetchone()["c"]
        revised = conn.execute(
            "SELECT COUNT(DISTINCT entity_id) c FROM change_history "
            "WHERE entity_type='moisture_cuts' AND field_name='cut_pct'"
        ).fetchone()["c"]
        return {
            "product": PRODUCT_META["name"],
            "domain": PRODUCT_META["domain"],
            "sub": PRODUCT_META["sub"],
            "skeleton": SKELETON,
            "h3_candidates": list(H3_CANDIDATES),
            "mines": c("SELECT COUNT(*) FROM mines"),
            "ore_lots": c("SELECT COUNT(*) FROM ore_lots"),
            "lots_by_status": lots_by,
            "samples_sealed": samples_sealed,
            "samples_draft": samples_draft,
            "official_grade_certs": official_certs,
            "moisture_locked": moisture_locked,
            "settle_posted": settle_posted,
            "settle_void": settle_void,
            "moisture_revisions": revised,
            "settle_rollback_pending": stale,
            "settle_board_consistent": stale == 0,
            "ship_released": ship_released,
            "assay_running": pending_assay,
            "open_rejects": c("SELECT COUNT(*) FROM reject_reasays WHERE status='open'"),
            "lab_benches": c("SELECT COUNT(*) FROM lab_benches"),
        }