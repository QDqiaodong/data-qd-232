"""Bounded LRU write-back buffer for a fixed-size block file."""

from collections import OrderedDict
import weakref


MAX_EXPORT_PAGES = 262_144
MAX_EXPORT_PAGE_SIZE = 4_096
MAX_EXPORT_CAPACITY = 1_024
MAX_EXTRA_PAGES = 128


class ExportPressureError(RuntimeError):
    """Raised when an export cannot reserve enough old-image page slots."""


class _Page:
    __slots__ = ("data", "dirty")

    def __init__(self, data, dirty=False):
        self.data = data
        self.dirty = dirty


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
            buffer = self._buffer_ref()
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
            self._store(page, _Page(self._backing.read(page)))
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
