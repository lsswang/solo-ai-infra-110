"""端到端演示：风险虚高复现 -> 核验服务 -> 复检翻红线 -> 签发台裁定。

运行：python3 scripts/demo.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bearing.engines import BucketEngine
from bearing.legacy import drop_running_naive, replaced_as_censor_km
from bearing.model import GroupKey
from bearing.procurement import Decision, ProcurementDesk
from bearing.service import VerificationService
from bearing.synthetic import default_specs, generate_events


def pct(x: float) -> str:
    return f"{x * 100:5.2f}%"


def main() -> None:
    events = generate_events(default_specs())
    print(f"灌入台账事件 {len(events):,} 条（含重传、低版次旧件、滞后复检修订）")

    svc = VerificationService(BucketEngine())
    svc.ingest(events)
    print(f"归并后真实轴承 {len(svc.engine.all_latest()):,} 台，"
          f"数据版号 {svc.data_version()[:16]}…\n")

    print("风场机型批次核验（25,000h 三项累计比例，和恒为 1）")
    print("-" * 78)
    for g in svc.groups():
        snap = svc.snapshot(g)
        rep = svc.check_invariants(g)
        tag = "朴素占比" if snap.is_degenerate else "竞争风险AJ"
        print(
            f"{g.farm:<12}{g.turbine:<7} n={snap.n_bearings:<6}[{tag}] "
            f"疲劳={pct(snap.fatigue_rate_25k)} 换新={pct(snap.replaced_rate_25k)} "
            f"在役={pct(snap.running_rate_25k)} "
            f"和=1:{rep.sums_to_one} 单调:{rep.monotonic} 分数参照:{rep.matches_fraction_reference}"
        )

    # 风险虚高复现
    north = GroupKey("FARM_NORTH", "GW4.5")
    recs = svc.engine.group_records(north)
    correct = svc.fatigue_rate_25k(north)
    wrong_drop = drop_running_naive(recs)
    wrong_km = replaced_as_censor_km(recs)
    print("\n老旧脚本风险虚高复现（FARM_NORTH）")
    print("-" * 78)
    print(f"  正确 Aalen-Johansen 竞争风险口径 : {pct(correct)}")
    print(f"  旧口径①剔除在役样本后算占比       : {pct(wrong_drop)} "
          f"（虚高 {(wrong_drop / correct - 1) * 100:.0f}%）")
    print(f"  旧口径②主动换新当普通断联做 KM    : {pct(wrong_km)} "
          f"（虚高 {(wrong_km / correct - 1) * 100:.0f}%）")

    # 复检翻越红线
    east = GroupKey("FARM_EAST", "GW6.25")
    pre = VerificationService(BucketEngine())
    pre.ingest([e for e in events if e.version <= 1])
    print("\n滞后拆解复检翻越 14% 红线（FARM_EAST）")
    print("-" * 78)
    print(f"  复检补录前 25k 疲劳率: {pct(pre.fatigue_rate_25k(east))} -> 维持安全库存")
    print(f"  复检补录后 25k 疲劳率: {pct(svc.fatigue_rate_25k(east))} -> 触发采购评估")

    # 签发台
    desk = ProcurementDesk(
        svc,
        audit_frozen={
            "FARM_EAST": False,
            "FARM_NORTH": True,
            "FARM_WEST": False,
        },
        budget_wan={
            "FARM_EAST": 600.0,
            "FARM_NORTH": 900.0,
            "FARM_WEST": 900.0,
        },
    )
    print("\n备件采购签发台裁定")
    print("-" * 78)
    cases = [
        (GroupKey("FARM_EAST", "GW6.25"), 500.0),   # 越线、未冻结、有钱 -> 批复
        (GroupKey("FARM_WEST", "GW5.0"), 500.0),    # 邻场越线、未冻结 -> 正常批复
        (GroupKey("FARM_NORTH", "GW4.5"), 500.0),   # 红线内 -> 维持安全库存
    ]
    codes = []
    for group, amount in cases:
        rec = desk.adjudicate(group, amount)
        codes.append(rec.code)
        print(f"  {rec.code}  {group.farm:<12} 失效率={pct(rec.fatigue_rate)} "
              f"-> {rec.decision.value:<20} {rec.reason}")

    # 审计冻结拦截：把 NORTH 冻结锁打开，并用一批补录把其失效率顶过红线
    from bearing.model import Event, State
    for i in range(900):
        svc.ingest_one(Event(f"FARM_NORTH-LATE{i}", 2, "FARM_NORTH", "GW4.5",
                             8000 + i, State.FATIGUE))
    rec = desk.adjudicate(GroupKey("FARM_NORTH", "GW4.5"), 500.0)
    print(f"  {rec.code}  FARM_NORTH    补录后失效率={pct(rec.fatigue_rate)} "
          f"且审计冻结 -> {rec.decision.value:<20} {rec.reason}")
    # 解锁但预算压到门槛以下
    desk.set_audit_freeze("FARM_NORTH", False)
    desk.set_budget("FARM_NORTH", 150.0)
    rec = desk.adjudicate(GroupKey("FARM_NORTH", "GW4.5"), 500.0)
    print(f"  {rec.code}  FARM_NORTH    解冻但预算150万 -> {rec.decision.value:<20} {rec.reason}")

    # 预算不足分支（EAST 预算扣到门槛以下）
    desk.set_budget("FARM_EAST", 150.0)
    rec = desk.adjudicate(GroupKey("FARM_EAST", "GW6.25"), 500.0)
    print(f"  {rec.code}  FARM_EAST     预算扣到150万 -> {rec.decision.value:<20} {rec.reason}")

    # 历史只读回查：第一张单之后数据已被多次修订，旧单内容不变、快照断链
    print("\n历史签单只读回查（数据后续修订，旧单内容不变）")
    print("-" * 78)
    first = desk.review(codes[0])
    print(f"  {first.code} 裁定={first.decision.value} 失效率={pct(first.fatigue_rate)} "
          f"版号={first.data_version[:12]}…（frozen 记录，禁止改写）")
    info = desk.reconcile(first)
    print(f"  复核: 快照断链={info['stale_snapshot']} "
          f"当前失效率={pct(info['current_rate'])} 漂移={pct(info['rate_drift'])}")
    try:
        desk.cross_check(first)
    except Exception as exc:
        print(f"  旧快照对照被拒: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
