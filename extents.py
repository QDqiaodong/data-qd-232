"""In-process temporary spill extents over a fixed block file and ``Buffer``.

The spill area carves the existing fixed-size block file into contiguous
page segments.  All segment table state (segments, free ranges, leases and
written-page markers) lives only in this process and is discarded when the
:class:`SpillArea` is closed; nothing is persisted across reopen.

Segments are addressed through stable :class:`SegmentHandle` objects.  A
handle keeps working when its segment migrates to another physical range,
and a freed handle is rejected forever even if its old physical pages are
reallocated to a new segment.

A :class:`ReadLease` pins a fully written logical sub-range to its current
physical pages: before the lease is granted every dirty page is written
back and the file is synchronized, so the caller may read the leased bytes
straight from a read-only file descriptor without going through the
buffer.  Leased pages can neither be overwritten nor moved.
"""

import os


class ExtentError(ValueError):
    """Base class for every spill area refusal."""


class InvalidHandleError(ExtentError):
    """The handle is unknown, belongs to another area, or was freed."""


class ExtentBoundsError(ExtentError):
    """An offset/length is out of range, non-positive, or a shrink was asked."""


class LeaseError(ExtentError):
    """A lease cannot be granted/honored or a leased segment is busy."""


class NoSpaceError(ExtentError):
    """No legal contiguous physical placement exists for the request."""


class _SegmentRecord:
    __slots__ = ("id", "start", "length", "written", "leases")

    def __init__(self, segment_id, start, length):
        self.id = segment_id
        self.start = start
        self.length = length
        # Logical offsets that have received at least one successful full
        # page write.  Metadata only; page content itself stays in Buffer.
        self.written = set()
        # lease id -> (logical offset low, logical offset high)
        self.leases = {}


class SegmentHandle:
    """Opaque handle returned by :meth:`SpillArea.allocate`."""

    __slots__ = ("_area", "_id")

    def __init__(self, area, segment_id):
        self._area = area
        self._id = segment_id

    def __repr__(self):
        return f"SegmentHandle(id={self._id})"


class ReadLease:
    """A direct-read grant over a contiguous, fully written physical range.

    ``start_page`` and ``page_count`` describe physical pages of the backing
    file.  The bytes at those pages stay fixed until the lease is released:
    logical writes overlapping the lease are refused and the owning segment
    cannot migrate while any lease is active.
    """

    __slots__ = (
        "_area",
        "_lease_id",
        "_segment_id",
        "start_page",
        "page_count",
        "_released",
    )

    def __init__(self, area, lease_id, segment_id, start_page, page_count):
        self._area = area
        self._lease_id = lease_id
        self._segment_id = segment_id
        self.start_page = start_page
        self.page_count = page_count
        self._released = False

    @property
    def active(self):
        return not self._released

    def read_page(self, index):
        """Read one leased page through the area's read-only descriptor."""
        if self._released:
            raise LeaseError("read lease has already been released")
        if type(index) is not int or not 0 <= index < self.page_count:
            raise ExtentBoundsError("leased page index outside the lease")
        area = self._area
        at = (self.start_page + index) * area.page_size
        data = bytearray()
        while len(data) < area.page_size:
            part = os.pread(
                area.read_only_fd, area.page_size - len(data), at + len(data)
            )
            if not part:
                raise OSError("truncated backing file while reading a lease")
            data.extend(part)
        return bytes(data)

    def release(self):
        """Release this lease.  Idempotent; other leases are unaffected."""
        if self._released:
            return
        self._released = True
        self._area._release_lease(self._lease_id)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()

    def __repr__(self):
        state = "active" if self.active else "released"
        return (
            f"ReadLease(start_page={self.start_page}, "
            f"page_count={self.page_count}, {state})"
        )


