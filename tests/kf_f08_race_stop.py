"""kilnfire-08 争用失败测：停窑与正式补点两路抢「停窑补点互斥」。

无锁实现下存在交错窗口：加点事务先读到在烧态、停窑事务随后提交，
加点再落正式行——结果停窑戳之后仍有正式测温点（无锁双成）。
修复后停窑/复窑写口与正式点插入经同一 SQLite 写锁串行化，
任意交错下都满足：停窑戳后无正式点写入。

并发双请求脚本另见 scripts/race_kf_f08_stop.py。
"""
from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path):
    dbfile = tmp_path / f"kf08_race_{uuid.uuid4().hex}.db"
    os.environ["KILNFIRE_DB"] = str(dbfile)
    from backend import auth, db
    from app import create_app, seed_if_empty

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()
    with TestClient(create_app()) as c:
        yield c


def _token(client):
    r = client.post("/api/login", json={"username": "chief", "password": "kiln-demo"})
    assert r.status_code == 200
    return r.json()["token"]


def _prepare_firing(client, token, minute_seed=0):
    h = {"Authorization": f"Bearer {token}"}
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 820})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 41})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": f"F-KF08-R-{uuid.uuid4().hex[:8]}",
            "target_peak_c": 1250,
        },
    ).json()["id"]
    for minute, temp in [(0, 30), (60, 520), (180, 1240)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    client.post(f"/api/firings/{fid}/start", headers=h, json={})
    return fid


def _raw_db():
    from backend import db

    conn = db.connect()
    return conn


def test_stop_and_point_race_never_double_wins(client):
    """反复并发停窑 vs 正式加点：任何一轮都不许出现「停窑成功且补点也成功」。"""
    token = _token(client)
    rounds = 12
    double_wins = 0
    late_rows = 0

    for round_idx in range(rounds):
        fid = _prepare_firing(client, token, minute_seed=round_idx)
        barrier = threading.Barrier(2)
        outcomes = {}

        def do_stop():
            local = TestClient(client.app)
            h = {"Authorization": f"Bearer {token}"}
            barrier.wait()
            r = local.post(f"/api/firings/{fid}/stop", headers=h, json={})
            outcomes["stop"] = r.status_code

        def do_point(minute):
            local = TestClient(client.app)
            h = {"Authorization": f"Bearer {token}"}
            barrier.wait()
            r = local.post(
                f"/api/curves/{fid}/points",
                headers=h,
                json={"minute_offset": minute, "temp_c": 880},
            )
            outcomes[f"point_{minute}"] = r.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_stop)
            f2 = pool.submit(do_point, 240 + round_idx)
            f1.result()
            f2.result()

        # 互斥语义：两路并发下状态码可能同为 200（补点先拿写锁、停窑后拿），
        # 但「双成」的唯一判定是停窑戳之后是否仍有正式行落库——以时间序为准。
        assert outcomes["stop"] in (200, 409)
        point_status = outcomes[f"point_{240 + round_idx}"]
        assert point_status in (200, 409)

        conn = _raw_db()
        try:
            firing = conn.execute("SELECT stopped_at FROM firings WHERE id=?", (fid,)).fetchone()
            rows = conn.execute(
                "SELECT created_at FROM curve_points WHERE firing_id=? AND minute_offset>=240",
                (fid,),
            ).fetchall()
            if firing["stopped_at"] is not None:
                for row in rows:
                    if row["created_at"] >= firing["stopped_at"]:
                        late_rows += 1
                        double_wins += 1
        finally:
            conn.close()

    assert double_wins == 0, "停窑与补点无锁双成：互斥闸失效"
    assert late_rows == 0, "停窑戳后仍有正式测温点落库"


