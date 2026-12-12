"""确定性合成台账生成器。

生成的场景含四类风场批次，并刻意夹带重传、低版次旧件与滞后复检修订：
  * 竞争风险批次（大量在役 + 主动换新）：正确口径在红线之下，旧口径越线；
  * 复检翻越红线批次：滞后数周补录的拆解复检把真实疲劳失效率顶破 14%；
  * 朴素批次：无在役退出也无主动换新，结果须回归失效台数朴素占比；
  * 邻场批次：未冻结、资金充沛，红线越线后正常批复。

全部随机数来自固定种子的本地 LCG，不依赖全局 random，保证可复现、
可分片、乱序一致。
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from .model import Event, State

HORIZON = 25_000


@dataclass(frozen=True, slots=True)
class FarmSpec:
    farm: str
    turbine: str
    n: int
    lambda_f: float      # 疲劳剥落强度
    lambda_r: float      # 主动换新强度
    lambda_c: float      # 在役观测（右删失）强度
    late_fatigue: int = 0   # 复检滞后补录、由在役改判疲劳的台数


def _simulate(rng: random.Random, spec: FarmSpec):
    """生成每台轴承 (id, hours, state) 的真实最终态及复检改判 id 集合。"""
    out = []
    for i in range(spec.n):
        bid = f"{spec.farm}-B{i:05d}"
        tf = rng.expovariate(spec.lambda_f)
        tr = rng.expovariate(spec.lambda_r)
        tc = rng.expovariate(spec.lambda_c)
        m = min(tf, tr, tc)
        if m >= HORIZON:
            out.append((bid, HORIZON, State.RUNNING))
        elif m == tf:
            out.append((bid, max(1, int(tf)), State.FATIGUE))
        elif m == tr:
            out.append((bid, max(1, int(tr)), State.REPLACED))
        else:
            out.append((bid, max(1, int(tc)), State.RUNNING))
    # 滞后拆解复检：前 late_fatigue 台在役轴承被改判为疲劳剥落
    flip_set: set[str] = set()
    for k, (bid, hours, state) in enumerate(out):
        if len(flip_set) >= spec.late_fatigue:
            break
        if state == State.RUNNING:
            out[k] = (bid, max(1, hours - rng.randint(50, 2000)), State.FATIGUE)
            flip_set.add(bid)
    return out, flip_set


def generate_events(specs: list[FarmSpec], seed: int = 20261212) -> list[Event]:
    """生成含重传/旧版次/滞后修订的事件流。

    每个真实态先以 v1 上报；约 15% 轴承产生一条完全相同的重传（同版次，
    应被消解）；约 10% 产生一条低版次旧件（v0 的旧内容，应被压制）；
    被复检改判的轴承先以在役 v1 上报，再补发高版次 v2 修订。
    """
    rng = random.Random(seed)
    events: list[Event] = []
    for spec in specs:
        finals, flip_set = _simulate(rng, spec)

        for bid, hours, state in finals:
            if bid in flip_set:
                # 初报在役（拆解信息尚未到位），v2 才补录疲劳真相
                initial_hours = rng.randint(8000, HORIZON - 1)
                events.append(
                    Event(bid, 1, spec.farm, spec.turbine, initial_hours, State.RUNNING)
                )
                events.append(
                    Event(bid, 2, spec.farm, spec.turbine, hours, state)
                )
            else:
                events.append(Event(bid, 1, spec.farm, spec.turbine, hours, state))

            # 低版次旧件：v0，内容过时，必须被 v1/v2 压制
            if rng.random() < 0.10:
                events.append(
                    Event(bid, 0, spec.farm, spec.turbine,
                          rng.randint(1000, 5000), State.RUNNING)
                )
            # 完全相同的重传（针对当前最高版次内容）
            if rng.random() < 0.15:
                if bid in flip_set:
                    events.append(
                        Event(bid, 2, spec.farm, spec.turbine, hours, state)
                    )
                else:
                    events.append(
                        Event(bid, 1, spec.farm, spec.turbine, hours, state)
                    )
    return events


def default_specs() -> list[FarmSpec]:
    """四条验收主线共用的标准场景。"""
    return [
        # 竞争风险：正确 11.9% < 红线；旧口径误判越线
        FarmSpec("FARM_NORTH", "GW4.5", 6000, 8e-6, 4e-5, 6e-6),
        # 复检滞后补录后翻越 14% 红线（约 10% 台数由在役改判疲劳，
        # 复检前 25k 疲劳率约 3%，补录后约 14.05%）
        FarmSpec("FARM_EAST", "GW6.25", 3000, 1.5e-6, 1.2e-5, 5e-6, late_fatigue=300),
        # 朴素批次：无换新、无未满期在役退出（在役均满 25k）
        FarmSpec("FARM_SOUTH", "GW8.0", 1200, 6e-6, 1e-12, 1e-12),
        # 邻场：越线但未冻结、预算充沛，正常批复
        FarmSpec("FARM_WEST", "GW5.0", 2500, 1.0e-5, 1.0e-12, 1.0e-12),
    ]
