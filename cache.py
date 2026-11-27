"""Bounded LRU write-back buffer for a fixed-size block file."""

from collections import OrderedDict
from collections.abc import Mapping
import os
import struct
import weakref
import zlib


MAX_EXPORT_PAGES = 262_144
MAX_EXPORT_PAGE_SIZE = 4_096
MAX_EXPORT_CAPACITY = 1_024
MAX_EXTRA_PAGES = 128

RECOVERY_SUFFIX = ".recover"


class ExportPressureError(RuntimeError):
    """Raised when an export cannot reserve enough old-image page slots."""


class RecoverableBufferError(OSError, RuntimeError, ValueError):
    """A recoverable buffer is closed or has entered a fatal I/O state."""


class _Page:
    __slots__ = ("data", "dirty")

    def __init__(self, data, dirty=False):
        self.data = data
        self.dirty = dirty


class PoolPressureError(RuntimeError):
    """Raised when no page may be evicted to admit a miss.

    This is a pure admission decision: the pool has not touched any backing
    file, installed the requested page, or changed cache membership or use
    order.  It is distinct from :class:`PoolWritebackError`, which means a
    victim existed but its dirty write-back failed.
    """


class PoolWritebackError(OSError):
    """A dirty victim could not be written back during admission.

    ``volume`` and ``page`` identify the victim.  ``oserror`` is the original
    :class:`OSError` (also available as ``__cause__``).  The victim keeps its
    complete latest cached value and stays dirty for a later retry.
    """

    def __init__(self, volume, page, oserror):
        self.volume = volume
        self.page = page
        self.oserror = oserror
        super().__init__(
            "write-back failed for volume {!r} page {}: {}".format(
                volume, page, oserror
            )
        )


class ExportHandle:
    """Sequential snapshot iterator returned by :meth:`Buffer.begin_export`.

    A handle is itself an iterator.  Producing a page advances the snapshot
    cursor and immediately releases that page's export protection.
    """

    __slots__ = (
        "_buffer_ref",
        "_backing",
        "_extra_pages",
        "_protected",
        "_next_page",
        "_page_count",
        "_closed",
    )

    def __init__(self, buffer, extra_pages, page_count):
        self._buffer_ref = weakref.ref(buffer)
        self._backing = buffer._backing
        self._extra_pages = extra_pages
        # page number -> complete snapshot bytes for a page that foreground
        # write-back has already started to overwrite.
        self._protected = {}
        self._next_page = 0
        self._page_count = page_count
        self._closed = False

    def __iter__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    @property
    def active(self):
        return not self._closed and self._next_page < self._page_count

    def close(self):
        """Stop the export and release all export-only page versions.

        This intentionally performs no I/O and never discards foreground
        writes held by the buffer.
        """
        if self._closed:
            return
        self._closed = True
        self._protected.clear()
        buffer = self._buffer_ref()
        if buffer is not None and buffer._export is self:
            buffer._export = None

    def __next__(self):
        # A fatal/closed buffer must refuse even when the handle itself was
        # closed, so this check precedes the normal StopIteration below.
        buffer = self._buffer_ref()
        if buffer is not None:
            buffer._before_export_next()

        if self._closed or self._next_page >= self._page_count:
            raise StopIteration

        page = self._next_page
        if page in self._protected:
            data = self._protected[page]
        else:
            # A failure leaves _next_page unchanged, so retrying next()
            # retries this same page.
            data = self._backing.read(page)

        # Release protection before handing the page to the caller.  The
        # returned tuple itself is caller-owned.
        self._next_page = page + 1
        self._protected.pop(page, None)

        if self._next_page >= self._page_count:
            self._closed = True
            if buffer is not None and buffer._export is self:
                buffer._export = None

        return page, data


