"""kilnfire-08 失败测甲：停窑后禁补写正式测温点（甲写法·同事务拒写）。

主链钉「停窑后禁补写正式测温点」。本枪锁死甲写法：
停窑态校验与正式测温点插入处于同一写事务，已停窑则 curve_points 正式表无新行；
不引入影子补点簿承接停窑补点，禁止甲乙混搭。

独停口径（题内备忘08）：
- 停窑戳之后的采集写入一律按事故拒绝（HTTP 409，正式表行数不增）；
- 末笔合法点必须早于停窑戳；
- 复窑前禁止任何正式点写入。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient


def _fresh_client(tmp_path):
    import os

    dbfile = tmp_path / f"kf08_stop_{uuid.uuid4().hex}.db"
    os.environ["KILNFIRE_DB"] = str(dbfile)
    from backend import auth, db
    from app import create_app, seed_if_empty

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()
    return TestClient(create_app())


@pytest.fixture()
def client(tmp_path):
    with _fresh_client(tmp_path) as c:
        yield c


def _headers(client, username="chief"):
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _connect_stubs(client, h):
    r1 = client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 820})
    r2 = client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 41})
    assert r1.status_code == 200
    assert r2.status_code == 200


def _open_firing(client, h):
    run_no = f"F-KF08-{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": run_no,
            "target_peak_c": 1250,
        },
    )
    assert r.status_code == 200
    fid = r.json()["id"]
    for minute, temp in [(0, 30), (60, 520), (180, 1240)]:
        pr = client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
        assert pr.status_code == 200
    _connect_stubs(client, h)
    sr = client.post(f"/api/firings/{fid}/start", headers=h, json={})
    assert sr.status_code == 200
    return fid


def _formal_count(client, h, fid):
    data = client.get(f"/api/curves/{fid}", headers=h).json()
    return len(data["points"])


def test_stop_blocks_formal_point_insert_same_txn(client):
    """停窑后补写正式点：409 事故拒绝，curve_points 无新行（同事务，无影子承接）。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    before = _formal_count(client, h, fid)
    assert before == 3

    stop = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert stop.status_code == 200
    stop_body = stop.json()
    stopped_at = stop_body["stopped_at"]
    assert stopped_at  # 停窑戳必须落库且回传
    assert stop_body["id"] == fid
    assert stop_body["state"] == "firing"  # 停窑不改窑次生命周期状态，仅钉戳
    assert stop_body["sealed"] == 0

    late = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 240, "temp_c": 980},
    )
    # 停窑戳后采集写入一律事故
    assert late.status_code == 409
    assert "停窑" in late.json()["detail"]

    # 甲写法核心：正式测温点表无新行
    after = _formal_count(client, h, fid)
    assert after == before
    curve = client.get(f"/api/curves/{fid}", headers=h).json()
    assert all(p["minute_offset"] != 240 for p in curve["points"])

    # 禁止乙写法暗度陈仓：停窑补点不得落影子补点簿
    assert curve["shadow_edits"] == []

    # 末笔合法点必须早于停窑戳（题内备忘08）
    last_point = max(curve["points"], key=lambda p: p["created_at"])
    assert last_point["created_at"] < stopped_at


