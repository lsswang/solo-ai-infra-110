"""竞争风险下的累积发生率核验算法。

三台"去向"：
  - 疲劳剥落 FATIGUE ：关注事件（用来备货的失效率）
  - 主动换新 REPLACED：竞争事件，提前退出在险机群
  - 在役运转 RUNNING ：右删失，只在其观测小时之前处于在险集

采用 Aalen–Johansen 估计量（多状态 Kaplan–Meier 的竞争风险版本）。
对事件小时 t，在险集 n(t) 先扣除当时删失的在役轴承，再处理事件。为同时
拿到浮点性能与"三项之和严格为一"的可复算性，比例用整数计数器维护，
每个阶梯点按 (计数器 / 总台数) 精确归一化：

    w(t) = 1 - (f_cnt(t) + r_cnt(t)) / N        # 完好留存权重
    F(t) = f_cnt(t) / N,  R(t) = r_cnt(t) / N
    f_cnt(t) = f_cnt(t-) + w(t-) * df / n(t)    # 计数可为小数（含权重）

构造上保证：
  * F、R 单调不减；S = 1 - F - R 单调不增（在险集只被退出事件消耗）；
  * 任意节点 F + R + S 严格等于 1（S 为残差，同一次除法得出，无累加漂移）；
  * 批次内既无未满期在役退出、也无主动换新时，结果精确退化为疲劳台数 /
    总台数的朴素占比（退化分支直接用整数台数相除）。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

from .model import HORIZON_25K, CurvePoint, State


@dataclass(frozen=True, slots=True)
class Curve:
    """阶梯累积曲线，times 严格升序，各数组按下标对齐。"""

    total: int
    times: tuple[int, ...]
    fatigue: tuple[float, ...]
    replaced: tuple[float, ...]
    is_degenerate: bool
    naive_failure_fraction: float

    def value_at(self, hours: int) -> CurvePoint:
        """右连续阶梯取值：返回 hours 时刻（含当时事件）的三项比例。"""
        idx = bisect_right(self.times, hours) - 1
        if idx < 0:
            return CurvePoint(hours=hours, fatigue=0.0, replaced=0.0, running=1.0)
        f = self.fatigue[idx]
        r = self.replaced[idx]
        return CurvePoint(hours=hours, fatigue=f, replaced=r, running=1.0 - f - r)

    def points(self) -> tuple[CurvePoint, ...]:
        return tuple(
            CurvePoint(hours=t, fatigue=f, replaced=r, running=1.0 - f - r)
            for t, f, r in zip(self.times, self.fatigue, self.replaced)
        )


def build_curve(records, horizon: int = HORIZON_25K) -> Curve:
    """根据 (hours, State) 记录序列构建 Aalen-Johansen 阶梯曲线。

    records 可任意顺序；相同小时的事件按合计计数一次性处理，结果只依赖
    每台轴承的最终状态，与灌入顺序、分片方式无关。
    """
    event_f: dict[int, int] = {}
    event_r: dict[int, int] = {}
    censored: dict[int, int] = {}
    n_fatigue = 0
    total = 0
    FATIGUE = State.FATIGUE
    REPLACED = State.REPLACED

    for hours, state in records:
        total += 1
        if state is FATIGUE:
            event_f[hours] = event_f.get(hours, 0) + 1
            n_fatigue += 1
        elif state is REPLACED:
            event_r[hours] = event_r.get(hours, 0) + 1
        else:  # RUNNING：在其观测小时处右删失
            censored[hours] = censored.get(hours, 0) + 1

    naive = (n_fatigue / total) if total else 0.0
    if total == 0:
        return Curve(0, (), (), (), False, 0.0)

    # 退化判定：评估窗口内既没有主动换新，也没有未满期在役退出。
    early_censor = any(t < horizon for t in censored)
    replaced_in_window = any(t <= horizon for t in event_r)
    if not early_censor and not replaced_in_window:
        # 朴素占比：失效台数 / 总台数；终点精确等于整数台数之比，
        # 与"无干扰批次回归简单失效台数占比"的要求逐位一致。
        times = sorted(event_f)
        cum = 0
        fs: list[float] = []
        rs: list[float] = []
        for t in times:
            cum += event_f[t]
            fs.append(cum / total)
            rs.append(0.0)
        return Curve(total, tuple(times), tuple(fs), tuple(rs), True, naive)

    times = sorted(set(event_f) | set(event_r) | set(censored))
    at_risk = total
    # 比例计数器（量纲为"台数"，因含存活权重可为小数）
    f_cnt = 0.0
    r_cnt = 0.0
    fs: list[float] = []
    rs: list[float] = []
    out_times: list[int] = []
    f_get = event_f.get
    r_get = event_r.get
    c_get = censored.get

    for t in times:
        # 同一小时：在役删失先退出在险集，事件再在缩小后的在险集上发生。
        at_risk -= c_get(t, 0)
        df = f_get(t, 0)
        dr = r_get(t, 0)
        if df == 0 and dr == 0:
            continue  # 纯删失小时：比例不变，不产生阶梯点
        survive_cnt = total - f_cnt - r_cnt
        if at_risk > 0:
            f_cnt += survive_cnt * df / at_risk
            r_cnt += survive_cnt * dr / at_risk
        at_risk -= df + dr
        # 同一分母一次除法，残差 S = 1 - F - R 与之严格配平
        f = f_cnt / total
        r = r_cnt / total
        out_times.append(t)
        fs.append(f)
        rs.append(r)

    return Curve(total, tuple(out_times), tuple(fs), tuple(rs), False, naive)