class Buffer:
    def __init__(self, backing, *, capacity):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self._backing = backing
        self._capacity = capacity
        self._pages = OrderedDict()
        self._export = None

    @classmethod
    def open_recoverable(cls, path, *, page_size, capacity):
        """Open a block file with atomic, recoverable batch semantics.

        The returned object is also a context manager.  Recovery is completed
        before the buffer is returned to the caller.
        """
        if type(page_size) is not int or isinstance(page_size, bool):
            raise ValueError("page_size must be an integer from 1 through 4096")
        if not 1 <= page_size <= MAX_EXPORT_PAGE_SIZE:
            raise ValueError("page_size must be an integer from 1 through 4096")
        if type(capacity) is not int or isinstance(capacity, bool):
            raise ValueError("capacity must be an integer from 1 through 1024")
        if not 1 <= capacity <= MAX_EXPORT_CAPACITY:
            raise ValueError("capacity must be an integer from 1 through 1024")

        # Import here to keep the fixed-page I/O wrapper independent and avoid
        # a module import cycle in type checkers.
        from blocks import BlockFile

        backing = BlockFile(path, page_size=page_size)
        journal = None
        try:
            page_count = backing.pages
            if not 0 <= page_count <= MAX_EXPORT_PAGES:
                raise ValueError("recoverable mode supports at most 262144 pages")
            journal = _RecoveryJournal.open(path, page_size, page_count)
            journal.recover(backing)
            return RecoverableBuffer(
                backing,
                capacity=capacity,
                journal=journal,
            )
        except BaseException:
            if journal is not None:
                try:
                    journal.close()
                except OSError:
                    pass
            try:
                backing.close()
            except OSError:
                pass
            raise

    def _before_export_next(self):
        """Hook used by recoverable buffers to reject use after I/O faults."""

    def _read_page_for_cache(self, page):
        """Read a page on an LRU miss.

        Recoverable mode overrides this to consult an evicted latest page in
        its recovery slot file.
        """
        return self._backing.read(page)

    def _writeback_needs_quota(self, export, page, entry):
        return (
            entry.dirty
            and page >= export._next_page
            and page not in export._protected
        )

    def _check_writeback_quota(self, page, entry):
        """Return whether this write-back needs a new protection slot."""
        export = self._export
        if export is None:
            return False
        if not self._writeback_needs_quota(export, page, entry):
            return False
        if len(export._protected) >= export._extra_pages:
            raise ExportPressureError(
                "not enough extra_pages to preserve the export snapshot"
            )
        return True

    def _prepare_writeback(self, page, entry):
        """Reserve and preserve the export image before first overwrite."""
        if self._check_writeback_quota(page, entry):
            # Read the complete old page before foreground write-back can
            # mix new bytes into the backing page.
            self._export._protected[page] = self._backing.read(page)

    def _check_flush_quota(self):
        """Check the quota for every new protected write in one decision."""
        export = self._export
        if export is None:
            return

        needed = 0
        cursor = export._next_page
        protected = export._protected
        for page, entry in self._pages.items():
            if (
                entry.dirty
                and page >= cursor
                and page not in protected
            ):
                needed += 1

        if len(protected) + needed > export._extra_pages:
            raise ExportPressureError(
                "flush needs more extra_pages than remain for this export"
            )

    def _persist(self, page, entry):
        if entry.dirty:
            self._prepare_writeback(page, entry)
            self._backing.write(page, entry.data)
            entry.dirty = False

    def _store(self, page, entry):
        if page not in self._pages and len(self._pages) == self._capacity:
            oldest, victim = next(iter(self._pages.items()))
            # Any quota error is raised here, before mutation or backing
            # writes, preserving cache contents, dirty bits and LRU order.
            self._persist(oldest, victim)
            del self._pages[oldest]
        self._pages[page] = entry
        self._pages.move_to_end(page)

    def read(self, page):
        self._backing.check(page)
        if page not in self._pages:
            # Reject an impossible LRU eviction before doing the miss read,
            # so the failed call leaves no temporary page work behind.
            if len(self._pages) == self._capacity:
                oldest, victim = next(iter(self._pages.items()))
                self._check_writeback_quota(oldest, victim)
            data = self._read_page_for_cache(page)
            self._store(page, _Page(data))
        self._pages.move_to_end(page)
        return self._pages[page].data

    def write(self, page, data):
        self._backing.check(page)
        if not isinstance(data, bytes) or len(data) != self._backing.page_size:
            raise ValueError("write requires exactly one page of bytes")
        self._store(page, _Page(data, True))

    def flush(self):
        """Write dirty pages, then synchronize all writes including past spills."""
        self._check_flush_quota()
        for page, entry in self._pages.items():
            self._persist(page, entry)
        self._backing.sync()

    def begin_export(self, *, extra_pages):
        """Flush/synchronize and begin a sequential point-in-time export.

        ``extra_pages`` is the maximum number of additional old-image page
        versions that foreground write-back may need to retain.
        """
        if type(extra_pages) is not int or not 0 <= extra_pages <= MAX_EXTRA_PAGES:
            raise ValueError(
                "extra_pages must be an integer from 0 through 128"
            )

        page_size = self._backing.page_size
        page_count = self._backing.pages
        if (
            type(page_size) is not int
            or not 1 <= page_size <= MAX_EXPORT_PAGE_SIZE
        ):
            raise ValueError("export requires a page size from 1 through 4096")
        if (
            type(page_count) is not int
            or not 0 <= page_count <= MAX_EXPORT_PAGES
        ):
            raise ValueError("export supports at most 262144 pages")
        if self._capacity > MAX_EXPORT_CAPACITY:
            raise ValueError("export requires Buffer capacity of at most 1024")

        if self._export is not None:
            raise RuntimeError("an export is already active")

        # No export exists while this flush runs, so it uses the original
        # direct write-back path.  Failure leaves no export state behind.
        self.flush()

        export = ExportHandle(self, extra_pages, page_count)
        self._export = export
        if page_count == 0:
            export.close()
        return export


