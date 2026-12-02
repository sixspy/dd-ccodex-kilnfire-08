"""烧成窑次起停与状态。"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import auth, db
from backend import kiln_svc, stubs_humidity, stubs_thermo

router = APIRouter(prefix="/api/firings", tags=["firings"])


class FiringIn(BaseModel):
    kiln_id: int
    cart_id: int
    glaze_batch_id: int | None = None
    run_no: str
    target_peak_c: float = Field(gt=400, lt=1500)
    note: str = ""


@router.get("")
def list_firings(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        items = db.rows(
            conn,
            """
            SELECT f.*, k.code AS kiln_code, c.code AS cart_code, g.batch_no AS glaze_batch_no
            FROM firings f
            JOIN kilns k ON k.id=f.kiln_id
            JOIN carts c ON c.id=f.cart_id
            LEFT JOIN glaze_batches g ON g.id=f.glaze_batch_id
            ORDER BY f.id DESC
            """,
        )
        return {"items": items}
    finally:
        conn.close()


@router.get("/{firing_id}")
def get_firing(firing_id: int, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not row:
            raise HTTPException(status_code=404, detail="窑次不存在")
        return row
    finally:
        conn.close()


@router.post("")
def create_firing(body: FiringIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        kiln_svc.require_kiln(conn, body.kiln_id)
        cart = db.one(conn, "SELECT * FROM carts WHERE id=?", (body.cart_id,))
        if not cart:
            raise HTTPException(status_code=404, detail="窑车不存在")
        if body.glaze_batch_id:
            glaze = db.one(conn, "SELECT * FROM glaze_batches WHERE id=?", (body.glaze_batch_id,))
            if not glaze or glaze["status"] != "open":
                raise HTTPException(status_code=400, detail="釉料批次不可用")
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            """
            INSERT INTO firings(kiln_id, cart_id, glaze_batch_id, run_no, state, sealed,
              target_peak_c, created_at, note)
            VALUES (?,?,?,?, 'draft', 0, ?, ?, ?)
            """,
            (
                body.kiln_id,
                body.cart_id,
                body.glaze_batch_id,
                body.run_no,
                body.target_peak_c,
                now,
                body.note,
            ),
        )
        fid = cur.lastrowid
        conn.execute("UPDATE carts SET status='loaded' WHERE id=?", (body.cart_id,))
        db.audit(conn, user["username"], "firing.create", f"firing:{fid}", body.model_dump())
        conn.commit()
        return db.one(conn, "SELECT * FROM firings WHERE id=?", (fid,))
    finally:
        conn.close()


@router.post("/{firing_id}/start")
def start_firing(firing_id: int, user=Depends(auth.current_user)):
    """起烧要求测温仪空桩已接通；湿度空桩须可读（禁缓存顶替）。"""
    conn = db.connect()
    try:
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not row:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if row["state"] not in {"draft", "ready"}:
            raise HTTPException(status_code=400, detail="当前状态不可起烧")
        if not stubs_thermo.is_connected(conn):
            raise HTTPException(status_code=409, detail="测温仪空桩未接通，禁止起烧")
        if not stubs_humidity.is_connected(conn):
            raise HTTPException(status_code=409, detail="湿度空桩未接通，禁止起烧")
        conn.execute("UPDATE firings SET state='firing' WHERE id=?", (firing_id,))
        conn.execute("UPDATE kilns SET status='firing' WHERE id=?", (row["kiln_id"],))
        db.audit(conn, user["username"], "firing.start", f"firing:{firing_id}", {})
        conn.commit()
        return db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    finally:
        conn.close()


@router.post("/{firing_id}/finish")
def finish_firing(firing_id: int, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not row:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if row["state"] not in {"firing", "sealed"}:
            raise HTTPException(status_code=400, detail="非烧成中")
        if not row["sealed"]:
            raise HTTPException(status_code=409, detail="曲线未封存，禁止结束窑次")
        conn.execute("UPDATE firings SET state='finished' WHERE id=?", (firing_id,))
        conn.execute("UPDATE kilns SET status='cooling' WHERE id=?", (row["kiln_id"],))
        db.audit(conn, user["username"], "firing.finish", f"firing:{firing_id}", {})
        conn.commit()
        return db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    finally:
        conn.close()


@router.post("/{firing_id}/stop")
def stop_firing(firing_id: int, user=Depends(auth.current_user)):
    """停窑：同事务钉停窑戳并把窑炉置冷却。

    kilnfire-08 甲写法：停窑态校验与正式测温点插入共用同一 SQLite 写锁
    （BEGIN IMMEDIATE），停窑提交后任何补点事务都能读到 stopped_at 并被拒，
    不存在「先读在烧、停窑插队、补点照落」的无锁双成窗口。
    复窑前禁止任何正式点写入；停窑补点不进影子簿。
    """
    conn = db.connect()
    try:
        db.begin_write(conn)
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not row:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if row["state"] != "firing":
            raise HTTPException(status_code=400, detail="非烧成中，不可停窑")
        if row["stopped_at"]:
            raise HTTPException(status_code=409, detail="窑次已停窑，禁止重复落停窑戳")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE firings SET stopped_at=? WHERE id=?", (now, firing_id))
        conn.execute("UPDATE kilns SET status='cooling' WHERE id=?", (row["kiln_id"],))
        db.audit(
            conn,
            user["username"],
            "firing.stop",
            f"firing:{firing_id}",
            {"stopped_at": now},
        )
        conn.commit()
        return db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    finally:
        conn.close()


@router.post("/{firing_id}/resume")
def resume_firing(firing_id: int, user=Depends(auth.current_user)):
    """复窑：清除停窑戳、窑炉回在烧。复窑前正式点保持冻结。"""
    conn = db.connect()
    try:
        db.begin_write(conn)
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not row:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if row["state"] != "firing":
            raise HTTPException(status_code=400, detail="非烧成中，不可复窑")
        if not row["stopped_at"]:
            raise HTTPException(status_code=409, detail="窑次未停窑，无需复窑")
        conn.execute("UPDATE firings SET stopped_at=NULL WHERE id=?", (firing_id,))
        conn.execute("UPDATE kilns SET status='firing' WHERE id=?", (row["kiln_id"],))
        db.audit(conn, user["username"], "firing.resume", f"firing:{firing_id}", {})
        conn.commit()
        return db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    finally:
        conn.close()
