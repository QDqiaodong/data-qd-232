from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from blocks import BlockFile
from cache import Buffer


class CacheTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "image"
        self.path.write_bytes(b"000011112222")

    def test_lru_dirty_eviction_and_explicit_flush(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            buf.write(0, b"AAAA")
            buf.write(1, b"BBBB")
            self.assertEqual(disk.read(0), b"0000")
            self.assertEqual(buf.read(0), b"AAAA")
            self.assertEqual(buf.read(2), b"2222")
            self.assertEqual(self.path.read_bytes(), b"0000BBBB2222")
            buf.flush()
        self.assertEqual(self.path.read_bytes(), b"AAAABBBB2222")

    def test_failed_eviction_preserves_dirty_page_for_retry(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            buf.write(0, b"AAAA")
            with patch.object(disk, "write", side_effect=OSError("temporary write error")):
                with self.assertRaisesRegex(OSError, "temporary write error"):
                    buf.write(1, b"BBBB")
            self.assertEqual(buf.read(0), b"AAAA")
            buf.flush()
        self.assertEqual(self.path.read_bytes(), b"AAAA11112222")

    def test_reject_invalid_geometry_and_writes(self):
        with self.assertRaisesRegex(ValueError, "misaligned"):
            BlockFile(self.path, page_size=5)
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            for page in (-1, 3, True):
                with self.assertRaises(IndexError):
                    buf.write(page, b"AAAA")
            with self.assertRaises(ValueError):
                buf.write(0, b"A")
            buf.flush()
        self.assertEqual(self.path.read_bytes(), b"000011112222")

    def test_write_and_read_handle_short_io(self):
        with BlockFile(self.path, page_size=4) as disk:
            from os import pread, pwrite
            with patch("blocks.os.pwrite", side_effect=lambda fd, data, at: pwrite(fd, data[:1], at)):
                disk.write(1, b"ABCD")
            with patch("blocks.os.pread", side_effect=lambda fd, size, at: pread(fd, min(1, size), at)):
                self.assertEqual(disk.read(1), b"ABCD")
        self.assertEqual(self.path.read_bytes(), b"0000ABCD2222")
