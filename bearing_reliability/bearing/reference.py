"""独立分数核算参照。

与 estimator.build_curve 完全独立的另一条代码路径：全程使用
fractions.Fraction 精确有理数运算，不使用浮点，仅在最终比对时转 float。
两条路径在同一批 (hours, state) 记录上必须严密吻合（误差仅来自最终的
有理数 -> float 转换）。
"""

from __future__ import annotations

from fractions import Fraction
from typing import Iterable

from .model import HORIZON_25K, State


def reference_curve(
    records: Iterable[tuple[int, State]], horizon: int = HORIZON_25K
) -> list[tuple[int, Fraction, Fraction]]:
    """返回 [(hours, 疲劳累计F, 换新累计R), ...]，F+R+S 恒为 1。"""
    f_count: dict[int, int] = {}
    r_count: dict[int, int] = {}
    c_count: dict[int, int] = {}
    n_total = n_f = n_r = 0

    for hours, state in records:
        n_total += 1
        if state == State.FATIGUE:
            f_count[hours] = f_count.get(hours, 0) + 1
            n_f += 1
        elif state == State.REPLACED:
            r_count[hours] = r_count.get(hours, 0) + 1
            n_r += 1
        else:
            c_count[hours] = c_count.get(hours, 0) + 1

    if n_total == 0:
        return []

    early_censor = any(t < horizon for t in c_count)
    replaced_in_window = any(t <= horizon for t in r_count)
    if not early_censor and not replaced_in_window:
        # 与主路径相同的退化规则：精确朴素占比
        out = []
        cum = 0
        for t in sorted(f_count):
            cum += f_count[t]
            out.append((t, Fraction(cum, n_total), Fraction(0)))
        return out

    times = sorted(set(f_count) | set(r_count) | set(c_count))
    at_risk = n_total
    cum_f = Fraction(0)
    cum_r = Fraction(0)
    out: list[tuple[int, Fraction, Fraction]] = []

    for t in times:
        at_risk -= c_count.get(t, 0)
        df = f_count.get(t, 0)
        dr = r_count.get(t, 0)
        if df == 0 and dr == 0:
            continue
        survive = Fraction(1) - cum_f - cum_r
        if at_risk > 0:
            cum_f += survive * Fraction(df, at_risk)
            cum_r += survive * Fraction(dr, at_risk)
        at_risk -= df + dr
        out.append((t, cum_f, cum_r))
    return out


def reference_rates_at(
    records: Iterable[tuple[int, State]], hours: int, horizon: int = HORIZON_25K
) -> tuple[Fraction, Fraction, Fraction]:
    """任意小时节点的 (疲劳, 换新, 在役留存) 精确比例，三者之和恰为 1。"""
    curve = reference_curve(list(records), horizon)
    f = Fraction(0)
    r = Fraction(0)
    for t, tf, tr in curve:
        if t <= hours:
            f, r = tf, tr
        else:
            break
    return f, r, Fraction(1) - f - r
