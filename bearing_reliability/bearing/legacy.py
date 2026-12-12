"""老旧统计脚本的两种错误口径（用于复现风险虚高，切勿用于真实备货）。

错误口径一  drop_running_naive：
    把未满期在役记录统统删掉，再用 失效台数 / 留下台数 算占比。
    在役轴承是"尚未出事"而不是"不会出事"，删样本直接缩小分母，
    失效率被系统性抬高。

错误口径二  replaced_as_censor_km：
    把主动换新视作普通中途断联（右删失），单事件 Kaplan–Meier 后
    取 1-S(25k)。换新轴承在竞争风险下本会占掉一部分在险份额、对疲劳
    事件起"保护"作用；当成普通删失后这份保护被忽略，疲劳风险被拔高。

正确口径见 estimator.build_curve（Aalen–Johansen 竞争风险估计）。
"""

from __future__ import annotations

from .model import HORIZON_25K, State


def drop_running_naive(records, horizon: int = HORIZON_25K) -> float:
    """错误一：剔除全部在役样本后的失效台数占比。"""
    kept = [(h, s) for h, s in records if s != State.RUNNING and h <= horizon]
    denom = len(kept)
    if denom == 0:
        return 0.0
    fails = sum(1 for _, s in kept if s == State.FATIGUE)
    return fails / denom


def replaced_as_censor_km(records, horizon: int = HORIZON_25K) -> float:
    """错误二：主动换新按普通断联处理的 Kaplan–Meier 1-S(25k)。"""
    # 疲劳 -> 事件；换新、在役 -> 右删失
    events: dict[int, int] = {}
    cens: dict[int, int] = {}
    n = 0
    for h, s in records:
        if h > horizon:
            continue
        n += 1
        if s == State.FATIGUE:
            events[h] = events.get(h, 0) + 1
        else:
            cens[h] = cens.get(h, 0) + 1
    if n == 0:
        return 0.0
    times = sorted(set(events) | set(cens))
    at_risk = n
    survival = 1.0
    for t in times:
        d = events.get(t, 0)
        c = cens.get(t, 0)
        if d:
            survival *= 1.0 - d / at_risk
        at_risk -= d + c
    return 1.0 - survival
