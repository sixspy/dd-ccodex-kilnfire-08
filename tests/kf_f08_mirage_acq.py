"""kilnfire-08 失败测乙：测温曲线页不得把停窑映成「可采集」假绿。

缝针辛：停窑态与测温点分册对读——曲线接口必须同时给出停窑戳、采集闸门、
末笔合法点（含落库时刻），前端据同一载荷渲染，禁止曲线页单独提示字交差。

补叙辛：停窑禁止补点正式点与停窑态联剔；停窑时间戳与末笔测温点必须同屏对照。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
CURVE_VIEW = ROOT / "frontend" / "js" / "views" / "curve_seal.js"
FIRING_VIEW = ROOT / "frontend" / "js" / "views" / "firing_board.js"


@pytest.fixture()
def client(tmp_path):
    dbfile = tmp_path / f"kf08_mirage_{uuid.uuid4().hex}.db"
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


def _headers(client):
    r = client.post("/api/login", json={"username": "chief", "password": "kiln-demo"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _started_firing(client, h):
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 820})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 41})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": f"F-KF08-M-{uuid.uuid4().hex[:8]}",
            "target_peak_c": 1250,
        },
    ).json()["id"]
    for minute, temp in [(0, 30), (90, 700), (210, 1230)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    client.post(f"/api/firings/{fid}/start", headers=h, json={})
    return fid


def test_curve_payload_honestly_exposes_collection_gate(client):
    """曲线接口同时给停窑态、采集闸门、末笔点落库时刻——分册对读，不许只回提示字。"""
    h = _headers(client)
    fid = _started_firing(client, h)

    live = client.get(f"/api/curves/{fid}", headers=h).json()
    assert live["firing"]["stopped_at"] is None
    assert live["collection"]["collectable"] is True
    assert live["collection"]["stopped"] is False
    last = live["last_point"]
    assert last is not None
    assert last["minute_offset"] == 210
    assert last["created_at"]  # 末笔合法点须带落库时刻，才能与停窑戳对读

    stop = client.post(f"/api/firings/{fid}/stop", headers=h, json={}).json()
    payload = client.get(f"/api/curves/{fid}", headers=h).json()

    # 停窑后闸门必须诚实翻红，禁止假绿
    assert payload["firing"]["stopped_at"] == stop["stopped_at"]
    assert payload["collection"]["stopped"] is True
    assert payload["collection"]["collectable"] is False
    assert "停窑" in payload["collection"]["reason"]

    # 停窑戳与末笔测温点同载荷对照：末笔合法点早于停窑戳
    assert payload["last_point"]["id"] == last["id"]
    assert payload["last_point"]["created_at"] < payload["firing"]["stopped_at"]
    assert payload["last_point"]["minute_offset"] == 210
    assert payload["last_point"]["temp_c"] == 1230
    assert payload["last_point"]["firing_id"] == fid

    # 拒写后载荷不被污染：正式点不增、影子簿不接停窑补点
    blocked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 260, "temp_c": 900},
    )
    assert blocked.status_code == 409
    reloaded = client.get(f"/api/curves/{fid}", headers=h).json()
    assert reloaded["collection"]["collectable"] is False
    assert len(reloaded["points"]) == 3
    assert reloaded["shadow_edits"] == []
    assert reloaded["last_point"]["id"] == last["id"]


def test_resume_flips_gate_back_without_fake_history(client):
    """复窑翻回可采集；停窑期间不存在被映绿的补点。"""
    h = _headers(client)
    fid = _started_firing(client, h)
    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    frozen = client.get(f"/api/curves/{fid}", headers=h).json()
    assert frozen["collection"]["collectable"] is False

    client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    reopened = client.get(f"/api/curves/{fid}", headers=h).json()
    assert reopened["firing"]["stopped_at"] is None
    assert reopened["collection"]["collectable"] is True
    assert reopened["collection"]["stopped"] is False
    assert len(reopened["points"]) == len(frozen["points"]) == 3


def test_curve_view_binds_gate_instead_of_static_green():
    """前端测温曲线页：写入按钮须绑定采集闸门禁用态，停窑不得恒绿可点。"""
    view = CURVE_VIEW.read_text(encoding="utf-8")

    # 必须消费后端闸门字段，而非把写入按钮写死为可点
    assert "data.collection.collectable" in view
    assert ":disabled" in view
    # 停窑态徽标按闸门翻色，禁止恒显 tag-ok 假绿
    assert "data.collection.stopped" in view
    assert "tag-bad" in view


def test_curve_view_shows_stop_stamp_and_last_point_together():
    """停窑时间戳与末笔测温点必须同屏对照，禁止曲线页单独提示交差。"""
    view = CURVE_VIEW.read_text(encoding="utf-8")
    # 同一面板区块内同时出现停窑戳与末笔点落库时刻绑定
    assert "data.firing.stopped_at" in view
    assert "data.last_point" in view
    assert "created_at" in view


def test_firing_board_exposes_stop_resume_controls():
    """窑次看板页须有停窑/复窑入口并展示停窑戳，而不是只改一句提示字。"""
    view = FIRING_VIEW.read_text(encoding="utf-8")
    assert "/stop" in view
    assert "/resume" in view
    assert "stopped_at" in view


def test_every_returned_point_carries_created_at_for_comparison(client):
    """分册对读的前提：每笔正式点都带落库时刻，否则无法与停窑戳同屏对照。"""
    h = _headers(client)
    fid = _started_firing(client, h)
    payload = client.get(f"/api/curves/{fid}", headers=h).json()
    assert len(payload["points"]) == 3
    for p in payload["points"]:
        assert p["created_at"]
    ordered = sorted(payload["points"], key=lambda p: p["created_at"])
    assert ordered[-1]["id"] == payload["last_point"]["id"]


def test_gate_reason_never_claims_collectable_when_stopped(client):
    """闸门理由文案在停窑态不得出现任何「可采集」假绿措辞。"""
    h = _headers(client)
    fid = _started_firing(client, h)
    live = client.get(f"/api/curves/{fid}", headers=h).json()
    assert live["collection"]["collectable"] is True

    client.post(f"/api/firings/{fid}/stop", headers=h, json={})
    stopped = client.get(f"/api/curves/{fid}", headers=h).json()
    assert stopped["collection"]["collectable"] is False
    assert "可采集" not in stopped["collection"]["reason"]
    assert stopped["collection"]["reason"]

    client.post(f"/api/firings/{fid}/resume", headers=h, json={})
    reopened = client.get(f"/api/curves/{fid}", headers=h).json()
    assert reopened["collection"]["collectable"] is True
    assert reopened["collection"]["stopped"] is False