class SpillArea:
    """Temporary in-process spill area layered on an ordinary ``Buffer``.

    ``buffer`` is a regular :class:`cache.Buffer` backed by a
    :class:`blocks.BlockFile`; ``path`` is that same file's path, opened once
    here with ``O_RDONLY`` so lease holders can bypass the buffer.

    The area owns the block file while it is open.  The plain Buffer/BlockFile
    calls still work, but mixing the area with online export or recoverable
    mode on the same file is not supported.
    """

    def __init__(self, buffer, path):
        self._buffer = buffer
        self._backing = buffer._backing
        self.page_size = self._backing.page_size
        self.pages = self._backing.pages
        self._zero = b"\x00" * self.page_size
        self._segments = {}
        self._leases = {}
        self._next_segment_id = 1
        self._next_lease_id = 1
        self._closed = False
        self._free = [(0, self.pages)] if self.pages else []
        self._read_only_fd = os.open(os.fspath(path), os.O_RDONLY)

    # ------------------------------------------------------------------
    # Lifecycle

    @property
    def read_only_fd(self):
        """Read-only descriptor for direct ``pread`` of leased physical pages."""
        if self._closed:
            raise InvalidHandleError("spill area is closed")
        return self._read_only_fd

    def close(self):
        """Close the read-only descriptor.  The in-memory segment table is lost."""
        if self._closed:
            return
        self._closed = True
        if self._read_only_fd >= 0:
            fd = self._read_only_fd
            self._read_only_fd = -1
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # ------------------------------------------------------------------
    # Segment allocation / release

    def allocate(self, page_count):
        """Allocate ``page_count`` contiguous pages; first fit from page 0."""
        self._require_open()
        if type(page_count) is not int or page_count <= 0:
            raise ExtentBoundsError("allocation length must be a positive integer")
        for index, (lo, hi) in enumerate(self._free):
            if hi - lo >= page_count:
                segment_id = self._next_segment_id
                self._next_segment_id += 1
                record = _SegmentRecord(segment_id, lo, page_count)
                self._segments[segment_id] = record
                self._rebuild_free()
                return SegmentHandle(self, segment_id)
        raise NoSpaceError("no free interval is large enough for the segment")

    def free(self, handle):
        """Release a segment.  Refused while it still has active leases."""
        record = self._use(handle)
        if record.leases:
            raise LeaseError("cannot free a segment with active read leases")
        lo, hi = record.start, record.start + record.length
        del self._segments[record.id]
        self._rebuild_free()
        # Drop cached entries for the reclaimed pages so a later occupant
        # can never be overwritten by a stale LRU write-back.
        self._discard_cached_pages(lo, hi)

    # ------------------------------------------------------------------
    # Logical page I/O

    def read(self, handle, offset):
        """Read one page at a segment-relative offset.

        Unwritten pages return a fresh all-zero page without touching disk,
        so bytes left by a previous occupant can never leak through.
        """
        record = self._use(handle)
        self._check_offset(record, offset)
        if offset not in record.written:
            return self._zero
        return self._buffer.read(record.start + offset)

    def write(self, handle, offset, data):
        """Write one complete page at a segment-relative offset."""
        record = self._use(handle)
        self._check_offset(record, offset)
        if not isinstance(data, bytes) or len(data) != self.page_size:
            raise ExtentBoundsError("write requires exactly one page of bytes")
        for lo, hi in record.leases.values():
            if lo <= offset < hi:
                raise LeaseError(
                    "written page is protected by an active read lease"
                )
        # Mark the page written only after the buffer accepted the write;
        # an eviction failure must not change the written set.
        self._buffer.write(record.start + offset, data)
        record.written.add(offset)

    def resize(self, handle, new_length):
        """Grow a segment to ``new_length`` pages; shrinking is refused.

        Requesting the current length is an I/O-free no-op.  Growth extends
        in place when the adjacent pages are free; otherwise a single
        migration window is searched, with leased segments pinned in place.
        """
        record = self._use(handle)
        if type(new_length) is not int:
            raise ExtentBoundsError("new_length must be an integer")
        if new_length <= 0:
            raise ExtentBoundsError("new_length must be a positive integer")
        old_length = record.length
        if new_length == old_length:
            return
        if new_length < old_length:
            raise ExtentBoundsError("segments cannot be shrunk")

        tail_lo = record.start + old_length
        tail_hi = record.start + new_length
        if tail_hi <= self.pages and self._range_is_free(tail_lo, tail_hi):
            record.length = new_length
            self._rebuild_free()
            return

        # Planning is pure metadata: a refusal here performs no I/O at all.
        initial_free = list(self._free)
        plan = self._plan_relocation(record, new_length, initial_free)
        if plan is None:
            raise NoSpaceError(
                "no legal layout fits the requested segment length"
            )
        self._execute_plan(record, new_length, plan)

    # ------------------------------------------------------------------
    # Direct-read leases

    def lend(self, handle, offset, length):
        """Lend a non-empty, fully written sub-range for direct reads.

        All leased pages are written back and synchronized before the lease
        is published.  A refused call never creates a lease.
        """
        record = self._use(handle)
        if type(offset) is not int or type(length) is not int:
            raise ExtentBoundsError("lease offset and length must be integers")
        if length <= 0:
            raise ExtentBoundsError("a lease must cover at least one page")
        if offset < 0 or offset + length > record.length:
            raise ExtentBoundsError("lease range lies outside the segment")
        for page_offset in range(offset, offset + length):
            if page_offset not in record.written:
                raise LeaseError(
                    "can only lend pages that have already been written"
                )

        # Publish nothing until the required write-back and sync succeeded.
        self._buffer.flush()

        lease_id = self._next_lease_id
        self._next_lease_id += 1
        record.leases[lease_id] = (offset, offset + length)
        self._leases[lease_id] = (record.id, offset, offset + length)
        return ReadLease(
            self,
            lease_id,
            record.id,
            record.start + offset,
            length,
        )

    def _release_lease(self, lease_id):
        entry = self._leases.pop(lease_id, None)
        if entry is None:
            return
        segment_id, _lo, _hi = entry
        record = self._segments.get(segment_id)
        if record is not None:
            record.leases.pop(lease_id, None)

    # ------------------------------------------------------------------
    # Introspection helpers

    def segment_start(self, handle):
        """Physical start page of the segment (may change on migration)."""
        return self._use(handle).start

    def segment_length(self, handle):
        return self._use(handle).length

    def free_ranges(self):
        """Snapshot of currently free physical intervals as ``(lo, hi)``."""
        self._require_open()
        return list(self._free)

    # ------------------------------------------------------------------
    # Validation helpers

    def _require_open(self):
        if self._closed:
            raise InvalidHandleError("spill area is closed")

    def _use(self, handle):
        self._require_open()
        if not isinstance(handle, SegmentHandle) or handle._area is not self:
            raise InvalidHandleError("unknown segment handle")
        record = self._segments.get(handle._id)
        if record is None:
            raise InvalidHandleError(
                "segment handle refers to a freed segment"
            )
        return record

    def _check_offset(self, record, offset):
        if type(offset) is not int or not 0 <= offset < record.length:
            raise ExtentBoundsError("offset lies outside the segment")

    # ------------------------------------------------------------------
    # Free-space metadata

    def _rebuild_free(self):
        occupied = sorted(
            (record.start, record.start + record.length)
            for record in self._segments.values()
        )
        free_ranges = []
        cursor = 0
        for lo, hi in occupied:
            if lo > cursor:
                free_ranges.append((cursor, lo))
            if hi > cursor:
                cursor = hi
        if cursor < self.pages:
            free_ranges.append((cursor, self.pages))
        self._free = free_ranges

    def _range_is_free(self, lo, hi):
        for free_lo, free_hi in self._free:
            if free_lo <= lo and hi <= free_hi:
                return True
            if free_lo >= hi:
                break
        return False

    def _discard_cached_pages(self, lo, hi):
        """Remove Buffer entries for a reclaimed physical page range."""
        pages = self._buffer._pages
        for page in range(lo, hi):
            pages.pop(page, None)

    # ------------------------------------------------------------------
    # Relocation planning and execution

    def _ordered_segments(self):
        return [
            self._segments[segment_id]
            for segment_id in sorted(self._segments)
        ]

    def _plan_relocation(self, target, new_length, initial_free):
        # Option A: move the growing segment itself into an initially free
        # interval.  A leased segment may not change its physical start.
        if not target.leases:
            for lo, hi in initial_free:
                if hi - lo >= new_length:
                    return ("move-target", lo)

        # Option B: the target grows in place and exactly one other,
        # lease-free segment migrates into an initially free interval.
        grown_lo = target.start
        grown_hi = target.start + new_length
        if grown_hi > self.pages:
            # Even moving every other segment could not create pages past
            # the end of this fixed-size file.
            return None
        for other in self._ordered_segments():
            if other is target or other.leases:
                continue
            # The destination must be an interval that was already free at
            # the start of this call; a segment may not be parked on top of
            # another occupant's (including its own) footprint.
            for lo, hi in initial_free:
                if hi - lo < other.length:
                    continue
                new_lo, new_hi = lo, lo + other.length
                if self._layout_fits(
                    target, (grown_lo, grown_hi), other, (new_lo, new_hi)
                ):
                    return ("move-other", other.id, lo)
        return None

    def _layout_fits(self, target, grown_range, moved, moved_new_range):
        g_lo, g_hi = grown_range
        n_lo, n_hi = moved_new_range
        # Half-open ranges overlap exactly when both starts precede the
        # other range's end; reject the layout on any overlap.
        if g_lo < n_hi and n_lo < g_hi:
            return False
        for record in self._segments.values():
            if record is target or record is moved:
                continue
            s_lo = record.start
            s_hi = record.start + record.length
            if g_lo < s_hi and s_lo < g_hi:
                return False
            if n_lo < s_hi and s_lo < n_hi:
                return False
        return True

    def _execute_plan(self, target, new_length, plan):
        if plan[0] == "move-target":
            destination = plan[1]
            old_start = target.start
            old_length = target.length
            self._relocate_written_pages(
                target, old_start, destination, old_length
            )
            # Publish only after the full destination is written and synced.
            target.start = destination
            target.length = new_length
            self._rebuild_free()
            self._discard_cached_pages(old_start, old_start + old_length)
            return

        _kind, other_id, destination = plan
        other = self._segments[other_id]
        old_start = other.start
        old_length = other.length
        self._relocate_written_pages(
            other, old_start, destination, old_length
        )
        other.start = destination
        target.length = new_length
        self._rebuild_free()
        self._discard_cached_pages(old_start, old_start + old_length)

    def _relocate_written_pages(self, record, src_start, dst_start, length):
        """Copy written pages to their new physical location.

        Latest logical values come through the Buffer, so dirty pages that
        have never reached disk migrate correctly.  Besides the Buffer's
        own entries, at most one page (``data``) is held at a time; the
        unwritten offsets are deliberately skipped and stay unwritten.
        """
        touched_destinations = []
        try:
            for offset in sorted(record.written):
                if offset >= length:
                    continue
                data = self._buffer.read(src_start + offset)
                destination_page = dst_start + offset
                self._buffer.write(destination_page, data)
                touched_destinations.append(destination_page)
            # Every migrated written page must be durable before publishing.
            self._buffer.flush()
        except BaseException:
            # The call failed before publishing: metadata still describes the
            # old layout.  Drop the destination-only cache entries so a later
            # reallocation can never meet a stale write-back; source entries
            # (and thus every accepted logical value) are left untouched.
            pages = self._buffer._pages
            for page in touched_destinations:
                pages.pop(page, None)
            raise
