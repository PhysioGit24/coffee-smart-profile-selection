"""Writing the JSON files under data/ without losing what is already in them.

A plain write_text truncates the file first, so a power cut, a full disk or a
second writer at the wrong moment leaves half a file. For a shot log that is
every shot ever pulled on a bean. Everything that rewrites user data goes
through here.
"""

import contextlib
import json
import os
import pathlib
import threading
from typing import Any

try:
    import fcntl
except ImportError:          # Windows: the thread lock still covers one process
    fcntl = None             # type: ignore[assignment]

_threads = threading.RLock()
_held = threading.local()


def write(path: pathlib.Path, obj: Any) -> None:
    """Replace `path` in one step: a reader sees the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(folder: pathlib.Path):
    """Hold `folder` for a read-change-write. Covers the server's threads and a
    `recommend` command running beside it. Re-entrant within a thread."""
    with _threads:
        if fcntl is None or getattr(_held, "depth", 0):
            yield
            return
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / ".lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            _held.depth = 1
            try:
                yield
            finally:
                _held.depth = 0
