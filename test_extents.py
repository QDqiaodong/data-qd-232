"""Acceptance tests for the temporary in-process spill area.

Everything runs on real temporary files with the standard library only.
Direct-read leases are exercised through a separate read-only descriptor
that bypasses the Buffer exactly like a downstream consumer would.
"""

import os
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from blocks import BlockFile
from cache import Buffer
from extents import (
    ExtentBoundsError,
    InvalidHandleError,
    LeaseError,
    NoSpaceError,
    ReadLease,
    SegmentHandle,
    SpillArea,
)


PAGE_SIZE = 4
NINE = 9


def garbage_byte(page):
    # Distinct, non-zero content per physical page so a missing zero-fill
    # would be immediately visible.
    return (0xA0 + page) & 0xFF


def make_file(path, pages=NINE, page_size=PAGE_SIZE):
    with open(path, "wb") as f:
        for page in range(pages):
            f.write(bytes((garbage_byte(page),)) * page_size)


def page(tag):
    return bytes((tag,)) * PAGE_SIZE


def direct_read(fd, physical_page, page_size=PAGE_SIZE):
    return os.pread(fd, page_size, physical_page * page_size)


class SpillAreaTest(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "spill")
        make_file(self.path)

    def open_area(self, capacity=4):
        disk = BlockFile(self.path, page_size=PAGE_SIZE)
        self.addCleanup(disk.close)
        return SpillArea(Buffer(disk, capacity=capacity), self.path)

    # ------------------------------------------------------------------
    # Basic allocation, zero-fill and handle rules

    def test_first_fit_allocation_and_zero_fill(self):
        area = self.open_area()
        a = area.allocate(2)
        b = area.allocate(1)
        guard = area.allocate(3)
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_start(b), 2)
        self.assertEqual(area.segment_start(guard), 3)
        self.assertEqual(area.free_ranges(), [(6, 9)])

        # Freshly allocated pages read as zeros, never the old occupant bytes.
        for offset in range(2):
            self.assertEqual(area.read(a, offset), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.read(b, 0), b"\x00" * PAGE_SIZE)
        self.assertEqual(
            direct_read(area.read_only_fd, 0),
            bytes((garbage_byte(0),)) * PAGE_SIZE,
        )

    def test_written_pages_go_through_buffer_and_read_back(self):
        area = self.open_area()
        a = area.allocate(2)
        area.write(a, 0, page(0x11))
        area.write(a, 1, page(0x22))
        self.assertEqual(area.read(a, 0), page(0x11))
        self.assertEqual(area.read(a, 1), page(0x22))

    def test_invalid_arguments_and_handles_are_rejected(self):
        area = self.open_area()
        with self.assertRaises(ExtentBoundsError):
            area.allocate(0)
        with self.assertRaises(ExtentBoundsError):
            area.allocate(-1)
        with self.assertRaises(ExtentBoundsError):
            area.allocate(1.5)
        with self.assertRaises(NoSpaceError):
            area.allocate(10)

        a = area.allocate(2)
        area.write(a, 0, page(1))
        for bad_offset in (-1, 2, True):
            with self.assertRaises(ExtentBoundsError):
                area.read(a, bad_offset)
            with self.assertRaises(ExtentBoundsError):
                area.write(a, bad_offset, page(1))
        with self.assertRaises(ExtentBoundsError):
            area.write(a, 0, b"x")  # not a full page

        with self.assertRaises(ExtentBoundsError):
            area.resize(a, 1)  # shrink
        with self.assertRaises(ExtentBoundsError):
            area.resize(a, 0)

        foreign = object()
        with self.assertRaises(InvalidHandleError):
            area.read(foreign, 0)

        other_area = self.open_area()
        with self.assertRaises(InvalidHandleError):
            other_area.read(a, 0)
        other_area.close()

        area.free(a)
        with self.assertRaises(InvalidHandleError):
            area.read(a, 0)
        with self.assertRaises(InvalidHandleError):
            area.free(a)

    def test_same_length_resize_is_io_free(self):
        area = self.open_area()
        a = area.allocate(2)
        with mock.patch.object(area._backing, "write") as writes, \
                mock.patch.object(area._backing, "sync") as syncs, \
                mock.patch.object(area._backing, "read") as reads:
            area.resize(a, 2)
            writes.assert_not_called()
            syncs.assert_not_called()
            reads.assert_not_called()
        self.assertEqual(area.segment_length(a), 2)

    def test_in_place_tail_growth(self):
        area = self.open_area()
        a = area.allocate(2)
        area.write(a, 0, page(0x10))
        area.resize(a, 3)
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 3)
        self.assertEqual(area.read(a, 0), page(0x10))
        self.assertEqual(area.read(a, 1), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.free_ranges(), [(3, 9)])

    def test_first_fit_reuses_lowest_hole(self):
        area = self.open_area()
        a = area.allocate(2)
        b = area.allocate(2)
        c = area.allocate(2)
        area.free(b)
        self.assertEqual(area.free_ranges(), [(2, 4), (6, 9)])
        d = area.allocate(1)
        self.assertEqual(area.segment_start(d), 2)

    # ------------------------------------------------------------------
    # Lease rules

    def test_lease_flushes_then_allows_direct_reads_and_pins_bytes(self):
        area = self.open_area()
        a = area.allocate(2)
        area.write(a, 0, page(0x31))
        area.write(a, 1, page(0x32))

        with mock.patch.object(area._backing, "write",
                               wraps=area._backing.write) as writes, \
                mock.patch.object(area._backing, "sync",
                                  wraps=area._backing.sync) as syncs:
            lease = area.lend(a, 0, 2)
            writes.assert_called()
            syncs.assert_called_once()

        self.assertIsInstance(lease, ReadLease)
        self.assertEqual(lease.start_page, 0)
        self.assertEqual(lease.page_count, 2)
        self.assertEqual(
            direct_read(area.read_only_fd, lease.start_page), page(0x31)
        )
        self.assertEqual(lease.read_page(1), page(0x32))

        # Logical writes overlapping the lease are refused.
        with self.assertRaises(LeaseError):
            area.write(a, 1, page(0x99))
        # Freeing while leased is refused.
        with self.assertRaises(LeaseError):
            area.free(a)

        lease.release()
        self.assertFalse(lease.active)
        lease.release()  # idempotent
        # After the only lease is gone, writes work again.
        area.write(a, 1, page(0x99))
        self.assertEqual(area.read(a, 1), page(0x99))

    def test_lease_refusals_create_nothing(self):
        area = self.open_area()
        a = area.allocate(2)
        area.write(a, 0, page(1))
        with self.assertRaises(LeaseError):
            area.lend(a, 0, 2)  # second page unwritten
        with self.assertRaises(ExtentBoundsError):
            area.lend(a, 0, 0)
        with self.assertRaises(ExtentBoundsError):
            area.lend(a, 1, 2)  # beyond the segment
        self.assertEqual(a and area._segments[a._id].leases, {})
        self.assertEqual(area._leases, {})

    def test_lend_flush_failure_creates_no_lease_and_retries(self):
        disk = BlockFile(self.path, page_size=PAGE_SIZE)
        self.addCleanup(disk.close)
        area = SpillArea(Buffer(disk, capacity=1), self.path)
        a = area.allocate(2)
        area.write(a, 0, page(0x71))
        area.write(a, 1, page(0x72))

        with mock.patch.object(disk, "sync",
                               side_effect=OSError("sync down")):
            with self.assertRaisesRegex(OSError, "sync down"):
                area.lend(a, 0, 2)

        self.assertEqual(area._leases, {})
        self.assertEqual(area._segments[a._id].leases, {})
        self.assertEqual(area.read(a, 0), page(0x71))
        self.assertEqual(area.read(a, 1), page(0x72))

        lease = area.lend(a, 0, 2)
        self.assertEqual(lease.read_page(0), page(0x71))
        lease.release()

    def test_overlapping_leases_release_independently(self):
        area = self.open_area()
        a = area.allocate(2)
        area.write(a, 0, page(1))
        area.write(a, 1, page(2))
        first = area.lend(a, 0, 2)
        second = area.lend(a, 0, 1)

        with self.assertRaises(LeaseError):
            area.write(a, 0, page(9))
        first.release()
        # The second lease still covers page 0.
        with self.assertRaises(LeaseError):
            area.write(a, 0, page(9))
        # Page 1 is no longer covered.
        area.write(a, 1, page(8))
        second.release()
        area.write(a, 0, page(9))
        self.assertEqual(area.read(a, 0), page(9))

    def test_growth_past_end_of_file_is_rejected_even_with_a_free_hole(self):
        area = self.open_area()
        a = area.allocate(7)
        b = area.allocate(1)  # physical page 7; page 8 stays free
        area.write(a, 0, page(1))
        area.write(b, 0, page(2))
        with self.assertRaises(NoSpaceError):
            area.resize(a, 10)  # would need pages 0..9 in a 9-page file
        # No metadata moved while rejecting the impossible layout.
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 7)
        self.assertEqual(area.segment_start(b), 7)
        self.assertEqual(area.free_ranges(), [(8, 9)])
        # The largest legal in-place growth uses the single migration slot:
        # B vacates into the free page so A can span pages 0..7.
        area.resize(a, 8)
        self.assertEqual(area.segment_start(b), 8)
        self.assertEqual(area.segment_length(a), 8)
        self.assertEqual(area.read(b, 0), page(2))
        self.assertEqual(area.read(a, 0), page(1))
        # One more page would need 10 pages in a 9-page file.
        with self.assertRaises(NoSpaceError):
            area.resize(a, 9)

    def test_unwritten_offsets_stay_unwritten_through_migration(self):
        area = self.open_area()
        a = area.allocate(3)
        area.write(a, 0, page(0x41))
        area.write(a, 2, page(0x43))
        # Fill the tail so growth has to migrate.
        area.allocate(3)
        area.resize(a, 4)
        self.assertEqual(area.read(a, 0), page(0x41))
        self.assertEqual(area.read(a, 1), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.read(a, 2), page(0x43))
        self.assertEqual(area.read(a, 3), b"\x00" * PAGE_SIZE)
        with self.assertRaises(LeaseError):
            area.lend(a, 0, 2)  # offset 1 has never been written
        lease = area.lend(a, 0, 1)
        lease.release()

    # ------------------------------------------------------------------
    # Scenario 1: nine pages, A=2, B=1, guard=3, pages 6-8 free

    def _build_scenario_one(self):
        area = self.open_area()
        a = area.allocate(2)
        b = area.allocate(1)
        guard = area.allocate(3)
        area.write(a, 0, page(0x0A))
        area.write(a, 1, page(0x0B))
        area.write(b, 0, page(0x0C))
        for offset in range(3):
            area.write(guard, offset, page(0x20 + offset))
        return area, a, b, guard

    def _assert_logical_contents(self, area, a, b, guard):
        self.assertEqual(area.read(a, 0), page(0x0A))
        self.assertEqual(area.read(a, 1), page(0x0B))
        self.assertEqual(area.read(b, 0), page(0x0C))
        for offset in range(3):
            self.assertEqual(area.read(guard, offset), page(0x20 + offset))

    def test_scenario_one_no_leases_growth_succeeds(self):
        area, a, b, guard = self._build_scenario_one()
        area.resize(a, 3)
        self._assert_logical_contents(area, a, b, guard)
        self.assertEqual(area.segment_length(a), 3)
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)

    def test_scenario_one_lease_on_a_pins_a_and_moves_b(self):
        area, a, b, guard = self._build_scenario_one()
        lease = area.lend(a, 0, 2)
        self.assertEqual(lease.start_page, 0)

        area.resize(a, 3)

        # A must stay at physical 0 and grow in place; B must migrate away.
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 3)
        self.assertNotEqual(area.segment_start(b), 2)
        self.assertEqual(lease.start_page, 0)
        self.assertEqual(
            direct_read(area.read_only_fd, 0), page(0x0A)
        )
        self.assertEqual(lease.read_page(1), page(0x0B))

        self._assert_logical_contents(area, a, b, guard)
        # New offset reads zero and cannot be lent before being written.
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)
        with self.assertRaises(LeaseError):
            area.lend(a, 2, 1)
        # Unleased offsets of A remain writable; leased ones do not.
        area.write(a, 2, page(0x0D))
        self.assertEqual(area.read(a, 2), page(0x0D))
        with self.assertRaises(LeaseError):
            area.write(a, 0, page(0x77))
        lease.release()

    def test_scenario_one_lease_on_b_pins_b_and_moves_a(self):
        area, a, b, guard = self._build_scenario_one()
        lease = area.lend(b, 0, 1)
        self.assertEqual(lease.start_page, 2)

        area.resize(a, 3)

        self.assertEqual(area.segment_start(b), 2)
        self.assertEqual(area.segment_start(a), 6)
        self.assertEqual(area.segment_length(a), 3)
        self.assertEqual(
            direct_read(area.read_only_fd, 2), page(0x0C)
        )
        self.assertEqual(lease.read_page(0), page(0x0C))
        self._assert_logical_contents(area, a, b, guard)
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)
        with self.assertRaises(LeaseError):
            area.lend(a, 2, 1)
        lease.release()

    def test_scenario_one_both_leased_fails_without_io_then_retries(self):
        area, a, b, guard = self._build_scenario_one()
        lease_a = area.lend(a, 0, 2)
        lease_b = area.lend(b, 0, 1)

        with mock.patch.object(area._backing, "write") as writes, \
                mock.patch.object(area._backing, "sync") as syncs:
            with self.assertRaises(NoSpaceError):
                area.resize(a, 3)
            writes.assert_not_called()
            syncs.assert_not_called()

        # Nothing changed: mappings, lengths, leases and bytes.
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 2)
        self.assertEqual(area.segment_start(b), 2)
        self.assertEqual(direct_read(area.read_only_fd, 0), page(0x0A))
        self.assertEqual(direct_read(area.read_only_fd, 2), page(0x0C))

        lease_a.release()
        area.resize(a, 3)  # same conditions, one lease released
        self.assertEqual(area.segment_start(b), 2)
        self.assertEqual(
            direct_read(area.read_only_fd, lease_b.start_page), page(0x0C)
        )
        self._assert_logical_contents(area, a, b, guard)
        lease_b.release()

    # ------------------------------------------------------------------
    # Scenario 2: fragmented free space, holes at pages 6 and 8

    def _build_scenario_two(self):
        area = self.open_area()
        a = area.allocate(2)
        b = area.allocate(1)
        guard = area.allocate(3)
        h6 = area.allocate(1)
        h7 = area.allocate(1)
        h8 = area.allocate(1)
        area.write(a, 0, page(0x50 + a._id))
        area.write(a, 1, page(0x60 + a._id))
        for handle in (b, guard, h6, h7, h8):
            area.write(handle, 0, page(0x50 + handle._id))
        area.free(h6)
        area.free(h8)
        self.assertEqual(area.free_ranges(), [(6, 7), (8, 9)])
        return area, a, b, guard, h7

    def test_scenario_two_leased_b_blocks_growth_across_holes(self):
        area, a, b, guard, h7 = self._build_scenario_two()
        lease_b = area.lend(b, 0, 1)

        with mock.patch.object(area._backing, "write") as writes, \
                mock.patch.object(area._backing, "sync") as syncs:
            with self.assertRaises(NoSpaceError):
                area.resize(a, 3)
            writes.assert_not_called()
            syncs.assert_not_called()

        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 2)
        self.assertEqual(area.segment_start(b), 2)
        lease_b.release()

    def test_scenario_two_leased_a_allows_b_into_single_page_hole(self):
        area, a, b, guard, h7 = self._build_scenario_two()
        lease_a = area.lend(a, 0, 2)

        area.resize(a, 3)  # physical placement, not total free count, matters

        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 3)
        self.assertEqual(area.segment_start(b), 6)
        self.assertEqual(area.read(b, 0), page(0x50 + b._id))
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.read(guard, 0), page(0x50 + guard._id))
        self.assertEqual(area.read(h7, 0), page(0x50 + h7._id))
        lease_a.release()

    # ------------------------------------------------------------------
    # Scenario 3: capacity 1 eviction, injected migration sync failure

    def test_scenario_three_fault_then_retry_and_stale_handle_rules(self):
        disk = BlockFile(self.path, page_size=PAGE_SIZE)
        self.addCleanup(disk.close)
        area = SpillArea(Buffer(disk, capacity=1), self.path)

        a = area.allocate(2)
        b = area.allocate(1)
        guard = area.allocate(3)
        area.write(a, 0, page(0x0A))
        area.write(a, 1, page(0x0B))
        area.write(b, 0, page(0x0C))
        area.write(guard, 0, page(0x20))

        lease_b = area.lend(b, 0, 1)  # flush+sync; B pinned at physical 2
        self.assertEqual(lease_b.start_page, 2)

        # Latest A/0 now exists only in the single Buffer slot.
        area.write(a, 0, page(0xAF))

        with mock.patch.object(disk, "sync",
                               side_effect=OSError("injected migration sync")):
            with self.assertRaisesRegex(OSError, "injected migration sync"):
                area.resize(a, 3)

        # Original mapping, length, leases and accepted content survive.
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.segment_length(a), 2)
        self.assertEqual(area.read(a, 0), page(0xAF))
        self.assertEqual(area.read(a, 1), page(0x0B))
        self.assertEqual(area.read(b, 0), page(0x0C))
        self.assertEqual(
            direct_read(area.read_only_fd, lease_b.start_page), page(0x0C)
        )
        self.assertTrue(lease_b.active)

        # I/O recovered: retry must migrate the latest values, not stale disk.
        area.resize(a, 3)
        self.assertEqual(area.segment_start(a), 6)
        self.assertEqual(area.segment_length(a), 3)
        self.assertEqual(direct_read(area.read_only_fd, 6), page(0xAF))
        self.assertEqual(direct_read(area.read_only_fd, 7), page(0x0B))
        self.assertEqual(area.read(a, 0), page(0xAF))
        self.assertEqual(area.read(a, 1), page(0x0B))
        self.assertEqual(area.read(a, 2), b"\x00" * PAGE_SIZE)
        lease_b.release()

        # Overlapping leases: returning one does not lift the other's pin.
        l1 = area.lend(a, 0, 1)
        l2 = area.lend(a, 0, 1)
        with self.assertRaises(LeaseError):
            area.write(a, 0, page(1))
        l1.release()
        with self.assertRaises(LeaseError):
            area.write(a, 0, page(1))
        l2.release()
        area.write(a, 0, page(0xAE))
        self.assertEqual(area.read(a, 0), page(0xAE))

        # Free and re-allocate: old handles die; the new segment reads zeros
        # rather than the bytes its physical pages still hold on disk.
        area.free(a)
        with self.assertRaises(InvalidHandleError):
            area.read(a, 0)
        with self.assertRaises(InvalidHandleError):
            area.resize(a, 3)

        # First fit reclaims the lowest hole (the migration source at 0-1),
        # whose disk bytes still belong to the previous occupant.
        fresh = area.allocate(2)
        self.assertEqual(area.segment_start(fresh), 0)
        self.assertEqual(direct_read(area.read_only_fd, 0), page(0xAF))
        self.assertEqual(direct_read(area.read_only_fd, 1), page(0x0B))
        self.assertEqual(area.read(fresh, 0), b"\x00" * PAGE_SIZE)
        self.assertEqual(area.read(fresh, 1), b"\x00" * PAGE_SIZE)

    def test_failed_migration_leaves_no_partial_dirty_cache_state(self):
        disk = BlockFile(self.path, page_size=PAGE_SIZE)
        self.addCleanup(disk.close)
        area = SpillArea(Buffer(disk, capacity=1), self.path)
        a = area.allocate(2)
        area.allocate(3)  # block the tail to force migration
        area.write(a, 0, page(0x61))
        area.write(a, 1, page(0x62))

        with mock.patch.object(disk, "sync",
                               side_effect=OSError("migration fault")):
            with self.assertRaisesRegex(OSError, "migration fault"):
                area.resize(a, 3)

        # The Buffer holds no destination-only entries after the failure.
        self.assertEqual(area.segment_start(a), 0)
        self.assertEqual(area.read(a, 0), page(0x61))
        self.assertEqual(area.read(a, 1), page(0x62))
        self.assertTrue(all(page < 3 or page not in area._buffer._pages
                            for page in range(area.pages)))

    # ------------------------------------------------------------------
    # Lifecycle

    def test_close_is_idempotent_and_invalidates_state(self):
        area = self.open_area()
        a = area.allocate(1)
        area.write(a, 0, page(1))
        area.close()
        area.close()
        with self.assertRaises(InvalidHandleError):
            area.read(a, 0)
        with self.assertRaises(InvalidHandleError):
            _ = area.read_only_fd

    def test_context_manager_closes_read_only_descriptor(self):
        with self.open_area() as area:
            fd = area.read_only_fd
            self.assertGreaterEqual(fd, 0)
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_plain_buffer_and_blockfile_still_usable(self):
        disk = BlockFile(self.path, page_size=PAGE_SIZE)
        self.addCleanup(disk.close)
        buf = Buffer(disk, capacity=2)
        buf.write(0, page(0x77))
        buf.flush()
        self.assertEqual(disk.read(0), page(0x77))
        area = SpillArea(buf, self.path)
        seg = area.allocate(1)
        area.write(seg, 0, page(0x88))
        self.assertEqual(buf.read(0), page(0x88))
        area.close()
