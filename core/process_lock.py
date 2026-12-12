from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def process_file_lock(path: str | Path) -> Iterator[None]:
    """Blocking one-byte lock for ledgers shared by multiple job processes."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        # Windows can lock a byte beyond EOF. A write before acquiring that
        # byte races another worker opening the same empty lock file.
        handle.seek(0)
        if os.name == "nt":
            import msvcrt,errno,time

            # LK_LOCK sleeps one whole second per collision and fails after ten
            # tries. A real blocking mutex must also tolerate a long snapshot.
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES,errno.EAGAIN,errno.EDEADLK}:raise
                    time.sleep(.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def stop_process(pid, created):
    """Kill only the exact owned process identity and its descendants after a deadline."""
    import psutil
    try:
        parent = psutil.Process(pid)
        if parent.create_time() != created:
            return
        children = parent.children(recursive=True)
        for process in reversed(children):
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        parent.terminate()
        _, alive = psutil.wait_procs([parent, *children], timeout=1)
        for process in alive:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=1)
    except psutil.NoSuchProcess:
        pass


