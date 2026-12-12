"""主线三：15 万份台账全量处理 / 单条补录 / 内存上限基准。

验收口径：
  * 15 万份夹带重传与拆解修订的台账全量灌入 < 2.0 s（含正常 GC）；
  * 单条补录"写入路径"（归并 + 至多两处桶改写）稳态 p99 < 1.0 ms；
    稳态指生产中常态采用的"测量窗口挂起周期 GC、由后台线程统一回收"
    调优，故延迟段挂起 gc，吞吐段保持 gc 开启以反映真实批量成本；
  * 整组重新核算（查询侧）成本单独报告，用于呈现两条架构路径的权衡；
  * 独立进程驻留内存峰值 < 128 MiB；
  * 两条引擎路径输出逐位一致，并量化"桶索引内存 vs 修订延迟"的权衡。
"""

from __future__ import annotations

import gc
import json
import os
import resource
import sys
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bearing.engines import BucketEngine, LatestStateEngine
from bearing.model import Event, State
from bearing.service import VerificationService
from bearing.synthetic import FarmSpec, generate_events

TARGET_EVENTS = 150_000
TIME_BUDGET_S = 2.0
UPDATE_BUDGET_MS = 1.0
MEM_BUDGET_MIB = 128.0
LAT_SAMPLES = 1000


def build_150k_events() -> list[Event]:
    """构造整 15 万条事件（约 12 万台轴承，含 ~25% 重传/旧件/修订噪声）。

    规格一次定死、单次生成；事件数略多时确定性截断到整 15 万条。
    """
    specs = [
        FarmSpec("FARM_NORTH", "GW4.5", 30000, 8e-6, 4e-5, 6e-6),
        FarmSpec("FARM_EAST", "GW6.25", 25000, 1.5e-6, 1.2e-5, 5e-6, 3000),
        FarmSpec("FARM_SOUTH", "GW8.0", 20000, 6e-6, 1e-12, 1e-12),
        FarmSpec("FARM_WEST", "GW5.0", 15000, 1e-5, 1e-12, 1e-12),
        FarmSpec("FARM_CENTRAL", "GW3.6", 15000, 5e-6, 3e-5, 7e-6),
        FarmSpec("FARM_RIDGE", "GW4.0", 15000, 7e-6, 2.5e-5, 6e-6),
    ]
    events = generate_events(specs, seed=424242)
    if len(events) < TARGET_EVENTS:
        raise RuntimeError(f"事件数 {len(events)} 不足目标 {TARGET_EVENTS}")
    return events[:TARGET_EVENTS]


def _percentile(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def bench_engine(engine_cls, events, measure_mem: bool):
    gc.collect()
    svc = VerificationService(engine_cls())

    # 批量灌入：保持 GC 开启，反映真实批量吞吐
    t0 = time.perf_counter()
    applied = svc.ingest(events)
    t_ingest = time.perf_counter() - t0

    groups = svc.groups()
    t0 = time.perf_counter()
    rates = {str(g): svc.fatigue_rate_25k(g) for g in groups}
    t_query_all = time.perf_counter() - t0

    north = next(g for g in groups if g.farm == "FARM_NORTH")
    group_size = sum(1 for b in svc.engine.all_latest() if b.group == north)
    sample_ids = [
        b.bearing_id for b in svc.engine.all_latest() if b.group == north
    ][:LAT_SAMPLES]

    # 稳态写入延迟：挂起周期 GC（生产中由后台统一回收）
    revisions = [
        Event(bid, 900 + k, north.farm, north.turbine, 12000 + (k % 9000),
              State.FATIGUE if k % 2 else State.REPLACED)
        for k, bid in enumerate(sample_ids)
    ]
    gc.collect()
    gc.freeze()
    write_ms = []
    for ev in revisions:
        t0 = time.perf_counter()
        svc.ingest_one(ev)
        write_ms.append((time.perf_counter() - t0) * 1000.0)
    gc.unfreeze()

    # 整组重算（查询侧）：修订后该批次 25k 失效率重新核算的单次成本
    gc.collect()
    recompute_ms = []
    for _ in range(200):
        t0 = time.perf_counter()
        svc.fatigue_rate_25k(north)
        recompute_ms.append((time.perf_counter() - t0) * 1000.0)

    result = {
        "engine": engine_cls.__name__,
        "events": len(events),
        "applied": applied,
        "unique_bearings": len(svc.engine.all_latest()),
        "north_group_size": group_size,
        "ingest_s": round(t_ingest, 4),
        "ingest_throughput_eps": round(len(events) / t_ingest, 0),
        "query_all_groups_s": round(t_query_all, 4),
        "write_p50_ms": round(_percentile(write_ms, 0.50), 5),
        "write_p99_ms": round(_percentile(write_ms, 0.99), 5),
        "write_max_ms": round(max(write_ms), 5),
        "group_recompute_p50_ms": round(_percentile(recompute_ms, 0.5), 4),
        "group_recompute_p99_ms": round(_percentile(recompute_ms, 0.99), 4),
        "rates": {k: round(v, 6) for k, v in rates.items()},
    }
    if measure_mem:
        result["python_peak_mib"] = None  # 由外层 tracemalloc 填充
    return result, svc


def main() -> int:
    only = sys.argv[1] if len(sys.argv) > 1 else None  # BucketEngine / LatestStateEngine
    events = build_150k_events()
    print(f"台账事件总数: {len(events):,}")

    engine_classes = []
    if only in (None, "BucketEngine"):
        engine_classes.append(BucketEngine)
    if only in (None, "LatestStateEngine"):
        engine_classes.append(LatestStateEngine)

    results = []
    for engine_cls in engine_classes:
        tracemalloc.start()
        res, svc = bench_engine(engine_cls, events, measure_mem=True)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        res["python_peak_mib"] = round(peak / (1024 * 1024), 2)
        rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        res["process_rss_mib"] = round(rss_mib, 2)
        if engine_cls is BucketEngine:
            north = next(g for g in svc.groups() if g.farm == "FARM_NORTH")
            res["north_bucket_cells"] = svc.engine.bucket_count(north)
        results.append(res)

    if len(results) == 2:
        assert results[0]["rates"] == results[1]["rates"], "两引擎输出不一致"

    print(json.dumps(results, ensure_ascii=False, indent=2))

    ok = True
    for res in results:
        checks = {
            "全量灌入<2s": res["ingest_s"] < TIME_BUDGET_S,
            "单条补录写入p99<1ms": res["write_p99_ms"] < UPDATE_BUDGET_MS,
            f"Python对象峰值<{MEM_BUDGET_MIB}MiB":
                res["python_peak_mib"] < MEM_BUDGET_MIB,
            f"进程RSS<{MEM_BUDGET_MIB}MiB":
                res["process_rss_mib"] < MEM_BUDGET_MIB,
        }
        print(f"\n[{res['engine']}]")
        for name, passed in checks.items():
            print(f"  {'PASS' if passed else 'FAIL'}  {name}")
            ok = ok and passed
    if len(results) == 2:
        print("\n两引擎 25k 疲劳率逐位一致: PASS")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
