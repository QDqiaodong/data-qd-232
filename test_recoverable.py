"""Acceptance tests for recoverable atomic batches.

The crash branches use deterministic child-process hooks: a pwrite wrapper
writes part of a page and then calls ``os._exit`` immediately.  There are no
sleeps, threads, or timing-dependent operations.
"""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from cache import (
    Buffer,
    ExportPressureError,
    RecoverableBufferError,
)
from blocks import BlockFile


PAGE_SIZE = 4
CAPACITY = 1

OLD0 = b"0000"
OLD1 = b"1111"
OLD2 = b"2222"
NEW0 = b"CCCC"
NEW1 = b"BBBB"
NEXT0 = b"DDDD"
NEXT1 = b"EEEE"


def three_page_image():
    return OLD0 + OLD1 + OLD2


def four_page_image():
    return b"".join(bytes((ord("0") + i,)) * 4 for i in range(4))


def recovery_path(path):
    return os.fspath(path) + ".recover"


TEST_FILE = Path(__file__).resolve()


def run_child(mode, path, expected_code=0):
    proc = subprocess.run(
        [
            sys.executable,
            str(TEST_FILE),
            "--child",
            mode,
            os.fspath(path),
        ],
        text=True,
        capture_output=True,
    )
    if expected_code is not None:
        assert proc.returncode == expected_code, (
            f"child {mode} exited {proc.returncode}, "
            f"expected {expected_code}\nSTDOUT:\n{proc.stdout}\n"
            f"STDERR:\n{proc.stderr}"
        )
    return proc


def read_all_pages(path, pages=3):
    with BlockFile(path, page_size=PAGE_SIZE) as disk:
        return tuple(disk.read(i) for i in range(pages))


def child_dirty_exit(path):
    buf = Buffer.open_recoverable(
        path, page_size=PAGE_SIZE, capacity=CAPACITY
    )
    buf.write(0, b"AAAA")
    buf.write(1, NEW1)  # capacity 1 evicts page 0 into recovery storage.

    # The evicted latest page is immediately readable.  This miss also
    # evicts the clean/latest copy of page 1 into its reusable slot.
    if buf.read(0) != b"AAAA":
        raise AssertionError("evicted latest page was not read")

    buf.write(0, NEW0)
    buf.read(2)  # Evict and overwrite page 0's existing slot once more.
    os._exit(0)


def child_commit_exit(path):
    buf = Buffer.open_recoverable(
        path, page_size=PAGE_SIZE, capacity=CAPACITY
    )
    buf.write(0, b"AAAA")
    buf.write(1, NEW1)
    if buf.read(0) != b"AAAA":
        raise AssertionError("evicted latest page was not read")
    buf.write(0, NEW0)
    buf.read(2)
    buf.flush()
    # Exit without context-manager cleanup after a successful commit.
    os._exit(0)


def child_next_batch_exit(path):
    buf = Buffer.open_recoverable(
        path, page_size=PAGE_SIZE, capacity=CAPACITY
    )
    buf.write(0, NEXT0)
    buf.write(1, NEXT1)  # Evicts NEXT0 into an emptied/reused slot.
    os._exit(0)


def child_export_reject_exit(path):
    buf = Buffer.open_recoverable(
        path, page_size=PAGE_SIZE, capacity=CAPACITY
    )
    export = buf.begin_export(extra_pages=1)
    buf.write(0, b"AAAA")
    buf.write(1, b"BBBB")  # Uses the single export protection slot.

    try:
        buf.flush()
    except ExportPressureError:
        print("CHILD_REJECTED", flush=True)
    else:
        raise AssertionError("flush unexpectedly had enough export quota")

    # Terminate immediately after the rejected call, without consuming page 0.
    os._exit(0)


def child_export_commit_exit(path):
    buf = Buffer.open_recoverable(
        path, page_size=PAGE_SIZE, capacity=CAPACITY
    )
    export = buf.begin_export(extra_pages=1)
    buf.write(0, b"AAAA")
    buf.write(1, b"BBBB")

    try:
        buf.flush()
    except ExportPressureError:
        print("CHILD_REJECTED", flush=True)

    page, old0 = next(export)
    if (page, old0) != (0, OLD0):
        raise AssertionError((page, old0))

    # Reuse the released slot to protect page 1 and commit the same batch.
    buf.flush()
    print("CHILD_COMMITTED", flush=True)
    os._exit(0)