def test_rejected_stop_write_leaves_no_audit_formal_point(client):
    """被拒的停窑补点不得留下 curve.point 正式写入审计。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 300, "temp_c": 700},
    )
    assert blocked.status_code == 409

    audit = client.get("/api/audit?limit=500", headers=h).json()["items"]
    point_events = [e for e in audit if e["action"] == "curve.point" and f"firing:{fid}" in e["entity"]]
    # 仅 _open_firing 的三笔合法点，无第四笔事故点审计
    assert len(point_events) == 3
    stop_events = [e for e in audit if e["action"] == "firing.stop" and e["entity"] == f"firing:{fid}"]
    assert len(stop_events) == 1
    assert "stopped_at" in stop_events[0]["detail"]
    # 停窑补点不得借影子簿留痕（甲乙不混搭的审计侧证据）
    shadow_events = [e for e in audit if e["action"] == "curve.shadow" and e["entity"] == f"firing:{fid}"]
    assert shadow_events == []


def test_resume_reopens_formal_collection_until_next_stop(client):
    """复窑后可继续正式采集；再次停窑后重落冻结，复窑前禁止任何正式点写入。"""
    h = _headers(client)
    fid = _open_firing(client, h)

    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 240, "temp_c": 980},
    )
    assert blocked.status_code == 409

    resume = client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    assert resume.status_code == 200
    assert resume.json()["stopped_at"] is None

    ok = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 240, "temp_c": 980},
    )
    assert ok.status_code == 200
    assert _formal_count(client, h, fid) == 4

    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    blocked_again = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 300, "temp_c": 760},
    )
    assert blocked_again.status_code == 409
    assert _formal_count(client, h, fid) == 4


def test_stop_requires_firing_state(client):
    """非烧成中（草稿）不得停窑。"""
    h = _headers(client)
    r = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": f"F-KF08-D-{uuid.uuid4().hex[:8]}",
            "target_peak_c": 1250,
        },
    )
    fid = r.json()["id"]
    bad = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert bad.status_code == 400

    missing = client.post("/api/firings/999999/stop", headers=h, json={})
    assert missing.status_code == 404


def test_double_stop_and_resume_without_stop_rejected(client):
    """重复停窑幂等拒绝；未停窑复窑同样拒绝。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    first = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert first.status_code == 200
    second = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert second.status_code == 409

    client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    resume_again = client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    assert resume_again.status_code == 409


def test_stopped_firing_can_still_seal_and_finish(client):
    """停窑冻结的是补点，不阻断封存与结束窑次主链。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 60})
    seal = client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})
    assert seal.status_code == 200
    finish = client.post(f"/api/firings/{fid}/finish", headers=h, json={})
    assert finish.status_code == 200
    assert finish.json()["state"] == "finished"


def test_stop_blocks_thermo_stub_path_too(client):
    """走测温仪空桩的采集路径同样被停窑闸拦截，空桩不能成为旁路。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 250, "temp_c": 880, "use_stub": True},
    )
    assert blocked.status_code == 409
    assert "停窑" in blocked.json()["detail"]
    assert _formal_count(client, h, fid) == 3


def test_stop_upsert_must_not_mutate_existing_formal_row(client):
    """停窑态对既有分钟轴的 upsert 也必须整笔拒，原行温度与来源不变。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    curve_before = client.get(f"/api/curves/{fid}", headers=h).json()
    target = next(p for p in curve_before["points"] if p["minute_offset"] == 180)
    original_temp = target["temp_c"]
    original_source = target["source"]

    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 180, "temp_c": 999},
    )
    assert blocked.status_code == 409

    curve_after = client.get(f"/api/curves/{fid}", headers=h).json()
    same = next(p for p in curve_after["points"] if p["minute_offset"] == 180)
    assert same["temp_c"] == original_temp
    assert same["source"] == original_source
    assert len(curve_after["points"]) == len(curve_before["points"]) == 3


def test_repeated_late_writes_all_rejected(client):
    """停窑戳后连续多笔补写全部事故，正式行数恒为停窑时刻存量。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    for minute in (240, 300, 360, 420):
        r = client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": 800},
        )
        assert r.status_code == 409
    assert _formal_count(client, h, fid) == 3


def test_stop_flips_kiln_status_and_resume_restores(client):
    """停窑把窑炉置冷却、复窑回在烧；停窑戳随复窑清除。"""
    h = _headers(client)
    fid = _open_firing(client, h)
    firing = client.get(f"/api/firings/{fid}", headers=h).json()
    kiln_id = firing["kiln_id"]

    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    kiln_cooling = client.get("/api/kilns", headers=h).json()["items"]
    kiln = next(k for k in kiln_cooling if k["id"] == kiln_id)
    assert kiln["status"] == "cooling"

    resume = client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    assert resume.status_code == 200
    assert resume.json()["stopped_at"] is None
    kiln_firing = next(k for k in client.get("/api/kilns", headers=h).json()["items"] if k["id"] == kiln_id)
    assert kiln_firing["status"] == "firing"


def test_non_chief_role_subject_to_same_stop_gate(client):
    """司炉角色同样受停窑补点闸约束，鉴权栈维持现网令牌形态。"""
    h = _headers(client, "firer")
    # 司炉可登录
    me = client.get("/api/me", headers=h).json()
    assert me["role"] == "firer"
    fid = _open_firing(client, h)
    stop = client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    assert stop.status_code == 200
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 270, "temp_c": 900},
    )
    assert blocked.status_code == 409
    assert _formal_count(client, h, fid) == 3
