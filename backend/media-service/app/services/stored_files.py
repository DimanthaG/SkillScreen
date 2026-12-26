"""Result types shared by the Azure and local storage backends."""
from datetime import datetime
from typing import Callable, Iterator, NamedTuple


class MergedFile(NamedTuple):
    uri: str
    size: int
    checksum: str   # sha256 hex of the merged bytes
    sources: list   # chunk blobs/paths that went into it


class StoredBlob(NamedTuple):
    size: int
    etag: str
    last_modified: datetime
    read: Callable[[int, int], Iterator[bytes]]   # (start, length)