def install_kill_on_data_fd(data_fd, *, exit_code):
    real_pwrite = os.pwrite

    def fake_pwrite(fd, data, offset):
        if fd == data_fd:
            # Deterministic half-page write, then immediate process death.
            real_pwrite(fd, data[:2], offset)
            os._exit(exit_code)
        return real_pwrite(fd, data, offset)

    os.pwrite = fake_pwrite


def install_kill_on_data_path(path, *, exit_code):
    target = os.stat(path)
    target_id = (target.st_dev, target.st_ino)
    real_pwrite = os.pwrite

    def fake_pwrite(fd, data, offset):
        stat = os.fstat(fd)
        if (stat.st_dev, stat.st_ino) == target_id:
            real_pwrite(fd, data[:2], offset)
            os._exit(exit_code)
        return real_pwrite(fd, data, offset)

    os.pwrite = fake_pwrite


def child_torn_commit_exit(path):
    buf = Buffer.open_recoverable(path, page_size=PAGE_SIZE, capacity=2)
    install_kill_on_data_fd(buf._backing._fd, exit_code=42)

    # Both pages remain resident until flush, as required by this acceptance.
    buf.write(0, b"AAAA")
    buf.write(1, b"BBBB")
    buf.flush()
    raise AssertionError("fault injection did not terminate the child")


def child_recover_kill_exit(path):
    # Installed before open so it interrupts recovery's first data redo.
    install_kill_on_data_path(path, exit_code=43)
    Buffer.open_recoverable(path, page_size=PAGE_SIZE, capacity=2)
    raise AssertionError("fault injection did not terminate recovery")


def child_main(mode, path):
    handlers = {
        "dirty-exit": child_dirty_exit,
        "commit-exit": child_commit_exit,
        "next-batch-exit": child_next_batch_exit,
        "export-reject-exit": child_export_reject_exit,
        "export-commit-exit": child_export_commit_exit,
        "torn-commit-exit": child_torn_commit_exit,
        "recover-kill-exit": child_recover_kill_exit,
    }
    handlers[mode](path)