class RecoverableBuffer(Buffer):
    """Buffer with redirect-on-eviction slots and atomic batch commit."""

    def __init__(self, backing, *, capacity, journal):
        super().__init__(backing, capacity=capacity)
        self._journal = journal
        self._closed = False
        self._fatal = False
        self._fault = None

    def __enter__(self):
        self._require_usable()
        return self

    @property
    def closed(self):
        return self._closed

    def __exit__(self, exc_type, exc, traceback):
        # Exiting never commits an unfinished batch.  The journal's EMPTY
        # header makes the uncommitted slots disposable on the next open.
        self.close()
        return None

    def _fail(self, exc):
        self._fatal = True
        self._fault = exc

    def _require_usable(self):
        if self._fatal:
            error = RecoverableBufferError(
                "recoverable Buffer has an unresolved I/O fault and is "
                "closed to further operations; call close() and reopen "
                "the block file"
            )
            if self._fault is not None:
                raise error from self._fault
            raise error
        if self._closed:
            raise RecoverableBufferError(
                "recoverable Buffer is closed; reopen the block file"
            )

    def _before_export_next(self):
        self._require_usable()

    def _read_page_for_cache(self, page):
        # A miss from the original data file is an ordinary retryable read.
        # A recovery-slot read is part of write-back state; an I/O fault there
        # poisons the handed-out buffer until it is reopened.
        slot = self._journal.slot_for_page(page)
        if slot is None:
            return self._backing.read(page)
        try:
            return self._journal.read_page(slot)
        except OSError as exc:
            self._fail(exc)
            raise

    def read(self, page):
        self._require_usable()
        return super().read(page)

    def write(self, page, data):
        self._require_usable()
        return super().write(page, data)

    def begin_export(self, *, extra_pages):
        self._require_usable()
        return super().begin_export(extra_pages=extra_pages)

    def _persist(self, page, entry):
        if not entry.dirty:
            return
        try:
            # Export accounting and old-image preservation remain exactly
            # where they were in the ordinary write-back path.  The only
            # redirect is the destination of the new page image.
            self._prepare_writeback(page, entry)
            self._journal.put_page(page, entry.data)
        except ExportPressureError:
            raise
        except OSError as exc:
            self._fail(exc)
            raise
        entry.dirty = False

    def flush(self):
        self._require_usable()
        try:
            # This is a pure in-memory decision.  A rejection must not write
            # either the data file or recovery file and must not poison us.
            self._check_flush_quota()

            # Move all still-resident dirty pages into their reusable
            # recovery slots.  Evicted pages are already there.
            for page, entry in list(self._pages.items()):
                self._persist(page, entry)

            # Durably choose redo/new, write every complete page to the data
            # file, sync it, then make the journal empty for the next batch.
            self._journal.commit(self._backing)
        except ExportPressureError:
            raise
        except OSError as exc:
            self._fail(exc)
            raise

    def close(self):
        """Close owned file descriptors without committing a batch."""
        if self._closed:
            return
        self._closed = True

        export = self._export
        if export is not None:
            try:
                export.close()
            except Exception:
                pass

        try:
            self._journal.close()
        except OSError:
            pass
        try:
            self._backing.close()
        except OSError:
            pass