def test_concurrent_points_against_repeated_stop_resume(client):
    """停窑/复窑/加点多路并发压测：不变量「停窑戳后正式点零新增」恒成立。"""
    token = _token(client)
    fid = _prepare_firing(client, token)
    errors = []

    def worker(kind, idx):
        local = TestClient(client.app)
        h = {"Authorization": f"Bearer {token}"}
        for step in range(8):
            barrier_marker = idx * 100 + step
            if kind == "stop":
                r = local.post(f"/api/firings/{fid}/stop", headers=h, json={})
                if r.status_code not in (200, 409, 400):
                    errors.append(f"stop unexpected {r.status_code}")
            elif kind == "resume":
                r = local.post(f"/api/firings/{fid}/resume", headers=h, json={})
                if r.status_code not in (200, 409, 400):
                    errors.append(f"resume unexpected {r.status_code}")
            else:
                r = local.post(
                    f"/api/curves/{fid}/points",
                    headers=h,
                    json={"minute_offset": 400 + barrier_marker, "temp_c": 650 + (step % 50)},
                )
                if r.status_code not in (200, 409):
                    errors.append(f"point unexpected {r.status_code}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(worker, "stop", 1),
            pool.submit(worker, "resume", 2),
            pool.submit(worker, "point", 3),
            pool.submit(worker, "point", 4),
        ]
        for f in futures:
            f.result()

    assert errors == []
    conn = _raw_db()
    try:
        firing = conn.execute("SELECT stopped_at FROM firings WHERE id=?", (fid,)).fetchone()
        if firing["stopped_at"] is not None:
            late = conn.execute(
                "SELECT COUNT(*) AS c FROM curve_points WHERE firing_id=? AND created_at>=?",
                (fid, firing["stopped_at"]),
            ).fetchone()
            assert late["c"] == 0
    finally:
        conn.close()


def test_stop_serializes_with_lock_trace_present(client):
    """停窑写口走同一写锁设施；争用服务仍可查持锁/争用痕迹（鉴权栈不动）。"""
    token = _token(client)
    fid = _prepare_firing(client, token)
    h = {"Authorization": f"Bearer {token}"}
    r = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert r.status_code == 200
    audit = client.get("/api/audit?limit=50", headers=h).json()["items"]
    actions = {e["action"] for e in audit}
    assert "firing.stop" in actions

    # 未登录访问仍被现网鉴权栈拦截
    denied = client.post(f"/api/firings/{fid}/stop", json={})
    assert denied.status_code == 401
    denied_curve = client.post(
        f"/api/curves/{fid}/points",
        json={"minute_offset": 500, "temp_c": 800},
    )
    assert denied_curve.status_code == 401


def test_post_chaos_api_gate_matches_database_state(client):
    """并发冲完后，曲线接口闸门与库内 stopped_at 必须一致，杜绝页面假绿。"""
    token = _token(client)
    fid = _prepare_firing(client, token)
    h = {"Authorization": f"Bearer {token}"}

    def chaos(kind):
        local = TestClient(client.app)
        local_h = {"Authorization": f"Bearer {token}"}
        for step in range(10):
            if kind == "stop":
                local.post(f"/api/firings/{fid}/stop", headers=local_h, json={})
            elif kind == "resume":
                local.post(f"/api/firings/{fid}/resume", headers=local_h, json={})
            else:
                local.post(
                    f"/api/curves/{fid}/points",
                    headers=local_h,
                    json={"minute_offset": 600 + step, "temp_c": 700},
                )

    with ThreadPoolExecutor(max_workers=3) as pool:
        for f in [
            pool.submit(chaos, "stop"),
            pool.submit(chaos, "resume"),
            pool.submit(chaos, "point"),
        ]:
            f.result()

    payload = client.get(f"/api/curves/{fid}", headers=h).json()
    db_stopped = payload["firing"]["stopped_at"] is not None
    assert payload["collection"]["stopped"] == db_stopped
    assert payload["collection"]["collectable"] is not db_stopped
    if db_stopped:
        assert payload["last_point"]["created_at"] < payload["firing"]["stopped_at"]
    # 影子簿在整轮停窑补点中保持空白（甲乙不混搭）
    assert payload["shadow_edits"] == []