class RecoverableAcceptanceTest(TestCase):
    def test_rollback_commit_and_return_to_latest_committed_batch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            rollback_path = root / "rollback"
            rollback_path.write_bytes(three_page_image())
            run_child("dirty-exit", rollback_path, 0)

            # No commit marker/data write happened before process death.
            self.assertEqual(rollback_path.read_bytes(), three_page_image())
            with Buffer.open_recoverable(
                rollback_path, page_size=4, capacity=1
            ) as buf:
                values = (buf.read(0), buf.read(1), buf.read(2))
            self.assertEqual(values, (OLD0, OLD1, OLD2))
            self.assertEqual(read_all_pages(rollback_path), values)
            print("rollback branch reopened pages:", values)

            commit_path = root / "commit"
            commit_path.write_bytes(three_page_image())
            run_child("commit-exit", commit_path, 0)
            expected_new = (NEW0, NEW1, OLD2)
            self.assertEqual(
                commit_path.read_bytes(), b"".join(expected_new)
            )
            with Buffer.open_recoverable(
                commit_path, page_size=4, capacity=1
            ) as buf:
                values = (buf.read(0), buf.read(1), buf.read(2))
            self.assertEqual(values, expected_new)
            print("committed branch reopened pages:", values)

            # A new uncommitted batch must restore the latest flush, not the
            # original file.
            run_child("next-batch-exit", commit_path, 0)
            self.assertEqual(
                commit_path.read_bytes(), b"".join(expected_new)
            )
            with Buffer.open_recoverable(
                commit_path, page_size=4, capacity=1
            ) as buf:
                values = (buf.read(0), buf.read(1), buf.read(2))
            self.assertEqual(values, expected_new)
            print("next-batch rollback reopened pages:", values)

    def test_context_exit_without_flush_does_not_commit(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(three_page_image())

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                buf.write(0, b"AAAA")
                buf.write(1, b"BBBB")  # Evicts page 0 to recovery storage.
                self.assertEqual(buf.read(0), b"AAAA")
            # Exiting the context must not implicitly call flush().

            self.assertEqual(path.read_bytes(), three_page_image())
            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                values = (buf.read(0), buf.read(1), buf.read(2))
            self.assertEqual(values, (OLD0, OLD1, OLD2))

    def test_export_quota_rejection_then_cursor_release_and_subprocesses(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(four_page_image())

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                export = buf.begin_export(extra_pages=1)
                buf.write(0, b"AAAA")
                buf.write(1, b"BBBB")  # Evicts/charges page 0.

                sidecar = Path(recovery_path(path))
                before_rejected_flush = sidecar.read_bytes()

                with mock.patch.object(
                    buf._backing, "write", wraps=buf._backing.write
                ) as data_writes, mock.patch.object(
                    buf._backing, "sync", wraps=buf._backing.sync
                ) as data_syncs, mock.patch(
                    "os.fsync", wraps=os.fsync
                ) as all_fsyncs:
                    with self.assertRaises(ExportPressureError):
                        buf.flush()

                    data_writes.assert_not_called()
                    data_syncs.assert_not_called()
                    all_fsyncs.assert_not_called()

                # The rejected call did not modify recovery records either.
                self.assertEqual(
                    sidecar.read_bytes(), before_rejected_flush
                )
                self.assertEqual(list(buf._pages), [1])
                self.assertTrue(buf._pages[1].dirty)
                self.assertEqual(buf._pages[1].data, b"BBBB")
                print(
                    "quota flush rejected before data/recovery writes or "
                    "syncs"
                )

                self.assertEqual(next(export), (0, OLD0))
                buf.flush()  # The cursor release supplies the needed slot.

                raw = Path(path).read_bytes()
                self.assertEqual(raw, b"AAAABBBB22223333")
                self.assertEqual(next(export), (1, OLD1))
                self.assertEqual(next(export), (2, OLD2))
                export.close()
                print(
                    "quota flush admitted after consuming export page 0; "
                    "active handle still returned page 1 old value"
                )

            reject_path = Path(tmp) / "reject-kill"
            reject_path.write_bytes(four_page_image())
            proc = run_child("export-reject-exit", reject_path, 0)
            self.assertIn("CHILD_REJECTED", proc.stdout)
            self.assertEqual(reject_path.read_bytes(), four_page_image())
            with Buffer.open_recoverable(
                reject_path, page_size=4, capacity=1
            ) as buf:
                reject_values = (buf.read(0), buf.read(1))
            self.assertEqual(reject_values, (OLD0, OLD1))
            print("reject-then-kill reopened pages:", reject_values)

            commit_path = Path(tmp) / "admit-kill"
            commit_path.write_bytes(four_page_image())
            proc = run_child("export-commit-exit", commit_path, 0)
            self.assertIn("CHILD_REJECTED", proc.stdout)
            self.assertIn("CHILD_COMMITTED", proc.stdout)
            self.assertEqual(
                commit_path.read_bytes(), b"AAAABBBB22223333"
            )
            with Buffer.open_recoverable(
                commit_path, page_size=4, capacity=1
            ) as buf:
                commit_values = (buf.read(0), buf.read(1))
            self.assertEqual(commit_values, (b"AAAA", b"BBBB"))
            print("admit-commit-then-kill reopened pages:", commit_values)

    def test_torn_commit_and_repeated_interruption_of_redo(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_path = root / "torn-first"
            first_path.write_bytes(three_page_image())

            run_child("torn-commit-exit", first_path, 42)
            # The child deterministically wrote the first half of page 0.
            self.assertEqual(first_path.read_bytes(), b"AA0011112222")

            with Buffer.open_recoverable(
                first_path, page_size=4, capacity=2
            ) as buf:
                direct_values = (buf.read(0), buf.read(1), buf.read(2))

            old_pair = (OLD0, OLD1, OLD2)
            new_pair = (b"AAAA", b"BBBB", OLD2)
            self.assertIn(direct_values, (old_pair, new_pair))
            self.assertEqual(direct_values, new_pair)
            self.assertEqual(first_path.read_bytes(), b"AAAABBBB2222")
            print("completed reopen after torn write:", direct_values)

            repeat_path = root / "torn-repeat"
            repeat_path.write_bytes(three_page_image())
            run_child("torn-commit-exit", repeat_path, 42)
            self.assertEqual(repeat_path.read_bytes(), b"AA0011112222")

            # Interrupt the first recovery attempt while it is redoing data.
            run_child("recover-kill-exit", repeat_path, 43)
            self.assertEqual(repeat_path.read_bytes(), b"AA0011112222")

            with Buffer.open_recoverable(
                repeat_path, page_size=4, capacity=2
            ) as buf:
                repeated_values = (buf.read(0), buf.read(1), buf.read(2))

            self.assertIn(repeated_values, (old_pair, new_pair))
            self.assertEqual(repeated_values, direct_values)
            self.assertEqual(repeat_path.read_bytes(), b"AAAABBBB2222")
            print(
                "reopen after interrupting recovery redo:",
                repeated_values,
            )

    def test_deterministic_sync_failure_poisons_buffer_until_reopen(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(three_page_image())

            with Buffer.open_recoverable(
                path, page_size=4, capacity=2
            ) as buf:
                export = buf.begin_export(extra_pages=2)
                buf.write(0, b"AAAA")
                buf.write(1, b"BBBB")

                with mock.patch.object(
                    buf._backing,
                    "sync",
                    side_effect=OSError("deterministic sync failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError, "deterministic sync failure"
                    ):
                        buf.flush()

                self.assertTrue(buf._fatal)

                def assert_unusable():
                    with self.assertRaises(RecoverableBufferError):
                        buf.read(0)
                    with self.assertRaises(RecoverableBufferError):
                        buf.write(2, b"CCCC")
                    with self.assertRaises(RecoverableBufferError):
                        buf.flush()
                    with self.assertRaises(RecoverableBufferError):
                        buf.begin_export(extra_pages=0)
                    with self.assertRaises(RecoverableBufferError):
                        next(export)

                assert_unusable()
                buf.close()
                assert_unusable()
                buf.close()  # Idempotent close.

            with Buffer.open_recoverable(
                path, page_size=4, capacity=2
            ) as reopened:
                values = (reopened.read(0), reopened.read(1), reopened.read(2))
            self.assertEqual(values, (b"AAAA", b"BBBB", OLD2))
            print("reopened after sync fault and close:", values)

    def test_recovery_record_write_fault_requires_reopen(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(three_page_image())

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                buf.write(0, b"AAAA")
                with mock.patch.object(
                    buf._journal,
                    "put_page",
                    side_effect=OSError("deterministic recovery write failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError, "recovery write failure"
                    ):
                        buf.write(1, b"BBBB")

                self.assertTrue(buf._fatal)
                with self.assertRaises(RecoverableBufferError):
                    buf.read(0)
                with self.assertRaises(RecoverableBufferError):
                    buf.flush()
                buf.close()

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as reopened:
                values = (reopened.read(0), reopened.read(1))
            self.assertEqual(values, (OLD0, OLD1))

    def test_plain_and_export_read_failures_remain_retryable(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(four_page_image())

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                # Make the cache full/dirty first.  The requested page read is
                # evaluated before eviction, so its failure must not poison.
                buf.write(0, b"AAAA")
                with mock.patch.object(
                    buf._backing,
                    "read",
                    side_effect=OSError("temporary foreground read failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError, "foreground read failure"
                    ):
                        buf.read(2)

                self.assertFalse(buf._fatal)
                self.assertFalse(buf._closed)
                self.assertEqual(buf.read(2), OLD2)
                self.assertEqual(buf.read(0), b"AAAA")

                self.assertFalse(buf._fatal)
                # begin_export commits the pending AAAA batch, so this export
                # starts at that new committed point.
                export = buf.begin_export(extra_pages=0)
                with mock.patch.object(
                    buf._backing,
                    "read",
                    side_effect=OSError("temporary export read failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError, "export read failure"
                    ):
                        next(export)

                self.assertFalse(buf._fatal)
                self.assertEqual(next(export), (0, b"AAAA"))
                export.close()

                # The healthy buffer can still commit another explicit flush.
                buf.flush()
                self.assertEqual(Path(path).read_bytes()[:4], b"AAAA")

    def test_repeated_rewrite_reuses_one_recovery_slot(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(four_page_image())
            sidecar = Path(recovery_path(path))

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                for i in range(20):
                    buf.write(0, bytes((65 + (i % 26),)) * 4)
                    buf.read(1)  # Force the dirty page through eviction.

                # One 64-byte slot header plus one 4-byte page after the
                # 128-byte superblock region.
                self.assertEqual(sidecar.stat().st_size, 128 + 64 + 4)

                for i in range(20, 100):
                    buf.write(0, bytes((65 + (i % 26),)) * 4)
                    buf.read(1)

                self.assertEqual(sidecar.stat().st_size, 128 + 64 + 4)
                buf.flush()

            with Buffer.open_recoverable(
                path, page_size=4, capacity=1
            ) as buf:
                self.assertEqual(buf.read(0), bytes((65 + (99 % 26),)) * 4)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--child":
        child_main(sys.argv[2], sys.argv[3])
    else:
        import unittest

        unittest.main()
