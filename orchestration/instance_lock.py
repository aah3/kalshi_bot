"""
orchestration/instance_lock.py

One running worker per blotter. Two workers on the same database would each
think the position slot is free and trade it twice, for example when autostart
fires while a manual session is still up.

The operating system drops the lock when the process ends, even in a crash, so
a leftover ``.lock`` file never blocks a restart.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import IO


def acquire_instance_lock(db_path: str | Path) -> IO[bytes] | None:
    """
    Lock ``<db_path>.lock``. Returns the open file, which the caller must keep
    referenced for the life of the process, or None if another process has it.
    """
    path = Path(f"{db_path}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
