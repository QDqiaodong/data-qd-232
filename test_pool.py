"""Acceptance tests for the multi-volume shared page cache (BufferPool).

Everything runs on real temporary files.  Faults are injected deterministically
(no sleeps, no threads) by wrapping each BlockFile in a recorder that can write
only a page prefix and then raise.
"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from blocks import BlockFile
from cache import (
    BufferPool,
    PoolPressureError,
    PoolWritebackError,
)

PAGE = 4


def page_text(letter):
    return (letter * PAGE).encode("ascii")


class EventLog:
    """Ordered record of every backing read/write/sync the pool performs."""

    def __init__(self):
        self.events = []  # ("read"|"write"|"sync", volume, page)

    def writes(self):
        return [e for e in self.events if e[0] == "write"]

    def reads(self):
        return [e for e in self.events if e[0] == "read"]

    def syncs(self):
        return [e for e in self.events if e[0] == "sync"]

    def clear(self):
        self.events.clear()


class RecordingBacking:
    """BlockFile wrapper that logs I/O and can fail a page write partially."""

    def __init__(self, name, real, log):
        self.name = name
        self._real = real
        self._log = log
        self.fail_pages = set()
        self.partial = 2

    @property
    def page_size(self):
        return self._real.page_size

    @property
    def pages(self):
        return self._real.pages

    def check(self, page):
        return self._real.check(page)

    def read(self, page):
        data = self._real.read(page)
        self._log.events.append(("read", self.name, page))
        return data

    def write(self, page, data):
        self._log.events.append(("write", self.name, page))
        if page in self.fail_pages:
            # A genuine partial write of the first page-prefix bytes, then a
            # deterministic error.  Nothing is rolled back.
            at = page * self._real.page_size
            os.pwrite(self._real._fd, data[: self.partial], at)
            raise OSError(
                "injected partial write for volume %s page %d"
                % (self.name, page)
            )
        self._real.write(page, data)

    def sync(self):
        self._log.events.append(("sync", self.name, None))
        self._real.sync()


class PoolTestBase(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = EventLog()
        self.real = {}
        self.paths = {}
        self.backings = {}

    def add_volume(self, name, content):
        path = self.dir / (name + ".img")
        path.write_bytes(content)
        self.paths[name] = path
        real = BlockFile(path, page_size=PAGE)
        self.addCleanup(real.close)
        self.real[name] = real
        self.backings[name] = RecordingBacking(name, real, self.log)
        return path

    def make_four(self):
        for name, content in (
            ("A", b"aaaa0000"),
            ("B", b"bbbb1111"),
            ("C", b"cccc2222"),
            ("D", b"dddd3333"),
        ):
            self.add_volume(name, content)

    def resident(self, pool):
        return pool.resident

    def page_data(self, name, page=0):
        return self.real[name].read(page)


class SharedPoolTest(PoolTestBase):
    def test_shared_content_order_and_isolation(self):
        self.make_four()
        pool = BufferPool(
            self.backings, capacity=4, floors={"A": 0, "B": 0, "C": 0, "D": 0}
        )
        a1 = pool.volume("A")
        a2 = pool.volume("A")
        b = pool.volume("B")
        self.assertEqual(a1.read(0), b"aaaa")
        a1.write(0, b"AAAA")
        self.assertEqual(a2.read(0), b"AAAA")
        self.assertEqual(b.read(0), b"bbbb")
        self.assertEqual(b.read(0), b"bbbb")
        # Same-number pages of different volumes never alias.
        self.assertEqual(a1.read(0), b"AAAA")
        # One more handle is independent of the stored one.
        self.assertEqual(pool.volume("A").read(0), b"AAAA")
        a2.flush()
        self.assertEqual(self.page_data("A"), b"AAAA")

    def test_bad_geometry_and_values(self):
        self.make_four()
        with self.assertRaises(ValueError):
            BufferPool({}, capacity=1, floors={})
        with self.assertRaises(ValueError):
            BufferPool(self.backings, capacity=0, floors={})
        with self.assertRaises(ValueError):
            BufferPool(self.backings, capacity=True, floors={})
        with self.assertRaises(ValueError):
            BufferPool(
                self.backings,
                capacity=3,
                floors={"A": 2, "B": 1, "C": 1, "D": 0},  # sum 4 > 3
            )
        with self.assertRaises(ValueError):
            BufferPool(
                self.backings,
                capacity=4,
                floors={"A": 1, "B": 1, "C": 1},  # missing D
            )
        pool = BufferPool(
            self.backings, capacity=2, floors={"A": 0, "B": 0, "C": 0, "D": 0}
        )
        a = pool.volume("A")
        with self.assertRaises(IndexError):
            a.read(2)
        with self.assertRaises(IndexError):
            a.write(True, b"AAAA")
        with self.assertRaises(ValueError):
            a.write(0, b"AA")

    def test_floors_validation_is_atomic(self):
        self.make_four()
        pool = BufferPool(
            self.backings, capacity=3, floors={"A": 1, "B": 0, "C": 0, "D": 1}
        )
        with self.assertRaisesRegex(ValueError, "non-negative"):
            pool.set_floors({"A": -1, "B": 2, "C": 0, "D": 1})
        with self.assertRaises(ValueError):
            pool.set_floors({"A": 1, "B": 2, "C": 1, "D": 1})  # sum > cap
        with self.assertRaises(ValueError):
            pool.set_floors({"A": 1, "B": 0, "C": 0})  # missing D
        # A previously valid config remains fully in force after a rejection.
        self.assertEqual(pool._volumes["A"].floor, 1)
        self.assertEqual(pool._volumes["B"].floor, 0)
        self.assertEqual(pool._volumes["D"].floor, 1)
        pool.set_floors({"A": 0, "B": 0, "C": 0, "D": 0})
        self.assertEqual(pool._volumes["A"].floor, 0)


class TwoCostsForOneAdmissionTest(PoolTestBase):
    """Scenario 1: the admission may pay a write-back or choose a clean page."""

    def test_clean_victim_leaves_dirty_volume_untouched_then_miss_is_real_io(self):
        self.make_four()
        pool = BufferPool(
            self.backings, capacity=3, floors={"A": 1, "B": 0, "C": 0, "D": 1}
        )
        a, b, c, d = (pool.volume(n) for n in "ABCD")

        b.write(0, b"BBBB")
        c.read(0)
        d.read(0)
        self.assertEqual(self.resident(pool), 3)
        self.assertEqual(self.page_data("B"), b"bbbb")

        # A's admission has a clean eligible victim (C), so it must not touch
        # dirty B at all.
        self.log.clear()
        a.write(0, b"AAAA")
        self.assertEqual(self.log.writes(), [])  # chose clean C, no write-back
        self.assertEqual(self.page_data("B"), b"bbbb")
        self.assertEqual(self.page_data("C"), b"cccc")

        # The first admission paid no write-back: it evicted clean C, so C is
        # now a real miss.  A and D both hold their reserved floors, leaving
        # dirty B as the only source, so re-reading C costs a disk read plus
        # exactly one write-back of B.
        self.log.clear()
        self.assertEqual(c.read(0), b"cccc")
        self.assertEqual(self.log.reads(), [("read", "C", 0)])
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertEqual(self.page_data("B"), b"BBBB")
        self.assertEqual(self.page_data("D"), b"dddd")
        self.assertNotIn(("write", "D", 0), self.log.events)
        self.assertEqual(self.resident(pool), 3)

        # B was evicted by that write-back; the next read is a real miss.
        self.log.clear()
        self.assertEqual(b.read(0), b"BBBB")
        self.assertEqual(self.log.reads(), [("read", "B", 0)])

        print(
            "[场景1] A 准入牺牲者=C(干净，零写回)；A 准入后 C 是否为盘上旧值=%r；"
            "重读 C 写回卷=%s 页=%s；B 盘面=%r D 盘面=%r 驻留=%d"
            % (
                self.page_data("C") == b"cccc",
                self.log.reads() and "B",
                0,
                self.page_data("B"),
                self.page_data("D"),
                self.resident(pool),
            )
        )
        self.assertEqual(self.page_data("D"), b"dddd")


class WritebackFaultVsReservationTest(PoolTestBase):
    """Scenario 2: capacity is reclaimed by floors, not by write-back success."""

    def setUp(self):
        super().setUp()
        self.make_four()
        self.pool = BufferPool(
            self.backings, capacity=3, floors={"A": 0, "B": 0, "C": 0, "D": 1}
        )
        self.a = self.pool.volume("A")
        self.b = self.pool.volume("B")
        self.c = self.pool.volume("C")
        self.d = self.pool.volume("D")

    def prime(self, c_floor):
        # Same initial state as scenario 1: A and D hold their reserved
        # floors, B is a dirty newcomer and C is a clean newcomer.
        self.pool.set_floors({"A": 1, "B": 0, "C": c_floor, "D": 1})
        self.b.write(0, b"BBBB")
        self.c.read(0)
        self.d.read(0)
        self.assertEqual(self.resident(self.pool), 3)

    def test_clean_room_admits_without_touching_faulty_dirty_victim(self):
        self.prime(c_floor=0)
        self.backings["B"].fail_pages.add(0)
        self.log.clear()

        self.a.write(0, b"AAAA")  # must succeed via clean C, no write attempt
        self.assertEqual(self.log.writes(), [])
        self.assertEqual(self.page_data("B"), b"bbbb")  # disk untouched

        # B's complete latest value still comes from the cache, not the disk.
        self.log.clear()
        self.assertEqual(self.b.read(0), b"BBBB")
        self.assertEqual(self.log.reads(), [])

        # With the fault still armed, re-reading evicted C can only try B.
        self.log.clear()
        with self.assertRaises(PoolWritebackError) as caught:
            self.c.read(0)
        error = caught.exception
        self.assertEqual(error.volume, "B")
        self.assertEqual(error.page, 0)
        self.assertIsInstance(error.oserror, OSError)
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertEqual(self.page_data("B"), b"BBbb")  # real partial bytes
        self.assertEqual(self.page_data("D"), b"dddd")  # D protected, untouched
        self.assertEqual(self.resident(self.pool), 3)

        # The failed C re-read admitted nothing: membership is unchanged and
        # A's earlier accepted write is still resident and cached.
        self.log.clear()
        self.assertEqual(self.a.read(0), b"AAAA")
        self.assertEqual(self.log.reads(), [])
        self.assertNotIn(("C", 0), self.pool._order)
        self.assertEqual(self.resident(self.pool), 3)

        print(
            "[场景2a] C 保留额0：A 成功，未尝试写回（B 盘面不变）；"
            "重读 C 报 B 页0 写回错误，实盘字节=%r"
            % (self.page_data("B"),)
        )

    def test_protected_others_turn_writeback_fault_into_refusal(self):
        self.prime(c_floor=1)  # C is now protected too; only dirty B eligible
        self.backings["B"].fail_pages.add(0)
        self.log.clear()

        with self.assertRaises(PoolWritebackError) as caught:
            self.a.write(0, b"AAAA")
        error = caught.exception
        self.assertEqual((error.volume, error.page), ("B", 0))
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertEqual(self.page_data("B"), b"BBbb")
        self.assertEqual(self.page_data("C"), b"cccc")
        self.assertEqual(self.page_data("D"), b"dddd")
        self.assertEqual(self.resident(self.pool), 3)

        # A not admitted: a plain read has no clean page either (C and D are
        # protected, dirty B's write-back still fails), so it reports the same
        # B write-back fault and installs nothing.
        self.log.clear()
        with self.assertRaises(PoolWritebackError) as again:
            self.a.read(0)
        self.assertEqual((again.exception.volume, again.exception.page), ("B", 0))
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertNotIn(("A", 0), self.pool._order)
        # C and D remain resident and hit the cache.
        self.log.clear()
        self.assertEqual(self.c.read(0), b"cccc")
        self.assertEqual(self.d.read(0), b"dddd")
        self.assertEqual(self.log.reads(), [])

        # Release C's floor but keep B's fault armed: the retry succeeds by
        # evicting clean C, and dirty B keeps its complete value.
        self.pool.set_floors({"A": 0, "B": 0, "C": 0, "D": 1})
        self.log.clear()
        self.a.write(0, b"AAAA")
        self.assertEqual(self.log.writes(), [])
        self.assertEqual(self.page_data("C"), b"cccc")
        self.assertEqual(self.page_data("B"), b"BBbb")
        self.assertEqual(self.b.read(0), b"BBBB")
        self.assertNotIn(("read", "B", 0), self.log.events)
        # The retried admission really replaced C: re-reading C is a miss.
        self.log.clear()
        self.assertEqual(self.c.read(0), b"cccc")
        self.assertEqual(self.log.reads(), [("read", "C", 0)])
        self.assertEqual(self.log.writes(), [("write", "A", 0)])

        print(
            "[场景2b] C 保留额1：A 报 B 页0 写回错误并未接纳；解除后重试成功，"
            "B 缓存完好=%r，重试写回尝试=%d"
            % (self.b.read(0), 0)
        )

    def test_no_eligible_page_is_pressure_not_writeback(self):
        self.pool.set_floors({"A": 0, "B": 1, "C": 1, "D": 1})
        self.b.write(0, b"BBBB")  # resident dirty B
        self.c.read(0)  # resident clean C
        self.d.read(0)  # resident clean D; all three protected
        self.backings["B"].fail_pages.add(0)
        self.log.clear()

        with self.assertRaises(PoolPressureError):
            self.a.write(0, b"AAAA")
        self.assertEqual(self.log.events, [])  # no device access at all
        self.assertEqual(self.resident(self.pool), 3)

        # A miss read is rejected on the same pure admission decision before
        # any device access: no miss read, no eviction, no write-back.
        self.log.clear()
        with self.assertRaises(PoolPressureError):
            self.a.read(0)
        self.assertEqual(self.log.events, [])
        self.assertEqual(self.resident(self.pool), 3)
        self.assertEqual(self.b.read(0), b"BBBB")

        print("[场景2c] 三份驻留均受保留额保护：A 的读写都被 PoolPressureError "
              "拒绝，零设备访问、零写回尝试")

    def test_partial_write_keeps_value_dirty_and_order_for_retry(self):
        self.prime(c_floor=0)
        self.backings["B"].fail_pages.add(0)
        self.a.write(0, b"AAAA")  # evicts clean C; B untouched
        self.log.clear()
        with self.assertRaises(PoolWritebackError):
            self.c.read(0)  # tries B, partially writes, fails
        self.assertEqual(self.page_data("B"), b"BBbb")

        # Retry after clearing the fault must succeed and write B fully.
        self.backings["B"].fail_pages.clear()
        self.log.clear()
        self.assertEqual(self.c.read(0), b"cccc")
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertEqual(self.page_data("B"), b"BBBB")
        self.assertEqual(self.resident(self.pool), 3)


class PerVolumeFlushTest(PoolTestBase):
    """Scenario 3: a failure (or empty cache) only affects its own volume."""

    def setUp(self):
        super().setUp()
        self.make_four()
        self.pool = BufferPool(
            self.backings, capacity=3, floors={"A": 0, "B": 0, "C": 0, "D": 1}
        )
        self.a = self.pool.volume("A")
        self.b = self.pool.volume("B")
        self.c = self.pool.volume("C")
        self.d = self.pool.volume("D")

    def enter_faulted_state(self):
        # Initial state: dirty B, clean C and protected D fill the pool.
        self.b.write(0, b"BBBB")
        self.c.read(0)
        self.d.read(0)
        # A is admitted by evicting clean C, so B's disk is still untouched.
        self.a.write(0, b"AAAA")
        self.assertEqual(self.page_data("B"), b"bbbb")

        # Re-reading the evicted C (with a C floor of 0) is now the only way
        # to free a slot: it must write back dirty B, and the injected fault
        # half-writes B before failing.  A stays admitted throughout.
        self.backings["B"].fail_pages.add(0)
        self.log.clear()
        with self.assertRaises(PoolWritebackError) as caught:
            self.c.read(0)
        self.assertEqual((caught.exception.volume, caught.exception.page), ("B", 0))
        self.assertEqual(self.page_data("B"), b"BBbb")  # B really half-written
        self.assertEqual(self.b.read(0), b"BBBB")  # cache still complete
        self.assertEqual(self.page_data("A"), b"aaaa")  # A only in cache, dirty

    def test_flush_a_syncs_a_only_while_b_fault_armed(self):
        self.enter_faulted_state()
        self.log.clear()
        self.a.flush()
        self.assertEqual(self.log.writes(), [("write", "A", 0)])
        self.assertEqual(self.log.syncs(), [("sync", "A", None)])
        self.assertNotIn(("write", "B", 0), self.log.events)
        self.assertNotIn(("sync", "B", None), self.log.events)
        self.assertEqual(self.page_data("A"), b"AAAA")
        self.assertEqual(self.b.read(0), b"BBBB")  # complete cached value
        self.assertEqual(self.page_data("B"), b"BBbb")  # B still half-written

        self.backings["B"].fail_pages.clear()
        self.log.clear()
        self.b.flush()
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertEqual(self.log.syncs(), [("sync", "B", None)])
        self.assertEqual(self.page_data("B"), b"BBBB")
        self.assertEqual(self.page_data("A"), b"AAAA")

        print(
            "[场景3] A.flush 仅写/同步 A（B 盘面保持半写=%r）；解除故障后 "
            "B.flush 写全页并同步 B，B 盘面=%r，A 盘面=%r"
            % (b"BBbb", self.page_data("B"), self.page_data("A"))
        )

    def test_flush_of_evicted_clean_volume_still_syncs(self):
        # No fault: B gets evicted by a later admission and has no dirty page.
        self.b.write(0, b"BBBB")
        self.c.read(0)
        self.d.read(0)
        self.a.write(0, b"AAAA")  # evicts clean C
        self.c.read(0)  # evicts dirty B, writes it fully back
        self.assertEqual(self.page_data("B"), b"BBBB")
        self.assertNotIn(("B", 0), self.pool._order)  # no dirty page resident
        self.log.clear()
        self.b.flush()
        self.assertEqual(self.log.writes(), [])
        self.assertEqual(self.log.syncs(), [("sync", "B", None)])
        self.assertNotIn(("write", "A", 0), self.log.events)
        print("[场景3b] B 已淘汰且无脏页驻留：B.flush 仍只同步 B，无写回")


class PoolRulesTest(PoolTestBase):
    def test_self_replacement_only_up_to_own_floor(self):
        # C alone holds all capacity; it may replace its own page up to its
        # floor, but never invent capacity by dropping a reserved page.
        self.make_four()
        # Give C four pages of its own.
        c_path = self.dir / "C4.img"
        c_path.write_bytes(b"ccccCCCCddddEEEE")
        c_real = BlockFile(c_path, page_size=PAGE)
        self.addCleanup(c_real.close)
        c_backing = RecordingBacking("C", c_real, self.log)
        self.backings["C"] = c_backing
        pool = BufferPool(
            self.backings, capacity=2, floors={"A": 0, "B": 0, "C": 2, "D": 0}
        )
        c = pool.volume("C")
        c.read(0)
        c.read(1)
        # At the floor: replacing own page keeps the resident count and is
        # allowed even though C is "protected" against others.
        c.read(2)
        self.assertEqual(self.resident(pool), 2)
        self.assertEqual(self.log.writes(), [])
        self.assertEqual(c.read(1), b"CCCC")  # page 1 was the LRU own page
        self.assertEqual(self.resident(pool), 2)

        # Lower the floor so C has room to grow: a third page is now admitted
        # only by replacing its own older page, not by exceeding capacity.
        pool.set_floors({"A": 0, "B": 0, "C": 1, "D": 0})
        c.read(3)
        self.assertEqual(self.resident(pool), 2)
        self.assertEqual(self.log.writes(), [])

    def test_floors_change_has_no_io_and_keeps_handles(self):
        self.make_four()
        pool = BufferPool(
            self.backings, capacity=2, floors={"A": 0, "B": 0, "C": 0, "D": 0}
        )
        a = pool.volume("A")
        a.write(0, b"AAAA")
        self.assertEqual(self.resident(pool), 1)
        self.log.clear()
        pool.set_floors({"A": 1, "B": 0, "C": 0, "D": 0})
        pool.set_floors({"A": 0, "B": 0, "C": 0, "D": 0})
        self.assertEqual(self.log.events, [])
        self.assertEqual(self.resident(pool), 1)
        self.assertEqual(a.read(0), b"AAAA")

    def test_lru_breakpoints_within_clean_and_dirty_classes(self):
        self.make_four()
        pool = BufferPool(
            self.backings, capacity=2, floors={"A": 0, "B": 0, "C": 0, "D": 0}
        )
        a, b, c, d = (pool.volume(n) for n in "ABCD")

        # Dirty class: A and B are both dirty.  Touching A makes B the LRU
        # dirty page, so admitting D writes back B (not A).
        a.write(0, b"AAAA")
        b.write(0, b"BBBB")
        a.read(0)  # A now newer than B
        self.log.clear()
        d.read(0)
        self.assertEqual(self.log.writes(), [("write", "B", 0)])
        self.assertIn(("A", 0), pool._order)
        self.assertIn(("D", 0), pool._order)
        self.assertNotIn(("B", 0), pool._order)
        self.assertEqual(self.page_data("B"), b"BBBB")

        # Clean class: start fresh.  A and C clean; touching A makes C the
        # LRU clean page, so admitting B evicts C with no write-back.
        self.log.clear()
        pool2 = BufferPool(
            self.backings, capacity=2, floors={"A": 0, "B": 0, "C": 0, "D": 0}
        )
        a2, b2, c2 = pool2.volume("A"), pool2.volume("B"), pool2.volume("C")
        a2.read(0)
        c2.read(0)
        a2.read(0)  # A now newer than C
        self.log.clear()
        b2.read(0)
        self.assertEqual(self.log.writes(), [])
        self.assertEqual(self.log.reads(), [("read", "B", 0)])
        self.assertIn(("A", 0), pool2._order)
        self.assertNotIn(("C", 0), pool2._order)

    def test_per_volume_page_sizes_are_independent(self):
        # Small volume: 2-byte pages.  Large volume: 4-byte pages.  Both
        # contribute whole pages to the same capacity count.
        small_path = self.dir / "small.img"
        small_path.write_bytes(b"aabb")
        large_path = self.dir / "large.img"
        large_path.write_bytes(b"00001111")
        small = BlockFile(small_path, page_size=2)
        self.addCleanup(small.close)
        large = BlockFile(large_path, page_size=4)
        self.addCleanup(large.close)
        small_b = RecordingBacking("S", small, self.log)
        large_b = RecordingBacking("L", large, self.log)
        pool = BufferPool(
            {"S": small_b, "L": large_b},
            capacity=2,
            floors={"S": 0, "L": 0},
        )
        s, l = pool.volume("S"), pool.volume("L")
        self.assertEqual(s.read(0), b"aa")
        self.assertEqual(l.read(0), b"0000")
        with self.assertRaises(ValueError):
            s.write(0, b"aaa")  # wrong page length for S
        l.write(0, b"LLLL")
        s.write(1, b"bb")
        # Both resident; admitting one more evicts the oldest (S page 0).
        l.read(1)
        self.assertEqual(self.resident(pool), 2)
        self.assertEqual(small_path.read_bytes(), b"aabb")  # clean, no write
        self.log.clear()
        self.assertEqual(s.read(0), b"aa")
        self.assertEqual(self.log.reads(), [("read", "S", 0)])
        s.write(1, b"BB")
        s.flush()
        self.assertEqual(small_path.read_bytes(), b"aaBB")
        self.assertEqual(l.read(1), b"1111")


if __name__ == "__main__":
    import unittest

    unittest.main()
