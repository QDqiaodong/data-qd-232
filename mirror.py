"""Online replacement-disk mirroring for the fixed-block write-back Buffer.

``ReplacementFile`` is a normal block backend for :class:`cache.Buffer`.  While
the original file remains primary, every page is synchronously written there;
the replacement only receives a best-effort same-page shadow write.  Rebuilding
is explicit and in-process state records which replacement pages contain a
complete version of a backend-accepted page.
"""

import heapq
import os

import blocks
from blocks import BlockFile


MAX_PAGE_COUNT = 262_144
MAX_PAGE_SIZE = 4_096
MAX_REBUILD_LIMIT = 1_024

_ORIGINAL_BLOCK_FILE = BlockFile

__all__ = ["ReplacementFile", "ReplacementNotReadyError"]


def _block_file_class():
    """Resolve either common patch target for deterministic fault injection."""
    mirror_cls = globals()["BlockFile"]
    if mirror_cls is not _ORIGINAL_BLOCK_FILE:
        return mirror_cls
    return blocks.BlockFile


class ReplacementNotReadyError(RuntimeError):
    """Raised when promote() is called while replacement pages are pending."""


class ReplacementFile:
    """Two equal block files with explicit online catch-up and promotion.

    The object is a context manager.  Closing it closes both underlying
    :class:`~blocks.BlockFile` descriptors without synchronizing either file.
    """

    def __init__(self, primary_path, replacement_path, *, page_size):
        if (
            type(page_size) is not int
            or isinstance(page_size, bool)
            or not 1 <= page_size <= MAX_PAGE_SIZE
        ):
            raise ValueError(
                "page_size must be an integer from 1 through 4096"
            )

        self.page_size = page_size
        block_file_cls = _block_file_class()
        self._primary = block_file_cls(
            primary_path, page_size=page_size
        )
        try:
            self._replacement = block_file_cls(
                replacement_path, page_size=page_size
            )
        except BaseException:
            self._primary.close()
            raise

        try:
            primary_stat = os.fstat(self._primary._fd)
            replacement_stat = os.fstat(self._replacement._fd)
            primary_id = (primary_stat.st_dev, primary_stat.st_ino)
            replacement_id = (
                replacement_stat.st_dev,
                replacement_stat.st_ino,
            )
            if primary_id == replacement_id:
                raise ValueError(
                    "primary and replacement must be different files "
                    "(hard links are not allowed)"
                )

            page_count = self._primary.pages
            if page_count != self._replacement.pages:
                raise ValueError(
                    "primary and replacement must have equal page counts"
                )
            if not 0 <= page_count <= MAX_PAGE_COUNT:
                raise ValueError(
                    "replacement supports at most 262144 pages"
                )
            self.pages = page_count
        except BaseException:
            # BlockFile.close() is idempotent.  Preserve the original failure.
            try:
                self._primary.close()
            finally:
                self._replacement.close()
            raise

        # A set bit means the replacement contains the complete current
        # backend-accepted version of that page.  Everything starts untrusted,
        # even if the bytes happen to compare equal to the primary.
        self._current = bytearray(page_count)
        self._remaining = page_count

        # Ascending rebuilds use a lazy min-heap.  _heaped guarantees at most
        # one token per page; stale tokens are discarded when they reach top.
        self._heap = list(range(page_count))
        heapq.heapify(self._heap)
        self._heaped = bytearray(b"\x01") * page_count
        self._promoted = False

    @property
    def remaining(self):
        """Number of pages that still lack a complete current replacement."""
        return self._remaining

    @property
    def primary(self):
        """The old/current-primary BlockFile before promotion."""
        return self._primary

    @primary.setter
    def primary(self, value):
        self._primary = value

    @property
    def replacement(self):
        """The replacement BlockFile that catches up and becomes primary."""
        return self._replacement

    @replacement.setter
    def replacement(self, value):
        self._replacement = value

    def check(self, page):
        """Validate a zero-based page number using BlockFile conventions."""
        if type(page) is not int or not 0 <= page < self.pages:
            raise IndexError("page outside the backing file")

    def read(self, page):
        """Read while primary, falling back only to a known-current new page."""
        self.check(page)

        if self._promoted:
            return self._replacement.read(page)

        try:
            return self._primary.read(page)
        except OSError:
            if not self._current[page]:
                raise

            # The metadata bit is set only after a complete replacement write
            # returned successfully this session, or after a successful rebuild.
            # A failure from this fallback is the immediate backend failure.
            return self._replacement.read(page)

    def write(self, page, data):
        """Write the primary, then make one best-effort same-page shadow write."""
        self.check(page)

        if self._promoted:
            self._replacement.write(page, data)
            self._mark_current(page, True)
            return

        # BlockFile performs the exact page-length/type validation and the
        # complete short-I/O write loop.  A primary failure is a foreground
        # failure and leaves the cached page dirty for retry.
        self._primary.write(page, data)

        try:
            self._replacement.write(page, data)
        except OSError:
            # A partial replacement write may be on disk.  Clear currency so
            # neither its raw bytes nor a stale page can be used as fallback.
            self._mark_pending(page)
        else:
            self._mark_current(page, True)

    def sync(self):
        """Synchronize the active primary backend.

        Before promotion this intentionally syncs only the old disk.  Ordinary
        Buffer.flush() therefore retains its old-disk durability meaning and a
        replacement sync failure cannot turn a completed old write-back into a
        foreground failure.
        """
        if self._promoted:
            self._replacement.sync()
        else:
            self._primary.sync()

    def rebuild(self, limit):
        """Copy pending pages in ascending page order, up to ``limit`` pages."""
        if (
            type(limit) is not int
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_REBUILD_LIMIT
        ):
            raise ValueError(
                "limit must be an integer from 1 through 1024 and not a bool"
            )

        if self._promoted:
            return

        completed = 0
        while completed < limit:
            while self._heap and self._current[self._heap[0]]:
                stale_page = heapq.heappop(self._heap)
                self._heaped[stale_page] = 0

            if not self._heap:
                break

            page = self._heap[0]
            # Invariant: the heap's top token represents a pending page after
            # stale current tokens have been removed.
            data = self._primary.read(page)
            self._replacement.write(page, data)

            self._mark_current(page, True)
            popped_page = heapq.heappop(self._heap)
            self._heaped[popped_page] = 0
            completed += 1

    def promote(self):
        """Sync the replacement and switch all future backend I/O to it."""
        if self._promoted:
            return

        if self._remaining:
            raise ReplacementNotReadyError(
                "cannot promote while replacement pages remain pending: "
                f"{self._remaining}"
            )

        # No Buffer reference is held, so promotion cannot flush cache dirty
        # pages.  The replacement sync is the only I/O on the success path.
        self._replacement.sync()
        self._promoted = True

        # Release the old device descriptor now that it is no longer part of
        # any read/write/sync path.  A close error has no required sync
        # semantics here and must not undo a successful promotion.
        try:
            self._primary.close()
        except OSError:
            pass

    def close(self):
        """Close both ends without flushing or synchronizing either one."""
        first_error = None
        for backend in (self._primary, self._replacement):
            try:
                backend.close()
            except OSError as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return None

    def _mark_current(self, page, is_current):
        if is_current:
            if not self._current[page]:
                self._current[page] = 1
                self._remaining -= 1
        else:
            self._mark_pending(page)

    def _mark_pending(self, page):
        if self._current[page]:
            self._current[page] = 0
            self._remaining += 1

        # Preserve at most one heap token per page.  A token already in the
        # heap will be retried or discarded according to the current bit.
        if not self._heaped[page]:
            heapq.heappush(self._heap, page)
            self._heaped[page] = 1
