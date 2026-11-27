"""Acceptance tests for online replacement-disk rebuild and promotion."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blocks import BlockFile
from cache import Buffer
from mirror import ReplacementFile, ReplacementNotReadyError

from unittest import TestCase, main


class ReplacementFileTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.primary = self.dir / "primary"
        self.replacement = self.dir / "replacement"

    def make_pair(self, primary=b"00001111", replacement=b"xxxxxxxx"):
        self.primary.write_bytes(primary)
        self.replacement.write_bytes(replacement)

    def half_write(self, rf, page, data):
        """Deterministically write half a page, then report an OSError."""
        fd = rf._replacement._fd
        at = page * rf.page_size
        half = len(data) // 2
        written = os.pwrite(fd, data[:half], at)
        self.assertEqual(written, half)
        raise OSError("injected deterministic half-page write failure")

    def test_identity_geometry_and_arguments_are_rejected(self):
        self.make_pair()

        same = self.dir / "same"
        same.write_bytes(b"00001111")
        os.link(same, self.dir / "hardlink")

        with self.assertRaisesRegex(ValueError, "different files"):
            ReplacementFile(same, same, page_size=4)
        with self.assertRaisesRegex(ValueError, "different files"):
            ReplacementFile(same, self.dir / "hardlink", page_size=4)

        longer = self.dir / "longer"
        longer.write_bytes(b"000011112222")
        with self.assertRaisesRegex(ValueError, "equal page counts"):
            ReplacementFile(self.primary, longer, page_size=4)

        misaligned = self.dir / "misaligned"
        misaligned.write_bytes(b"123456789")
        with self.assertRaisesRegex(ValueError, "misaligned"):
            ReplacementFile(self.primary, misaligned, page_size=4)

        for bad_size in (0, -1, 4097, True, 4.0, "4"):
            with self.assertRaises(ValueError):
                ReplacementFile(
                    self.primary, self.replacement, page_size=bad_size
                )

        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            self.assertEqual(rf.pages, 2)
            self.assertEqual(rf.page_size, 4)
            self.assertEqual(rf.remaining, 2)
            for bad_limit in (0, 1025, True, False, 1.5, "1"):
                with self.assertRaises(ValueError):
                    rf.rebuild(bad_limit)
            for bad_page in (-1, 2, True, "0"):
                with self.assertRaises(IndexError):
                    rf.check(bad_page)

    def test_open_checks_identity_and_geometry_without_page_io(self):
        self.make_pair()
        with patch.object(BlockFile, "read") as read_mock, \
                patch.object(BlockFile, "write") as write_mock:
            rf = ReplacementFile(
                self.primary, self.replacement, page_size=4
            )
            try:
                self.assertEqual(rf.remaining, 2)
                read_mock.assert_not_called()
                write_mock.assert_not_called()
            finally:
                rf.close()

    def test_empty_files_are_supported(self):
        self.primary.write_bytes(b"")
        self.replacement.write_bytes(b"")
        with ReplacementFile(
            self.primary, self.replacement, page_size=1
        ) as rf:
            self.assertEqual(rf.pages, 0)
            self.assertEqual(rf.remaining, 0)
            rf.rebuild(1)  # legal and a no-op
            rf.promote()
            rf.promote()  # repeated successful promotion is a no-op

    def test_rebuild_ascending_limits_and_skips_current_pages(self):
        self.primary.write_bytes(b"aaaabbbbcccc")
        self.replacement.write_bytes(b"xxxxxxxxxxxx")

        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            written = []
            original = rf._replacement.write

            def spy_write(page, data):
                written.append(page)
                return original(page, data)

            with patch.object(
                rf._replacement, "write", side_effect=spy_write
            ):
                rf.rebuild(2)
                self.assertEqual(written, [0, 1])
                self.assertEqual(rf.remaining, 1)

                rf.rebuild(2)
                self.assertEqual(written, [0, 1, 2])
                self.assertEqual(rf.remaining, 0)

                rf.rebuild(1024)
                self.assertEqual(written, [0, 1, 2])

            self.assertEqual(
                self.replacement.read_bytes(), b"aaaabbbbcccc"
            )

    def test_short_io_continuation_is_one_page_attempt(self):
        self.make_pair(b"0000", b"xxxx")
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            real_pwrite = os.pwrite
            real_pread = os.pread

            def one_byte_pwrite(fd, data, offset):
                return real_pwrite(fd, data[:1], offset)

            def one_byte_pread(fd, size, offset):
                return real_pread(fd, min(1, size), offset)

            with patch("blocks.os.pwrite", side_effect=one_byte_pwrite):
                with patch("blocks.os.pread", side_effect=one_byte_pread):
                    rf.rebuild(1)

            self.assertEqual(rf._replacement.read(0), b"0000")
            self.assertEqual(rf.remaining, 0)

    def test_acceptance_one_instrumented_branches(self):
        for keeps_up in (True, False):
            with self.subTest(keeps_up=keeps_up):
                self.make_pair()
                with ReplacementFile(
                    self.primary, self.replacement, page_size=4
                ) as rf:
                    buf = Buffer(rf, capacity=1)
                    rf.rebuild(1)

                    with patch.object(
                        rf._primary,
                        "read",
                        side_effect=OSError("old read"),
                    ):
                        # The successful fallback also places page 0 in cache.
                        self.assertEqual(buf.read(0), b"0000")
                        with self.assertRaisesRegex(OSError, "old read"):
                            buf.read(1)

                    # The failed read 1 leaves cached page 0 resident; dirty it.
                    buf.write(0, b"AAAA")

                    writes = []
                    original_write = rf._replacement.write

                    def maybe_write(page, data):
                        writes.append(page)
                        if not keeps_up:
                            raise OSError("new write failed")
                        return original_write(page, data)

                    with patch.object(
                        rf._replacement, "write", side_effect=maybe_write
                    ):
                        self.assertEqual(buf.read(1), b"1111")

                    self.assertEqual(writes, [0])
                    self.assertEqual(
                        self.primary.read_bytes(), b"AAAA1111"
                    )
                    expected_remaining = 1 if keeps_up else 2
                    self.assertEqual(rf.remaining, expected_remaining)

                    with patch.object(
                        rf._primary,
                        "read",
                        side_effect=OSError("old read"),
                    ):
                        if keeps_up:
                            self.assertEqual(buf.read(0), b"AAAA")
                        else:
                            with self.assertRaisesRegex(OSError, "old read"):
                                buf.read(0)

                    rebuild_writes = []

                    def rebuild_write(page, data):
                        rebuild_writes.append(page)
                        return original_write(page, data)

                    with patch.object(
                        rf._replacement,
                        "write",
                        side_effect=rebuild_write,
                    ):
                        rf.rebuild(1)

                    expected_page = 1 if keeps_up else 0
                    self.assertEqual(rebuild_writes, [expected_page])
                    self.assertEqual(rf.remaining, 0 if keeps_up else 1)

                    with patch.object(
                        rf._replacement, "sync"
                    ) as new_sync, patch.object(
                        rf._replacement, "write"
                    ) as new_write, patch.object(
                        rf._primary, "sync"
                    ) as old_sync:
                        if keeps_up:
                            rf.promote()
                            new_sync.assert_called_once_with()
                        else:
                            with self.assertRaises(
                                ReplacementNotReadyError
                            ):
                                rf.promote()
                            new_sync.assert_not_called()
                            new_write.assert_not_called()
                            old_sync.assert_not_called()

    def test_acceptance_two_foreground_half_write_is_not_fallback(self):
        self.make_pair()
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            buf = Buffer(rf, capacity=1)
            rf.rebuild(1)

            buf.write(0, b"AAAA")
            with patch.object(
                rf._replacement,
                "write",
                side_effect=lambda page, data: self.half_write(
                    rf, page, data
                ),
            ) as write_mock:
                # The old-disk write succeeded; the replacement failure must
                # not become a foreground failure.
                self.assertEqual(buf.read(1), b"1111")
                write_mock.assert_called_once()

            self.assertEqual(self.primary.read_bytes(), b"AAAA1111")
            # Page 0 had already been rebuilt as 0000 before the half overwrite.
            self.assertEqual(self.replacement.read_bytes(), b"AA00xxxx")
            self.assertEqual(rf.remaining, 2)

            with patch.object(
                rf._primary,
                "read",
                side_effect=OSError("old read"),
            ):
                with self.assertRaises(OSError):
                    buf.read(0)

            # Page 1 is still pending too: promotion must do no I/O.
            with patch.object(rf._replacement, "sync") as sync_mock:
                with self.assertRaises(ReplacementNotReadyError):
                    rf.promote()
                sync_mock.assert_not_called()

            rf.rebuild(1)
            self.assertEqual(rf.remaining, 1)

            with patch.object(
                rf._primary,
                "read",
                side_effect=OSError("old read"),
            ):
                self.assertEqual(buf.read(0), b"AAAA")

            with patch.object(rf._replacement, "sync") as sync_mock:
                with self.assertRaises(ReplacementNotReadyError):
                    rf.promote()
                sync_mock.assert_not_called()

            rf.rebuild(1)
            rf.promote()
            self.assertEqual(rf.remaining, 0)

    def test_acceptance_two_rebuild_half_write_is_reported_and_retriable(self):
        self.make_pair()
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            # Simulate a complete new page already accepted by the old backend.
            rf._primary.write(0, b"AAAA")

            with patch.object(
                rf._replacement,
                "write",
                side_effect=lambda page, data: self.half_write(
                    rf, page, data
                ),
            ):
                with self.assertRaisesRegex(
                    OSError, "half-page write failure"
                ):
                    rf.rebuild(1)

            self.assertEqual(rf.remaining, 2)
            self.assertEqual(rf._primary.read(0), b"AAAA")
            self.assertEqual(self.replacement.read_bytes(), b"AAxxxxxx")

            with patch.object(
                rf._primary,
                "read",
                side_effect=OSError("old read"),
            ):
                with self.assertRaises(OSError):
                    rf.read(0)

            rf.rebuild(1)
            self.assertEqual(rf.remaining, 1)
            with patch.object(
                rf._primary,
                "read",
                side_effect=OSError("old read"),
            ):
                self.assertEqual(rf.read(0), b"AAAA")

    def test_foreground_flush_syncs_only_old_but_old_errors_are_reported(self):
        self.make_pair(b"0000", b"xxxx")
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            buf = Buffer(rf, capacity=1)
            buf.write(0, b"AAAA")

            with patch.object(
                rf._replacement, "write", side_effect=OSError("new write")
            ), patch.object(
                rf._replacement,
                "sync",
                side_effect=AssertionError("new sync is not ordinary flush"),
            ):
                buf.flush()

            self.assertEqual(self.primary.read_bytes(), b"AAAA")
            self.assertEqual(rf.remaining, 1)

            buf.write(0, b"BBBB")
            with patch.object(
                rf._primary, "sync", side_effect=OSError("old sync")
            ):
                with self.assertRaisesRegex(OSError, "old sync"):
                    buf.flush()

    def test_acceptance_three_failed_promote_sync_then_dirty_flush_on_new(self):
        self.make_pair()
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            buf = Buffer(rf, capacity=1)
            rf.rebuild(2)
            self.assertEqual(rf.remaining, 0)

            # A newer page-1 value remains dirty only in the Buffer.
            buf.write(1, b"BBBB")
            primary_before = self.primary.read_bytes()
            replacement_before = self.replacement.read_bytes()

            real_new_sync = rf._replacement.sync
            fail_next_sync = True

            def sync_once_failure():
                nonlocal fail_next_sync
                if fail_next_sync:
                    fail_next_sync = False
                    raise OSError("injected replacement sync failure")
                return real_new_sync()

            with patch.object(
                rf._replacement, "sync", side_effect=sync_once_failure
            ):
                with self.assertRaisesRegex(
                    OSError, "replacement sync failure"
                ):
                    rf.promote()

                self.assertFalse(rf._promoted)
                self.assertEqual(
                    self.primary.read_bytes(), primary_before
                )
                self.assertEqual(
                    self.replacement.read_bytes(), replacement_before
                )

                # While promotion has not succeeded, sync is still old-disk.
                with patch.object(rf._primary, "sync") as old_sync:
                    rf.sync()
                    old_sync.assert_called_once_with()

                rf.promote()
                self.assertTrue(rf._promoted)

                # The original Buffer still serves its dirty latest value.
                self.assertEqual(buf.read(1), b"BBBB")
                buf.flush()

            self.assertEqual(self.primary.read_bytes(), b"00001111")
            self.assertEqual(
                self.replacement.read_bytes(), b"0000BBBB"
            )

            new_reads = []
            original_new_read = rf._replacement.read

            def spy_new_read(page):
                new_reads.append(page)
                return original_new_read(page)

            with patch.object(
                rf._primary,
                "read",
                side_effect=AssertionError("old read after promote"),
            ), patch.object(
                rf._replacement, "read", side_effect=spy_new_read
            ):
                self.assertEqual(buf.read(0), b"0000")
                self.assertEqual(new_reads, [0])

            # A later dirty eviction must also write only the new disk.
            buf.write(0, b"CCCC")
            with patch.object(
                rf._primary,
                "write",
                side_effect=AssertionError("old write after promote"),
            ):
                self.assertEqual(buf.read(1), b"BBBB")

            self.assertEqual(self.primary.read_bytes(), b"00001111")
            self.assertEqual(
                self.replacement.read_bytes(), b"CCCCBBBB"
            )

            # Removing the old path must not affect post-promotion misses.
            self.primary.unlink()
            self.assertEqual(buf.read(0), b"CCCC")

            # Repeated promotion does not synchronize or switch again.
            with patch.object(rf._replacement, "sync") as sync_mock:
                rf.promote()
                sync_mock.assert_not_called()
            self.assertEqual(rf.remaining, 0)
            with patch.object(rf._replacement, "write") as write_mock:
                rf.rebuild(1)
                write_mock.assert_not_called()

    def test_close_does_not_flush_dirty_buffer_page(self):
        self.make_pair(b"0000", b"xxxx")
        rf = ReplacementFile(self.primary, self.replacement, page_size=4)
        buf = Buffer(rf, capacity=1)
        buf.write(0, b"AAAA")
        rf.close()
        self.assertEqual(self.primary.read_bytes(), b"0000")
        self.assertEqual(self.replacement.read_bytes(), b"xxxx")

        # Idempotent close.
        rf.close()

    def test_rebuild_does_not_change_buffer_lru_order(self):
        self.primary.write_bytes(b"aaaabbbbcccc")
        self.replacement.write_bytes(b"xxxxxxxxxxxx")
        with ReplacementFile(
            self.primary, self.replacement, page_size=4
        ) as rf:
            buf = Buffer(rf, capacity=2)
            buf.read(0)
            buf.read(1)
            order_before = list(buf._pages)
            rf.rebuild(3)
            self.assertEqual(list(buf._pages), order_before)
            self.assertEqual(buf.read(0), b"aaaa")


if __name__ == "__main__":
    main()