class _RecoveryJournal:
    """O(D) reusable page slots plus a crash-stable two-copy superblock.

    The on-disk convention is a normal file at ``<data-path>.recover``.
    Uncommitted batches leave the superblock in the EMPTY state; their slots
    are discarded by the next open.  A COMMITTED superblock is a stable redo
    decision and remains in that state until all new data pages and the data
    file sync have completed.
    """

    SUFFIX = RECOVERY_SUFFIX
    HEADER_SIZE = 64
    HEADER_COPIES = 2
    SLOT_BASE = 128
    SLOT_HEADER_SIZE = 64

    HDR_MAGIC = b"RCVHDR01"
    SLOT_MAGIC = b"RCVSLOT1"
    HDR_STRUCT = struct.Struct("<8sQBIIII")
    SLOT_STRUCT = struct.Struct("<8sIIQII")

    STATE_EMPTY = 1
    STATE_COMMITTED = 2

    def __init__(self, fd, path, page_size, page_count):
        self._fd = fd
        self._path = path
        self._page_size = page_size
        self._page_count = page_count
        self._page_to_slot = {}
        self._slot_pages = []
        self._header_slot = 0
        self._generation = 0
        self._state = self.STATE_EMPTY
        self._committed_count = 0

    @classmethod
    def open(cls, data_path, page_size, page_count):
        path = cls.recovery_path(data_path)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        journal = cls(fd, path, page_size, page_count)
        try:
            journal._load_or_initialize()
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return journal

    @classmethod
    def recovery_path(cls, data_path):
        path = os.fspath(data_path)
        if isinstance(path, bytes):
            return path + cls.SUFFIX.encode("ascii")
        return path + cls.SUFFIX

    def close(self):
        if self._fd >= 0:
            fd = self._fd
            self._fd = -1
            os.close(fd)

    def slot_for_page(self, page):
        return self._page_to_slot.get(page)

    def put_page(self, page, data):
        slot = self._page_to_slot.get(page)
        if slot is None:
            slot = len(self._slot_pages)
            self._page_to_slot[page] = slot
            self._slot_pages.append(page)
        self._write_slot(slot, page, data)

    def read_page(self, slot):
        if slot < 0:
            raise OSError("invalid recovery slot")
        header_offset = self.SLOT_BASE + slot * self._slot_stride()
        header = self._read_exact(self.SLOT_HEADER_SIZE, header_offset)
        try:
            magic, page, got_slot, _generation, data_crc, header_crc = (
                self.SLOT_STRUCT.unpack(header[: self.SLOT_STRUCT.size])
            )
        except struct.error as exc:
            raise OSError("invalid recovery slot header") from exc

        expected_header_crc = zlib.crc32(header[: self.SLOT_STRUCT.size - 4])
        if (
            magic != self.SLOT_MAGIC
            or got_slot != slot
            or header_crc != expected_header_crc
            or not 0 <= page < self._page_count
        ):
            raise OSError("recovery slot header is invalid")

        data = self._read_exact(
            self._page_size,
            header_offset + self.SLOT_HEADER_SIZE,
        )
        if zlib.crc32(data) & 0xFFFFFFFF != data_crc:
            raise OSError("recovery page checksum mismatch")
        return data

    def commit(self, backing):
        count = len(self._slot_pages)

        # Persist all slot writes before publishing the redo decision.
        os.fsync(self._fd)
        self._write_header(self.STATE_COMMITTED, count)

        # Redo every page from the journal, using one page-sized buffer.
        # Re-reading also keeps commit memory independent of D.
        for slot in range(count):
            page = self._slot_pages[slot]
            data = self.read_page(slot)
            backing.write(page, data)

        backing.sync()

        # Data is now durable.  Publishing EMPTY only enables slot reuse;
        # even if this final header update is lost, COMMITTED recovery merely
        # repeats the same idempotent redo.
        self._write_header(self.STATE_EMPTY, 0)
        self._page_to_slot.clear()
        self._slot_pages.clear()

    def recover(self, backing):
        if self._state != self.STATE_COMMITTED:
            return

        # The header's count and deterministic slot layout are the recovery
        # index.  Only D page slots are touched; the data file is not scanned.
        count = self._committed_count
        for slot in range(count):
            # Read and validate through the same constant-buffer path used by
            # foreground/commit reads.  The header tells us the data page.
            data = self.read_page(slot)
            header_offset = self.SLOT_BASE + slot * self._slot_stride()
            header = self._read_exact(self.SLOT_HEADER_SIZE, header_offset)
            page = self.SLOT_STRUCT.unpack(header[: self.SLOT_STRUCT.size])[1]
            backing.write(page, data)

        backing.sync()
        self._write_header(self.STATE_EMPTY, 0)

    def _slot_stride(self):
        return self.SLOT_HEADER_SIZE + self._page_size

    def _write_all(self, data, offset):
        view = memoryview(data)
        done = 0
        while done < len(data):
            written = os.pwrite(self._fd, view[done:], offset + done)
            if written <= 0:
                raise OSError("recovery file write did not make progress")
            done += written

    def _read_exact(self, size, offset):
        data = bytearray()
        while len(data) < size:
            part = os.pread(self._fd, size - len(data), offset + len(data))
            if not part:
                raise OSError("short recovery file read")
            data.extend(part)
        return bytes(data)

    def _read_header_if_valid(self, slot_index):
        offset = slot_index * self.HEADER_SIZE
        try:
            header = self._read_exact(self.HEADER_SIZE, offset)
        except OSError:
            return None

        try:
            (
                magic,
                generation,
                state,
                page_size,
                page_count,
                count,
                crc,
            ) = self.HDR_STRUCT.unpack(header[: self.HDR_STRUCT.size])
        except struct.error:
            return None

        expected_crc = zlib.crc32(header[: self.HDR_STRUCT.size - 4])
        if magic != self.HDR_MAGIC or crc != expected_crc:
            return None
        if page_size != self._page_size or page_count != self._page_count:
            raise OSError("recovery file geometry does not match block file")
        if state not in (self.STATE_EMPTY, self.STATE_COMMITTED):
            return None
        return generation, state, count

    def _load_or_initialize(self):
        try:
            file_size = os.fstat(self._fd).st_size
        except OSError:
            raise

        best = None
        for index in range(self.HEADER_COPIES):
            parsed = self._read_header_if_valid(index)
            if parsed is None:
                continue
            generation, state, count = parsed
            if best is None or generation > best[0]:
                best = (generation, state, count, index)

        if best is None:
            # A zero/short file can only be from interruption during initial
            # creation; no COMMITTED copy can have been published yet.
            if file_size > self.HEADER_SIZE * self.HEADER_COPIES:
                raise OSError("recovery file has no valid superblock")
            self._generation = 1
            self._header_slot = 0
            self._write_header_at(
                0,
                1,
                self.STATE_EMPTY,
                0,
                sync=True,
            )
            self._state = self.STATE_EMPTY
            self._committed_count = 0
            return

        generation, state, count, index = best
        self._generation = generation
        self._state = state
        self._committed_count = count
        self._header_slot = index

    def _write_header(self, state, count):
        next_slot = 1 - self._header_slot
        next_generation = self._generation + 1
        self._write_header_at(
            next_slot,
            next_generation,
            state,
            count,
            sync=True,
        )
        self._header_slot = next_slot
        self._generation = next_generation
        self._state = state
        self._committed_count = count

    def _write_header_at(self, slot_index, generation, state, count, *, sync):
        packed_zero = self.HDR_STRUCT.pack(
            self.HDR_MAGIC,
            generation,
            state,
            self._page_size,
            self._page_count,
            count,
            0,
        )
        crc = zlib.crc32(packed_zero[: self.HDR_STRUCT.size - 4]) & 0xFFFFFFFF
        packed = packed_zero[: self.HDR_STRUCT.size - 4] + struct.pack(
            "<I", crc
        )
        header = packed.ljust(self.HEADER_SIZE, b"\0")
        self._write_all(header, slot_index * self.HEADER_SIZE)
        if sync:
            os.fsync(self._fd)

    def _write_slot(self, slot, page, data):
        data_crc = zlib.crc32(data) & 0xFFFFFFFF
        packed_zero = self.SLOT_STRUCT.pack(
            self.SLOT_MAGIC,
            page,
            slot,
            0,
            data_crc,
            0,
        )
        header_crc = zlib.crc32(
            packed_zero[: self.SLOT_STRUCT.size - 4]
        ) & 0xFFFFFFFF
        header = packed_zero[: self.SLOT_STRUCT.size - 4] + struct.pack(
            "<I", header_crc
        )
        header = header.ljust(self.SLOT_HEADER_SIZE, b"\0")

        offset = self.SLOT_BASE + slot * self._slot_stride()
        self._write_all(header, offset)
        self._write_all(data, offset + self.SLOT_HEADER_SIZE)


