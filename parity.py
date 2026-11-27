"""Resident three-data-plus-XOR parity backend for :class:`cache.Buffer`.

``ParityFile`` wraps four already-created, equally sized block files that stay
online together.  The first three paths hold data members 0-2; the fourth path
holds the XOR parity member.  Logical page ``3 * s + i`` maps to physical page
``s`` of data member ``i`` (``i`` in 0-2).  Parity member 3, physical page
``s``, is the bytewise XOR of the three complete logical pages of stripe ``s``.
The caller prepares the initial files using that relation; opening validates
only arguments, geometry and file identity.  It does not read, recompute or
format any page.

A data or parity member whose write reports ``OSError`` may have left a partial
page on disk, so it is disqualified for the rest of the session.  Ordinary
operations never read or write a disqualified member and never restore its
qualification on their own.  A read error is not evidence of silent damage and
never disqualifies a member.  :meth:`ParityFile.repair` rebuilds one degraded
stripe in place and restores the member only after a successful sync.
"""

import os

from blocks import BlockFile


MAX_PAGE_COUNT = 262_144
MAX_PAGE_SIZE = 4_096

DATA_MEMBERS = 3
MEMBER_COUNT = 4
PARITY_MEMBER = 3

_ORIGINAL_BLOCK_FILE = BlockFile

__all__ = ["ParityFile"]


def _block_file_class():
    """Resolve either common patch target for deterministic fault injection."""
    block_file_cls = globals()["BlockFile"]
    if block_file_cls is not _ORIGINAL_BLOCK_FILE:
        return block_file_cls
    return BlockFile


def _xor_into(target, data):
    """XOR ``data`` into the mutable bytearray ``target`` in place."""
    for offset, byte in enumerate(data):
        target[offset] ^= byte


def _xor_bytes(first, *rest):
    """Return the bytewise XOR of one or more equally sized byte strings."""
    result = bytearray(first)
    for data in rest:
        _xor_into(result, data)
    return bytes(result)


