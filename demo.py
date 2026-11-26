from pathlib import Path
from tempfile import TemporaryDirectory

from blocks import BlockFile
from cache import Buffer


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "disk"
        path.write_bytes(b"aaaabbbbcccc")
        with BlockFile(path, page_size=4) as disk:
            pages = Buffer(disk, capacity=2)
            pages.write(0, b"AAAA")
            pages.write(1, b"BBBB")
            before = path.read_bytes()
            assert pages.read(0) == b"AAAA"
            assert pages.read(2) == b"cccc"
            evicted = path.read_bytes()
            pages.flush()
        with BlockFile(path, page_size=4) as reopened:
            after = b"".join(map(reopened.read, range(reopened.pages)))
        assert (before, evicted, after) == (b"aaaabbbbcccc", b"aaaaBBBBcccc", b"AAAABBBBcccc")
        for name, image in zip(("cached", "evicted", "reopened"), (before, evicted, after)):
            print(f"{name}: {image.decode()}")