class _PoolPage:
    """One resident page shared by every access object of a volume."""

    __slots__ = ("volume", "page", "data", "dirty")

    def __init__(self, volume, page, data, dirty=False):
        self.volume = volume
        self.page = page
        self.data = data
        self.dirty = dirty


class _PoolVolume:
    """Internal bookkeeping for one volume; holds the borrowed backing."""

    __slots__ = ("name", "backing", "floor", "pages")

    def __init__(self, name, backing, floor):
        self.name = name
        self.backing = backing
        self.floor = floor
        # page number -> _PoolPage, for resident pages of this volume only.
        self.pages = {}


class PoolVolume:
    """Read/write/durability handle for one volume of a :class:`BufferPool`.

    Multiple handles for the same volume share content and access order.
    Handles do not own the backing file and never close it.
    """

    __slots__ = ("_pool", "_name")

    def __init__(self, pool, name):
        self._pool = pool
        self._name = name

    @property
    def name(self):
        return self._name

    def read(self, page):
        return self._pool._read(self._name, page)

    def write(self, page, data):
        return self._pool._write(self._name, page, data)

    def flush(self):
        return self._pool._flush_volume(self._name)


class BufferPool:
    """Capacity shared by several volumes, with per-volume reserved floors.

    ``backings`` maps fixed, non-empty volume names to already-open
    :class:`blocks.BlockFile` objects.  The pool borrows but never closes
    them, and all calls are expected to be serialized by the caller.

    ``capacity`` bounds the total number of resident pages across all
    volumes.  ``floors`` reserves, for each volume, how many already-resident
    pages may not be chosen as another volume's eviction victim.  Floors are
    not pre-filled with cache: an unused reservation keeps nothing resident.
    """

    def __init__(self, backings, *, capacity, floors):
        if not isinstance(backings, Mapping) or not backings:
            raise ValueError("backings must be a non-empty mapping")
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if not isinstance(floors, Mapping):
            raise ValueError("floors must be a mapping of every volume")

        volumes = {}
        for name, backing in backings.items():
            if type(name) is not str or not name:
                raise ValueError("volume names must be non-empty strings")
            page_size = getattr(backing, "page_size", None)
            page_count = getattr(backing, "pages", None)
            if (
                type(page_size) is not int
                or page_size < 1
                or type(page_count) is not int
                or page_count < 0
                or not callable(getattr(backing, "read", None))
                or not callable(getattr(backing, "write", None))
                or not callable(getattr(backing, "sync", None))
                or not callable(getattr(backing, "check", None))
            ):
                raise ValueError(
                    "backings must be opened BlockFile-like objects"
                )
            volumes[name] = _PoolVolume(name, backing, 0)

        self._capacity = capacity
        self._volumes = volumes
        self._order = OrderedDict()  # (name, page) -> _PoolPage, LRU first
        self._floors = self._validated_floors(floors)
        for name, floor in self._floors.items():
            volumes[name].floor = floor

    @property
    def capacity(self):
        return self._capacity

    @property
    def resident(self):
        """Number of pages currently held across all volumes."""
        return len(self._order)

    def volume(self, name):
        """Return an access handle for ``name``; a new handle each call."""
        if type(name) is not str or name not in self._volumes:
            raise KeyError(name)
        return PoolVolume(self, name)

    def set_floors(self, floors):
        """Replace every floor as a whole, without I/O or cache changes."""
        new_floors = self._validated_floors(floors)
        for name, floor in new_floors.items():
            self._volumes[name].floor = floor
        self._floors = new_floors

    def _validated_floors(self, floors):
        if not isinstance(floors, Mapping):
            raise ValueError("floors must be a mapping of every volume")
        unknown = set(floors) - set(self._volumes)
        if unknown:
            raise ValueError(
                "floors names unknown volumes: {!r}".format(sorted(unknown))
            )
        result = {}
        total = 0
        for name in self._volumes:
            if name not in floors:
                raise ValueError(
                    "floors must give a value for volume {!r}".format(name)
                )
            value = floors[name]
            if type(value) is not int or value < 0:
                raise ValueError(
                    "floor for volume {!r} must be a non-negative integer".format(
                        name
                    )
                )
            total += value
            result[name] = value
        if total > self._capacity:
            raise ValueError(
                "reserved floors ({}) exceed pool capacity ({})".format(
                    total, self._capacity
                )
            )
        return result

    # -- internal helpers -------------------------------------------------

    def _check_page(self, name, page):
        self._volumes[name].backing.check(page)

    def _check_write(self, name, data):
        page_size = self._volumes[name].backing.page_size
        if not isinstance(data, bytes) or len(data) != page_size:
            raise ValueError("write requires exactly one page of bytes")

    def _protected(self, name):
        """Whether a volume is at or below its reserved floor.

        Such a volume's pages are not offered to other volumes as victims.
        """
        volume = self._volumes[name]
        return len(volume.pages) <= volume.floor

    def _candidates(self, requester):
        """Yield evictable pages in LRU order.

        Another volume contributes pages only while it is strictly above its
        floor.  The requesting volume may replace its own page in place when
        it already holds at least its floor, so the replacement keeps its
        count unchanged instead of dropping a protected page.
        """
        me = self._volumes[requester]
        own_allowed = bool(me.pages) and len(me.pages) >= me.floor
        for entry in self._order.values():
            if entry.volume == requester:
                if own_allowed:
                    yield entry
            elif not self._protected(entry.volume):
                yield entry

    def _pick_clean(self, requester):
        for entry in self._candidates(requester):
            if not entry.dirty:
                return entry
        return None

    def _has_candidate(self, requester):
        for _ in self._candidates(requester):
            return True
        return False

    def _pick_dirty(self, requester):
        for entry in self._candidates(requester):
            if entry.dirty:
                return entry
        return None

    def _pressure_error(self, name):
        return PoolPressureError(
            "no evictable page: volume {!r} is at its reserved floor and "
            "every other volume's resident pages are reserved".format(name)
        )

    def _writeback(self, entry):
        """Write a dirty victim; on success it is no longer dirty.

        A partial write failure leaves the complete latest value and dirty
        bit in the cache and does not change its use order.  The backing may
        remain partially written; that is not rolled back.
        """
        backing = self._volumes[entry.volume].backing
        try:
            backing.write(entry.page, entry.data)
        except OSError as exc:
            raise PoolWritebackError(entry.volume, entry.page, exc) from exc
        entry.dirty = False

    def _evict_one(self, entry):
        volume = self._volumes[entry.volume]
        del self._order[(entry.volume, entry.page)]
        del volume.pages[entry.page]

    def _load(self, name, page):
        """Read one complete page, sized to the volume's page length."""
        volume = self._volumes[name]
        data = volume.backing.read(page)
        if len(data) != volume.backing.page_size:
            raise OSError("short backing page read")
        return bytes(data)

    # -- public operations through PoolVolume ----------------------------

    def _read(self, name, page):
        self._check_page(name, page)
        key = (name, page)
        entry = self._order.get(key)
        if entry is not None:
            self._order.move_to_end(key)
            return entry.data

        # A full pool with no eligible victim rejects before any device
        # access.  Eligibility is pure metadata, so a pressure rejection
        # leaves the cache, dirty bits and LRU order untouched.
        if len(self._order) >= self._capacity and not self._has_candidate(name):
            raise self._pressure_error(name)

        # Complete the miss read before any eviction side effect: a read
        # error must leave membership, dirty bits and order untouched.
        data = self._load(name, page)
        if len(self._order) >= self._capacity:
            entry = self._admit_miss(name, page, data)
            return entry.data
        entry = _PoolPage(name, page, data)
        self._install(entry)
        return entry.data

    def _write(self, name, page, data):
        self._check_page(name, page)
        self._check_write(name, data)
        key = (name, page)
        entry = self._order.get(key)
        if entry is not None:
            entry.data = bytes(data)
            entry.dirty = True
            self._order.move_to_end(key)
            return None
        if len(self._order) >= self._capacity:
            self._admit_miss(name, page, bytes(data), dirty=True)
            return None
        self._install(_PoolPage(name, page, bytes(data), dirty=True))
        return None

    def _admit_miss(self, name, page, data, dirty=False):
        """Evict one page to make room for ``data``.

        With any eligible page at all, an eligible clean page is preferred
        because it needs no I/O.  Only when every candidate is dirty is a
        single write-back attempted; if it fails, the request fails with
        ``PoolWritebackError`` and nothing is installed or reordered.
        """
        if not self._has_candidate(name):
            # Nothing may be evicted.  Refuse before any device access, and
            # before considering a dirty write-back at all.
            raise self._pressure_error(name)

        # An eligible clean page costs no write-back.  Trying it first keeps
        # an admission from disturbing a dirty volume when capacity can be
        # reclaimed for free.
        clean = self._pick_clean(name)
        if clean is not None:
            self._evict_one(clean)
            entry = _PoolPage(name, page, data, dirty)
            self._install(entry)
            return entry

        # Only dirty candidates remain; attempt exactly one write-back.  A
        # failure is reported as-is: there is no clean page left to fall back
        # to, so the victim keeps its complete value and dirty bit for retry.
        dirty_entry = self._pick_dirty(name)
        self._writeback(dirty_entry)
        self._evict_one(dirty_entry)
        entry = _PoolPage(name, page, data, dirty)
        self._install(entry)
        return entry

    def _install(self, entry):
        key = (entry.volume, entry.page)
        self._volumes[entry.volume].pages[entry.page] = entry
        self._order[key] = entry
        self._order.move_to_end(key)

    def _flush_volume(self, name):
        """Write this volume's dirty pages and sync its file.

        Other volumes' dirty pages, errors and sync state are never touched.
        A failed page keeps its complete value and dirty bit for retry; pages
        written earlier in this call are already accepted and stay clean.
        """
        volume = self._volumes[name]
        for entry in list(volume.pages.values()):
            if entry.dirty:
                volume.backing.write(entry.page, entry.data)
                entry.dirty = False
        volume.backing.sync()
