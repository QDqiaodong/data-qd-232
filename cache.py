"""Bounded LRU write-back buffer for a BlockFile."""
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class _Page:
    data: bytes
    dirty: bool = False


class Buffer:
    def __init__(self, backing, *, capacity):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self._backing = backing
        self._capacity = capacity
        self._pages = OrderedDict()

    def _persist(self, page, entry):
        if entry.dirty:
            self._backing.write(page, entry.data)
            entry.dirty = False

    def _store(self, page, entry):
        if page not in self._pages and len(self._pages) == self._capacity:
            oldest, victim = next(iter(self._pages.items()))
            self._persist(oldest, victim)
            del self._pages[oldest]
        self._pages[page] = entry
        self._pages.move_to_end(page)

    def read(self, page):
        self._backing.check(page)
        if page not in self._pages:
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
        for page, entry in self._pages.items():
            self._persist(page, entry)
        self._backing.sync()
