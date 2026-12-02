#!/usr/bin/env python3
"""kilnfire-08 并发双请求脚本：停窑 vs 正式补点抢「停窑补点互斥」。

用法（独立临时库，不碰现网 data/kilnfire.db）：

    python scripts/race_kf_f08_stop.py            # 直接对 ASGI 应用并发（默认 20 轮）
    python scripts/race_kf_f08_stop.py --rounds 50
    python scripts/race_kf_f08_stop.py --base-url http://127.0.0.1:12640  # 打已起的服务

退出码：0 表示全部轮次满足互斥（停窑成功则补点必败，且停窑戳后无正式行）；
        1 表示复现「无锁双成」事故。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _build_isolated_client():
    db_dir = tempfile.mkdtemp(prefix="kf08_race_")
    os.environ["KILNFIRE_DB"] = str(Path(db_dir) / "race.db")
    from backend import auth, db
    from app import create_app, seed_if_empty
    from fastapi.testclient import TestClient

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()
    return TestClient(create_app())


class Http:
    """统一 TestClient / httpx 两种后端的最小调用面。"""

    def __init__(self, client, base_url: str | None, token: str):
        self.client = client
        self.base_url = base_url
        self.headers = {"Authorization": f"Bearer {token}"}

    def post(self, path, payload):
        if self.base_url:
            r = self.client.post(f"{self.base_url}{path}", headers=self.headers, json=payload)
        else:
            r = self.client.post(path, headers=self.headers, json=payload)
        try:
            return r.status_code, r.json()
        except Exception:  # noqa: BLE001
            return r.status_code, {}

    def get(self, path):
        if self.base_url:
            r = self.client.get(f"{self.base_url}{path}", headers=self.headers)
        else:
            r = self.client.get(path, headers=self.headers)
        return r.json()


def _login_http(base_url):
    if base_url:
        import httpx

        client = httpx.Client(timeout=10)
        r = client.post(
            f"{base_url}/api/login",
            json={"username": "chief", "password": "kiln-demo"},
        )
        r.raise_for_status()
        token = r.json()["token"]
    else:
        client = _build_isolated_client()
        r = client.post("/api/login", json={"username": "chief", "password": "kiln-demo"})
        token = r.json()["token"]
    return client, token


def _prepare_firing(http: Http) -> int:
    http.post("/api/stubs/thermo", {"connected": True, "last_temp_c": 820})
    http.post("/api/stubs/humidity", {"connected": True, "rh_pct": 41})
    _, body = http.post(
        "/api/firings",
        {
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": f"F-RACE-{uuid.uuid4().hex[:8]}",
            "target_peak_c": 1250,
        },
    )
    return body["id"]


def _seed_three_points_and_start(http: Http, fid: int) -> None:
    for minute, temp in [(0, 30), (60, 520), (180, 1240)]:
        status, _ = http.post(f"/api/curves/{fid}/points", {"minute_offset": minute, "temp_c": temp})
        assert status == 200
    status, _ = http.post(f"/api/firings/{fid}/start", {})
    assert status == 200


def run_round(http_factory, fid: int, late_minute: int) -> dict:
    barrier = threading.Barrier(2)
    result: dict = {}

    def stop_call():
        http = http_factory()
        barrier.wait()
        result["stop"], _ = http.post(f"/api/firings/{fid}/stop", {})

    def point_call():
        http = http_factory()
        barrier.wait()
        result["point"], _ = http.post(
            f"/api/curves/{fid}/points",
            {"minute_offset": late_minute, "temp_c": 880},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(stop_call)
        f2 = pool.submit(point_call)
        f1.result()
        f2.result()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="kilnfire-08 停窑/补点并发互斥双请求脚本")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--base-url", default=None, help="留空则用隔离临时库直驱 ASGI")
    args = parser.parse_args()

    client, token = _login_http(args.base_url)

    if args.base_url:
        def http_factory():
            import httpx

            return Http(httpx.Client(timeout=10), args.base_url, token)
    else:
        def http_factory():
            return Http(client, None, token)

    double_wins = 0
    late_rows = 0
    for idx in range(args.rounds):
        http = http_factory()
        fid = _prepare_firing(http)
        _seed_three_points_and_start(http, fid)
        outcome = run_round(http_factory, fid, 240 + idx)

        curve = http.get(f"/api/curves/{fid}")
        stopped_at = curve["firing"].get("stopped_at")
        points = curve["points"]
        shadow = curve.get("shadow_edits", [])

        double = False
        if stopped_at is not None:
            for p in points:
                if p.get("created_at") and p["created_at"] >= stopped_at and p["minute_offset"] >= 240:
                    double = True
                    late_rows += 1
        double_wins += int(double)
        if shadow:
            print(f"[round {idx}] 事故：停窑补点落入影子簿 {len(shadow)} 行（甲乙混搭）")
        print(
            f"[round {idx:02d}] stop={outcome['stop']} point={outcome['point']} "
            f"stopped_at={stopped_at} points={len(points)} double_win={double}"
        )

    print("=" * 60)
    print(f"轮次={args.rounds} 无锁双成={double_wins} 停窑戳后正式行={late_rows}")
    if double_wins or late_rows:
        print("结论：互斥闸失效，停窑后存在正式测温点写入（事故）")
        return 1
    print("结论：停窑补点互斥成立，停窑戳后正式点零新增")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
