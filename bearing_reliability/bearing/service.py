"""多风场主轴承累积失效率核验服务。

职责：
  * 接收任意顺序、任意分片的台账事件，委托引擎消解重传与低版次旧件；
  * 为当前数据核算确定性"数据版号"（对每台轴承最高版次真实态做规范
    SHA-256 摘要）；乱序、拆片灌入只要最终每台轴承态相同，版号即相同；
  * 输出各风场机型在 25,000h 的疲劳/换新/在役三项累计比例、完整阶梯
    曲线，并附带三项之和恒为一、单调不反转的自检结论。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .engines import BaseEngine, BucketEngine
from .estimator import Curve
from .model import (
    HORIZON_25K,
    CurvePoint,
    Event,
    GroupKey,
    GroupSnapshot,
)
from .reference import reference_rates_at


@dataclass(frozen=True, slots=True)
class InvariantReport:
    """单批次曲线的不变量自检结果。"""

    group: GroupKey
    sums_to_one: bool
    monotonic: bool          # 疲劳、换新累计不减；在役留存不升
    max_abs_sum_error: float
    matches_fraction_reference: bool


class VerificationService:
    def __init__(self, engine: BaseEngine | None = None) -> None:
        self.engine: BaseEngine = engine or BucketEngine()
        self._version: str | None = None
        self._curve_cache: dict[GroupKey, Curve] = {}

    # ---------- 灌入 ----------
    def ingest(self, events) -> int:
        """灌入一批事件（可重复调用模拟分片），返回真实更新条数。"""
        applied = 0
        for ev in events:
            if self.engine.upsert(ev):
                applied += 1
        if applied:
            self._version = None
            self._curve_cache.clear()
        return applied

    def ingest_one(self, event: Event) -> bool:
        ok = self.engine.upsert(event)
        if ok:
            self._version = None
            self._curve_cache.clear()
        return ok

    # ---------- 数据版号 ----------
    def data_version(self) -> str:
        """对归并后的每台轴承真实态做规范摘要；与灌入顺序/分片无关。"""
        if self._version is not None:
            return self._version
        h = hashlib.sha256()
        for b in sorted(self.engine.all_latest(), key=lambda x: x.bearing_id):
            h.update(
                f"{b.bearing_id}|{b.version}|{b.group.farm}|{b.group.turbine}"
                f"|{b.hours}|{b.state.value}\n".encode("utf-8")
            )
        self._version = h.hexdigest()
        return self._version

    # ---------- 查询 ----------
    def groups(self) -> list[GroupKey]:
        return self.engine.groups()

    def _curve(self, group: GroupKey) -> Curve:
        c = self._curve_cache.get(group)
        if c is None:
            c = self.engine.curve(group)
            self._curve_cache[group] = c
        return c

    def value_at(self, group: GroupKey, hours: int) -> CurvePoint:
        return self._curve(group).value_at(hours)

    def snapshot(self, group: GroupKey, horizon: int = HORIZON_25K) -> GroupSnapshot:
        curve = self._curve(group)
        pt = curve.value_at(horizon)
        return GroupSnapshot(
            group=group,
            version=self.data_version(),
            n_bearings=curve.total,
            fatigue_rate_25k=pt.fatigue,
            replaced_rate_25k=pt.replaced,
            running_rate_25k=pt.running,
            curve=curve.points(),
            is_degenerate=curve.is_degenerate,
            naive_failure_fraction=curve.naive_failure_fraction,
        )

    def fatigue_rate_25k(self, group: GroupKey) -> float:
        return self._curve(group).value_at(HORIZON_25K).fatigue

    # ---------- 不变量 + 独立分数参照核对 ----------
    _EPS = 1e-12

    def check_invariants(
        self, group: GroupKey, horizon: int = HORIZON_25K
    ) -> InvariantReport:
        curve = self._curve(group)
        max_err = 0.0
        mono = True
        prev_f = prev_r = -0.0
        prev_s = 2.0
        for t, f, r in zip(curve.times, curve.fatigue, curve.replaced):
            s = 1.0 - f - r
            max_err = max(max_err, abs(f + r + s - 1.0))
            if f + self._EPS < prev_f or r + self._EPS < prev_r or s > prev_s + self._EPS:
                mono = False
            prev_f, prev_r, prev_s = f, r, s
        # 与独立分数参照严密比对（25k 节点三项比例）
        rf, rr, rs = reference_rates_at(self.engine.group_records(group), horizon)
        pt = curve.value_at(horizon)
        ref_match = (
            abs(pt.fatigue - float(rf)) < self._EPS
            and abs(pt.replaced - float(rr)) < self._EPS
            and abs(pt.running - float(rs)) < self._EPS
            and float(rf + rr + rs) == 1.0
        )
        return InvariantReport(
            group=group,
            sums_to_one=max_err <= self._EPS,
            monotonic=mono,
            max_abs_sum_error=max_err,
            matches_fraction_reference=ref_match,
        )
