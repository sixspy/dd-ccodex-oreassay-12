"""改口回滚 · 写路径红测（oreassay-12）。

主链路：扣湿改口须回滚已交割吨。改口与吨回滚同事务，先回滚后改口。
失败测甲：改口成功后旧交割吨不得仍为 posted。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

from app import app  # noqa: E402

DB = ROOT / "data" / "test_feat_moist_rev_write.db"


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


def login(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def by_code(rows, code):
    for row in rows:
        if row["code"] == code:
            return row
    raise AssertionError(f"{code} 不在台账：{[r['code'] for r in rows]}")


def test_revise_rolls_back_posted_settle(client):
    """改口必须回滚该扣湿单下已 posted 的交割吨，且同笔写回新系数。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-01")
    settle_before = by_code(client.get("/api/settle", headers=h).json(), "ST-FE-7001")
    assert settle_before["status"] == "posted"

    r = client.post(
        f"/api/moisture/{mc['id']}/revise",
        headers=h,
        json={"cut_pct": 9.2, "reason": "复检全水上调"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["moisture_cut"]["cut_pct"] == pytest.approx(9.2)
    rolled = body["rollback"]
    assert rolled["count"] >= 1
    assert "ST-FE-7001" in [s["code"] for s in rolled["settles"]]
    assert body["receipt"]["lock_key"] == "改口回滚互斥"
    assert body["receipt"]["from_cut_pct"] == pytest.approx(8.5)

    # 旧交割吨不得仍为 posted
    settle_after = by_code(client.get("/api/settle", headers=h).json(), "ST-FE-7001")
    assert settle_after["status"] == "void"

    # 矿批服务：回滚后矿批退出 settling 待重新交割
    lot = client.get("/api/lots/3", headers=h).json()
    assert lot["status"] != "settling"

    # 必链沿革与审计
    hist = client.get(f"/api/history/entity/moisture_cuts/{mc['id']}", headers=h).json()
    assert any(
        c["field_name"] == "cut_pct" and c["old_value"] == "8.5" and c["new_value"] == "9.2"
        for c in hist
    ), hist
    audits = client.get("/api/audit", headers=h, params={"action": "settle.rollback"}).json()
    assert any(a["target"] == "ST-FE-7001" for a in audits), audits


def test_revise_rejects_when_settle_already_shipped(client):
    """已发运放行的交割吨不可回滚：整笔拒绝写新系数，吨册正式区零增。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-AU-01")
    assert mc["cut_pct"] == pytest.approx(6.2)

    r = client.post(
        f"/api/moisture/{mc['id']}/revise",
        headers=h,
        json={"cut_pct": 6.9, "reason": "到港复测"},
    )
    assert r.status_code == 409, r.text

    mc_after = by_code(client.get("/api/moisture", headers=h).json(), "MC-AU-01")
    assert mc_after["cut_pct"] == pytest.approx(6.2)
    settle_after = by_code(client.get("/api/settle", headers=h).json(), "ST-AU-7002")
    assert settle_after["status"] == "posted"
    lot = client.get("/api/lots/4", headers=h).json()
    assert lot["status"] == "released"


def test_revise_without_posted_settle_updates_coefficient(client):
    """锁定但尚无交割吨的扣湿单可改口，回滚凭证为空。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")
    assert client.post(f"/api/moisture/{mc['id']}/lock", headers=h).status_code == 200

    r = client.post(
        f"/api/moisture/{mc['id']}/revise",
        headers=h,
        json={"cut_pct": 10.0, "reason": "红外复测"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["rollback"]["count"] == 0
    assert r.json()["moisture_cut"]["cut_pct"] == pytest.approx(10.0)


def test_revise_rejects_unchanged_coefficient(client):
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")
    r = client.post(
        f"/api/moisture/{mc['id']}/revise",
        headers=h,
        json={"cut_pct": 10.0},
    )
    assert r.status_code == 409, r.text