class ParityFile:
    """Four equal block files with one XOR member per three-page stripe.

    The object is a context manager.  Closing it closes the four underlying
    :class:`~blocks.BlockFile` descriptors without synchronizing any of them.
    Reads/writes and maintenance calls must be serialized by one process; no
    other handles may write to or resize the files.
    """

    def __init__(self, paths, *, page_size):
        if type(page_size) is not int or isinstance(page_size, bool):
            raise ValueError("page_size must be an integer from 1 through 4096")
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError("page_size must be an integer from 1 through 4096")

        try:
            if isinstance(paths, (str, bytes)):
                raise TypeError("paths must be a sequence, not one path")
            given = list(paths)
        except TypeError:
            raise ValueError(
                "paths must be a sequence of four distinct existing files"
            ) from None
        if len(given) != MEMBER_COUNT:
            raise ValueError(
                "paths must name exactly four files: three data members "
                "followed by one parity member"
            )

        self.page_size = page_size
        block_file_cls = _block_file_class()
        self._members = []
        try:
            for path in given:
                self._members.append(
                    block_file_cls(path, page_size=page_size)
                )

            identities = set()
            for member in self._members:
                stat = os.fstat(member._fd)
                identity = (stat.st_dev, stat.st_ino)
                if identity in identities:
                    raise ValueError(
                        "paths must name four different files "
                        "(hard links are not allowed)"
                    )
                identities.add(identity)

            page_count = self._members[0].pages
            for member in self._members[1:]:
                if member.pages != page_count:
                    raise ValueError(
                        "all four members must have equal page counts"
                    )
            if not 1 <= page_count <= MAX_PAGE_COUNT:
                raise ValueError(
                    "each member must hold from 1 through 262144 pages"
                )
            self.stripes = page_count
            # ``pages`` is the addressable logical space required by the
            # Buffer backend convention: three pages per stripe.
            self.pages = page_count * DATA_MEMBERS
        except BaseException:
            for member in self._members:
                try:
                    member.close()
                except OSError:
                    pass
            self._members = []
            raise

        # stripe -> member number whose current bytes are untrusted.  At most
        # one member per stripe is degraded; the fault model does not promise
        # service after a second member write failure in the same stripe.
        self._degraded = {}
        # Stripes that lost two members before repair; they cannot be read,
        # written or repaired safely in this session.
        self._fatal = set()

    # -- geometry ---------------------------------------------------------

    def _logical_pages(self):
        return self.pages

    def check(self, page):
        """Validate a zero-based logical page using BlockFile conventions."""
        if type(page) is not int or not 0 <= page < self._logical_pages():
            raise IndexError("page outside the backing stripe array")

    def _check_stripe(self, stripe):
        if type(stripe) is not int or isinstance(stripe, bool):
            raise IndexError("stripe must be an integer member page number")
        if not 0 <= stripe < self.stripes:
            raise IndexError("stripe outside the backing file")

    def _check_stripe_usable(self, stripe):
        if stripe in self._fatal:
            raise OSError(
                "stripe {} lost two members and must be recovered "
                "out of band".format(stripe)
            )

    # -- ordinary page I/O ---------------------------------------------

    def read(self, page):
        """Read one complete logical page, reconstructing when needed."""
        self.check(page)
        stripe, member = divmod(page, DATA_MEMBERS)
        self._check_stripe_usable(stripe)
        degraded = self._degraded.get(stripe)

        if degraded != member:
            try:
                return self._members[member].read(stripe)
            except OSError as exc:
                direct_error = exc
        else:
            direct_error = None

        return self._reconstruct_read(stripe, member, degraded, direct_error)

    def _reconstruct_read(self, stripe, missing, degraded, direct_error):
        """Rebuild ``missing`` from every other usable member of the stripe.

        A disqualified member is never read.  Exactly three usable sources are
        required (two sibling data pages plus the parity page); anything less
        cannot produce the complete page and is reported as ``OSError``.
        """
        sources = []
        for member in range(DATA_MEMBERS):
            if member != missing and member != degraded:
                sources.append(member)
        if degraded != PARITY_MEMBER:
            sources.append(PARITY_MEMBER)

        if len(sources) != MEMBER_COUNT - 1:
            raise OSError(
                "stripe {} page {} cannot be reconstructed: not enough "
                "usable members".format(stripe, missing)
            ) from direct_error

        scratch = bytearray(self.page_size)
        for member in sources:
            try:
                data = self._members[member].read(stripe)
            except OSError as exc:
                raise OSError(
                    "stripe {} page {} cannot be reconstructed".format(
                        stripe, missing
                    )
                ) from exc
            _xor_into(scratch, data)
        return bytes(scratch)

    def write(self, page, data):
        """Write one complete logical page and update its stripe's parity.

        All evidence needed to compute the new parity page is gathered before
        the first member write.  A stripe whose parity member is degraded
        accepts the new data page directly (parity is left untouched and is
        rebuilt later); a degraded data member is neither read nor written,
        and its logical page is represented by the parity member.
        """
        self.check(page)
        if not isinstance(data, bytes) or len(data) != self.page_size:
            raise ValueError("write requires exactly one page of bytes")
        stripe, target = divmod(page, DATA_MEMBERS)
        self._check_stripe_usable(stripe)
        degraded = self._degraded.get(stripe)

        if degraded == PARITY_MEMBER:
            # Parity is unusable and may not be touched.  The target data
            # member receives the complete new page; repair later rebuilds
            # the parity member from the three data pages.
            self._execute(stripe, degraded, [(target, data)])
            return

        if degraded == target:
            # The logical target is represented by parity.  Encode the new
            # page there from the two healthy siblings; the physical partial
            # member keeps its bytes and is never read or written.
            siblings = self._read_siblings(stripe, target, degraded)
            parity = _xor_bytes(data, *siblings)
            self._execute(stripe, degraded, [(PARITY_MEMBER, parity)])
            return

        if degraded is not None:
            # A different data member is degraded.  Its intended value is
            # still reflected by the healthy parity member, so a delta update
            # keeps later repair correct without reading the bad member.
            old_target = self._members[target].read(stripe)
            old_parity = self._members[PARITY_MEMBER].read(stripe)
            parity = _xor_bytes(old_parity, old_target, data)
            self._execute(
                stripe, degraded, [(target, data), (PARITY_MEMBER, parity)]
            )
            return

        # Healthy stripe: the two-read delta form is tried first.  Only a read
        # error widens this to the sibling form, still within the four-read
        # error budget and never retrying the same member page.
        parity = self._healthy_parity(stripe, target, data)
        self._execute(
            stripe, degraded, [(target, data), (PARITY_MEMBER, parity)]
        )

    def _healthy_parity(self, stripe, target, data):
        try:
            old_target = self._members[target].read(stripe)
        except OSError:
            pass
        else:
            try:
                old_parity = self._members[PARITY_MEMBER].read(stripe)
            except OSError:
                pass
            else:
                return _xor_bytes(old_parity, old_target, data)

        # A read error leaves the old value unknown only through that member;
        # two healthy siblings plus the new page fully determine the new
        # parity because new XOR = new page XOR both siblings.
        siblings = self._read_siblings(stripe, target, None)
        return _xor_bytes(data, *siblings)

    def _read_siblings(self, stripe, target, degraded):
        """Read both other data members of a stripe, never a degraded one."""
        values = []
        for member in range(DATA_MEMBERS):
            if member == target or member == degraded:
                continue
            try:
                values.append(self._members[member].read(stripe))
            except OSError as exc:
                raise OSError(
                    "stripe {} cannot compute the new parity value".format(
                        stripe
                    )
                ) from exc
        if len(values) != DATA_MEMBERS - 1:
            raise OSError(
                "stripe {} cannot compute the new parity value".format(stripe)
            )
        return values

    def _execute(self, stripe, degraded, planned):
        """One attempt per planned member write, with pair-failure rules.

        With no prior degradation, a single failed member does not fail the
        write-back: the member becomes disqualified and the other complete
        component keeps the new value readable.  A second distinct member
        failure in the same stripe is outside the promised fault model, so the
        stripe becomes fatal and the call reports ``OSError``.
        """
        failed = []
        for member, data in planned:
            try:
                self._members[member].write(stripe, data)
            except OSError as exc:
                failed.append((member, exc))

        if not failed:
            return
        if degraded is None and len(failed) == 1:
            # First fault in a healthy stripe: disqualify the failed member;
            # the other complete component serves the new value.
            self._degraded[stripe] = failed[0][0]
            return

        # Two failures in one write-back, or another member failing while a
        # stripe is already degraded, is outside the promised fault model.
        # Never report this write-back as successful.  The first failed member
        # is still recorded as untrusted for observability.
        self._degraded[stripe] = failed[0][0]
        self._fatal.add(stripe)
        raise OSError(
            "stripe {} cannot continue after member write failure(s): "
            "{}".format(stripe, ", ".join(str(m) for m, _ in failed))
        ) from failed[-1][1]

    def sync(self):
        """Synchronize all four members, including earlier spill writes.

        Every member is attempted even after a failure; the first ``OSError``
        is then reported to the caller.
        """
        first_error = None
        for member in range(MEMBER_COUNT):
            try:
                self._members[member].sync()
            except OSError as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    # -- maintenance ------------------------------------------------------

    def degraded(self, stripe):
        """Return the disqualified member of ``stripe``, or ``None``."""
        self._check_stripe(stripe)
        return self._degraded.get(stripe)

    def repair(self, stripe):
        """Rebuild one degraded stripe's member in place and sync it.

        Returns ``False`` without I/O for a healthy stripe.  Otherwise the
        missing page is reconstructed from the other three members, written
        exactly once to the disqualified member, and synchronized.  Only after
        that success does the member become usable again.  Any error leaves it
        disqualified and the call can be retried.
        """
        self._check_stripe(stripe)
        self._check_stripe_usable(stripe)
        member = self._degraded.get(stripe)
        if member is None:
            return False

        rebuilt = self._rebuild_member(stripe, member)
        try:
            self._members[member].write(stripe, rebuilt)
        except OSError as exc:
            raise OSError(
                "stripe {} member {} repair write failed".format(
                    stripe, member
                )
            ) from exc
        try:
            self._members[member].sync()
        except OSError as exc:
            raise OSError(
                "stripe {} member {} repair sync failed".format(
                    stripe, member
                )
            ) from exc

        del self._degraded[stripe]
        return True

    def _rebuild_member(self, stripe, missing):
        sources = []
        for member in range(DATA_MEMBERS):
            if member != missing:
                sources.append(member)
        if missing != PARITY_MEMBER:
            sources.append(PARITY_MEMBER)
        if len(sources) != MEMBER_COUNT - 1:
            raise OSError(
                "stripe {} member {} cannot be rebuilt".format(stripe, missing)
            )

        scratch = bytearray(self.page_size)
        for member in sources:
            try:
                data = self._members[member].read(stripe)
            except OSError as exc:
                raise OSError(
                    "stripe {} member {} cannot be rebuilt".format(
                        stripe, missing
                    )
                ) from exc
            _xor_into(scratch, data)
        return bytes(scratch)

    # -- lifecycle --------------------------------------------------------

    def close(self):
        """Close every member without flushing or synchronizing anything."""
        for member in self._members:
            member.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return None
