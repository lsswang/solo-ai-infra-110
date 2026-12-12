"""主线一（中）：归并引擎、版号、乱序/分片确定性、桶计数探针。"""

import random
import unittest

from bearing.engines import BucketEngine, LatestStateEngine
from bearing.model import Event, GroupKey, State
from bearing.service import VerificationService


def _ev(bid, ver, farm="F", turbine="T", hours=1000, state=State.RUNNING):
    return Event(bid, ver, farm, turbine, hours, state)


class _EngineContractMixin:
    def make_engine(self):  # pragma: no cover - 由子类实现
        raise NotImplementedError

    def test_duplicate_and_low_version_suppressed(self):
        eng = self.make_engine()
        self.assertTrue(eng.upsert(_ev("B1", 1, hours=1000, state=State.RUNNING)))
        # 完全相同重传
        self.assertFalse(eng.upsert(_ev("B1", 1, hours=1000, state=State.RUNNING)))
        # 低版次旧件
        self.assertFalse(eng.upsert(_ev("B1", 0, hours=500, state=State.RUNNING)))
        # 高版次修订生效
        self.assertTrue(eng.upsert(_ev("B1", 2, hours=1800, state=State.FATIGUE)))
        latest = eng.latest("B1")
        self.assertEqual(latest.version, 2)
        self.assertEqual(latest.state, State.FATIGUE)
        self.assertEqual(latest.hours, 1800)

    def test_group_change_on_revision(self):
        eng = self.make_engine()
        eng.upsert(_ev("B1", 1, farm="FA", turbine="X"))
        eng.upsert(_ev("B1", 2, farm="FB", turbine="Y"))
        groups = {g.farm for g in eng.groups()}
        self.assertIn("FB", groups)
        self.assertNotIn("FA", groups)
        self.assertEqual(eng.latest("B1").group, GroupKey("FB", "Y"))

    def test_records_reflect_latest_only(self):
        eng = self.make_engine()
        eng.upsert(_ev("B1", 1, state=State.RUNNING))
        eng.upsert(_ev("B1", 2, state=State.FATIGUE, hours=2000))
        recs = eng.group_records(GroupKey("F", "T"))
        self.assertEqual(recs, [(2000, State.FATIGUE)])


class TestBucketEngine(_EngineContractMixin, unittest.TestCase):
    def make_engine(self):
        return BucketEngine()

    def test_single_revision_touches_at_most_two_cells(self):
        eng = BucketEngine()
        eng.upsert(_ev("B1", 1, hours=100, state=State.RUNNING))
        before = eng.cell_mutations
        eng.upsert(_ev("B1", 2, hours=200, state=State.FATIGUE))
        self.assertLessEqual(eng.cell_mutations - before, 2)
        # 新插入只改一处
        before = eng.cell_mutations
        eng.upsert(_ev("B2", 1, hours=100, state=State.RUNNING))
        self.assertEqual(eng.cell_mutations - before, 1)

    def test_bucket_counts_stay_consistent(self):
        eng = BucketEngine()
        for i in range(50):
            eng.upsert(_ev(f"B{i}", 1, hours=100 + i % 3,
                           state=list(State)[i % 3]))
        g = GroupKey("F", "T")
        self.assertEqual(sum(eng._buckets[g].values()), 50)
        # 全部修订到同一状态后，桶表合计仍等于总台数
        for i in range(50):
            eng.upsert(_ev(f"B{i}", 2, hours=999, state=State.FATIGUE))
        self.assertEqual(sum(eng._buckets[g].values()), 50)


class TestLatestStateEngine(_EngineContractMixin, unittest.TestCase):
    def make_engine(self):
        return LatestStateEngine()


class TestServiceDeterminism(unittest.TestCase):
    def _events(self):
        rng = random.Random(123)
        evs = []
        states = list(State)
        for i in range(500):
            bid = f"B{i:04d}"
            farm = f"FARM{i % 3}"
            evs.append(Event(bid, 1, farm, "GW", rng.randint(100, 25000),
                             rng.choice(states)))
            if rng.random() < 0.3:
                evs.append(Event(bid, 0, farm, "GW", rng.randint(100, 5000),
                                 State.RUNNING))
            if rng.random() < 0.2:
                evs.append(Event(bid, 2, farm, "GW", rng.randint(100, 25000),
                                 rng.choice(states)))
        return evs

    def _digest(self, engine_cls, ordering):
        svc = VerificationService(engine_cls())
        svc.ingest(ordering)
        return svc

    def test_shard_and_order_produce_identical_output(self):
        evs = self._events()
        ref_svc = self._digest(BucketEngine, evs)
        ref_version = ref_svc.data_version()

        # 打乱顺序
        shuffled = evs[:]
        random.Random(7).shuffle(shuffled)
        svc_shuf = self._digest(BucketEngine, shuffled)
        self.assertEqual(svc_shuf.data_version(), ref_version)

        # 分片灌入（每片 37 条）
        svc_chunk = VerificationService(BucketEngine())
        for i in range(0, len(evs), 37):
            svc_chunk.ingest(evs[i:i + 37])
        self.assertEqual(svc_chunk.data_version(), ref_version)

        # 另一条引擎路径结果逐位一致
        svc_ls = self._digest(LatestStateEngine, shuffled)
        self.assertEqual(svc_ls.data_version(), ref_version)

        for g in ref_svc.groups():
            a = ref_svc.snapshot(g)
            b = svc_shuf.snapshot(g)
            c = svc_chunk.snapshot(g)
            d = svc_ls.snapshot(g)
            for snap in (b, c, d):
                self.assertEqual(snap.curve, a.curve)
                self.assertEqual(snap.fatigue_rate_25k, a.fatigue_rate_25k)
                self.assertEqual(snap.n_bearings, a.n_bearings)

    def test_version_changes_after_real_revision_only(self):
        svc = VerificationService()
        svc.ingest([_ev("B1", 1), _ev("B2", 1)])
        v1 = svc.data_version()
        svc.ingest_one(_ev("B1", 1))          # 重传
        self.assertEqual(svc.data_version(), v1)
        svc.ingest_one(_ev("B1", 0, hours=1))  # 旧版次
        self.assertEqual(svc.data_version(), v1)
        svc.ingest_one(_ev("B1", 2, state=State.FATIGUE, hours=3000))
        self.assertNotEqual(svc.data_version(), v1)


if __name__ == "__main__":
    unittest.main()
