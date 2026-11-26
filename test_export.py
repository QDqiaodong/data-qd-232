"""Reproducible tests for the online block-image export."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blocks import BlockFile
from cache import Buffer, ExportPressureError
from unittest import TestCase


def page_byte(i):
    return bytes((ord("0") + i,)) * 4


def four_page_image():
    return b"".join(page_byte(i) for i in range(4))


class ExportAcceptanceTest(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "image")
        with open(self.path, "wb") as f:
            f.write(four_page_image())

    def test_cursor_progress_releases_foreground_pressure(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)

            old0, old1 = b"AAAA", b"BBBB"
            buf.write(0, old0)
            buf.write(1, old1)  # evicts page 0 before export

            export = buf.begin_export(extra_pages=1)

            new0, new1 = b"a000", b"b111"
            buf.write(0, new0)  # evicts clean page 1
            buf.write(1, new1)  # evicts protected page 0 with one slot

            self.assertEqual(list(buf._pages), [1])
            self.assertTrue(buf._pages[1].dirty)

            with patch.object(disk, "read", wraps=disk.read) as reads, \
                    patch.object(disk, "write", wraps=disk.write) as writes, \
                    patch.object(disk, "sync", wraps=disk.sync) as syncs:
                with self.assertRaises(ExportPressureError):
                    buf.read(2)
                reads.assert_not_called()
                writes.assert_not_called()

                # The whole flush is rejected before any write or sync.
                with self.assertRaises(ExportPressureError):
                    buf.flush()
                reads.assert_not_called()
                writes.assert_not_called()
                syncs.assert_not_called()

            # Rejected operations leave LRU/dirty state and latest value.
            self.assertEqual(list(buf._pages), [1])
            self.assertTrue(buf._pages[1].dirty)
            self.assertEqual(buf.read(1), new1)

            self.assertEqual(next(export), (0, old0))

            # Consuming page 0 released its extra quota.
            self.assertEqual(buf.read(2), b"2222")

            buf.flush()
            with open(self.path, "rb") as f:
                raw = f.read()
            self.assertEqual(raw, new0 + new1 + b"22223333")

            self.assertEqual(next(export), (1, old1))
            self.assertEqual(next(export), (2, b"2222"))
            self.assertEqual(next(export), (3, b"3333"))
            with self.assertRaises(StopIteration):
                next(export)

    def test_write_eviction_pressure_preserves_cache_and_can_retry(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=1)
            buf.write(0, b"AAAA")
            buf.write(1, b"BBBB")  # accounts for page 0

            with patch.object(disk, "write") as writes:
                with self.assertRaises(ExportPressureError):
                    buf.write(2, b"CCCC")
                writes.assert_not_called()

            self.assertEqual(list(buf._pages), [1])
            self.assertTrue(buf._pages[1].dirty)
            self.assertEqual(buf.read(1), b"BBBB")

            self.assertEqual(next(export), (0, b"0000"))
            buf.write(2, b"CCCC")
            self.assertEqual(buf.read(2), b"CCCC")

    def test_flush_checks_entire_quota_before_writes(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            export = buf.begin_export(extra_pages=1)

            new0, new1 = b"AAAA", b"BBBB"
            buf.write(0, new0)
            buf.write(1, new1)

            with patch.object(disk, "write", wraps=disk.write) as writes, \
                    patch.object(disk, "sync", wraps=disk.sync) as syncs:
                with self.assertRaises(ExportPressureError):
                    buf.flush()
                writes.assert_not_called()
                syncs.assert_not_called()

            self.assertEqual(next(export), (0, b"0000"))

            buf.flush()
            self.assertEqual(
                Path(self.path).read_bytes(),
                new0 + new1 + b"22223333",
            )

            # The still-protected second page has its start-of-export value.
            self.assertEqual(next(export), (1, b"1111"))
            self.assertEqual(next(export), (2, b"2222"))
            self.assertEqual(next(export), (3, b"3333"))

    def test_protected_eviction_partial_write_preserves_both_versions(self):
        real_pwrite = os.pwrite

        def write_first_half_and_fail(fd, data, offset):
            real_pwrite(fd, bytes(data)[:2], offset)
            raise OSError("injected partial write")

        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=1)
            new0 = b"AAAA"
            buf.write(0, new0)

            with patch("blocks.os.pwrite",
                       side_effect=write_first_half_and_fail):
                with self.assertRaisesRegex(OSError, "partial write"):
                    buf.read(1)  # evicts page 0 and performs its first write

            # The backing page is deterministically mixed, but both complete
            # versions remain available through the buffer/export.
            self.assertEqual(Path(self.path).read_bytes()[:4], b"AA00")
            self.assertEqual(buf.read(0), new0)
            self.assertEqual(next(export), (0, b"0000"))

            buf.flush()  # I/O has recovered after the patch context exits.
            self.assertEqual(Path(self.path).read_bytes()[:4], new0)

    def test_partial_write_reported_by_explicit_flush(self):
        real_pwrite = os.pwrite

        def write_first_half_and_fail(fd, data, offset):
            real_pwrite(fd, bytes(data)[:2], offset)
            raise OSError("injected flush partial write")

        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=1)
            new0 = b"AAAA"
            buf.write(0, new0)

            with patch("blocks.os.pwrite",
                       side_effect=write_first_half_and_fail):
                with self.assertRaisesRegex(OSError, "flush partial write"):
                    buf.flush()

            self.assertEqual(buf.read(0), new0)
            self.assertEqual(next(export), (0, b"0000"))

            buf.flush()
            with BlockFile(self.path, page_size=4) as reopened:
                self.assertEqual(reopened.read(0), new0)

    def test_recovered_flush_keeps_protected_old_for_later_export(self):
        real_pwrite = os.pwrite

        def write_first_half_and_fail(fd, data, offset):
            real_pwrite(fd, bytes(data)[:2], offset)
            raise OSError("injected partial write")

        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=1)
            buf.write(0, b"AAAA")

            with patch("blocks.os.pwrite",
                       side_effect=write_first_half_and_fail):
                with self.assertRaises(OSError):
                    buf.flush()

            buf.flush()
            self.assertEqual(export._protected[0], b"0000")
            self.assertEqual(next(export), (0, b"0000"))
            self.assertEqual(disk.read(0), b"AAAA")

    def test_clean_lru_page_needs_no_export_quota(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            buf.read(0)
            buf.read(1)
            export = buf.begin_export(extra_pages=0)

            buf.write(2, b"CCCC")  # evicts oldest clean page 0
            self.assertEqual(list(buf._pages), [1, 2])
            self.assertEqual(buf.read(2), b"CCCC")

            self.assertEqual(next(export), (0, b"0000"))
            export.close()

    def test_sync_failure_can_be_retried(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=1)
            new0 = b"AAAA"
            buf.write(0, new0)

            with patch.object(disk, "sync",
                              side_effect=OSError("sync temporarily failed")):
                with self.assertRaisesRegex(OSError, "sync temporarily failed"):
                    buf.flush()

            self.assertEqual(buf.read(0), new0)
            self.assertEqual(next(export), (0, b"0000"))

            with patch.object(disk, "sync", wraps=disk.sync) as sync:
                buf.flush()
                sync.assert_called_once_with()
            self.assertEqual(Path(self.path).read_bytes()[:4], new0)

    def test_failed_begin_leaves_no_export_and_can_retry(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            with patch.object(disk, "sync", side_effect=OSError("no sync")):
                with self.assertRaisesRegex(OSError, "no sync"):
                    buf.begin_export(extra_pages=1)
            self.assertIsNone(buf._export)

            export = buf.begin_export(extra_pages=1)
            self.assertEqual(next(export), (0, b"0000"))
            export.close()

    def test_close_is_idempotent_io_free_and_keeps_foreground_writes(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=0)
            buf.write(0, b"AAAA")

            with patch.object(disk, "read") as reads, \
                    patch.object(disk, "write") as writes, \
                    patch.object(disk, "sync") as syncs:
                export.close()
                export.close()
                reads.assert_not_called()
                writes.assert_not_called()
                syncs.assert_not_called()

            with self.assertRaises(StopIteration):
                next(export)

            buf.flush()
            self.assertEqual(Path(self.path).read_bytes()[:4], b"AAAA")

            # The buffer can start a replacement export after abandonment.
            export2 = buf.begin_export(extra_pages=0)
            self.assertEqual(next(export2), (0, b"AAAA"))
            export2.close()

    def test_duplicate_export_does_not_flush_or_move_cursor(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            export = buf.begin_export(extra_pages=0)
            self.assertEqual(next(export), (0, b"0000"))

            with patch.object(buf, "flush") as flush:
                with self.assertRaises(RuntimeError):
                    buf.begin_export(extra_pages=0)
                flush.assert_not_called()

            self.assertEqual(next(export), (1, b"1111"))
            export.close()

            export2 = buf.begin_export(extra_pages=0)
            self.assertEqual(next(export2), (0, b"0000"))
            export2.close()

    def test_read_failure_retries_same_page(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            export = buf.begin_export(extra_pages=0)
            self.assertEqual(next(export), (0, b"0000"))

            real_read = disk.read

            def fail_page_one(page):
                if page == 1:
                    raise OSError("temporary export read failure")
                return real_read(page)

            with patch.object(disk, "read", side_effect=fail_page_one):
                with self.assertRaisesRegex(OSError, "export read failure"):
                    next(export)

            self.assertEqual(next(export), (1, b"1111"))

    def test_empty_file_export_ends_immediately(self):
        empty = os.path.join(self._tmp.name, "empty")
        open(empty, "wb").close()
        with BlockFile(empty, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            export = buf.begin_export(extra_pages=0)
            with self.assertRaises(StopIteration):
                next(export)
            export.close()
            # Empty export is finished, so another may start.
            export2 = buf.begin_export(extra_pages=0)
            with self.assertRaises(StopIteration):
                next(export2)

    def test_invalid_export_arguments_and_geometry_do_not_flush(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=1)
            bad_extras = (True, False, -1, 129, 1.0, "1", None)
            with patch.object(buf, "flush") as flush:
                for extra in bad_extras:
                    with self.subTest(extra=extra):
                        with self.assertRaises(ValueError):
                            buf.begin_export(extra_pages=extra)
                flush.assert_not_called()

            big_buffer = Buffer(disk, capacity=1025)
            with patch.object(big_buffer, "flush") as flush:
                with self.assertRaises(ValueError):
                    big_buffer.begin_export(extra_pages=0)
                flush.assert_not_called()

        large_page = os.path.join(self._tmp.name, "large-page")
        with open(large_page, "wb") as f:
            f.write(b"x" * 4097)
        with BlockFile(large_page, page_size=4097) as disk:
            with self.assertRaises(ValueError):
                Buffer(disk, capacity=1).begin_export(extra_pages=0)

        many_pages = os.path.join(self._tmp.name, "many-pages")
        with open(many_pages, "wb") as f:
            f.truncate(262145)
        with BlockFile(many_pages, page_size=1) as disk:
            with self.assertRaises(ValueError):
                Buffer(disk, capacity=1).begin_export(extra_pages=0)

    def test_supported_boundaries_are_accepted(self):
        many_pages = os.path.join(self._tmp.name, "boundary")
        with open(many_pages, "wb") as f:
            f.truncate(262144)
        with BlockFile(many_pages, page_size=1) as disk:
            buf = Buffer(disk, capacity=1024)
            export = buf.begin_export(extra_pages=128)
            self.assertEqual(next(export), (0, b"\0"))
            export.close()

    def test_accounted_page_writeback_is_charged_once(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            export = buf.begin_export(extra_pages=1)
            buf.write(0, b"AAAA")
            buf.write(1, b"BBBB")

            self.assertEqual(next(export), (0, b"0000"))
            buf.flush()  # uses the single slot to protect page 1
            self.assertEqual(export._protected[1], b"1111")

            buf.write(1, b"CCCC")  # rewrite the already-protected resident page
            buf.flush()             # must not need a second slot

            self.assertEqual(next(export), (1, b"1111"))
            self.assertEqual(disk.read(1), b"CCCC")

    def test_original_lru_and_reopen_still_work_without_export(self):
        with BlockFile(self.path, page_size=4) as disk:
            buf = Buffer(disk, capacity=2)
            buf.write(0, b"AAAA")
            buf.write(1, b"BBBB")
            self.assertEqual(buf.read(0), b"AAAA")
            self.assertEqual(buf.read(2), b"2222")
            buf.flush()

        with BlockFile(self.path, page_size=4) as reopened:
            self.assertEqual(
                b"".join(reopened.read(i) for i in range(4)),
                b"AAAABBBB22223333",
            )

    def test_original_large_geometry_remains_available_without_export(self):
        large_page = os.path.join(self._tmp.name, "original-large-page")
        with open(large_page, "wb") as f:
            f.write(b"x" * 5)
        with BlockFile(large_page, page_size=5) as disk:
            buf = Buffer(disk, capacity=1025)
            buf.write(0, b"hello")
            buf.flush()
            self.assertEqual(disk.read(0), b"hello")
