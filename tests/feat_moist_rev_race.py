"""改口回滚 · 并发争用红测（oreassay-12）。

占位键「改口回滚互斥」：同一扣湿单双抢改口，败者零正式写入。
争用过程可在 lock_events 回看。

点名用例：duel_moist_settle_rollback
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402
import moisture_svc  # noqa: E402

from app import app  # noqa: E402

DB = ROOT / "data" / "test_feat_moist_rev_race.db"
MUTEX = "改口回滚互斥"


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
    raise AssertionError(code)


def cut_changes(client, h, cut_id):
    return client.get(f"/api/history/entity/moisture_cuts/{cut_id}", headers=h).json()


def duel_moist_settle_rollback(client, cut_id: int, *, pct_a: float, pct_b: float):
    """两席并发改口，且在临界区内强制重叠，确保撞到同一把互斥。

    甲进入临界区后挂起，乙此时发起改口 —— 无互斥则会双成。
    """
    headers = [login(client, "assayer", "assay123"), login(client, "admin", "admin123")]
    entered = threading.Event()
    resume = threading.Event()
    # moisture_svc 在导入时绑定了 rollback_posted_for_cut，补丁打在它的命名空间上
    original = moisture_svc.rollback_posted_for_cut

    def paused_rollback(*a, **kw):
        entered.set()
        assert resume.wait(timeout=10), "乙未能在甲挂起期间完成，测试超时"
        return original(*a, **kw)

    moisture_svc.rollback_posted_for_cut = paused_rollback
    results: dict = {}

    def fire(idx: int, pct: float):
        r = client.post(
            f"/api/moisture/{cut_id}/revise",
            headers=headers[idx],
            json={"cut_pct": pct, "reason": f"双抢-{idx}"},
        )
        results[idx] = (r.status_code, r.json() if r.content else None)

    try:
        t_a = threading.Thread(target=fire, args=(0, pct_a))
        t_a.start()
        assert entered.wait(timeout=10), "甲未进入临界区"
        t_b = threading.Thread(target=fire, args=(1, pct_b))
        t_b.start()
        t_b.join(timeout=10)
        assert not t_b.is_alive(), "乙被挂死：互斥未拒绝败方"
        resume.set()
        t_a.join(timeout=10)
        assert not t_a.is_alive()
    finally:
        resume.set()
        moisture_svc.rollback_posted_for_cut = original
    return results


def test_duel_loser_has_zero_official_write(client):
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-01")
    before = cut_changes(client, h, mc["id"])
    before_max = max((b["id"] for b in before), default=0)

    # 甲改 9.2，乙改 9.9 —— 无互斥时两笔都会落账（双成假绿）
    results = duel_moist_settle_rollback(client, mc["id"], pct_a=9.2, pct_b=9.9)
    codes = sorted(r[0] for r in results.values())
    assert codes == [200, 409], results

    after_cut = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-01")
    assert after_cut["cut_pct"] == pytest.approx(9.2)

    new_rows = [c for c in cut_changes(client, h, mc["id"]) if c["id"] > before_max]
    assert len(new_rows) == 1, new_rows  # 败方不得留下第二条改口沿革

    locks = client.get("/api/locks", headers=h).json()
    mutex_rows = [e for e in locks if e["resource_key"] == f"{MUTEX}:{mc['id']}"]
    assert any(e["action"] == "acquire" for e in mutex_rows), mutex_rows
    assert any(e["action"] == "release" for e in mutex_rows), mutex_rows

    settles = client.get("/api/settle", headers=h).json()
    rolled = [s for s in settles if s["code"] == "ST-FE-7001"]
    assert len(rolled) == 1 and rolled[0]["status"] == "void"


def test_duel_failure_would_be_no_lock_double_success(client):
    """不同系数双抢（非重复值），无互斥必然双成——本测钉死该假绿。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    before_max = max(
        (b["id"] for b in cut_changes(client, h, mc["id"])), default=0
    )

    results = duel_moist_settle_rollback(client, mc["id"], pct_a=10.4, pct_b=11.2)
    wins = [r for r in results.values() if r[0] == 200]
    assert len(wins) == 1, results

    new_rows = [c for c in cut_changes(client, h, mc["id"]) if c["id"] > before_max]
    assert len(new_rows) == 1, new_rows


def test_mutex_held_by_other_seat_blocks_revise(client):
    """他席持有「改口回滚互斥」时，改口整笔 409，系数与吨册零改。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")
    key = f"{MUTEX}:{mc['id']}"
    current_cut = mc["cut_pct"]
    assert client.post(
        "/api/locks/acquire", headers=h, json={"resource_key": key, "reason": "他席改口中"}
    ).status_code == 200

    target = round(current_cut + 0.7, 2)
    r = client.post(
        f"/api/moisture/{mc['id']}/revise", headers=h, json={"cut_pct": target, "reason": "应被拒"}
    )
    assert r.status_code == 409, r.text
    now = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")["cut_pct"]
    assert now == pytest.approx(current_cut)
    hist = [c for c in cut_changes(client, h, mc["id"]) if c["field_name"] == "cut_pct"]
    assert not any(float(c["new_value"]) == pytest.approx(target) for c in hist), hist


def test_stale_mutex_placeholder_is_taken_over(client):
    """掉线残留占位超时后可接管，且在审计留痕，避免改口永久卡死。"""
    h = login(client)
    mc = by_code(client.get("/api/moisture", headers=h).json(), "MC-FE-02")
    key = f"{MUTEX}:{mc['id']}"
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("LKX-STALE", key, "ghost", "acquire", "掉线残留", 0.0),
        )
        conn.commit()

    r = client.post(
        f"/api/moisture/{mc['id']}/revise", headers=h, json={"cut_pct": 13.0, "reason": "接管残留"}
    )
    assert r.status_code == 200, r.text
    audits = client.get("/api/audit", headers=h, params={"action": "lock.takeover"}).json()
    assert any(a["target"] == key for a in audits), audits
