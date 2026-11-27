"""Acceptance tests for the resident 3-data + 1 XOR parity backend.

All tests use standard-library temporary real files and deterministic fault
injection (monkey-patched member methods or a half-page ``pwrite``).  No test
depends on random timing.  Key assertions print the members actually read,
the attempted writes and the on-disk bytes after failure or repair.
"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from blocks import BlockFile
from cache import Buffer
from parity import ParityFile


PAGE = 4


def xor_pages(*pages):
    result = bytearray(len(pages[0]))
    for page in pages:
        for offset, byte in enumerate(page):
            result[offset] ^= byte
    return bytes(result)


class Faults:
    """Observation plus deterministic fail-on-call hooks per member page."""

    OPS = ("read", "write", "sync")

    def __init__(self, testcase, parity_file):
        self.parity_file = parity_file
        self.events = {"read": [], "write": [], "sync": []}
        self.faults = {}
        self._originals = {}
        for index, member in enumerate(parity_file._members):
            for op in self.OPS:
                self._originals[(op, index)] = getattr(member, op)
        for index, member in enumerate(parity_file._members):
            member.read = self._make("read", index)
            member.write = self._make("write", index)
            member.sync = self._make("sync", index)
        testcase.addCleanup(self.restore)

    def _make(self, op, index):
        original = self._originals[(op, index)]

        def instrumented_page_op(page, *args):
            self.events[op].append((index, page))
            hook = self.faults.get((op, index, page))
            if hook is not None:
                return hook(page, *args)
            return original(page, *args)

        def instrumented_sync():
            self.events[op].append((index, None))
            hook = self.faults.get((op, index, None))
            if hook is not None:
                return hook()
            return original()

        return instrumented_sync if op == "sync" else instrumented_page_op

    def snapshot(self):
        return {op: len(events) for op, events in self.events.items()}

    def since(self, snapshot):
        return {
            op: self.events[op][snapshot[op]:] for op in self.OPS
        }

    def restore(self):
        for index, member in enumerate(self.parity_file._members):
            for op in self.OPS:
                setattr(member, op, self._originals[(op, index)])

    # -- deterministic failure builders ---------------------------------

    def raise_read(self, index, page, message=None):
        def hook(page_number):
            raise OSError(
                message or "injected member {} read failure".format(index)
            )

        self.faults[("read", index, page)] = hook

    def half_write(self, index, page):
        """Write the first half of the incoming page, then report OSError."""
        parity_file = self.parity_file

        def hook(page_number, data):
            fd = parity_file._members[index]._fd
            half = len(data) // 2
            written = os.pwrite(fd, data[:half], page_number * PAGE)
            if written != half:
                raise AssertionError("injected write made no progress")
            raise OSError(
                "injected half-page write failure on member {}".format(index)
            )

        self.faults[("write", index, page)] = hook

    def raise_write(self, index, page):
        def hook(page_number, data):
            raise OSError(
                "injected member {} write failure".format(index)
            )

        self.faults[("write", index, page)] = hook

    def raise_sync(self, index):
        def hook():
            raise OSError(
                "injected member {} sync failure".format(index)
            )

        self.faults[("sync", index, None)] = hook


class ParityTest(TestCase):
    # stripe 0: aaaa / bbbb / cccc ; stripe 1: dddd / eeee / ffff
    STRIPES = (
        (b"aaaa", b"bbbb", b"cccc"),
        (b"dddd", b"eeee", b"ffff"),
    )

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.paths = [self.dir / "member{}".format(i) for i in range(4)]

    # -- real-file helpers ------------------------------------------------

    def build(self, stripes=None):
        stripes = stripes or self.STRIPES
        for member in range(3):
            self.paths[member].write_bytes(
                b"".join(stripe[member] for stripe in stripes)
            )
        parity = b"".join(
            xor_pages(*stripe) for stripe in stripes
        )
        self.paths[3].write_bytes(parity)

    def phys(self, member, stripe):
        data = self.paths[member].read_bytes()
        return data[stripe * PAGE:(stripe + 1) * PAGE]

    def member_pages(self, member, stripes=None):
        stripes = stripes or self.STRIPES
        return [stripe[member] for stripe in stripes]

    def assert_stripe1_unchanged(self):
        for member in range(3):
            self.assertEqual(
                self.phys(member, 1), self.STRIPES[1][member]
            )
        self.assertEqual(
            self.phys(3, 1), xor_pages(*self.STRIPES[1])
        )

    # -- open-time validation --------------------------------------------

    def test_open_validates_arguments_without_page_io(self):
        self.build()
        with patch.object(BlockFile, "read") as read_mock, \
                patch.object(BlockFile, "write") as write_mock, \
                patch.object(BlockFile, "sync") as sync_mock:
            with ParityFile(self.paths, page_size=PAGE) as pf:
                self.assertEqual(pf.stripes, 2)
                self.assertEqual(pf.pages, 6)
                self.assertEqual(pf.page_size, PAGE)
                read_mock.assert_not_called()
                write_mock.assert_not_called()
                sync_mock.assert_not_called()

        extra = self.dir / "extra"
        extra.write_bytes(b"00000000")
        for bad_paths in (
            [self.paths[0], self.paths[0], self.paths[2], self.paths[3]],
            [self.paths[0], self.paths[1], self.paths[2]],
            [self.paths[0], self.paths[1], self.paths[2], self.paths[0]],
            b"single-path",
        ):
            with self.assertRaises(ValueError):
                ParityFile(bad_paths, page_size=PAGE)

        hardlink = self.dir / "hardlink"
        os.link(self.paths[0], hardlink)
        with self.assertRaisesRegex(ValueError, "different files"):
            ParityFile(
                [hardlink, self.paths[0], self.paths[2], self.paths[3]],
                page_size=PAGE,
            )

        longer = self.dir / "longer"
        longer.write_bytes(b"000000000000")
        with self.assertRaisesRegex(ValueError, "equal page counts"):
            ParityFile(
                [self.paths[0], self.paths[1], self.paths[2], longer],
                page_size=PAGE,
            )

        misaligned = self.dir / "misaligned"
        misaligned.write_bytes(b"12345")
        with self.assertRaisesRegex(ValueError, "misaligned"):
            ParityFile(
                [self.paths[0], self.paths[1], self.paths[2], misaligned],
                page_size=PAGE,
            )

        empties = []
        for index in range(4):
            empty = self.dir / "empty{}".format(index)
            empty.write_bytes(b"")
            empties.append(empty)
        with self.assertRaisesRegex(ValueError, "1 through 262144"):
            ParityFile(empties, page_size=PAGE)

        for bad_size in (0, -1, 4097, True, False, 4.0, "4"):
            with self.assertRaises(ValueError):
                ParityFile(self.paths, page_size=bad_size)

        with ParityFile(self.paths, page_size=PAGE) as pf:
            for bad_page in (-1, 6, True, False, "0", 3.0):
                with self.assertRaises(IndexError):
                    pf.check(bad_page)
            for bad_stripe in (-1, 2, True, False, "0"):
                with self.assertRaises(IndexError):
                    pf.degraded(bad_stripe)
            with self.assertRaises(IndexError):
                pf.repair(True)
            with self.assertRaises(ValueError):
                pf.write(0, b"A")
            with self.assertRaises(IndexError):
                pf.read(True)

    def test_close_does_not_flush(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            # Closing only closes descriptors; nothing is written back yet.
        self.assertEqual(self.phys(0, 0), b"aaaa")
        self.assertEqual(self.phys(3, 0), xor_pages(b"aaaa", b"bbbb", b"cccc"))

    # -- acceptance 1: one write-back with a bounded read budget ----------

    def test_healthy_writeback_reads_and_writes_are_bounded(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()

            reads = list(faults.events["read"])
            writes = list(faults.events["write"])
            self.assertLessEqual(len(reads), 2)
            self.assertEqual(sorted(member for member, _ in reads), [0, 3])
            self.assertEqual(sorted(member for member, _ in writes), [0, 3])
            self.assertEqual(
                sorted({member for member, _ in faults.events["sync"]}),
                [0, 1, 2, 3],
            )
            print("healthy flush: reads={} writes={}".format(reads, writes))

            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"bbbb", b"cccc")
            )
            self.assertEqual(pf.degraded(0), None)
            self.assert_stripe1_unchanged()

            # Independent miss on the same backend.
            fresh = Buffer(pf, capacity=1)
            self.assertEqual(fresh.read(0), b"ABCD")

    def test_half_write_of_target_data_member_degrades_it(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.half_write(0, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()  # must still succeed

            reads = list(faults.events["read"])
            writes = list(faults.events["write"])
            self.assertLessEqual(len(reads), 2)
            self.assertEqual(sorted(member for member, _ in reads), [0, 3])
            self.assertIn(0, [member for member, _ in writes])
            self.assertIn(3, [member for member, _ in writes])
            print(
                "half target write: reads={} writes={} degraded={}".format(
                    reads, writes, pf.degraded(0)
                )
            )

            self.assertEqual(self.phys(0, 0), b"ABaa")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"bbbb", b"cccc")
            )
            self.assertEqual(pf.degraded(0), 0)
            self.assert_stripe1_unchanged()

            fresh = Buffer(pf, capacity=1)
            self.assertEqual(fresh.read(0), b"ABCD")
            print("post-failure read returns {}".format(fresh.read(0)))

    def test_read_error_on_old_target_uses_siblings(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.raise_read(0, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()

            reads = list(faults.events["read"])
            writes = list(faults.events["write"])
            self.assertLessEqual(len(reads), 4)
            self.assertEqual([member for member, _ in reads], [0, 1, 2])
            self.assertEqual(sorted(member for member, _ in writes), [0, 3])
            print("target read fault: reads={} writes={}".format(reads, writes))

            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"bbbb", b"cccc")
            )
            self.assertEqual(pf.degraded(0), None)
            self.assert_stripe1_unchanged()

    def test_read_error_on_other_data_member_is_never_needed(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.raise_read(1, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()

            reads = list(faults.events["read"])
            self.assertLessEqual(len(reads), 2)
            self.assertNotIn(1, [member for member, _ in reads])
            print("member 1 read fault: reads={}".format(reads))
            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"bbbb", b"cccc")
            )
            self.assert_stripe1_unchanged()

    def test_all_pre_reads_failing_fails_before_any_write(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            for index in range(4):
                faults.raise_read(index, 0, "all pre-reads fail")
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            with self.assertRaisesRegex(OSError, "reconstruct|parity|unavailable"):
                buf.flush()

            self.assertEqual(list(faults.events["write"]), [])
            print(
                "all pre-reads fail: reads={} writes={}".format(
                    faults.events["read"], faults.events["write"]
                )
            )
            self.assertEqual(self.phys(0, 0), b"aaaa")
            self.assertEqual(self.phys(3, 0), xor_pages(b"aaaa", b"bbbb", b"cccc"))

    # -- acceptance 2: maintenance actually changes readable service -----

    def test_degraded_target_updates_repair_scope_and_qualification(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)

            # Establish the documented degradation: half target write.
            faults.half_write(0, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()
            del faults.faults[("write", 0, 0)]
            self.assertEqual(self.phys(0, 0), b"ABaa")
            self.assertEqual(pf.degraded(0), 0)

            # Capacity 1 forces an eviction write-back of the degraded page.
            buf.write(0, b"WXYZ")
            buf.read(3)  # another stripe, forces eviction of logical page 0
            snapshot = faults.snapshot()
            self.assertEqual(self.phys(0, 0), b"ABaa")
            self.assertEqual(pf.read(0), b"WXYZ")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"WXYZ", b"bbbb", b"cccc")
            )
            self.assertEqual(pf.degraded(0), 0)
            self.assert_stripe1_unchanged()
            print(
                "after WXYZ eviction: phys member0={} parity={} degraded={}".format(
                    self.phys(0, 0), self.phys(3, 0), pf.degraded(0)
                )
            )

            # First repair: the member sync fails even though the page write
            # already landed, so qualification must not return.
            faults.raise_sync(0)
            snapshot = faults.snapshot()
            with self.assertRaises(OSError):
                pf.repair(0)
            scope = faults.since(snapshot)
            self.assertEqual(
                sorted(member for member, _ in scope["read"]), [1, 2, 3]
            )
            self.assertEqual(
                [member for member, _ in scope["write"]], [0]
            )
            self.assertEqual(
                [member for member, _ in scope["sync"]], [0]
            )
            self.assertEqual(self.phys(0, 0), b"WXYZ")
            self.assertEqual(pf.degraded(0), 0)
            print(
                "failed repair: reads={} writes={} syncs={} phys={} "
                "degraded={}".format(
                    scope["read"], scope["write"], scope["sync"],
                    self.phys(0, 0), pf.degraded(0),
                )
            )

            # Same-stripe read error on data member 1 must fail the read and
            # must not fall back to the disqualified member 0.
            faults.raise_read(1, 0)
            snapshot = faults.snapshot()
            with self.assertRaises(OSError):
                pf.read(0)
            scope = faults.since(snapshot)
            self.assertEqual([member for member, _ in scope["read"]], [1])
            self.assertNotIn(0, [member for member, _ in scope["read"]])
            print(
                "read during failed repair: reads={} -> OSError".format(
                    scope["read"]
                )
            )

            # Remove the read fault and complete the repair.
            del faults.faults[("read", 1, 0)]
            del faults.faults[("sync", 0, None)]
            snapshot = faults.snapshot()
            self.assertTrue(pf.repair(0))
            scope = faults.since(snapshot)
            self.assertEqual(
                sorted(member for member, _ in scope["read"]), [1, 2, 3]
            )
            self.assertEqual([member for member, _ in scope["write"]], [0])
            self.assertEqual([member for member, _ in scope["sync"]], [0])
            self.assertEqual(pf.degraded(0), None)
            self.assertEqual(self.phys(0, 0), b"WXYZ")
            print(
                "successful repair: degraded={} phys member0={}".format(
                    pf.degraded(0), self.phys(0, 0)
                )
            )

            # The identical member 1 read error now cannot matter: the target
            # page is read directly from member 0.
            faults.raise_read(1, 0)
            snapshot = faults.snapshot()
            self.assertEqual(pf.read(0), b"WXYZ")
            scope = faults.since(snapshot)
            self.assertEqual([member for member, _ in scope["read"]], [0])
            print(
                "repaired then same read fault: reads={} value={}".format(
                    scope["read"], pf.read(0)
                )
            )

            snapshot = faults.snapshot()
            self.assertFalse(pf.repair(0))
            self.assertEqual(
                faults.since(snapshot), {"read": [], "write": [], "sync": []}
            )
            self.assert_stripe1_unchanged()

    def test_flush_syncs_all_members_and_reports_sync_errors(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.read(3)  # capacity 1 evicts logical page 0, writing it back
            self.assertEqual(self.phys(0, 0), b"ABCD")

            faults.raise_sync(2)
            snapshot = faults.snapshot()
            with self.assertRaisesRegex(OSError, "sync failure"):
                buf.flush()
            scope = faults.since(snapshot)
            self.assertEqual(
                sorted(member for member, _ in scope["sync"]), [0, 1, 2, 3]
            )
            print("sync fault: syncs attempted={}".format(scope["sync"]))

    def test_parity_read_error_still_completes_writeback(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.raise_read(3, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()

            reads = list(faults.events["read"])
            writes = list(faults.events["write"])
            self.assertLessEqual(len(reads), 4)
            self.assertEqual([member for member, _ in reads], [0, 3, 1, 2])
            self.assertEqual(sorted(member for member, _ in writes), [0, 3])
            self.assertEqual(pf.degraded(0), None)
            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"bbbb", b"cccc")
            )
            self.assert_stripe1_unchanged()
            print("parity read fault: reads={} writes={}".format(reads, writes))

    def test_other_data_page_update_while_one_member_degraded(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.half_write(0, 0)
            buf = Buffer(pf, capacity=2)
            buf.write(0, b"ABCD")
            buf.flush()
            del faults.faults[("write", 0, 0)]
            self.assertEqual(pf.degraded(0), 0)

            # Overwrite the physical page of healthy member 1 in the same
            # stripe.  The intended value of member 0 (ABCD) is preserved
            # through parity so a later repair is exact.
            buf.write(1, b"1234")
            buf.flush()
            self.assertEqual(self.phys(0, 0), b"ABaa")
            self.assertEqual(self.phys(1, 0), b"1234")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"1234", b"cccc")
            )
            self.assertEqual(pf.read(0), b"ABCD")
            self.assertEqual(pf.read(1), b"1234")
            self.assertEqual(pf.read(2), b"cccc")
            self.assertEqual(pf.degraded(0), 0)
            self.assert_stripe1_unchanged()
            print(
                "sibling update while degraded: phys0={} phys1={} "
                "parity={} degraded={}".format(
                    self.phys(0, 0), self.phys(1, 0), self.phys(3, 0),
                    pf.degraded(0),
                )
            )

            snapshot = faults.snapshot()
            self.assertTrue(pf.repair(0))
            scope = faults.since(snapshot)
            self.assertEqual([member for member, _ in scope["write"]], [0])
            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(
                self.phys(3, 0), xor_pages(b"ABCD", b"1234", b"cccc")
            )
            self.assertEqual(pf.degraded(0), None)

    def test_second_member_write_failure_is_reported(self):
        self.build()
        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.raise_write(0, 0)
            faults.raise_write(3, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            with self.assertRaises(OSError):
                buf.flush()
            self.assertIsNotNone(pf.degraded(0))
            with self.assertRaises(OSError):
                pf.read(0)
            self.assert_stripe1_unchanged()
            print(
                "double write fault: degraded={} (service refused)".format(
                    pf.degraded(0)
                )
            )

    # -- acceptance 3: half parity write is another degradation ----------

    def test_half_write_of_parity_member_and_repair_scope(self):
        self.build()
        initial_parity = xor_pages(b"aaaa", b"bbbb", b"cccc")

        with ParityFile(self.paths, page_size=PAGE) as pf:
            faults = Faults(self, pf)
            faults.half_write(3, 0)
            buf = Buffer(pf, capacity=1)
            buf.write(0, b"ABCD")
            buf.flush()  # target data write is complete; parity write failed

            correct_parity = xor_pages(b"ABCD", b"bbbb", b"cccc")
            torn_parity = correct_parity[:2] + initial_parity[2:]
            self.assertEqual(self.phys(0, 0), b"ABCD")
            self.assertEqual(self.phys(3, 0), torn_parity)
            self.assertEqual(pf.degraded(0), 3)
            print(
                "half parity write: phys data={} torn parity={} degraded={}".format(
                    self.phys(0, 0), self.phys(3, 0), pf.degraded(0)
                )
            )
            self.assert_stripe1_unchanged()
            del faults.faults[("write", 3, 0)]

            # A later normal write-back must not touch the disqualified parity.
            snapshot = faults.snapshot()
            buf.write(0, b"WXYZ")
            buf.read(3)
            scope = faults.since(snapshot)
            self.assertEqual([member for member, _ in scope["write"]], [0])
            self.assertEqual(self.phys(0, 0), b"WXYZ")
            self.assertEqual(self.phys(3, 0), torn_parity)
            self.assertEqual(pf.read(0), b"WXYZ")
            print(
                "WXYZ while parity degraded: writes={} parity stays {}".format(
                    scope["write"], self.phys(3, 0)
                )
            )

            # Member 1 read error: logical page 0 is still directly readable
            # from complete member 0, but page 1 cannot use torn parity.
            faults.raise_read(1, 0)
            snapshot0 = faults.snapshot()
            self.assertEqual(pf.read(0), b"WXYZ")
            reads0 = faults.since(snapshot0)["read"]
            self.assertEqual([member for member, _ in reads0], [0])

            snapshot1 = faults.snapshot()
            with self.assertRaises(OSError):
                pf.read(1)
            reads1 = faults.since(snapshot1)["read"]
            self.assertEqual([member for member, _ in reads1], [1])
            self.assertNotIn(3, [member for member, _ in reads1])
            print(
                "parity degraded + member 1 read fault: page0 reads={} "
                "page1 reads={} -> OSError".format(reads0, reads1)
            )

            del faults.faults[("read", 1, 0)]
            snapshot = faults.snapshot()
            self.assertTrue(pf.repair(0))
            scope = faults.since(snapshot)
            self.assertEqual([member for member, _ in scope["write"]], [3])
            self.assertEqual([member for member, _ in scope["sync"]], [3])
            self.assertEqual(
                sorted(member for member, _ in scope["read"]), [0, 1, 2]
            )
            final_parity = xor_pages(b"WXYZ", b"bbbb", b"cccc")
            self.assertEqual(self.phys(3, 0), final_parity)
            self.assertEqual(pf.degraded(0), None)
            print(
                "parity repair: writes={} syncs={} parity={} degraded={}".format(
                    scope["write"], scope["sync"], self.phys(3, 0),
                    pf.degraded(0),
                )
            )
            self.assert_stripe1_unchanged()


if __name__ == "__main__":
    main()
