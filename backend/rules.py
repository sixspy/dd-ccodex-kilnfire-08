"""窑次业务规则校验（供服务调用）。"""
from __future__ import annotations

from typing import Any


class RuleError(ValueError):
    pass


# kilnfire-08：甲写法专用错误文案。停窑补点不进影子簿（禁止甲乙混搭），
# 只允许同事务硬拒，复窑前任何正式点写入一律按事故处理。
STOP_POINT_DETAIL = "窑次已停窑，停窑戳后禁补写正式测温点（复窑前正式点一律拒收）"


def assert_firing_collectable(firing: dict[str, Any]) -> None:
    """停窑态与正式测温点联剔：firing.stopped_at 非空即冻结正式采集。"""
    if firing is not None and firing.get("stopped_at"):
        raise RuleError(STOP_POINT_DETAIL)


def assert_peak_within_kiln(kiln_max: float, target_peak: float, margin: float = 20.0) -> None:
    if target_peak > kiln_max - margin:
        raise RuleError(f"目标峰温 {target_peak} 接近或超过窑炉上限 {kiln_max}")


def assert_points_monotonic_time(points: list[dict[str, Any]]) -> None:
    prev = -1
    for p in sorted(points, key=lambda x: x["minute_offset"]):
        if p["minute_offset"] < prev:
            raise RuleError("测温点时间轴乱序")
        prev = p["minute_offset"]


def assert_enough_points(points: list[dict[str, Any]], minimum: int = 3) -> None:
    if len(points) < minimum:
        raise RuleError(f"测温点不足 {minimum} 笔")


def peak_of(points: list[dict[str, Any]]) -> float:
    if not points:
        return 0.0
    return max(float(p["temp_c"]) for p in points)


def cooling_rate_ok(points: list[dict[str, Any]], max_drop_per_hour: float = 200.0) -> bool:
    ordered = sorted(points, key=lambda x: x["minute_offset"])
    if len(ordered) < 2:
        return True
    for a, b in zip(ordered, ordered[1:]):
        dt_h = max((b["minute_offset"] - a["minute_offset"]) / 60.0, 1e-6)
        drop = a["temp_c"] - b["temp_c"]
        if drop > 0 and drop / dt_h > max_drop_per_hour:
            return False
    return True


def grade_weight(grade: str) -> float:
    return {"优等": 1.0, "合格": 0.85, "次品": 0.4, "废品": 0.0}.get(grade, 0.0)


def lot_value_score(grade: str, qty: int) -> float:
    return grade_weight(grade) * max(qty, 0)
