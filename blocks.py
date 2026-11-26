"""Exact fixed-size reads and writes to an existing local block file."""
import os


class BlockFile:
    def __init__(self, path, *, page_size):
        if type(page_size) is not int or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        self.page_size = page_size
        self._fd = os.open(path, os.O_RDWR)
        try:
            size = os.fstat(self._fd).st_size
            if size % page_size:
                raise ValueError("misaligned block file")
            self.pages = size // page_size
        except BaseException:
            os.close(self._fd)
            raise

    def check(self, page):
        if type(page) is not int or not 0 <= page < self.pages:
            raise IndexError("page outside the backing file")

    def read(self, page):
        self.check(page)
        at = page * self.page_size
        data = bytearray()
        while len(data) < self.page_size:
            part = os.pread(self._fd, self.page_size - len(data), at + len(data))
            if not part:
                raise OSError("truncated backing file")
            data.extend(part)
        return bytes(data)

    def write(self, page, data):
        self.check(page)
        if not isinstance(data, bytes) or len(data) != self.page_size:
            raise ValueError("write requires exactly one page of bytes")
        at = page * self.page_size
        done = 0
        view = memoryview(data)
        while done < len(data):
            result = os.pwrite(self._fd, view[done:], at + done)
            if result == 0:
                raise OSError("page write did not make progress")
            done += result

    def sync(self):
        os.fsync(self._fd)

    def close(self):
        if self._fd >= 0:
            fd = self._fd
            self._fd = -1
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
