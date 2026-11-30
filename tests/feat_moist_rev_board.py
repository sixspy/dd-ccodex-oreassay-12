"""改口回滚 · 总览五页红测（oreassay-12）。

失败测乙：总览不得把「未回滚吨 + 新系数」当成齐套假绿。
改口回滚后五页（交割吨 / 矿批 / 总览 / 品位证 / 扣湿）须同口径。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

from app import app  # noqa: E402

DB = ROOT / "data" / "test_feat_moist_rev_board.db"


@pytest.fixture(scope="module")
def client():
    prev = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c
    dbmod.DB_PATH = prev


def login(client):
    r = client.post("/api/auth/login", json={"username": "assayer", "password": "assay123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def by_code(rows, code):
    for row in rows:
        if row["code"] == code:
            return row
    raise AssertionError(f"{code} 不在台账：{[r['code'] for r in rows]}")


def all_pages(client, h):
    return {
        "settle": client.get("/api/settle", headers=h).json(),
        "lots": client.get("/api/lots", headers=h).json(),
        "dashboard": client.get("/api/dashboard", headers=h).json(),
        "grades": client.get("/api/grades", headers=h).json(),
        "moisture": client.get("/api/moisture", headers=h).json(),
    }


def test_five_pages_consistent_after_revise(client):
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-01")
    r = client.post(
        f"/api/moisture/{mc['id']}/revise",
        headers=h,
        json={"cut_pct": 9.2, "reason": "复检全水上调"},
    )
    assert r.status_code == 200, r.text

    pages = all_pages(client, h)
    settle = by_code(pages["settle"], "ST-FE-7001")
    assert settle["status"] == "void"
    assert settle["dry_tonnes"] > 0  # 交割吨页保留原始吨数，不只闪数

    lot = by_code(pages["lots"], "LOT-FE-2403")
    assert lot["status"] != "settling"
    assert lot["void_settles"] >= 1

    d = pages["dashboard"]
    assert d["settle_rollback_pending"] == 0
    assert d["settle_board_consistent"] is True
    assert d["moisture_revisions"] >= 1
    assert d["settle_void"] >= 1

    cert = by_code(pages["grades"], "GC-FE-9002")
    assert cert["status"] == "active"

    cut = by_code(pages["moisture"], "MC-FE-01")
    assert cut["cut_pct"] == pytest.approx(9.2)
    assert cut["revised_at"], cut


def test_board_flags_stale_tonnes_not_fake_green(client):
    """人为制造「改了系数、吨未回滚」，总览必须见红而非齐套假绿。"""
    h = login(client)
    now = time.time()
    with dbmod.connect() as conn:
        cut = conn.execute("SELECT * FROM moisture_cuts WHERE code='MC-AU-01'").fetchone()
        settle = conn.execute("SELECT * FROM settle_tonnes WHERE code='ST-AU-7002'").fetchone()
        conn.execute(
            "UPDATE settle_tonnes SET status='posted' WHERE id=?", (settle["id"],)
        )
        # 只改系数、不回滚已 posted 吨 —— 制造「改口未回滚」脏口径
        conn.execute("UPDATE moisture_cuts SET cut_pct=7.1 WHERE id=?", (cut["id"],))
        dbmod.record_change(
            conn, "moisture_cuts", cut["id"], "cut_pct", "6.2", "7.1", "assayer"
        )
        conn.commit()

    d = client.get("/api/dashboard", headers=h).json()
    assert d["settle_rollback_pending"] >= 1, d
    assert d["settle_board_consistent"] is False, d

    settle_row = by_code(client.get("/api/settle", headers=h).json(), "ST-AU-7002")
    assert settle_row["status"] == "posted"
